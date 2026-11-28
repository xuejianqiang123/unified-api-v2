// 站点额度（free-call 权益窗口）解析与耗尽判据回归测试（Validation-First）。
//
// 背景：智能网关（new-api/ainew2）有「近 5 小时 / 本周」两级免费额度窗口，
// 额度耗尽后请求会被上游拒或降级。用户要求把额度取回面板，用于看使用情况
// 与「自动切换」。这里先固化解析与判据，再接 HTTP 与面板。
//
// 真实响应样本（2026-11-28 实测 /api/user/free-call）：
//
//	{"data":{"enabled":true,"mode":"amount","window_hours":5,
//	  "used_quota":19659882,"window_used":0.999998,"weekly_used":1.0003,
//	  "window_reset_in":2546,"week_reset_in":119477,
//	  "level":{"level":1,"name":"白银权益","window_limit":1,"weekly_limit":5},
//	  "next_level":{...},"levels":[...]}}
package relay

import (
	"encoding/json"
	"testing"
)

const freeCallSample = `{"data":{"enabled":true,"mode":"amount","window_hours":5,
"used_quota":19659882,"window_used":0.999998,"weekly_used":1.0003,
"window_reset_in":2546,"week_reset_in":119477,
"level":{"level":1,"name":"白银权益","min_spend_quota":5000000,"window_limit":1,"weekly_limit":5,"benefits":""},
"next_level":{"level":2,"name":"黄金权益","min_spend_quota":25000000,"window_limit":3,"weekly_limit":10,"benefits":""}},
"message":"","success":true}`

func TestParseFreeCallQuota(t *testing.T) {
	q, err := parseFreeCall([]byte(freeCallSample))
	if err != nil {
		t.Fatalf("解析失败: %v", err)
	}
	if !q.Enabled {
		t.Error("Enabled=false，样本是启用状态")
	}
	if q.WindowHours != 5 {
		t.Errorf("WindowHours=%d，want 5", q.WindowHours)
	}
	if q.LevelName != "白银权益" {
		t.Errorf("LevelName=%q，want 白银权益", q.LevelName)
	}
	if q.WindowLimit != 1 || q.WeeklyLimit != 5 {
		t.Errorf("窗口限额 = %v/%v，want 1/5", q.WindowLimit, q.WeeklyLimit)
	}
	if q.WindowResetIn != 2546 || q.WeekResetIn != 119477 {
		t.Errorf("重置秒数 = %d/%d，want 2546/119477", q.WindowResetIn, q.WeekResetIn)
	}
	if q.WindowUsed < 0.99 || q.WindowUsed > 1.01 {
		t.Errorf("WindowUsed=%v，want ≈1.0", q.WindowUsed)
	}
}

// 耗尽判据是「自动切换」的依据，必须有明确边界：
//   - window_used >= window_limit × 容差 → 窗口耗尽；
//   - weekly_used >= weekly_limit      → 本周耗尽；
//   - 两者都没到 → 可用。
//
// 容差存在的理由：上游返回 0.999998 这种浮点，实际等于「已用满」，
// 严格 == 会漏判，导致明明没额度还继续打。
func TestFreeCallExhaustedVerdict(t *testing.T) {
	cases := []struct {
		name         string
		windowUsed   float64
		windowLimit  float64
		weeklyUsed   float64
		weeklyLimit  float64
		enabled      bool
		wantWindow   bool
		wantWeekly   bool
		wantAnyLimit bool
	}{
		{"样本：窗口刚好用满", 0.999998, 1, 1.0003, 5, true, true, false, true},
		{"窗口有余量", 0.42, 1, 1.0, 5, true, false, false, false},
		{"本周用满", 0.5, 1, 5.0001, 5, true, false, true, true},
		{"两者都满", 3.0, 3, 10.0, 10, true, true, true, true},
		{"未启用免费额度", 99, 1, 99, 5, false, false, false, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			q := FreeCallQuota{
				Enabled:     tc.enabled,
				WindowUsed:  tc.windowUsed, WindowLimit: tc.windowLimit,
				WeeklyUsed: tc.weeklyUsed, WeeklyLimit: tc.weeklyLimit,
			}
			if got := q.WindowExhausted(); got != tc.wantWindow {
				t.Errorf("WindowExhausted=%v，want %v", got, tc.wantWindow)
			}
			if got := q.WeeklyExhausted(); got != tc.wantWeekly {
				t.Errorf("WeeklyExhausted=%v，want %v", got, tc.wantWeekly)
			}
			if got := q.Exhausted(); got != tc.wantAnyLimit {
				t.Errorf("Exhausted=%v，want %v", got, tc.wantAnyLimit)
			}
		})
	}
}

// 上游返回非 JSON / 业务失败时，解析必须报错而不是给出「额度充足」的假结论
// ——那会让自动切换在最需要的时候失效。
func TestParseFreeCallRejectsBadPayload(t *testing.T) {
	bad := [][]byte{
		[]byte(`<html>not json</html>`),
		[]byte(`{"code":"AUTH_UNAUTHORIZED","success":false}`),
		[]byte(`{}`),
	}
	for _, raw := range bad {
		if q, err := parseFreeCall(raw); err == nil {
			t.Errorf("应报错，却解析出 %+v（raw=%s）", q, raw)
		}
	}
}

// 落盘/读回必须保真：额度是缓存值，重启后仍要能展示（避免一启动就空白）。
func TestFreeCallQuotaJSONRoundTrip(t *testing.T) {
	q, err := parseFreeCall([]byte(freeCallSample))
	if err != nil {
		t.Fatal(err)
	}
	raw, err := json.Marshal(q)
	if err != nil {
		t.Fatal(err)
	}
	var back FreeCallQuota
	if err := json.Unmarshal(raw, &back); err != nil {
		t.Fatal(err)
	}
	if back.WindowLimit != q.WindowLimit || back.LevelName != q.LevelName ||
		back.WindowResetIn != q.WindowResetIn {
		t.Errorf("往返丢字段：%+v vs %+v", back, q)
	}
	if !back.WindowExhausted() {
		t.Error("往返后耗尽判据失效")
	}
}
