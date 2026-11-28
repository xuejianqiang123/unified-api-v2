// 中转站优先级选号的回归测试（Validation-First）。
//
// 用户反馈（截图）：「中转站没有优先级控制」——账号页的「优先级」列全是「—」，
// 站点之间也没有顺序。实际代码里 KeyState.Priority 存得下来、也能在面板填，
// 但 Pick() 从不读它：所有 key 按列表顺序轮转，priority 完全是死字段。
//
// 语义对齐 internal/pool（全项目一致）：priority 越小越优先，1 起，0 = 未排序（末位）。
//
// 覆盖两条边界：
//   - 站点级：站点 A 额度耗尽后，才轮到站点 B（而不是两边轮流各撞一次）；
//   - key 级：同站内只挑最高一档 priority 的健康 key，该档全挂才降级到下一档。
package relay

import (
	"testing"
	"time"
)

// 站点级 priority：数字小的先被选中；0 视为未排序排最后。
func TestPickPrefersLowerEndpointPriority(t *testing.T) {
	p := quotaPool(t) // s1 / s2 各一把 key
	if err := p.SetEndpointPriority("s1", 2); err != nil {
		t.Fatalf("设置 s1 优先级失败: %v", err)
	}
	if err := p.SetEndpointPriority("s2", 1); err != nil {
		t.Fatalf("设置 s2 优先级失败: %v", err)
	}
	for i := 0; i < 6; i++ {
		if got := pickEndpoint(p); got != "s2" {
			t.Fatalf("第 %d 次选中 %q，want s2（priority=1 应压过 priority=2 的 s1）", i+1, got)
		}
	}
}

// 未排序（priority=0）的站点排在已排序之后，但仍可被选中（不能因为没排序就摘掉）。
func TestPickUnrankedEndpointGoesLast(t *testing.T) {
	p := quotaPool(t)
	if err := p.SetEndpointPriority("s1", 0); err != nil {
		t.Fatalf("重置 s1 优先级失败: %v", err)
	}
	if err := p.SetEndpointPriority("s2", 5); err != nil {
		t.Fatalf("设置 s2 优先级失败: %v", err)
	}
	for i := 0; i < 4; i++ {
		if got := pickEndpoint(p); got != "s2" {
			t.Fatalf("第 %d 次选中 %q，want s2（已排序压过未排序 s1）", i+1, got)
		}
	}
}

