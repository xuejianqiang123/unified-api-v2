package server

import (
	"context"
	"strconv"
	"strings"
	"time"
)

// 面板侧 CodeArts 签到统一走这道闸。
//
// 为什么要单独加：CodeArts 有 3 个面板入口（卡片「签到」、任务页单 provider、
// 「全部账号」），此前都直接调 CodeArtsCheckin 闭包，既不受 /v1/checkin 的
// 30s 冷却约束，也不看当天历史。2026-11-27 00:34 实测连点 4 秒内打了两次上游，
// 两次都返回 claimed（各 +100），第三次才 already —— 服务端 claimable 状态刷新
// 有窗口，不能依赖上游幂等。
//
// 两道保护缺一不可：
//  1. 当天历史里已有 ok/already 的 CodeArts 结果 → 直接回 already-claimed，
//     不打上游（覆盖跨冷却窗口的重复点击与进程重启后的重复点击）。
//  2. 30s 冷却 → 挡住历史尚未落盘时的连点（与 /v1/checkin 同常量）。
//
// 注意：scheduler 的自动排程直接调闭包，不经过这里 —— 它每天只跑一次，
// 且上游本就幂等，不应被面板的冷却状态牵连。
func (h *Handler) codeArtsCheckinGuarded(ctx context.Context) (kind string, credit int64, message string, err error) {
	if h.cfg.CodeArtsCheckin == nil {
		return "failed", 0, "CodeArts 签到未接线", nil
	}
	now := time.Now()
	if last := h.lastCodeArtsCheckinUnix.Load(); last > 0 {
		if wait := checkinCooldown - now.Sub(time.Unix(last, 0)); wait > 0 {
			secs := strconv.Itoa(int(wait.Seconds()) + 1)
			return "already-claimed", 0, "刚签到过，请 " + secs + "s 后再试（重复请求已拦截）", nil
		}
	}
	if codeArtsSignedToday(h.cfg.CheckinHistory, now) {
		return "already-claimed", 0, "今天已签到（重复请求已拦截）", nil
	}

	kind, credit, message, err = h.cfg.CodeArtsCheckin(ctx)
	// 只有真实触达上游才算冷却起点；失败（含 inactive/failed）允许立刻重试。
	if err == nil && (kind == "claimed" || kind == "already-claimed") {
		h.lastCodeArtsCheckinUnix.Store(time.Now().Unix())
	}
	return kind, credit, message, err
}

// codeArtsSignedToday 判断当天落盘历史里是否已有 CodeArts 的 ok/already 结果。
// 兼容两种 UID 形态（新记录带 provider 字段；老记录只有 codearts:<账号名>）。
func codeArtsSignedToday(st *CheckinHistoryStore, now time.Time) bool {
	if st == nil {
		return false
	}
	day := now.Format("2006-01-02")
	for _, rec := range st.Snapshot() {
		if rec.FinishedAt.IsZero() || rec.FinishedAt.Format("2006-01-02") != day {
			continue
		}
		for _, x := range rec.Results {
			if x.Provider != "codearts" && !strings.HasPrefix(x.UID, "codearts:") {
				continue
			}
			if x.Status == "ok" || x.Status == "already" {
				return true
			}
		}
	}
	return false
}
