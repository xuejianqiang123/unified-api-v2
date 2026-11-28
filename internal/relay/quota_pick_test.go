// 额度耗尽站点自动避让的回归测试（Validation-First）。
//
// 用户诉求：「这样就能知道当前使用情况和自动切换」。
// 自动切换的前置条件：额度耗尽的站点不能再被选中，否则每轮都先撞一次失败
// 才切走，既浪费一次往返，也会让日志里出现无谓的「已切换」。
//
// 边界（重要）：
//   - 额度耗尽 → 该站点所有 key 都不选；
//   - 额度未知（未配置/取回失败）→ **不**避让，照常选。「不知道」不等于「不可用」，
//     否则一次网络抖动就会把整个站点摘掉；
//   - 全部站点都耗尽 → 仍要返回「无可用」，由上层 failover 到其它 provider。
package relay

import (
	"testing"
	"time"
)

// quotaPool 造一个两站点池：s1 有额度问题，s2 正常。
func quotaPool(t *testing.T) *Pool {
	t.Helper()
	p, err := New(Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []EndpointSeed{
			{Name: "s1", BaseURL: "https://s1.example.com/v1", Keys: []KeySeed{{Key: "sk-1111111111111111"}}},
			{Name: "s2", BaseURL: "https://s2.example.com/v1", Keys: []KeySeed{{Key: "sk-2222222222222222"}}},
		},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	return p
}

func pickEndpoint(p *Pool) string {
	l, ok := p.Pick()
	if !ok {
		return ""
	}
	return l.Endpoint
}

// 窗口耗尽：该站点必须被跳过，只选另一站点。
func TestPickSkipsWindowExhaustedSite(t *testing.T) {
	p := quotaPool(t)
	p.SetQuotaForTest("s1", FreeCallQuota{
		Enabled: true, WindowUsed: 1, WindowLimit: 1, WeeklyUsed: 1, WeeklyLimit: 5,
		FetchedAt: time.Now(),
	})
	for i := 0; i < 6; i++ {
		if ep := pickEndpoint(p); ep != "s2" {
			t.Fatalf("第 %d 次选中 %q，want s2（s1 窗口已耗尽必须跳过）", i+1, ep)
		}
	}
}

// 本周耗尽同理。
func TestPickSkipsWeeklyExhaustedSite(t *testing.T) {
	p := quotaPool(t)
	p.SetQuotaForTest("s1", FreeCallQuota{
		Enabled: true, WindowUsed: 0.2, WindowLimit: 1, WeeklyUsed: 5, WeeklyLimit: 5,
		FetchedAt: time.Now(),
	})
	for i := 0; i < 4; i++ {
		if ep := pickEndpoint(p); ep != "s2" {
			t.Fatalf("第 %d 次选中 %q，want s2（本周额度耗尽必须跳过）", i+1, ep)
		}
	}
}

// 额度有余量：不能被误跳。
func TestPickKeepsSiteWithRemainingQuota(t *testing.T) {
	p := quotaPool(t)
	p.SetQuotaForTest("s1", FreeCallQuota{
		Enabled: true, WindowUsed: 0.3, WindowLimit: 1, WeeklyUsed: 1, WeeklyLimit: 5,
		FetchedAt: time.Now(),
	})
	seen := map[string]bool{}
	for i := 0; i < 8; i++ {
		seen[pickEndpoint(p)] = true
	}
	if !seen["s1"] {
		t.Error("s1 额度还有 70%，却从未被选中——过滤条件过严")
	}
}

// 额度未知（未配置/失败）：不得避让。一次网络抖动不能把站点摘掉。
func TestPickDoesNotSkipWhenQuotaUnknown(t *testing.T) {
	p := quotaPool(t)
	// 只写错误、没有成功值 —— 模拟取回失败
	p.setQuotaErr("s1", "网络超时")
	seen := map[string]bool{}
	for i := 0; i < 8; i++ {
		seen[pickEndpoint(p)] = true
	}
	if !seen["s1"] {
		t.Error("额度未知时把 s1 摘掉了——「不知道」不等于「不可用」")
	}
}

// 全部耗尽：Pick 必须返回 false，让上层 failover 到其它 provider。
func TestPickReturnsFalseWhenAllExhausted(t *testing.T) {
	p := quotaPool(t)
	full := FreeCallQuota{Enabled: true, WindowUsed: 1, WindowLimit: 1, WeeklyUsed: 5, WeeklyLimit: 5, FetchedAt: time.Now()}
	p.SetQuotaForTest("s1", full)
	p.SetQuotaForTest("s2", full)
	if l, ok := p.Pick(); ok {
		t.Fatalf("全部耗尽仍选中 %q，应返回 false 交给上层 failover", l.Endpoint)
	}
}

// 未启用免费额度（enabled=false）：不参与耗尽判定，照常可选。
func TestPickIgnoresDisabledQuota(t *testing.T) {
	p := quotaPool(t)
	p.SetQuotaForTest("s1", FreeCallQuota{
		Enabled: false, WindowUsed: 999, WindowLimit: 1, WeeklyUsed: 999, WeeklyLimit: 5,
		FetchedAt: time.Now(),
	})
	seen := map[string]bool{}
	for i := 0; i < 8; i++ {
		seen[pickEndpoint(p)] = true
	}
	if !seen["s1"] {
		t.Error("enabled=false 的额度不应导致避让")
	}
}