package server

import (
	"log"
	"sync/atomic"
	"time"
)

// codeartsCooldown 是进程内 codearts provider 的限流冷却闸。
//
// 为什么单独做，而不复用 internal/pool 的账号冷却：
//   - pool 的冷却按账号 UID 管，服务 workbuddy / doubao 多账号池；
//   - codearts 是**单账号进程内 provider**，一次 429 影响整个 provider，
//     冷却维度是「provider」而非「账号」；
//   - 上游错误码 ModelArts.81114 是 TPM 限流，切下一家能立即拿到结果，
//     但下一个请求若立刻再打 codearts 仍会 429 —— 需要 provider 级窗口。
//
// 语义与 pool 的软限流一致：窗口内跳过该候选，到期自动恢复；连续触发按
// 指数退避放大（避免脚本反复重试把窗口越堆越厚），有硬上限防止永久冷却。
type codeartsCooldown struct {
	// untilUnix 冷却截止 unix 秒；0 = 未冷却。atomic 读在无锁请求路径上。
	untilUnix atomic.Int64
	// streak 连续限流次数，驱动指数退避；冷却到期后被成功请求清零。
	streak atomic.Int64
}

// 退避边界：首次 base，逐次翻倍，硬上限 30 分钟。
// 30 分钟上限对齐上游 TPM 桶的典型恢复窗口，再长就该由运维介入。
const (
	codeartsCoolBase = 60 * time.Second
	codeartsCoolMax  = 30 * time.Minute
)

func (g *codeartsCooldown) cooling(now time.Time) bool {
	u := g.untilUnix.Load()
	return u > 0 && now.Unix() < u
}

// noteRateLimit 记录一次 TPM 限流并延长冷却。
// base 由调用方注入（便于测试与将来按上游 Retry-After 调整）。
func (g *codeartsCooldown) noteRateLimit(now time.Time, base time.Duration) {
	if base <= 0 {
		base = codeartsCoolBase
	}
	// streak 只在冷却窗口内累加：窗口外的限流视为新一轮，从基数起算。
	var n int64
	if g.cooling(now) {
		n = g.streak.Add(1)
	} else {
		g.streak.Store(1)
		n = 1
	}
	shift := n - 1
	if shift > 10 {
		shift = 10 // 防 1<<n 溢出
	}
	d := base * time.Duration(1<<uint(shift))
	if d > codeartsCoolMax {
		d = codeartsCoolMax
	}
	g.untilUnix.Store(now.Add(d).Unix())
	log.Printf("codearts 限流冷却：%.0fs（连续第 %d 次，上游 ModelArts.81114 TPM 限流）", d.Seconds(), n)
}

// noteSuccess 成功请求清零退避级数；不主动清冷却窗口（让窗口自然到期，
// 避免一次兜底探测把仍处限流的上游重新放行）。
func (g *codeartsCooldown) noteSuccess() {
	g.streak.Store(0)
}
