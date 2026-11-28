// bodyheaders_test.go 守卫「所有 relay 写出路径都不能透传上游的 body 派生头」。
//
// r39 只修了非流式成功分支；失败响应（body 被 4KB 截断后重组）与流式成功
// 分支仍在复制上游 Content-Length / Content-Encoding，客户端会按错误长度
// 等待剩余字节，或把已解压的 body 再解压一次。这里用真实 HTTP server
// 让这两条路径的缺陷现形（ResponseRecorder 不会暴露客户端读取错误）。
package relay

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// relayDownstreamClient 建一个「上游 → relay.Chat → 真实下游 server」链路，
// 返回下游 client 与清理函数。
func relayDownstreamClient(t *testing.T, upstream http.Handler, maxAttempts int) (*http.Client, string, func()) {
	t.Helper()
	srv := httptest.NewServer(upstream)
	p, err := New(Options{
		StateFile: t.TempDir() + "/r.json", CooldownBase: time.Minute, MaxAttempts: maxAttempts,
		Seed: []EndpointSeed{{Name: "a", BaseURL: srv.URL, Keys: []KeySeed{{Key: "sk-1"}}}},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	gw := httptest.NewServer(http.HandlerFunc(NewClient(p).Chat))
	return &http.Client{Timeout: 3 * time.Second}, gw.URL, func() { gw.Close(); srv.Close() }
}

func TestFailureResponseContentLengthNotFromUpstream(t *testing.T) {
	body := `{"error":{"message":"model_not_found"}}`
	client, url, cleanup := relayDownstreamClient(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Content-Length", "99999") // 故意与实际 body 不符
		w.WriteHeader(http.StatusBadRequest)
		_, _ = w.Write([]byte(body))
	}), 1)
	defer cleanup()
	resp, err := client.Post(url+"/v1/chat/completions", "application/json",
		strings.NewReader(string(chatBody("m"))))
	if err != nil {
		t.Fatalf("relay 未改写错误 Content-Length，客户端读失败: %v", err)
	}
	defer resp.Body.Close()
	got, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("错误响应 body 读取不完整（错误 Content-Length）: %v", err)
	}
	if string(got) != body {
		t.Fatalf("body=%q want %q", got, body)
	}
	if resp.ContentLength >= 0 && resp.ContentLength != int64(len(body)) {
		t.Fatalf("Content-Length=%d want %d", resp.ContentLength, len(body))
	}
}

func TestStreamResponseContentLengthNotFromUpstream(t *testing.T) {
	body := "data: {\"choices\":[]}\n\ndata: [DONE]\n\n"
	client, url, cleanup := relayDownstreamClient(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Content-Length", "99999") // 流式响应残留错误长度头
		_, _ = w.Write([]byte(body))
	}), 1)
	defer cleanup()
	resp, err := client.Post(url+"/v1/chat/completions", "application/json",
		strings.NewReader(string(chatBody("m"))))
	if err != nil {
		t.Fatalf("流式响应请求失败: %v", err)
	}
	defer resp.Body.Close()
	got, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("流式 body 读取不完整（错误 Content-Length）: %v", err)
	}
	if string(got) != body {
		t.Fatalf("body=%q want %q", got, body)
	}
}
