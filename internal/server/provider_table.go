// provider_table.go 把「某家 provider 该怎么接」收敛到一张注册表。
//
// 为什么需要它：此前加一家 provider 要同时改四处 —— 单 provider 分发 switch、
// failover 分发 switch、validProviders 白名单、enabledProviders 的 if 链。
// 四处手工同步，漏一处就静默降级（实测踩过：概览页少两行、别名校验报未知）。
//
// 现在：Config 的扁平字段仍是**装配输入**（测试与 config 都按老样子填），
// NewHandler 一次性装成表，之后所有分发与展示逻辑只查表。
package server

import (
	"bytes"
	"context"
	"io"
	"net/http"

	"unified-api-v2/internal/relay"
)

// ProviderEntry 是一个 provider 的接线描述。
//
// 字段刻意只描述「怎么调用」，不描述「能力」——能力在 internal/providercap。
type ProviderEntry struct {
	Name string
	// Chat 实际处理聊天的函数。workbuddy 允许为 nil，表示走网关自己的
	// chatCompletions 原生路径（由 NewHandler 兜底绑定）。
	Chat http.HandlerFunc
	// AliasHeader 把客户端请求的别名写进 X-Unified-Alias，供上游回显。
	AliasHeader bool
	// SessionID 注入会话粘性头（doubao / loomy 需要，同一轮对话不能被拆成两个会话）。
	SessionID bool
	// Bypass 绕过别名分发，直接进原生聊天（workbuddy），用上下文标记防递归。
	Bypass bool
	// Order 决定 /v1/models 与面板里的展示顺序，数值小在前。
	// 加一家 provider 只需在这里给一个号，不必再去改排序函数。
	Order int
	// Healthy 返回 (健康数, 总数)；nil 表示该家没有健康概念（进程内单实例）。
	Healthy func() (int, int)
	// Checkin 可选的签到入口（面板「立即签到」用）。
	Checkin func(ctx context.Context) (kind string, credit int64, message string, err error)
	// Panel 可选的面板信息（账号/额度快照）。
	Panel func(ctx context.Context) CodeArtsPanelInfo
	// Reason 未接线时给用户的提示（指向该检查什么）。
	Reason string
	// Relay 指向 relay 号池（仅 relay 条目非 nil）。分发层用它把 X-Relay-Key
	// 回传的指纹翻译成「站点名 / 脱敏 key」，否则请求日志的账号列只有裸指纹，
	// 用户无法与账号页对应（2026-11-28 实测反馈）。
	// 注意：面板 CRUD 直接用 Config.Relay，不依赖本字段；这里只服务展示翻译。
	Relay *relay.Pool
}

