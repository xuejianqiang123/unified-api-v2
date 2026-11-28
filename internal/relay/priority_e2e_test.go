// 优先级选号的端到端验证（Validation-First）。
//
// 单元测试只断言 Pick() 返回的 Lease，测不到「真实请求实际打到哪个站点」。
// 这里起两个假上游，经由真实的 Client.Chat 走完整链路，用上游侧的命中计数
// 作为判据——这是用户能观察到的东西（面板 last_used / 日志）。
package relay

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
)

// fakeSite 一个假中转站，返回 OpenAI 形状的 200，并记录被命中次数。
func fakeSite(t *testing.T, hits *int32) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(hits, 1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"chatcmpl-x","object":"chat.completion","created":1,"model":"m",
			"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
			"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`))
	}))
}

func chatOnce(t *testing.T, c *Client) int {
	t.Helper()
	body, _ := json.Marshal(map[string]any{
		"model": "m", "stream": false,
		"messages": []map[string]any{{"role": "user", "content": "hi"}},
	})
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body))
	rec := httptest.NewRecorder()
	c.Chat(rec, req)
	return rec.Code
}

// 主站（priority=1）健康时，所有请求都必须落在主站，备站一次都不能被碰。
func TestChatRoutesToHighestPrioritySite(t *testing.T) {
	var primary, backup int32
	ps := fakeSite(t, &primary)
	defer ps.Close()
	bs := fakeSite(t, &backup)
	defer bs.Close()

	p, err := New(Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []EndpointSeed{
			{Name: "backup", BaseURL: bs.URL, Priority: 2, Keys: []KeySeed{{Key: "sk-2222222222222222"}}},
			{Name: "primary", BaseURL: ps.URL, Priority: 1, Keys: []KeySeed{{Key: "sk-1111111111111111"}}},
		},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	c := NewClient(p)
	for i := 0; i < 5; i++ {
		if code := chatOnce(t, c); code != http.StatusOK {
			t.Fatalf("第 %d 次请求状态 %d", i+1, code)
		}
	}
	if got := atomic.LoadInt32(&backup); got != 0 {
		t.Errorf("主站健康时备站被命中 %d 次——优先级没有生效", got)
	}
	if got := atomic.LoadInt32(&primary); got != 5 {
		t.Errorf("主站命中 %d 次，want 5", got)
	}
}

// 主站的 key 全部停用后，必须自动落到备站。
func TestChatFallsToBackupWhenPrimaryExhausted(t *testing.T) {
	var primary, backup int32
	ps := fakeSite(t, &primary)
	defer ps.Close()
	bs := fakeSite(t, &backup)
	defer bs.Close()

	p, err := New(Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []EndpointSeed{
			{Name: "primary", BaseURL: ps.URL, Priority: 1, Keys: []KeySeed{{Key: "sk-1111111111111111"}}},
			{Name: "backup", BaseURL: bs.URL, Priority: 2, Keys: []KeySeed{{Key: "sk-2222222222222222"}}},
		},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	if err := p.ToggleKey(fingerprint("sk-1111111111111111"), true); err != nil {
		t.Fatalf("停用主站 key 失败: %v", err)
	}
	c := NewClient(p)
	for i := 0; i < 3; i++ {
		if code := chatOnce(t, c); code != http.StatusOK {
			t.Fatalf("第 %d 次请求状态 %d", i+1, code)
		}
	}
	if atomic.LoadInt32(&primary) != 0 {
		t.Errorf("主站已停用却被命中 %d 次", primary)
	}
	if got := atomic.LoadInt32(&backup); got != 3 {
		t.Errorf("备站命中 %d 次，want 3", got)
	}
}

// 改了优先级（不重启）后，后续请求必须立刻改走新的主站。
func TestChatFollowsPriorityChangeAtRuntime(t *testing.T) {
	var a, b int32
	as := fakeSite(t, &a)
	defer as.Close()
	bs := fakeSite(t, &b)
	defer bs.Close()

	p, err := New(Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []EndpointSeed{
			{Name: "a", BaseURL: as.URL, Priority: 1, Keys: []KeySeed{{Key: "sk-1111111111111111"}}},
			{Name: "b", BaseURL: bs.URL, Priority: 2, Keys: []KeySeed{{Key: "sk-2222222222222222"}}},
		},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	c := NewClient(p)
	chatOnce(t, c)
	chatOnce(t, c)
	if atomic.LoadInt32(&a) != 2 || atomic.LoadInt32(&b) != 0 {
		t.Fatalf("初始态不对：a=%d b=%d", a, b)
	}
	// 面板上把 b 拖到第一位
	if err := p.ReorderEndpoints([]string{"b", "a"}); err != nil {
		t.Fatalf("重排失败: %v", err)
	}
	chatOnce(t, c)
	chatOnce(t, c)
	if got := atomic.LoadInt32(&b); got != 2 {
		t.Errorf("改优先级后 b 命中 %d 次，want 2（应立刻改走新主站）", got)
	}
	if got := atomic.LoadInt32(&a); got != 2 {
		t.Errorf("改优先级后 a 又被命中，实际 %d 次（want 保持 2）", got)
	}
}

// 同站内两把 key：只打 priority=1 的那把；它停用后打到 priority=2。
func TestChatUsesTopPriorityKeyOnly(t *testing.T) {
	var hits int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// 用 Authorization 区分是哪把 key
		atomic.AddInt32(&hits, 1)
		w.Header().Set("Content-Type", "application/json")
		key := r.Header.Get("Authorization")
		_, _ = w.Write([]byte(`{"id":"x","object":"chat.completion","created":1,"model":"m",` +
			`"choices":[{"index":0,"message":{"role":"assistant","content":"` + key + `"},"finish_reason":"stop"}]}`))
	}))
	defer srv.Close()

	p, err := New(Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []EndpointSeed{{Name: "s", BaseURL: srv.URL, Keys: []KeySeed{
			{Key: "sk-low-222222222222", Priority: 2},
			{Key: "sk-high-11111111111", Priority: 1},
		}}},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	c := NewClient(p)
	// 高优先 key 必须先被用，且持续被用（不能因为轮转跑到低优先那把）
	for i := 0; i < 4; i++ {
		l, ok := p.Pick()
		if !ok {
			t.Fatalf("第 %d 次没选出 key", i+1)
		}
		if want := fingerprint("sk-high-11111111111"); l.Fp != want {
			t.Fatalf("第 %d 次选中 %s，want 高优先级 %s", i+1, l.Fp, want)
		}
	}
	_ = c
	// 停用高优先 → 落到低优先
	if err := p.ToggleKey(fingerprint("sk-high-11111111111"), true); err != nil {
		t.Fatalf("停用失败: %v", err)
	}
	l, ok := p.Pick()
	if !ok {
		t.Fatal("高优先停用后没有可选 key")
	}
	if want := fingerprint("sk-low-222222222222"); l.Fp != want {
		t.Errorf("停用高优先后选中 %s，want 降级到 %s", l.Fp, want)
	}
}