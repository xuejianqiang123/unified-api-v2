// quota_client.go 站点额度取回：登录换 access_token → GET /api/user/free-call。
//
// 为什么不能直接用 sk key：该接口是**用户会话**接口，只认 access_token
// （实测：用 relay 的 sk key 请求返回 AUTH_UNAUTHORIZED）。所以要按站点保存
// 一套登录凭据。
//
// 安全约束：
//   - 密码只在请求上游时用，**绝不落盘、绝不写日志**；
//   - 落盘的只有 access_token（用于免重复登录）与额度缓存，统一放在 relay.json
//     （0600），与已有的明文 key 同级保护，不新增暴露面；
//   - 面板只回显「是否已配置账号」与脱敏后的账号名，不回传密码。
//
// 频率：额度有 5 小时窗口，几分钟取一次足够；取回失败保留上次缓存并记 Err，
// 面板展示「上次值 + 失败原因」比清空更有用。
package relay

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

// quotaHTTPTimeout 单次额度取回（含登录）的总超时。
// 比聊天请求短得多：这是辅助信息，不该拖住面板。
const quotaHTTPTimeout = 20 * time.Second

// rootOfBaseURL 从 base_url 提取站点根。
//
// base_url 通常是 https://host/v1，而 /api/user/* 挂在站点根下；
// 直接拼会得到 /v1/api/user/free-call（404）。这里剥掉最后一段路径。
// 保留子目录部署（https://host/openai/v1 → https://host/openai）。
func rootOfBaseURL(base string) string {
	base = strings.TrimSpace(base)
	if base == "" {
		return ""
	}
	u, err := url.Parse(base)
	if err != nil || u.Scheme == "" || u.Host == "" {
		return strings.TrimRight(base, "/")
	}
	path := strings.TrimRight(u.Path, "/")
	if i := strings.LastIndex(path, "/"); i >= 0 {
		path = path[:i]
	}
	return u.Scheme + "://" + u.Host + path
}

// QuotaClient 针对单个站点的额度取回器。
//
// 每站点一个实例（token 与站点绑定），由 Pool 按站点名持有。
type QuotaClient struct {
	root  string
	http  *http.Client
	mu    sync.Mutex
	token string // access_token，可持久化后注入
}

// NewQuotaClient 用站点 base_url 构造。
func NewQuotaClient(baseURL string) *QuotaClient {
	return &QuotaClient{
		root: rootOfBaseURL(baseURL),
		http: &http.Client{Timeout: quotaHTTPTimeout},
	}
}

// setToken 注入已保存的 token（不发请求）。
func (c *QuotaClient) setToken(tok string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.token = tok
}

// Token 返回当前缓存的 token（供 Pool 落盘）。
func (c *QuotaClient) Token() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.token
}

// Fetch 取回额度。user/pass 用于在无有效 token 时登录。
//
// 流程：
//  1. 有 token 就直接查额度过；401 则丢掉 token 走登录再重试一次；
//  2. 无 token → 登录 → 查额度；
//  3. 登录失败把上游 message 透出（「用户名或密码错误」比「登录失败」有用）。
func (c *QuotaClient) Fetch(user, pass string) (FreeCallQuota, error) {
	c.mu.Lock()
	tok := c.token
	c.mu.Unlock()

	if tok != "" {
		q, err := c.fetchQuota(tok)
		if err == nil {
			return q, nil
		}
		if !isUnauthorized(err) {
			return FreeCallQuota{}, err
		}
		// token 过期：清掉后走登录。
		c.setToken("")
	}

	newTok, err := c.login(user, pass)
	if err != nil {
		return FreeCallQuota{}, err
	}
	c.setToken(newTok)
	return c.fetchQuota(newTok)
}

// errUnauthorized 标记 401/403，供 Fetch 决定是否重登。
type errUnauthorized struct{ msg string }

func (e *errUnauthorized) Error() string { return e.msg }

func isUnauthorized(err error) bool {
	_, ok := err.(*errUnauthorized)
	return ok
}

// login 用户名密码换 access_token。
func (c *QuotaClient) login(user, pass string) (string, error) {
	if user == "" || pass == "" {
		return "", fmt.Errorf("未配置站点登录账号（额度查询需要）")
	}
	payload, _ := json.Marshal(map[string]string{"username": user, "password": pass})
	req, err := http.NewRequestWithContext(context.Background(),
		http.MethodPost, c.root+"/api/user/login", bytes.NewReader(payload))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return "", fmt.Errorf("登录请求失败: %w", err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 32<<10))

	var env struct {
		Data struct {
			AccessToken string `json:"access_token"`
		} `json:"data"`
		Success bool   `json:"success"`
		Message string `json:"message"`
	}
	_ = json.Unmarshal(raw, &env)
	if env.Data.AccessToken == "" {
		msg := env.Message
		if msg == "" {
			msg = fmt.Sprintf("HTTP %d", resp.StatusCode)
		}
		return "", fmt.Errorf("登录失败: %s", msg)
	}
	return env.Data.AccessToken, nil
}

// fetchQuota 用 token 拉 /api/user/free-call。
func (c *QuotaClient) fetchQuota(tok string) (FreeCallQuota, error) {
	req, err := http.NewRequestWithContext(context.Background(),
		http.MethodGet, c.root+"/api/user/free-call", nil)
	if err != nil {
		return FreeCallQuota{}, err
	}
	req.Header.Set("Authorization", "Bearer "+tok)
	req.Header.Set("Accept", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return FreeCallQuota{}, fmt.Errorf("额度请求失败: %w", err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 256<<10))

	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
		return FreeCallQuota{}, &errUnauthorized{msg: fmt.Sprintf("额度接口 %d：token 失效", resp.StatusCode)}
	}
	if resp.StatusCode != http.StatusOK {
		return FreeCallQuota{}, fmt.Errorf("额度接口 HTTP %d", resp.StatusCode)
	}
	return parseFreeCall(raw)
}