// buildProviderTable 把 Config 里的扁平字段装配成注册表。
//
// 这是**唯一**知道「哪家怎么接」的地方：以后加 provider 只需要在这里加一个分支，
// 分发、白名单、展示顺序都会自动跟上。
func (c Config) buildProviderTable() map[string]*ProviderEntry {
	t := make(map[string]*ProviderEntry, 5)

	// workbuddy 恒在（进程内原生路径），Chat 由 NewHandler 兜底绑定。
	t["workbuddy"] = &ProviderEntry{
		Name:   "workbuddy",
		Bypass: true,
		Order:  10,
	}

	// 注意：**已知 provider 全部入表**，用 Chat==nil 表示「未接线」。
	// 这样优先序校验能接受历史配置里尚未启用的名字（旧行为兼容），
	// 而 enabledProviders 只返回真正接线的那些。
	t["doubao"] = &ProviderEntry{
		Name:        "doubao",
		Chat:        c.DoubaoChat,
		AliasHeader: true,
		SessionID:   true,
		Order:       20,
		Healthy:     c.DoubaoHealth,
		Reason:      "检查 providers.doubao.enabled 与启动日志",
	}
	t["trae"] = &ProviderEntry{
		Name:        "trae",
		Chat:        c.TraeChat,
		AliasHeader: true,
		Order:       30,
		Reason:      "检查 providers.trae.enabled 与 Trae2api 是否在线",
	}
	t["loomy"] = &ProviderEntry{
		Name:        "loomy",
		Chat:        c.LoomyChat,
		AliasHeader: true,
		SessionID:   true,
		Order:       40,
		Reason:      "检查启动日志与 loomy/accounts.json",
	}
	t["codearts"] = &ProviderEntry{
		Name:        "codearts",
		Chat:        c.CodeArtsChat,
		AliasHeader: true,
		Order:       50,
		Healthy:     c.CodeArtsHealth,
		Checkin:     c.CodeArtsCheckin,
		Panel:       c.CodeArtsPanel,
		Reason:      "检查 providers.codearts.enabled 与 codearts/accounts.json",
	}
	// Relay 中转站：一个 base_url + 多 key 号池，账单/会话由中转站自己管，
	// 网关只做标准 OpenAI 反代 + 内部换 key。无签到能力。
	var relayChat func(http.ResponseWriter, *http.Request)
	var relayHealth func() (int, int)
	var relayPool *relay.Pool
	// 号池已就绪但分发未启用时：保留表条目（白名单/优先序可见），Chat 留 nil 表示未接线。
	// 面板 CRUD 走 c.Relay 本身，不经过这里，所以未启用也能增删站点/key。
	if c.Relay != nil {
		// 号池与分发开关解耦：即使未启用分发，日志翻译仍需要池子（历史记录里
		// 可能有该池 key 的尝试）。Chat 才受 RelayEnabled 约束。
		relayPool = c.Relay.Pool()
		if c.RelayEnabled {
			relayChat = c.Relay.Chat
			relayHealth = relayPool.Health
		}
	}
	t["relay"] = &ProviderEntry{
		Name:        "relay",
		Chat:        relayChat,
		AliasHeader: true,
		Order:       60,
		Healthy:     relayHealth,
		Relay:       relayPool,
		Reason:      "检查 providers.relay.enabled 与 relay.json 是否配置了 key",
	}

	return t
}

// provider 查表；未接线返回 nil。
func (h *Handler) provider(name string) *ProviderEntry {
	if h.providers == nil {
		return nil
	}
	return h.providers[name]
}

// relayPool 返回 relay 号池（未接线/未装配时为 nil）。
// 分发层用它把 X-Relay-Key 指纹翻译成可读账号标签。
func (h *Handler) relayPool() *relay.Pool {
	if e := h.provider("relay"); e != nil {
		return e.Relay
	}
	return nil
}

// invokeProvider 是**唯一**知道「怎么调用一家 provider」的函数。
//
// 单 provider 路径与 failover 路径都走它，所以 session id / 别名头 / bypass
// 三处差异只写一遍 —— 这正是此前两条 switch 各自维护时最容易漏的地方。
func (h *Handler) invokeProvider(ctx context.Context, w http.ResponseWriter, r *http.Request,
	e *ProviderEntry, rewrittenBody []byte, aliasName string) {

	// 把本次尝试的账号探针注入 provider 请求：codearts / loomy 的实际账号
	// 由各自 Chat 决定，分发层无法凭配置推断。探针随 capture 创建，
	// 每次 failover 尝试独立，并发请求天然隔离。
	if capture, ok := w.(*streamCaptureWriter); ok && capture.account != nil {
		ctx = withAccountProbe(ctx, capture.account)
	}
	r2 := r.Clone(ctx)
	r2.Body = io.NopCloser(bytes.NewReader(rewrittenBody))
	r2.ContentLength = int64(len(rewrittenBody))
	r2.Header = r.Header.Clone()

	if e.AliasHeader {
		r2.Header.Set("X-Unified-Alias", aliasName)
	}
	if e.SessionID {
		r2.Header.Set(HeaderSessionID, doubaoSessionID(r))
	}
	if e.Bypass {
		r2 = r2.WithContext(context.WithValue(r2.Context(), ctxUnifiedBypass{}, true))
	}
	e.Chat(w, r2)
}
