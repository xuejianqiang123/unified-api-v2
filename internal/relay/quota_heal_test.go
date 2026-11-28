// 额度/余额类冷却的「自愈」回归测试（Validation-First）。
//
// 遗留问题（本轮排查智能网关时发现）：账户余额为负时上游回
// `用户额度不足, 剩余额度: ¥-2.335700`，被 classifyResponse 归为 FailQuota，
// 冷却时长 = CooldownMax/2 = 1 小时。
//
// 死锁在于：冷却只能由「成功请求」清除（NoteSuccess），而 key 冷却中就
// 不会被 Pick 选中，于是永远发不出成功请求 —— 用户充值后仍要干等 1 小时，
// 或者手动去面板点「启用→停用」走一遍 ToggleKey 才能立刻恢复。
//
// 判据：
//  1. 额度类冷却必须能被「额度刷新」提前解除，而不是干等冷却到期；
//  2. 解除只针对 quota/balance 类失败，不能顺手把 401 无效 key 也放回来；
//  3. 额度仍耗尽时不得解除（否则每轮都重新撞一次上游）。
package relay

import (
	"sync/atomic"
	"testing"
	"time"
)

// quotaCooledPool 造一个只有 s1 的池，并把它的 key 打成额度冷却。
func quotaCooledPool(t *testing.T) *Pool {
	t.Helper()
	p, err := New(Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []EndpointSeed{{
			Name:    "s1",
			BaseURL: "https://s1.example.com/v1",
			Keys:    []KeySeed{{Key: "sk-1111111111111111"}},
		}},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	fp := fingerprint("sk-1111111111111111")
	p.NoteFail(fp, FailQuota, `{"error":{"message":"用户额度不足, 剩余额度: ¥-2.335700"}}`)
	if l, ok := p.Pick(); ok {
		t.Fatalf("前提不成立：刚打完额度冷却仍可选 %q", l.Endpoint)
	}
	return p
}

// 额度刷新发现有余额后，必须自动解除额度冷却，让 key 立刻回到选号池。
func TestQuotaRefreshLiftsQuotaCooldown(t *testing.T) {
	p := quotaCooledPool(t)
	// 模拟「用户充值 + 后台刷新到额度已恢复」
	p.SetQuotaForTest("s1", FreeCallQuota{
		Enabled: true, WindowUsed: 0.2, WindowLimit: 1, WeeklyUsed: 1, WeeklyLimit: 5,
		FetchedAt: time.Now(),
	})
	p.HealQuotaCooldown()

	if l, ok := p.Pick(); !ok {
		t.Fatal("额度已恢复，key 仍被冷却挡住 —— 用户充值后要干等 1 小时")
	} else if l.Endpoint != "s1" {
		t.Fatalf("选中 %q，want s1", l.Endpoint)
	}
}

// 额度仍耗尽时不得解除：否则每轮请求都要白撞一次上游。
func TestQuotaHealSkipsWhenStillExhausted(t *testing.T) {
	p := quotaCooledPool(t)
	p.SetQuotaForTest("s1", FreeCallQuota{
		Enabled: true, WindowUsed: 1, WindowLimit: 1, WeeklyUsed: 1, WeeklyLimit: 5,
		FetchedAt: time.Now(),
	})
	p.HealQuotaCooldown()
	if l, ok := p.Pick(); ok {
		t.Fatalf("额度仍耗尽却解除冷却并选中 %q", l.Endpoint)
	}
}

// 401（key 无效）的冷却不能被额度刷新顺手解除 —— 那会把失效 key 放回池子。
func TestQuotaHealDoesNotTouchAuthCooldown(t *testing.T) {
	p, err := New(Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []EndpointSeed{{
			Name: "s1", BaseURL: "https://s1.example.com/v1",
			Keys: []KeySeed{{Key: "sk-1111111111111111"}},
		}},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	fp := fingerprint("sk-1111111111111111")
	p.NoteFail(fp, FailAuth, "401 无效的令牌")
	// 额度看起来是充足的
	p.SetQuotaForTest("s1", FreeCallQuota{
		Enabled: true, WindowUsed: 0.1, WindowLimit: 1, WeeklyUsed: 1, WeeklyLimit: 5,
		FetchedAt: time.Now(),
	})
	p.HealQuotaCooldown()
	if l, ok := p.Pick(); ok {
		t.Fatalf("401 失效 key 被额度刷新放回池子（选中 %q）", l.Endpoint)
	}
}

// 额度从未取回（未知）时不得解除：不知道就别乱动。
func TestQuotaHealSkipsWhenQuotaUnknown(t *testing.T) {
	p := quotaCooledPool(t) // 没有 SetQuota，Quota 为 nil
	p.HealQuotaCooldown()
	if l, ok := p.Pick(); ok {
		t.Fatalf("额度未知却解除冷却（选中 %q）", l.Endpoint)
	}
}

// 解除后必须清掉 last_err，否则面板仍显示旧的欠费报错。
func TestQuotaHealClearsStaleError(t *testing.T) {
	p := quotaCooledPool(t)
	fp := fingerprint("sk-1111111111111111")
	if lastErrOf(p, fp) == "" {
		t.Fatal("前提不成立：没有 last_err")
	}
	p.SetQuotaForTest("s1", FreeCallQuota{
		Enabled: true, WindowUsed: 0.1, WindowLimit: 1, WeeklyUsed: 1, WeeklyLimit: 5,
		FetchedAt: time.Now(),
	})
	p.HealQuotaCooldown()
	if got := lastErrOf(p, fp); got != "" {
		t.Errorf("冷却已解除但仍留着旧报错 %q，面板会显示成仍在失败", got)
	}
}
// 端到端：额度类冷却期间请求会落到备站；额度恢复并解除冷却后，必须自动回到主站。
// 单测只看 Pick 返回值不够 —— 这里用真实 Client.Chat + 上游命中计数。
func TestChatReturnsToPrimaryAfterQuotaHeal(t *testing.T) {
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
	// 主站因额度欠费被冷却
	p.NoteFail(fingerprint("sk-1111111111111111"), FailQuota,
		`{"error":{"message":"用户额度不足, 剩余额度: ¥-2.335700"}}`)

	c := NewClient(p)
	chatOnce(t, c)
	chatOnce(t, c)
	if atomic.LoadInt32(&primary) != 0 {
		t.Fatalf("主站冷却中却被命中 %d 次", primary)
	}
	if atomic.LoadInt32(&backup) != 2 {
		t.Fatalf("备站命中 %d 次，want 2", backup)
	}

	// 用户充值，后台刷新到额度已恢复 → 解除冷却
	p.SetQuotaForTest("primary", FreeCallQuota{
		Enabled: true, WindowUsed: 0.2, WindowLimit: 1, WeeklyUsed: 1, WeeklyLimit: 5,
		FetchedAt: time.Now(),
	})
	p.HealQuotaCooldown()

	chatOnce(t, c)
	chatOnce(t, c)
	if got := atomic.LoadInt32(&primary); got != 2 {
		t.Errorf("额度恢复后主站命中 %d 次，want 2（应自动回到主站）", got)
	}
	if got := atomic.LoadInt32(&backup); got != 2 {
		t.Errorf("额度恢复后仍在打备站 %d 次（want 保持 2）", got)
	}
}

// 老版本 relay.json 里的冷却没有 cool_kind（该字段是后加的）。
// 不兼容处理的话，升级后这些「历史欠费冷却」永远无法自愈 ——
// 用户充值完仍要干等，和修复前没区别（r50 部署后实测就撞到这一点）。
func TestQuotaHealHandlesLegacyCoolWithoutKind(t *testing.T) {
	p := quotaCooledPool(t)
	// 模拟旧数据：有 CoolUntil、有欠费文案，但没有 CoolKind
	p.mu.Lock()
	for ei := range p.state.Endpoints {
		for ki := range p.state.Endpoints[ei].Keys {
			p.state.Endpoints[ei].Keys[ki].CoolKind = ""
		}
	}
	p.mu.Unlock()

	p.SetQuotaForTest("s1", FreeCallQuota{
		Enabled: true, WindowUsed: 0.2, WindowLimit: 1, WeeklyUsed: 1, WeeklyLimit: 5,
		FetchedAt: time.Now(),
	})
	p.HealQuotaCooldown()
	if l, ok := p.Pick(); !ok {
		t.Fatal("历史欠费冷却（无 cool_kind）没有被解除 —— 升级后老数据仍卡死")
	} else if l.Endpoint != "s1" {
		t.Fatalf("选中 %q", l.Endpoint)
	}
}

// 但「无 cool_kind + 文案不含额度字样」的老数据不能被误解除（如 401 老记录）。
func TestQuotaHealLegacyDoesNotHealAuthError(t *testing.T) {
	p, err := New(Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []EndpointSeed{{
			Name: "s1", BaseURL: "https://s1.example.com/v1",
			Keys: []KeySeed{{Key: "sk-1111111111111111"}},
		}},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	fp := fingerprint("sk-1111111111111111")
	p.NoteFail(fp, FailAuth, `{"error":{"message":"无效的令牌"}}`)
	p.mu.Lock()
	p.state.Endpoints[0].Keys[0].CoolKind = "" // 旧数据
	p.mu.Unlock()
	p.SetQuotaForTest("s1", FreeCallQuota{
		Enabled: true, WindowUsed: 0.1, WindowLimit: 1, WeeklyUsed: 1, WeeklyLimit: 5,
		FetchedAt: time.Now(),
	})
	p.HealQuotaCooldown()
	if l, ok := p.Pick(); ok {
		t.Fatalf("无 cool_kind 的 401 老记录被误解除（选中 %q）", l.Endpoint)
	}
}
