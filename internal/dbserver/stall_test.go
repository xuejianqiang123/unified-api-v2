package dbserver

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// fakeDoubaoStall 复刻实抓的挂起流：ACK 后只有心跳，正文块全空，无 SSE_REPLY_END。
// 服务端 ACK 明确 answer_first_pending_time=180000，即首答允许挂起。
type fakeDoubaoStall struct{ srv *httptest.Server }

func newFakeDoubaoStall(t *testing.T) *fakeDoubaoStall {
	f := &fakeDoubaoStall{}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, `event: SSE_ACK`+"\n"+`data: {"ack_client_meta":{"conversation_id":"c-stall","section_id":"s-stall"}}`+"\n\n")
		_, _ = io.WriteString(w, "event: SSE_HEARTBEAT\ndata: 1\n\n")
		if fl, ok := w.(http.Flusher); ok {
			fl.Flush()
		}
		// 心跳持续但不结束；网关 stall 检测断流后这里会因客户端关闭而退出。
		tick := time.NewTicker(50 * time.Millisecond)
		defer tick.Stop()
		for {
			select {
			case <-tick.C:
				if _, err := io.WriteString(w, "event: SSE_HEARTBEAT\ndata: 1\n\n"); err != nil {
					return
				}
				if fl, ok := w.(http.Flusher); ok {
					fl.Flush()
				}
			case <-r.Context().Done():
				return
			}
		}
	}))
	t.Cleanup(f.srv.Close)
	return f
}

// TestStalledUpstreamIsVisible 锁定：上游只发心跳、无实质进展超过阈值时，
// 客户端必须收到可见提示与 finish_reason=upstream_stall，不能无限等下去。
func TestStalledUpstreamIsVisible(t *testing.T) {
	f := newFakeDoubaoStall(t)
	// heartbeat_seconds=1 让网关心跳与 stall 检测每秒跑一次；stall_timeout_seconds=1 缩短用例。
	s := newTestServerWithUpstream(t, f.srv.URL, map[string]any{
		"heartbeat_seconds":     1,
		"stall_timeout_seconds": 1,
	})

	rec := post(t, s, `{"model":"deepseek","stream":true,"messages":[{"role":"user","content":"帮我整理项目文件"}]}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("code=%d body=%s", rec.Code, rec.Body.String())
	}
	body := rec.Body.String()
	if !strings.Contains(body, "等待回复") {
		t.Fatalf("缺可见提示：\n%s", body)
	}
	if !strings.Contains(body, `"finish_reason":"upstream_stall"`) {
		t.Fatalf("缺 upstream_stall 收尾：\n%s", body)
	}
	if strings.Contains(body, "(空响应)") {
		t.Fatalf("不应写空响应：\n%s", body)
	}
	// 确认响应是可解析的 SSE 增量，不是裸文本。
	if !strings.Contains(body, "data: [DONE]") {
		t.Fatalf("缺 DONE：\n%s", body)
	}
	_ = json.Valid
}
