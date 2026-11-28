package relay

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func chatBody(model string) []byte {
	raw, _ := json.Marshal(map[string]any{
		"model": model, "messages": []map[string]any{{"role": "user", "content": "hi"}},
	})
	return raw
}

// server 依次按 statuses 返回，每把 key 记一次。
func fakeUpstream(statuses []int, bodies []string) (*httptest.Server, *atomic.Int64, *[]string) {
	var n atomic.Int64
	var seen []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		i := int(n.Add(1)) - 1
		seen = append(seen, r.Header.Get("Authorization"))
		if i >= len(statuses) {
			i = len(statuses) - 1
		}
		st := statuses[i]
		bd := ""
		if i < len(bodies) {
			bd = bodies[i]
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(st)
		_, _ = w.Write([]byte(bd))
	}))
	return srv, &n, &seen
}

func TestFailoverToNextKey(t *testing.T) {
	srv, n, seen := fakeUpstream(
		[]int{401, 200},
		[]string{`{"error":{"message":"invalid key"}}`, `{"choices":[{"message":{"content":"ok"}}]}`},
	)
	defer srv.Close()
	p, err := New(Options{
		StateFile: t.TempDir() + "/r.json", CooldownBase: time.Minute, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "a", BaseURL: srv.URL, Keys: []KeySeed{{Key: "sk-1"}, {Key: "sk-2"}}}},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	// 固定起点是 sk-1（seq=0）
	rec := httptest.NewRecorder()
	NewClient(p).Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(chatBody("deepseek-v4-flash")))))
	if rec.Code != 200 {
		t.Fatalf("期望最终 200，实际 %d body=%s", rec.Code, rec.Body.String())
	}
	if n.Load() != 2 {
		t.Fatalf("期望 2 次上游请求（第一把失败换第二把），实际 %d", n.Load())
	}
	if len(*seen) != 2 || (*seen)[0] == (*seen)[1] {
		t.Fatalf("两次应使用不同 key: %v", *seen)
	}
	// 回归：JSON 成功响应必须给胜出的 key 累计 success_count 并清冷却，
	// 否则面板成功数恒为 0、被冷却的 key 也无法靠成功恢复。
	st := p.Status()
	gotSuccess := int64(0)
	for _, ep := range st {
		for _, km := range ep["keys"].([]map[string]any) {
			gotSuccess += km["success_count"].(int64)
		}
	}
	if gotSuccess != 1 {
		t.Fatalf("成功请求应累计 1 次 success_count，实际 %d", gotSuccess)
	}
}

func TestAllKeysFailReturnsLastError(t *testing.T) {
	srv, n, _ := fakeUpstream([]int{401, 401}, []string{`{"error":{"message":"bad"}}`, `{"error":{"message":"bad2"}}`})
	defer srv.Close()
	p, _ := New(Options{
		StateFile: t.TempDir() + "/r.json", CooldownBase: time.Minute, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "a", BaseURL: srv.URL, Keys: []KeySeed{{Key: "sk-1"}, {Key: "sk-2"}}}},
	})
	rec := httptest.NewRecorder()
	NewClient(p).Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(chatBody("m")))))
	if rec.Code != 401 {
		t.Fatalf("全部失败应回最后一次 401，实际 %d", rec.Code)
	}
	if n.Load() != 2 {
		t.Fatalf("期望尝试 2 把 key，实际 %d", n.Load())
	}
}

func TestFakeSuccessRetries(t *testing.T) {
	srv, n, _ := fakeUpstream(
		[]int{200, 200},
		[]string{`{"choices":[]}`, `{"choices":[{"message":{"content":"ok"}}]}`},
	)
	defer srv.Close()
	p, _ := New(Options{
		StateFile: t.TempDir() + "/r.json", CooldownBase: time.Minute, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "a", BaseURL: srv.URL, Keys: []KeySeed{{Key: "sk-1"}, {Key: "sk-2"}}}},
	})
	rec := httptest.NewRecorder()
	NewClient(p).Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(chatBody("m")))))
	if rec.Code != 200 {
		t.Fatalf("期望换 key 后 200，实际 %d", rec.Code)
	}
	if n.Load() != 2 {
		t.Fatalf("空壳应触发换 key，期望 2 次请求，实际 %d", n.Load())
	}
}

