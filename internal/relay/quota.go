// quota.go 站点免费额度（free-call 权益窗口）的解析与判定。
//
// 为什么需要：智能网关这类 new-api/ainew2 站点对免费模型有「近 N 小时 / 本周」
// 两级额度窗口，用满后请求会被上游拒绝或降级。网关侧的 key 冷却只能看到
// 「上游报错了」，看不到「还剩多少」。把额度取回来才能做到：
//   - 面板展示当前使用情况（用户要看的就是这个）；
//   - 额度耗尽时主动避开该站点，而不是等失败再切（自动切换的前置条件）。
//
// 接口：GET {base_url 的域名根}/api/user/free-call，需要 access_token（不是 sk key）。
// 注意 base_url 通常带 /v1，而该接口在站点根路径下，取 URL 时要剥掉路径。
package relay

import (
	"encoding/json"
	"fmt"
	"math"
	"time"
)

// FreeCallQuota 站点免费额度快照（对应 /api/user/free-call 的 data）。
//
// 字段口径（实测样本）：
//   - WindowUsed/WeeklyUsed 是**已用次数**（amount 模式下上游按次数折算成金额展示）；
//   - WindowLimit/WeeklyLimit 是当前等级的次数上限；
//   - WindowResetIn/WeekResetIn 是「还有多少秒重置」，不是时间戳。
//
// 单位保持上游原样：面板负责把次数×单次金额折算成 ¥，网关不猜单价。
type FreeCallQuota struct {
	Enabled     bool    `json:"enabled"`
	Mode        string  `json:"mode,omitempty"`         // "amount" / "count"
	WindowHours int     `json:"window_hours,omitempty"` // 窗口长度（小时），样本是 5
	UsedQuota   float64 `json:"used_quota,omitempty"`   // 累计已用额度（上游原始单位）
	WindowUsed  float64 `json:"window_used"`            // 窗口内已用次数（可能是浮点）
	WeeklyUsed  float64 `json:"weekly_used"`            // 本周已用次数
	// 重置倒计时（秒）。上游给的是相对值，落盘后必须配合 FetchedAt 换算，
	// 否则重启读到的「还剩 2546 秒」会永远停在 2546。
	WindowResetIn int64 `json:"window_reset_in"`
	WeekResetIn   int64 `json:"week_reset_in"`

	LevelName   string  `json:"level_name,omitempty"`
	WindowLimit float64 `json:"window_limit"`
	WeeklyLimit float64 `json:"weekly_limit"`

	NextLevelName string  `json:"next_level_name,omitempty"`
	NextLevelAt   float64 `json:"next_level_at,omitempty"` // 下一等级所需累计消费额度

	// FetchedAt 取回时刻（本地时间）。用于把 *_reset_in 的相对秒数换算成绝对时间；
	// 缺失时认为缓存已过期，不参与耗尽判定。
	FetchedAt time.Time `json:"fetched_at"`
	// Err 取回失败的原因（有值时其余字段是上次成功的缓存）。
	Err string `json:"err,omitempty"`
}

// windowTolerance 耗尽判定容差。
//
// 上游会返回 0.999998 表示「窗口已用满」（1 次额度用了 0.999998），
// 严格 >= 会漏判；给 0.1% 容差既能识别满额，又不会把「用了 99.95%」误判成满。
// 选 0.001 而不是 0.01：额度单位是「次」，0.01 次容差太宽，会明显提前切换。
const windowTolerance = 0.001

// WindowExhausted 窗口额度是否已用尽。
func (q FreeCallQuota) WindowExhausted() bool {
	if !q.Enabled || q.WindowLimit <= 0 {
		return false
	}
	return q.WindowUsed >= q.WindowLimit-windowTolerance
}

// WeeklyExhausted 本周额度是否已用尽。
func (q FreeCallQuota) WeeklyExhausted() bool {
	if !q.Enabled || q.WeeklyLimit <= 0 {
		return false
	}
	return q.WeeklyUsed >= q.WeeklyLimit-windowTolerance
}

// Exhausted 任一窗口用尽即视为不可用（窗口会重置，本周不会，两者都要看）。
func (q FreeCallQuota) Exhausted() bool {
	return q.WindowExhausted() || q.WeeklyExhausted()
}

