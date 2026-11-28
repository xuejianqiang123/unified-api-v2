// Package relay 中转站 provider：把用户自带的 OpenAI 兼容中转站纳入统一网关，
// 以「一个 base_url + 多个 key」为单位做号池管理，支持请求内换 key 与冷却自愈。
//
// 设计约束（用户 2026-11-26 确认）：
//   - 接口形态：标准 OpenAI（POST {base_url}/v1/chat/completions）。
//   - 模型名：网关别名同名；站点实际模型名不同时用 endpoint.model_map 映射。
//   - 一个 base_url 有多个 key，需要能切换（轮换 + 首字节前失败换 key 重放）。
//
// 与 internal/pool（WorkBuddy auth 号池）刻意分开：relay key 只有「字符串 + 健康态」，
// 没有 refresh token / 积分 / realm / 签到那套重状态，复用会让两边互相污染。
package relay

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/url"
	"strings"
	"time"
)

const (
	DefaultCooldownBase = 10 * time.Minute // 失败冷却基数（429/传输层）
	DefaultCooldownMax  = 2 * time.Hour    // 指数退避封顶
	DefaultMaxAttempts  = 8                // 单请求最多换几个 key（防异常配置下无限重试）
)

// EndpointSeed config.json 里的初始种子：首次启动（relay.json 不存在）时用它初始化。
// 之后 relay.json 是权威，面板增删改只写 relay.json，不回写 config.json。
type EndpointSeed struct {
	Name     string            `json:"name"`
	BaseURL  string            `json:"base_url"`
	ModelMap map[string]string `json:"model_map,omitempty"`
	Keys     []KeySeed         `json:"keys"`
}

// KeySeed 种子 key。明文只在 config.json（管理员手写）与 relay.json（0600）出现。
type KeySeed struct {
	Key      string `json:"key"`
	Name     string `json:"name,omitempty"`
	Priority int    `json:"priority,omitempty"`
}

// Options 由 cmd/server 从 config.json 装配后传入，relay 包不依赖 cmd 层。
type Options struct {
	StateFile    string
	CooldownBase time.Duration
	CooldownMax  time.Duration
	MaxAttempts  int
	// SelectionMode 选号策略：
	//   - "sticky"（生产默认）：成功请求连续用同一把 key，失败/冷却才换；
	//   - "round_robin"：每次请求换下一把健康 key（原行为，配置可切回）。
	SelectionMode string
	Seed          []EndpointSeed
}

// normalize 归一：空值回落默认，非法值报错（fail-fast，风格同 cmd/server config.normalize）。
func (o Options) normalize() (Options, error) {
	o.StateFile = strings.TrimSpace(o.StateFile)
	if o.CooldownBase <= 0 {
		o.CooldownBase = DefaultCooldownBase
	}
	if o.CooldownMax <= 0 {
		o.CooldownMax = DefaultCooldownMax
	}
	if o.CooldownMax < o.CooldownBase {
		o.CooldownMax = o.CooldownBase
	}
	if o.MaxAttempts <= 0 {
		o.MaxAttempts = DefaultMaxAttempts
	}
	o.SelectionMode = strings.ToLower(strings.TrimSpace(o.SelectionMode))
	if o.SelectionMode == "" {
		// 包级默认保持 round_robin（库调用方零回归）；生产默认由 cmd/server 显式设 sticky。
		o.SelectionMode = "round_robin"
	}
	if o.SelectionMode != "round_robin" && o.SelectionMode != "sticky" {
		return o, fmt.Errorf("selection_mode: must be sticky or round_robin, got %q", o.SelectionMode)
	}
	return o, nil
}

// StateFile relay.json 的完整内容。整个结构（含明文 key）以 0600 落盘。
type StateFile struct {
	Endpoints []EndpointState `json:"endpoints"`
}

// EndpointState 一个中转站站点。
type EndpointState struct {
	Name     string            `json:"name"`
	BaseURL  string            `json:"base_url"`
	ModelMap map[string]string `json:"model_map,omitempty"`
	Keys     []KeyState        `json:"keys"`
}

// KeyState 一把 key 的配置 + 运行态。
type KeyState struct {
	// Fingerprint 稳定 ID（sha256(key) 前 16 位 hex）。面板用它引用 key，
	// 既不暴露明文，又能在 key 明文不变时跨重启保持一致。
	Fingerprint  string    `json:"fingerprint"`
	Key          string    `json:"key"`
	Name         string    `json:"name,omitempty"`
	Priority     int       `json:"priority"`
	Disabled     bool      `json:"disabled"`
	CoolUntil    time.Time `json:"cool_until,omitempty"`
	ConsecFails  int       `json:"consec_fails,omitempty"`
	SuccessCount int64     `json:"success_count,omitempty"`
	ErrTotal     int64     `json:"err_total,omitempty"`
	LastErr      string    `json:"last_err,omitempty"`
	LastSuccess  time.Time `json:"last_success,omitempty"`
	LastUsed     time.Time `json:"last_used,omitempty"`
}

// fingerprint 生成 key 的稳定指纹。与网关其它处 apiKeyFP 同口径（sha256 前 16 位 hex），
// 仅用于标识与脱敏展示，不参与鉴权。
func fingerprint(key string) string {
	sum := sha256.Sum256([]byte(key))
	return hex.EncodeToString(sum[:])[:16]
}

// maskKey 面板展示用脱敏：sk-xxxxxxxx → sk-****xxxx（保留前 3 后 4）。
func maskKey(key string) string {
	k := strings.TrimSpace(key)
	if k == "" {
		return ""
	}
	if len(k) <= 8 {
		return k[:2] + "***"
	}
	return k[:3] + "***" + k[len(k)-4:]
}

// validateEndpoint 校验站点配置，返回可读错误。fail-fast 在 New 与面板写回时共用。
func validateEndpoint(e EndpointState) error {
	if strings.TrimSpace(e.Name) == "" {
		return fmt.Errorf("endpoint.name 不能为空")
	}
	raw := strings.TrimSpace(e.BaseURL)
	if raw == "" {
		return fmt.Errorf("endpoint %q 的 base_url 不能为空", e.Name)
	}
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return fmt.Errorf("endpoint %q 的 base_url 非法（须为 http/https 完整地址）: %q", e.Name, raw)
	}
	for _, k := range e.Keys {
		if strings.TrimSpace(k.Key) == "" {
			return fmt.Errorf("endpoint %q 含空 key", e.Name)
		}
	}
	return nil
}