func TestModelMapApplied(t *testing.T) {
	var gotModel string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var b struct {
			Model string `json:"model"`
		}
		_ = json.NewDecoder(r.Body).Decode(&b)
		gotModel = b.Model
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"ok"}}]}`))
	}))
	defer srv.Close()
	p, _ := New(Options{
		StateFile: t.TempDir() + "/r.json", CooldownBase: time.Minute, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "a", BaseURL: srv.URL,
			ModelMap: map[string]string{"deepseek-v4-flash": "deepseek-chat"},
			Keys:     []KeySeed{{Key: "sk-1"}}}},
	})
	rec := httptest.NewRecorder()
	NewClient(p).Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(chatBody("deepseek-v4-flash")))))
	if gotModel != "deepseek-chat" {
		t.Fatalf("model_map 未生效，上游收到 %q", gotModel)
	}
}

func TestNonRetryableStopsImmediately(t *testing.T) {
	srv, n, _ := fakeUpstream([]int{400}, []string{`{"error":{"message":"bad param"}}`})
	defer srv.Close()
	p, _ := New(Options{
		StateFile: t.TempDir() + "/r.json", CooldownBase: time.Minute, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "a", BaseURL: srv.URL, Keys: []KeySeed{{Key: "sk-1"}, {Key: "sk-2"}}}},
	})
	rec := httptest.NewRecorder()
	NewClient(p).Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(chatBody("m")))))
	if rec.Code != 400 {
		t.Fatalf("期望 400，实际 %d", rec.Code)
	}
	if n.Load() != 1 {
		t.Fatalf("400 不应换 key，期望 1 次请求，实际 %d", n.Load())
	}
}

// 失败响应也必须带 X-Relay-Key：分发层靠它把失败尝试写进面板请求日志，
// 否则被 failover 替换的那条 relay 记录没有账号标签，无从判断是哪把 key 挂了。
func TestFailureResponseCarriesKeyFingerprint(t *testing.T) {
	for _, tc := range []struct {
		name    string
		status  int
		body    string
		attempt int
	}{
		{"non_retryable", 400, `{"error":{"message":"model_not_found"}}`, 1},
		{"exhausted", 401, `{"error":{"message":"invalid key"}}`, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, _, _ := fakeUpstream([]int{tc.status}, []string{tc.body})
			defer srv.Close()
			p, _ := New(Options{
				StateFile: t.TempDir() + "/r.json", CooldownBase: time.Minute, MaxAttempts: tc.attempt,
				Seed: []EndpointSeed{{Name: "a", BaseURL: srv.URL, Keys: []KeySeed{{Key: "sk-fp"}}}},
			})
			rec := httptest.NewRecorder()
			NewClient(p).Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
				strings.NewReader(string(chatBody("m")))))
			if rec.Code != tc.status {
				t.Fatalf("status=%d want %d", rec.Code, tc.status)
			}
			if got, want := rec.Header().Get("X-Relay-Key"), fingerprint("sk-fp"); got != want {
				t.Fatalf("X-Relay-Key=%q want %q（失败尝试无法进面板账号列）", got, want)
			}
		})
	}
}

func TestTestKey(t *testing.T) {
	srv, _, _ := fakeUpstream([]int{200}, []string{`{"choices":[{"message":{"content":"pong"}}]}`})
	defer srv.Close()
	p, _ := New(Options{
		StateFile: t.TempDir() + "/r.json", CooldownBase: time.Minute, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "a", BaseURL: srv.URL, Keys: []KeySeed{{Key: "sk-1"}}}},
	})
	l, _ := p.Pick()
	st, msg := NewClient(p).TestKey(context.Background(), l.Fp, "m")
	if st != 200 || msg != "OK" {
		t.Fatalf("TestKey 结果 %d %q，期望 200 OK", st, msg)
	}
}

// base_url 含 /v1 时不得拼成 /v1/v1/chat/completions（面板「测试」与真实请求同一条链路）。
func TestBaseURLWithV1NoDuplicate(t *testing.T) {
	var paths []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"ok"}}]}`))
	}))
	defer srv.Close()
	p, err := New(Options{
		StateFile: t.TempDir() + "/r.json", CooldownBase: time.Minute, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "a", BaseURL: srv.URL + "/v1", Keys: []KeySeed{{Key: "sk-1"}}}},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	rec := httptest.NewRecorder()
	NewClient(p).Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(chatBody("m")))))
	if rec.Code != 200 {
		t.Fatalf("Chat 期望 200，实际 %d body=%s", rec.Code, rec.Body.String())
	}
	l, _ := p.Pick()
	if st, msg := NewClient(p).TestKey(context.Background(), l.Fp, "m"); st != 200 {
		t.Fatalf("TestKey 期望 200，实际 %d %q", st, msg)
	}
	if len(paths) != 2 {
		t.Fatalf("期望 2 次上游请求，实际 %d", len(paths))
	}
	for _, path := range paths {
		if path != "/v1/chat/completions" {
			t.Fatalf("上游收到路径 %q，期望 /v1/chat/completions（不得重复拼 /v1）", path)
		}
	}
}

// 代理/中转站有时会返回与实际 body 不符的 Content-Length（gzip 解压后长度变化、
// 多级反代头残留等）。relay 非流式分支把 body 完整读进内存再写回下游，
// 必须按实际写入字节数重新生成 Content-Length，不能透传上游声明值——
// 否则下游客户端按错误长度等待剩余字节，直到超时（2026-11-27 实测 curl exit 18 / Node fetch terminated）。
func TestJSONResponseContentLengthNotFromUpstream(t *testing.T) {
	body := `{"choices":[{"message":{"content":"ok"}}]}`
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Content-Length", "99999") // 故意与实际 body 不符
		_, _ = w.Write([]byte(body))
	}))
	defer srv.Close()
	p, err := New(Options{
		StateFile: t.TempDir() + "/r.json", CooldownBase: time.Minute, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "a", BaseURL: srv.URL, Keys: []KeySeed{{Key: "sk-1"}}}},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	// 用真实 server 承载 relay.Chat：ResponseRecorder 不模拟 net/http 自动计算
	// Content-Length 的行为，只有真实 server 能让"客户端按错误长度等待"的缺陷现形。
	c := NewClient(p)
	gw := httptest.NewServer(http.HandlerFunc(c.Chat))
	defer gw.Close()
	client := &http.Client{Timeout: 3 * time.Second}
	resp, err := client.Post(gw.URL+"/v1/chat/completions", "application/json", strings.NewReader(string(chatBody("m"))))
	if err != nil {
		t.Fatalf("下游读取失败（错误 Content-Length 会让客户端等待不存在的字节）: %v", err)
	}
	defer resp.Body.Close()
	got, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("下游 body 读取不完整: %v", err)
	}
	if string(got) != body {
		t.Fatalf("下游 body=%q，期望 %q", string(got), body)
	}
	if v := resp.Header.Get("Content-Length"); v == "99999" {
		t.Fatalf("下游透传了上游脏 Content-Length=99999")
	}
}