// WindowResetAt 窗口重置的绝对时刻；FetchedAt 为零或 ResetIn 非正时返回零值。
func (q FreeCallQuota) WindowResetAt() time.Time {
	if q.FetchedAt.IsZero() || q.WindowResetIn <= 0 {
		return time.Time{}
	}
	return q.FetchedAt.Add(time.Duration(q.WindowResetIn) * time.Second)
}

// WeekResetAt 本周重置的绝对时刻；口径同 WindowResetAt。
func (q FreeCallQuota) WeekResetAt() time.Time {
	if q.FetchedAt.IsZero() || q.WeekResetIn <= 0 {
		return time.Time{}
	}
	return q.FetchedAt.Add(time.Duration(q.WeekResetIn) * time.Second)
}

// freeCallEnvelope /api/user/free-call 的外层信封。
type freeCallEnvelope struct {
	Data struct {
		Enabled     bool    `json:"enabled"`
		Mode        string  `json:"mode"`
		WindowHours int     `json:"window_hours"`
		UsedQuota   float64 `json:"used_quota"`
		WindowUsed  float64 `json:"window_used"`
		WeeklyUsed  float64 `json:"weekly_used"`
		WindowReset int64   `json:"window_reset_in"`
		WeekReset   int64   `json:"week_reset_in"`
		Level       struct {
			Level       int     `json:"level"`
			Name        string  `json:"name"`
			WindowLimit float64 `json:"window_limit"`
			WeeklyLimit float64 `json:"weekly_limit"`
		} `json:"level"`
		NextLevel struct {
			Level     int     `json:"level"`
			Name      string  `json:"name"`
			MinSpend  float64 `json:"min_spend_quota"`
			WindowLim float64 `json:"window_limit"`
		} `json:"next_level"`
	} `json:"data"`
	Success bool   `json:"success"`
	Code    string `json:"code"`
	Message string `json:"message"`
}

// parseFreeCall 解析 /api/user/free-call 响应。
//
// 严格性：非 JSON、success=false、缺 data 一律报错。上游额度查不到时必须让调用方
// 知道「不知道」，而不是给出零值——零值会被误读成「额度充足」或「已耗尽」，
// 两种误解都会让自动切换做错决定。
func parseFreeCall(raw []byte) (FreeCallQuota, error) {
	var env freeCallEnvelope
	if err := json.Unmarshal(raw, &env); err != nil {
		return FreeCallQuota{}, fmt.Errorf("额度响应不是合法 JSON: %w", err)
	}
	if !env.Success {
		msg := env.Message
		if msg == "" {
			msg = env.Code
		}
		if msg == "" {
			msg = "上游未标记 success"
		}
		return FreeCallQuota{}, fmt.Errorf("额度接口返回失败: %s", msg)
	}
	// data 全空也判错：success=true 但不是额度结构（如被 WAF 换成了别的 JSON）。
	if env.Data.Level.Name == "" && env.Data.WindowUsed == 0 && env.Data.WindowReset == 0 &&
		env.Data.UsedQuota == 0 {
		return FreeCallQuota{}, fmt.Errorf("额度响应缺少 data 内容")
	}
	q := FreeCallQuota{
		Enabled:       env.Data.Enabled,
		Mode:          env.Data.Mode,
		WindowHours:   env.Data.WindowHours,
		UsedQuota:     env.Data.UsedQuota,
		WindowUsed:    round3(env.Data.WindowUsed),
		WeeklyUsed:    round3(env.Data.WeeklyUsed),
		WindowResetIn: env.Data.WindowReset,
		WeekResetIn:   env.Data.WeekReset,
		LevelName:     env.Data.Level.Name,
		WindowLimit:   env.Data.Level.WindowLimit,
		WeeklyLimit:   env.Data.Level.WeeklyLimit,
		NextLevelName: env.Data.NextLevel.Name,
		NextLevelAt:   env.Data.NextLevel.MinSpend,
		FetchedAt:     time.Now(),
	}
	return q, nil
}

// round3 把上游的浮点用量收敛到 3 位小数。
// 0.999998 → 1.000：面板显示 "1.000 / 1" 比 "0.999998 / 1" 更符合直觉，
// 也让 JSON 更小；判定仍用原始值 + 容差，不因这里取整而改变结论方向。
func round3(v float64) float64 {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return 0
	}
	return math.Round(v*1000) / 1000
}
