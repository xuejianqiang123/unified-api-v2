package relay

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func testOpts(t *testing.T) Options {
	t.Helper()
	return Options{
		StateFile:    filepath.Join(t.TempDir(), "relay.json"),
		CooldownBase: 100 * time.Millisecond,
		CooldownMax:  400 * time.Millisecond,
		MaxAttempts:  8,
	}
}

func seedPool(t *testing.T, n int) *Pool {
	t.Helper()
	seed := []EndpointSeed{{
		Name: "relay-A", BaseURL: "https://api.example.com/v1",
		Keys: func() []KeySeed {
			out := make([]KeySeed, 0, n)
			for i := 0; i < n; i++ {
				out = append(out, KeySeed{Key: "sk-test-key-" + string(rune('a'+i))})
			}
			return out
		}(),
	}}
	p, err := New(Options{
		StateFile:    testOpts(t).StateFile,
		CooldownBase: 100 * time.Millisecond,
		CooldownMax:  400 * time.Millisecond,
		MaxAttempts:  8,
		Seed:         seed,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	return p
}

func TestSeedInitializesAndPersists(t *testing.T) {
	p := seedPool(t, 2)
	h, total := p.Health()
	if h != 2 || total != 2 {
		t.Fatalf("健康数 %d/%d，期望 2/2", h, total)
	}
	if _, err := os.Stat(p.opts.StateFile); err != nil {
		t.Fatalf("state 未落盘: %v", err)
	}
	raw, _ := os.ReadFile(p.opts.StateFile)
	if !contains(string(raw), "sk-test-key-a") {
		t.Fatal("种子 key 应落盘到 state（生产靠 0600 保护，面板展示时脱敏）")
	}
}

func TestRoundRobin(t *testing.T) {
	p := seedPool(t, 3)
	seen := map[string]int{}
	for i := 0; i < 6; i++ {
		l, ok := p.Pick()
		if !ok {
			t.Fatal("期望选中 key")
		}
		seen[l.Fp]++
	}
	if len(seen) != 3 {
		t.Fatalf("轮换应覆盖 3 把 key，实际 %d", len(seen))
	}
	for fp, n := range seen {
		if n != 2 {
			t.Fatalf("key %s 被选 %d 次，期望 2", fp, n)
		}
	}
}

// 粘性优先：成功请求连续使用同一把 key，只有失败（NoteFail 推进游标）
// 或该 key 被冷却/停用才切到下一把。round_robin 仍保留为显式可选项。
func TestStickySelectionKeepsKeyUntilFailure(t *testing.T) {
	seed := []EndpointSeed{{Name: "relay-A", BaseURL: "https://api.example.com/v1",
		Keys: []KeySeed{{Key: "sk-sticky-a"}, {Key: "sk-sticky-b"}}}}
	newPool := func(mode string) *Pool {
		t.Helper()
		p, err := New(Options{
			StateFile: filepath.Join(t.TempDir(), "relay.json"), CooldownBase: time.Hour,
			MaxAttempts: 4, SelectionMode: mode, Seed: seed,
		})
		if err != nil {
			t.Fatalf("New(%s): %v", mode, err)
		}
		return p
	}

	sticky := newPool("sticky")
	a, _ := sticky.Pick()
	b, _ := sticky.Pick()
	if a.Fp != b.Fp {
		t.Fatalf("sticky 连续两次选号不同（%s → %s），长任务会跨站点切换", a.Fp, b.Fp)
	}
	sticky.NoteSuccess(a.Fp)
	c, _ := sticky.Pick()
	if c.Fp != a.Fp {
		t.Fatalf("sticky 成功后不应换 key：%s → %s", a.Fp, c.Fp)
	}
	sticky.NoteFail(a.Fp, FailAuth, "key 失效")
	d, _ := sticky.Pick()
	if d.Fp == a.Fp {
		t.Fatalf("sticky 失败后应切到下一把，仍选中 %s", d.Fp)
	}
	// 400/404 这类不罚 key 的失败也要推进游标，否则会一直撞同一家不支持的模型。
	// 先把 a 从冷却恢复，保证有两把健康 key 可选（否则只有 b 一把，换不动）。
	sticky.NoteSuccess(a.Fp)
	sticky.NoteNonRetryable(d.Fp)
	e, _ := sticky.Pick()
	if e.Fp == d.Fp {
		t.Fatalf("sticky 不可重试失败后应换 key，仍选中 %s", e.Fp)
	}

	rr := newPool("round_robin")
	x, _ := rr.Pick()
	y, _ := rr.Pick()
	if x.Fp == y.Fp {
		t.Fatalf("显式 round_robin 仍应每次换 key，实际连续选中 %s", x.Fp)
	}
}

func TestCooldownAndRecover(t *testing.T) {
	p := seedPool(t, 2)
	l1, _ := p.Pick()
	l2, _ := p.Pick()
	p.NoteFail(l1.Fp, FailRate, "429")
	// l1 冷却中，连续多次 Pick 都应只拿到 l2。
	for i := 0; i < 5; i++ {
		l, ok := p.Pick()
		if !ok || l.Fp != l2.Fp {
			t.Fatalf("冷却期只应选中 l2，实际 %+v ok=%v", l, ok)
		}
	}
	time.Sleep(150 * time.Millisecond)
	p.NoteSuccess(l2.Fp)
	p.NoteSuccess(l1.Fp)
	h, _ := p.Health()
	if h != 2 {
		t.Fatalf("成功后应恢复 2 把健康 key，实际 %d", h)
	}
}

func TestAllCooledReturnsFalse(t *testing.T) {
	p := seedPool(t, 1)
	l, _ := p.Pick()
	p.NoteFail(l.Fp, FailAuth, "401")
	if _, ok := p.Pick(); ok {
		t.Fatal("全部冷却时应返回 false")
	}
}

func TestDisableToggle(t *testing.T) {
	p := seedPool(t, 2)
	l, _ := p.Pick()
	if err := p.ToggleKey(l.Fp, true); err != nil {
		t.Fatalf("ToggleKey: %v", err)
	}
	h, _ := p.Health()
	if h != 1 {
		t.Fatalf("禁用一把后健康数应为 1，实际 %d", h)
	}
	if err := p.ToggleKey(l.Fp, false); err != nil {
		t.Fatalf("ToggleKey enable: %v", err)
	}
	h, _ = p.Health()
	if h != 2 {
		t.Fatalf("恢复后健康数应为 2，实际 %d", h)
	}
}

func TestPersistenceReload(t *testing.T) {
	opts := testOpts(t)
	p, err := New(Options{
		StateFile:    opts.StateFile,
		CooldownBase: time.Second, CooldownMax: time.Hour, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "a", BaseURL: "https://x/v1", Keys: []KeySeed{{Key: "sk-1"}, {Key: "sk-2"}}}},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	l, _ := p.Pick()
	p.NoteFail(l.Fp, FailAuth, "401") // 1 小时冷却，重启应保留
	p2, err := New(Options{StateFile: opts.StateFile})
	if err != nil {
		t.Fatalf("reload: %v", err)
	}
	h, _ := p2.Health()
	if h != 1 {
		t.Fatalf("重启后冷却应保留（1 健康），实际 %d", h)
	}
}

func TestStatusMasksKeys(t *testing.T) {
	p := seedPool(t, 1)
	st := p.Status()
	if len(st) != 1 || len(st[0]["keys"].([]map[string]any)) != 1 {
		t.Fatalf("Status 结构异常: %+v", st)
	}
	masked := st[0]["keys"].([]map[string]any)[0]["masked"].(string)
	if contains(masked, "sk-test-key-a") {
		t.Fatalf("Status 泄露明文 key: %s", masked)
	}
}

func TestDuplicateKeyRejected(t *testing.T) {
	_, err := New(Options{
		StateFile: testOpts(t).StateFile, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "a", BaseURL: "https://x/v1", Keys: []KeySeed{{Key: "sk-dup"}, {Key: "sk-dup"}}}},
	})
	if err == nil {
		t.Fatal("重复 key 应 fail-fast")
	}
}

