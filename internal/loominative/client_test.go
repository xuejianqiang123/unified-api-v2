package loominative

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// TestNativeChatHeadersAndPassthrough 守卫社区协议的两个必需认证头、
// traceparent 格式、以及原生 messages/tools 不被降级成单条 content。
func TestNativeChatHeadersAndPassthrough(t *testing.T) {
	var gotHeader http.Header
	var gotBody map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotHeader = r.Header.Clone()
		_ = json.NewDecoder(r.Body).Decode(&gotBody)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"choices\":[{\"delta\":{\"content\":\"原生回答\"}}]}\n\ndata: [DONE]\n\n")
	}))
	defer srv.Close()

	c := NewClient("test-session", srv.URL+"/api/v1")
	body := []byte(`{"model":"deepseek-v4-flash-1017","messages":[{"role":"user","content":"hi"}],` +
		`"tools":[{"type":"function","function":{"name":"get_weather"}}],"stream":true}`)
	resp, err := c.Chat(context.Background(), body)
	if err != nil {
		t.Fatalf("Chat: %v", err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	if !strings.Contains(string(raw), "原生回答") {
		t.Errorf("响应未原样透传: %s", raw)
	}

	if got := gotHeader.Get("token"); got != "test-session" {
		t.Errorf("token 头=%q，期望 test-session", got)
	}
	if got := gotHeader.Get("Authorization"); got != "Bearer test-session" {
		t.Errorf("Authorization 头=%q，期望 Bearer test-session", got)
	}
	tp := gotHeader.Get("traceparent")
	parts := strings.Split(tp, "-")
	if len(parts) != 4 || parts[0] != "00" || len(parts[1]) != 32 || len(parts[2]) != 16 || parts[3] != "01" {
		t.Errorf("traceparent 格式非法: %q", tp)
	}
	if got := gotHeader.Get("loomy-version"); got == "" {
		t.Error("缺 loomy-version 头（上游存在性检查）")
	}

	msgs, ok := gotBody["messages"].([]any)
	if !ok || len(msgs) != 1 {
		t.Errorf("messages 未原样转发: %v", gotBody["messages"])
	}
	if _, ok := gotBody["tools"]; !ok {
		t.Error("tools 未原样转发（被降级成单条 content）")
	}
}

// TestNativeChatBusinessError 守卫上游 200 + 业务码（如 100002 登录失效）被识别为错误，
// 否则 provider 会把错误 JSON 当成功响应透传，failover 也失效。
func TestNativeChatBusinessError(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"code":"100002","desc":"登录已失效，请重新登录","data":{}}`)
	}))
	defer srv.Close()

	c := NewClient("expired", srv.URL+"/api/v1")
	_, err := c.Chat(context.Background(), []byte(`{"model":"m","messages":[]}`))
	if err == nil {
		t.Fatal("业务码错误应返回 error")
	}
	if !strings.Contains(err.Error(), "登录已失效") {
		t.Errorf("错误信息应含上游原文，实际: %v", err)
	}
}
