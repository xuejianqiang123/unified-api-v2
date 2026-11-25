package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"unified-api-v2/internal/loominative"
	loomypkg "unified-api-v2/internal/loomy"
)

// newTestLoomyProviderWithNative 构造一个带可用 web 账号的 provider，
// web 端点指向测试服务器；native 字段由各用例自行注入。
func newTestLoomyProviderWithNative(t *testing.T, webURL string) *LoomyProvider {
	t.Helper()
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "accounts.json"),
		[]byte(`{"accounts":[{"name":"local","cookie":"loomy_web_session=test"}]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	return &LoomyProvider{
		client:       loomypkg.NewClient(webURL + "/web/api/chat/completions"),
		convs:        loomypkg.NewConversationStore(filepath.Join(dir, "convs.json"), time.Hour),
		accountsPath: filepath.Join(dir, "accounts.json"),
	}
}

func loominativeClientForTest(baseURL, session string) *loominative.Client {
	return loominative.NewClient(session, baseURL)
}

// TestLoomyNativePreferred 守卫原生优先：原生客户端可用时，请求体（含 tools）
// 原样发到 /api/v1/chat/completions，web 端点零调用。
// 修复前 LoomyProvider 没有 native 字段，本测试编译失败（判据红）。
func TestLoomyNativePreferred(t *testing.T) {
	nativeCalls, webCalls := 0, 0
	native := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		nativeCalls++
		if r.URL.Path != "/chat/completions" {
			t.Errorf("原生路径=%q，期望 /chat/completions", r.URL.Path)
		}
		if got := r.Header.Get("token"); got != "native-session" {
			t.Errorf("token 头=%q", got)
		}
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		if _, ok := body["tools"]; !ok {
			t.Error("tools 未透传到原生网关")
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"x","object":"chat.completion","choices":[{"index":0,`+
			`"message":{"role":"assistant","content":"原生回答"},"finish_reason":"stop"}]}`)
	}))
	defer native.Close()

	web := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		webCalls++
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: [DONE]\n\n")
	}))
	defer web.Close()

	p := newTestLoomyProviderWithNative(t, web.URL)
	p.native = loominativeClientForTest(native.URL, "native-session")

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(
		`{"model":"deepseek-v4-flash-1017","messages":[{"role":"user","content":"hi"}],`+
			`"tools":[{"type":"function","function":{"name":"get_weather"}}],"stream":false}`))
	rec := httptest.NewRecorder()
	p.Chat(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), "原生回答") {
		t.Errorf("客户端未收到原生回答: %s", rec.Body.String())
	}
	if nativeCalls != 1 {
		t.Errorf("原生调用次数=%d，期望 1", nativeCalls)
	}
	if webCalls != 0 {
		t.Errorf("原生可用时 web 不应被调用，实际 %d 次", webCalls)
	}
}

// TestLoomyNativeBusinessErrorFallsBack 守卫上游 200 + 业务码时回退 web：
// 登录失效是常见场景，必须回退而不是把错误 JSON 当成功返回给客户端。
func TestLoomyNativeBusinessErrorFallsBack(t *testing.T) {
	native := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"code":"100002","desc":"登录已失效，请重新登录","data":{}}`)
	}))
	defer native.Close()

	web := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"choices\":[{\"delta\":{\"content\":\"web 回退回答\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
	}))
	defer web.Close()

	p := newTestLoomyProviderWithNative(t, web.URL)
	p.native = loominativeClientForTest(native.URL, "expired-session")

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(
		`{"model":"m","messages":[{"role":"user","content":"hi"}],"stream":false}`))
	rec := httptest.NewRecorder()
	p.Chat(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), "web 回退回答") {
		t.Errorf("未回退到 web 链路: %s", rec.Body.String())
	}
}

// TestLoomyNativeThroughCapture 守卫原生响应经过 streamCaptureWriter（生产真实路径）
// 时 body 不丢失。此前只测了直接 ResponseRecorder，漏掉了 capture 攒段/回放这一层，
// 导致线上出现 Content-Length 有值但 body 为 0。
func TestLoomyNativeThroughCapture(t *testing.T) {
	body := `{"id":"x","object":"chat.completion","created":1,"model":"deepseek-v4-flash-1017","choices":[{"index":0,` +
		`"message":{"role":"assistant","content":"原生回答"},"finish_reason":"stop"}]}`
	native := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		w.Header().Set("Content-Length", strconv.Itoa(len(body))) // 真实上游带此头
		_, _ = io.WriteString(w, body)
	}))
	defer native.Close()

	p := newTestLoomyProviderWithNative(t, "http://127.0.0.1:1")
	p.native = loominativeClientForTest(native.URL, "native-session")

	// 模拟生产分发层：capture 包裹 provider，provider 返回后 successful→fallbackReplay。
	cap := newStreamCaptureWriter(httptest.NewRecorder(), "deepseek-v4-flash-loomy")
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(
		`{"model":"deepseek-v4-flash-1017","messages":[{"role":"user","content":"hi"}],"stream":false}`))
	p.Chat(cap, req)
	if !cap.successful() {
		t.Fatalf("capture 判定失败：status=%d body=%q", cap.status, cap.buf.String())
	}
	if !cap.committed {
		cap.fallbackReplay()
	}
	rec := cap.downstream.(*httptest.ResponseRecorder)
	out := rec.Body.String()
	if !strings.Contains(out, "原生回答") {
		t.Errorf("经过 capture 后 body 丢失: header=%v buf=%q out=%q", rec.Header(), cap.buf.String(), out)
	}
	if got := rec.Header().Get("Content-Length"); got != "" {
		t.Errorf("不应透传上游 Content-Length（改写 model 后长度会变），实际 %s", got)
	}
	if want := len(body) + len("deepseek-v4-flash-loomy") - len("deepseek-v4-flash-1017"); len(out) != want {
		t.Errorf("body 长度=%d，期望 %d（改写 model 后）", len(out), want)
	}
}
