package relay

import (
	"context"
	"encoding/json"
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
		var b struct{ Model string `json:"model"` }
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
