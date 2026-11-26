// Package browserbridge 是 Go 网关到 BrowserOnly sidecar 的客户端。
//
// sidecar 把豆包原始 SSE 帧编码为 "data: <frame>\n\n"；bridge 的 Chat 返回
// 一个"解码后的原始 SSE 流"——格式与 Go net/http 直连豆包时完全一致，
// 因此下游 streamOut/wholeOut/Pump 无需任何改动。
package browserbridge

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

type Client struct {
	base   string
	http   *http.Client
	apiKey string
}

func New(base string) *Client {
	return &Client{
		base: strings.TrimRight(base, "/"),
		http: &http.Client{Timeout: 0}, // 长流由上层 ctx 与 idle/stall 控制
	}
}

type chatRequest struct {
	Account         string `json:"account"`
	Cookie          string `json:"cookie"`
	Text            string `json:"text"`
	ConversationID  string `json:"conversation_id,omitempty"`
	ModelItemKey    string `json:"model_item_key,omitempty"`
	ReasoningEffort string `json:"reasoning_effort,omitempty"`
	BotID           string `json:"bot_id,omitempty"`
	WorkMode        bool   `json:"work_mode"`
}

func decode(r io.Reader, v any) error {
	return json.NewDecoder(io.LimitReader(r, 4<<20)).Decode(v)
}

// Chat 请求 sidecar，返回解码后的豆包原始 SSE 流（调用方负责 Close）。
func (c *Client) Chat(ctx context.Context, account, cookie, text, convID, modelItemKey, reasoning, botID string, workMode bool) (io.ReadCloser, error) {
	body, err := json.Marshal(chatRequest{
		Account: account, Cookie: cookie, Text: text,
		ConversationID: convID, ModelItemKey: modelItemKey,
		ReasoningEffort: reasoning, BotID: botID, WorkMode: workMode,
	})
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.base+"/chat", bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		resp.Body.Close()
		return nil, fmt.Errorf("browser-runtime status=%d body=%s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}

	pr, pw := io.Pipe()
	go func() {
		sc := bufio.NewScanner(resp.Body)
		sc.Buffer(make([]byte, 64<<10), 4<<20)
		for sc.Scan() {
			line := sc.Text()
			// sidecar  envelope: "data: <escaped-frame>"。
			if strings.HasPrefix(line, "data: ") {
				payload := strings.TrimPrefix(line, "data: ")
				if payload == "[DONE]" {
					break
				}
				// 帧内的换行被 sidecar 转义为 "\\n"，还原后就是原始 SSE 帧。
				frame := strings.ReplaceAll(payload, `\n`, "\n")
				if frame != "" {
					if _, err := io.WriteString(pw, frame+"\n\n"); err != nil {
						break
					}
				}
			}
		}
		resp.Body.Close()
		pw.Close()
	}()
	return pr, nil
}

type quotaRequest struct {
	Account  string `json:"account"`
	Cookie   string `json:"cookie"`
	DeviceID string `json:"device_id,omitempty"`
}

// Quota 在账号专属的浏览器页面内查询豆包额度（页面 JS 注入签名与登录态）。
// 返回 sidecar 的原始 JSON（含 status/data/error），由上层 parseQuotaBrowserResponse 解析；
// sidecar 非 200 时返回可读错误，不把错误体当额度数据。
func (c *Client) Quota(ctx context.Context, account, cookie, deviceID string) ([]byte, error) {
	body, err := json.Marshal(quotaRequest{Account: account, Cookie: cookie, DeviceID: deviceID})
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.base+"/quota", bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("browser-runtime quota status=%d body=%s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	return raw, nil
}

// checkinRequest 签到请求。scene 缺省时 sidecar 用 pc_incentive_task_mvp_v3。
type checkinRequest struct {
	Account  string `json:"account"`
	Cookie   string `json:"cookie"`
	DeviceID string `json:"device_id,omitempty"`
	Scene    string `json:"scene,omitempty"`
}

// Checkin 在账号专属的浏览器页面内 POST 签到接口。
// 页面内字节 JS 自动注入 a_bogus / 动态 msToken / web_id / tea_uuid —— 纯 Go
// 拼参数链路缺这些，是 2026-11-26 夜间抓包确认的 710010702 根因。
// 返回 sidecar 原始 JSON（含 status/data/error），由上层 doCheckin 解析；
// sidecar 非 200 时返回可读错误，不把错误体当签到成功。
func (c *Client) Checkin(ctx context.Context, account, cookie, deviceID, scene string) ([]byte, error) {
	body, err := json.Marshal(checkinRequest{
		Account: account, Cookie: cookie, DeviceID: deviceID, Scene: scene,
	})
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.base+"/checkin", bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("browser-runtime checkin status=%d body=%s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	return raw, nil
}

// Health 探测 sidecar 是否可用（带短超时，避免启动阶段拖住网关）。
func (c *Client) Health() error {
	cl := &http.Client{Timeout: 3 * time.Second}
	resp, err := cl.Get(c.base + "/healthz")
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("status=%d", resp.StatusCode)
	}
	return nil
}