// 站点编辑：改名后 key 必须归属新站点，base_url/model_map 更新且落盘。
func TestUpdateEndpoint(t *testing.T) {
	stateFile := t.TempDir() + "/r.json"
	p, err := New(Options{
		StateFile: stateFile, CooldownBase: time.Minute, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "A", BaseURL: "https://x.example/v1", Keys: []KeySeed{{Key: "sk-1"}}}},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	if _, err := p.AddKey("A", "sk-2", "k2", 0); err != nil {
		t.Fatalf("AddKey: %v", err)
	}
	if err := p.UpdateEndpoint("A", "B", "https://y.example/v1/", map[string]string{"alias": "upstream"}); err != nil {
		t.Fatalf("UpdateEndpoint: %v", err)
	}
	st := p.Status()
	if len(st) != 1 || st[0]["name"] != "B" || st[0]["base_url"] != "https://y.example/v1" {
		t.Fatalf("更新后状态异常: %+v", st)
	}
	if st[0]["model_map"].(map[string]string)["alias"] != "upstream" {
		t.Fatalf("model_map 未更新: %+v", st[0]["model_map"])
	}
	keys := st[0]["keys"].([]map[string]any)
	if len(keys) != 2 {
		t.Fatalf("改名后 key 数应为 2，实际 %d", len(keys))
	}
	// 从磁盘重新加载，确认编辑已持久化。
	p2, err := New(Options{StateFile: stateFile, CooldownBase: time.Minute, MaxAttempts: 8})
	if err != nil {
		t.Fatalf("重新加载 state: %v", err)
	}
	if got := p2.Status(); len(got) != 1 || got[0]["name"] != "B" || len(got[0]["keys"].([]map[string]any)) != 2 {
		t.Fatalf("编辑未落盘: %+v", got)
	}
	if err := p2.AddEndpoint("C", "https://z.example/v1", nil); err != nil {
		t.Fatalf("AddEndpoint C: %v", err)
	}
	if err := p2.UpdateEndpoint("B", "C", "https://y.example/v1", nil); err == nil {
		t.Fatal("改名为已存在站点应报错")
	}
	if err := p2.UpdateEndpoint("B", "D", "not-a-url", nil); err == nil {
		t.Fatal("非法 base_url 应报错")
	}
}

func TestInvalidBaseURLRejected(t *testing.T) {
	_, err := New(Options{
		StateFile: testOpts(t).StateFile, MaxAttempts: 8,
		Seed: []EndpointSeed{{Name: "a", BaseURL: "not-a-url", Keys: []KeySeed{{Key: "sk-1"}}}},
	})
	if err == nil {
		t.Fatal("非法 base_url 应 fail-fast")
	}
}

func contains(s, sub string) bool {
	if sub == "" {
		return true
	}
	for i := 0; i+len(sub) <= len(s); i++ {
		if s[i:i+len(sub)] == sub {
			return true
		}
	}
	return false
}
