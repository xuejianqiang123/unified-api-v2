package browserbridge

import (
	"bufio"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// TestChatStreamDecodesFrames 锁定：sidecar 把每帧编码为 "data: <frame>\n\n"，
// bridge 必须解码回原始 SSE 帧并透传给 Pump（Pump 只认 event:/data: 结构）。
func TestChatStreamDecodesFrames(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/chat" {
			t.Errorf("path=%s", r.URL.Path)
		}
		var body struct {
			Text string `json:"text"`
		}
		if err := decode(r.Body, &body); err != nil || body.Text != "你好" {
			t.Errorf("body decode: %v text=%q", err, body.Text)
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: event: SSE_ACK\\ndata: {}\\n\\n\n\n")
		io.WriteString(w, "data: event: STREAM_CHUNK\\ndata: {\"x\":1}\\n\\n\n\n")
		io.WriteString(w, "data: [DONE]\n\n")
	}))
	defer srv.Close()

	b := New(srv.URL)
	rc, err := b.Chat(context.Background(), "acct", "sessionid=x", "你好", "conv1", "mk", "5", "bot", true)
	if err != nil {
		t.Fatalf("Chat: %v", err)
	}
	defer rc.Close()
	sc := bufio.NewScanner(rc)
	var frames []string
	for sc.Scan() {
		frames = append(frames, sc.Text())
	}
	got := strings.Join(frames, "\n")
	if !strings.Contains(got, "event: SSE_ACK") || !strings.Contains(got, "event: STREAM_CHUNK") {
		t.Fatalf("帧未还原: %q", got)
	}
	if strings.Contains(got, "[DONE]") {
		t.Fatalf("[DONE] 不应透传给 Pump: %q", got)
	}
}

// TestErrorStatus 锁定：sidecar 非 200 时返回可读错误，不把错误体当 SSE 喂给 Pump。
func TestErrorStatus(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadGateway)
		io.WriteString(w, `{"error":"browser down"}`)
	}))
	defer srv.Close()
	b := New(srv.URL)
	_, err := b.Chat(context.Background(), "acct", "cookie", "你好", "", "", "", "", false)
	if err == nil || !strings.Contains(err.Error(), "browser down") {
		t.Fatalf("want error containing browser down, got %v", err)
	}
}
