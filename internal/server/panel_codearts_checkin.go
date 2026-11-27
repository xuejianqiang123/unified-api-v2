package server

import "net/http"

// panelCodeArtsCheckin POST /api/panel/codearts/checkin（CodeArts 卡片「签到」按钮）。
//
// 统一走 codeArtsCheckinGuarded：当天已签直接回 already-claimed，30s 内连点回
// 冷却，两者都不打上游。此前这里直调 CodeArtsCheckin，连点 4 秒内重复领了两次
// +100 —— 上游 claimable 状态有刷新窗口，不能依赖它幂等。
func (h *Handler) panelCodeArtsCheckin(w http.ResponseWriter, r *http.Request) {
	if h.cfg.CodeArtsCheckin == nil {
		writeOpenAIError(w, http.StatusServiceUnavailable, "provider_unavailable",
			"CodeArts 未接线：检查 providers.codearts.enabled")
		return
	}
	kind, credit, msg, err := h.codeArtsCheckinGuarded(r.Context())
	panelJSON(w, http.StatusOK, map[string]any{
		"ok":      err == nil && kind != "failed",
		"kind":    kind,
		"credit":  credit,
		"message": msg,
		"err":     errText(err),
	})
}