// key 级 priority：同站内只选最高一档；该档停用后才降级。
func TestPickPrefersLowerKeyPriorityWithinEndpoint(t *testing.T) {
	p, err := New(Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []EndpointSeed{{Name: "s1", BaseURL: "https://s1.example.com/v1", Keys: []KeySeed{
			{Key: "sk-1111111111111111", Priority: 2},
			{Key: "sk-2222222222222222", Priority: 1},
			{Key: "sk-3333333333333333", Priority: 3},
		}}},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	// 应稳定选 priority=1 的那把（指纹可反查）
	wantFp := fingerprint("sk-2222222222222222")
	for i := 0; i < 8; i++ {
		l, ok := p.Pick()
		if !ok {
			t.Fatalf("第 %d 次没有选出 key", i+1)
		}
		if l.Fp != wantFp {
			t.Fatalf("第 %d 次选中 %s，want priority=1 的 %s", i+1, l.Fp, wantFp)
		}
	}
	// 最高档停用 → 应降级到 priority=2
	if err := p.ToggleKey(wantFp, true); err != nil {
		t.Fatalf("停用最高档失败: %v", err)
	}
	want2 := fingerprint("sk-1111111111111111")
	for i := 0; i < 4; i++ {
		l, _ := p.Pick()
		if l.Fp != want2 {
			t.Fatalf("停用后第 %d 次选中 %s，want 降级到 priority=2 的 %s", i+1, l.Fp, want2)
		}
	}
}

// 所有 key 都是 0（未排序）：不能被全部摘掉，必须照常按列表顺序轮转。
func TestPickAllUnrankedKeysStillRotate(t *testing.T) {
	p := quotaPool(t)
	seen := map[string]bool{}
	for i := 0; i < 10; i++ {
		if l, ok := p.Pick(); ok {
			seen[l.Fp] = true
		}
	}
	if len(seen) < 2 {
		t.Errorf("未排序时应轮转使用全部 key，实际只用到 %d 把", len(seen))
	}
}

// 站点级 priority 必须可读回（面板要展示），并对未知站点报错。
func TestSetEndpointPriorityValidation(t *testing.T) {
	p := quotaPool(t)
	if err := p.SetEndpointPriority("s1", 3); err != nil {
		t.Fatalf("设置失败: %v", err)
	}
	got := map[string]int{}
	for _, e := range p.EndpointPriorities() {
		got[e.Name] = e.Priority
	}
	if got["s1"] != 3 {
		t.Errorf("s1 priority 读回 %d，want 3", got["s1"])
	}
	if err := p.SetEndpointPriority("不存在", 1); err == nil {
		t.Error("对未知站点设置优先级应报错")
	}
}

// 站点顺序整体重排（面板拖拽）：写入 1..N，且必须落盘可恢复。
func TestReorderEndpointsPersists(t *testing.T) {
	dir := t.TempDir()
	p, err := New(Options{
		StateFile: dir + "/relay.json",
		Seed: []EndpointSeed{
			{Name: "s1", BaseURL: "https://s1.example.com/v1", Keys: []KeySeed{{Key: "sk-1111111111111111"}}},
			{Name: "s2", BaseURL: "https://s2.example.com/v1", Keys: []KeySeed{{Key: "sk-2222222222222222"}}},
		},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	if err := p.ReorderEndpoints([]string{"s2", "s1"}); err != nil {
		t.Fatalf("重排失败: %v", err)
	}
	// 重新加载（模拟重启），顺序必须保持
	p2, err := New(Options{StateFile: dir + "/relay.json"})
	if err != nil {
		t.Fatalf("重载失败: %v", err)
	}
	names := []string{}
	for _, e := range p2.EndpointPriorities() {
		names = append(names, e.Name)
	}
	if len(names) != 2 || names[0] != "s2" || names[1] != "s1" {
		t.Fatalf("重启后站点顺序 %v，want [s2 s1]", names)
	}
	// 重排后 s2 的优先级应小于 s1，从而被优先选中
	for i := 0; i < 4; i++ {
		if got := pickEndpoint(p2); got != "s2" {
			t.Fatalf("重排后第 %d 次选中 %q，want s2", i+1, got)
		}
	}
}

// 站点数量变化（新增未排序站点）不得打断已有顺序。
func TestNewEndpointAmongRankedGoesLast(t *testing.T) {
	p := quotaPool(t)
	if err := p.ReorderEndpoints([]string{"s1", "s2"}); err != nil {
		t.Fatalf("重排失败: %v", err)
	}
	if err := p.AddEndpoint("s3", "https://s3.example.com/v1", nil); err != nil {
		t.Fatalf("新增站点失败: %v", err)
	}
	if _, err := p.AddKey("s3", "sk-3333333333333333", "", 0); err != nil {
		t.Fatalf("新增 key 失败: %v", err)
	}
	for i := 0; i < 4; i++ {
		if got := pickEndpoint(p); got != "s1" {
			t.Fatalf("新增站点后第 %d 次选中 %q，want s1（新站点未排序应排最后）", i+1, got)
		}
	}
}

// 站点的 priority 必须出现在 Status() 里（面板靠它渲染「优先级」列）。
func TestStatusExposesEndpointPriority(t *testing.T) {
	p := quotaPool(t)
	if err := p.SetEndpointPriority("s1", 7); err != nil {
		t.Fatalf("设置失败: %v", err)
	}
	for _, e := range p.Status() {
		if e["name"] == "s1" {
			if v, _ := e["priority"].(int); v != 7 {
				t.Fatalf("Status 里 s1.priority=%v，want 7", e["priority"])
			}
			return
		}
	}
	t.Fatal("Status 里找不到 s1")
}

// 时间说明：以上都不依赖真实时间，避免 flaky。
var _ = time.Now