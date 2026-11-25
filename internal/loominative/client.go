package loominative

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// DefaultBaseURL 是桌面端自己使用的模型网关（见 opencode.json 的 provider.imodel.options.baseURL）。
const DefaultBaseURL = "https://loomyad.xunfei.cn/api/v1"

// VersionHeader 只做存在性检查，值取客户端版本号即可。
const VersionHeader = "0.9.39"

// Client 是原生网关的最小 HTTP 客户端。
type Client struct {
	session string
	baseURL string
	http    *http.Client
}

// NewClient 构造客户端。session 为空时请求会带空认证头并被上游拒绝，
// 调用方应先检查 Session.IsExpired。
func NewClient(session, baseURL string) *Client {
	if baseURL == "" {
		baseURL = DefaultBaseURL
	}
	return &Client{
		session: session,
		baseURL: strings.TrimRight(baseURL, "/"),
		http:    &http.Client{Timeout: 20 * time.Minute},
	}
}

// Chat 把 OpenAI 请求体原样发给原生网关，返回未读取的响应。
//
// 关键：必须**同时**带 `token: <session>` 与 `Authorization: Bearer <session>`——
// 实测只带其中一个都会得到 HTTP 200 + `{"code":"100002","desc":"缺少 token"}`。
// traceparent 缺失会让上游挂到超时（PROTOCOL.md §2）。
func (c *Client) Chat(ctx context.Context, body []byte) (*http.Response, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+"/chat/completions", bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	c.applyHeaders(req)
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, err
	}
	if err := checkBusinessError(resp); err != nil {
		_ = resp.Body.Close()
		return nil, err
	}
	return resp, nil
}

// Models 拉取上游模型目录，用于启动期校验 session 是否有效。
func (c *Client) Models(ctx context.Context) (*http.Response, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+"/models", nil)
	if err != nil {
		return nil, err
	}
	c.applyHeaders(req)
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, err
	}
	if err := checkBusinessError(resp); err != nil {
		_ = resp.Body.Close()
		return nil, err
	}
	return resp, nil
}

func (c *Client) applyHeaders(req *http.Request) {
	req.Header.Set("token", c.session)
	req.Header.Set("Authorization", "Bearer "+c.session)
	req.Header.Set("traceparent", newTraceParent())
	req.Header.Set("loomy-version", VersionHeader)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
}

// checkBusinessError 识别「HTTP 200 + 业务错误码」：上游把鉴权失败、限流都包在这种响应里，
// 若不在这里拦住，provider 会把错误 JSON 当成功响应转发，failover 也不会触发。
func checkBusinessError(resp *http.Response) error {
	if resp.StatusCode >= 400 {
		return nil // HTTP 错误交给调用方按状态码处理
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 4096))
	if err != nil {
		return fmt.Errorf("读取上游响应失败: %w", err)
	}
	// 回放已读字节，供调用方继续读取完整响应。
	resp.Body = io.NopCloser(io.MultiReader(bytes.NewReader(raw), resp.Body))

	var obj struct {
		Code string `json:"code"`
		Desc string `json:"desc"`
	}
	if json.Unmarshal(raw, &obj) != nil || obj.Code == "" {
		return nil // SSE / 正常 JSON 没有 code 字段
	}
	// 正常响应体也可能带 code 字段（上游偶尔回 code=0），只把已知错误码当错误。
	if obj.Code == "0" || obj.Code == "200" {
		return nil
	}
	return fmt.Errorf("上游业务错误 code=%s: %s", obj.Code, obj.Desc)
}

func newTraceParent() string {
	var b [24]byte
	_, _ = rand.Read(b[:])
	return "00-" + hex.EncodeToString(b[:16]) + "-" + hex.EncodeToString(b[16:]) + "-01"
}
