package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"time"

	"unified-api-v2/internal/relay"
)

// relayNotWired 统一返回 relay 未接线提示。面板 relay 区据此显示「未接线」。
func (h *Handler) relayNotWired(w http.ResponseWriter) {
	writeOpenAIError(w, http.StatusServiceUnavailable, "relay_not_wired",
		"relay provider 未接线：请设置 providers.relay.enabled=true 并配置 base_url 与 key")
}

// panelRelayStatus 站点 + key 列表（全脱敏）+ 健康快照。
func (h *Handler) panelRelayStatus(w http.ResponseWriter, _ *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	p := h.cfg.Relay.Pool()
	healthy, total := p.Health()
	panelJSON(w, http.StatusOK, map[string]any{
		"wired": true, "endpoints": p.Status(),
		"healthy": healthy, "total": total,
		// enabled=false 时号池仍可管理，只是不参与请求分发；前端据此显示提示，
		// 不再把"未启用分发"误报成"未接线"。
		"enabled": h.cfg.RelayEnabled,
		"ok":      true, "checked_at": time.Now().Unix(),
	})
}

// relayAudit 记一条 relay 管理审计（target 用指纹或站点名，绝不记 key 明文）。
func (h *Handler) relayAudit(action, target string, status int) {
	if h.cfg.Audit == nil {
		return
	}
	h.cfg.Audit.record(auditEntry{
		TS: time.Now().Format(time.RFC3339), Action: action, Target: target, Status: status,
	})
}

// panelRelayEndpointAdd 添加站点。
func (h *Handler) panelRelayEndpointAdd(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Name     string            `json:"name"`
		BaseURL  string            `json:"base_url"`
		ModelMap map[string]string `json:"model_map"`
	}
	if err := decodePanelBody(r, &body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误: "+err.Error())
		return
	}
	err := h.cfg.Relay.Pool().AddEndpoint(body.Name, body.BaseURL, body.ModelMap)
	st := http.StatusOK
	if err != nil {
		st = http.StatusBadRequest
	}
	h.relayAudit("relay.endpoint.add", body.Name, st)
	panelJSON(w, st, map[string]any{"ok": err == nil, "err": errText(err), "endpoints": h.cfg.Relay.Pool().Status()})
}

// panelRelayEndpointUpdate 编辑站点：改名 / base_url / 模型映射，保留该站点全部 key。
func (h *Handler) panelRelayEndpointUpdate(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Name     string            `json:"name"`
		NewName  string            `json:"new_name"`
		BaseURL  string            `json:"base_url"`
		ModelMap map[string]string `json:"model_map"`
	}
	if err := decodePanelBody(r, &body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误: "+err.Error())
		return
	}
	err := h.cfg.Relay.Pool().UpdateEndpoint(body.Name, body.NewName, body.BaseURL, body.ModelMap)
	st := http.StatusOK
	if err != nil {
		st = http.StatusBadRequest
	}
	h.relayAudit("relay.endpoint.update", body.Name+"->"+body.NewName, st)
	panelJSON(w, st, map[string]any{"ok": err == nil, "err": errText(err), "endpoints": h.cfg.Relay.Pool().Status()})
}

// panelRelayEndpointRemove 删除站点（含其全部 key）。
func (h *Handler) panelRelayEndpointRemove(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Name string `json:"name"`
	}
	if err := decodePanelBody(r, &body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误: "+err.Error())
		return
	}
	err := h.cfg.Relay.Pool().RemoveEndpoint(body.Name)
	st := http.StatusOK
	if err != nil {
		st = http.StatusBadRequest
	}
	h.relayAudit("relay.endpoint.remove", body.Name, st)
	panelJSON(w, st, map[string]any{"ok": err == nil, "err": errText(err), "endpoints": h.cfg.Relay.Pool().Status()})
}

// panelRelayKeyAdd 添加 key。返回指纹供前端回显。
func (h *Handler) panelRelayKeyAdd(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Endpoint string `json:"endpoint"`
		Key      string `json:"key"`
		Name     string `json:"name"`
		Priority int    `json:"priority"`
	}
	if err := decodePanelBody(r, &body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误: "+err.Error())
		return
	}
	body.Key = strings.TrimSpace(body.Key)
	fp, err := h.cfg.Relay.Pool().AddKey(body.Endpoint, body.Key, body.Name, body.Priority)
	st := http.StatusOK
	if err != nil {
		st = http.StatusBadRequest
	}
	h.relayAudit("relay.key.add", fp, st)
	panelJSON(w, st, map[string]any{
		"ok": err == nil, "err": errText(err), "fingerprint": fp,
		"endpoints": h.cfg.Relay.Pool().Status(),
	})
}

// panelRelayKeyRemove 删除 key。
func (h *Handler) panelRelayKeyRemove(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Fingerprint string `json:"fingerprint"`
	}
	if err := decodePanelBody(r, &body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误: "+err.Error())
		return
	}
	err := h.cfg.Relay.Pool().RemoveKey(body.Fingerprint)
	st := http.StatusOK
	if err != nil {
		st = http.StatusBadRequest
	}
	h.relayAudit("relay.key.remove", body.Fingerprint, st)
	panelJSON(w, st, map[string]any{"ok": err == nil, "err": errText(err), "endpoints": h.cfg.Relay.Pool().Status()})
}

// panelRelayKeyToggle 启停 key。
func (h *Handler) panelRelayKeyToggle(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Fingerprint string `json:"fingerprint"`
		Disabled    bool   `json:"disabled"`
	}
	if err := decodePanelBody(r, &body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误: "+err.Error())
		return
	}
	err := h.cfg.Relay.Pool().ToggleKey(body.Fingerprint, body.Disabled)
	st := http.StatusOK
	if err != nil {
		st = http.StatusBadRequest
	}
	h.relayAudit("relay.key.toggle", body.Fingerprint, st)
	panelJSON(w, st, map[string]any{"ok": err == nil, "err": errText(err), "endpoints": h.cfg.Relay.Pool().Status()})
}

// panelRelayKeyReorder 拖拽排序某站点的 key。
func (h *Handler) panelRelayKeyReorder(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Endpoint string   `json:"endpoint"`
		Order    []string `json:"order"`
	}
	if err := decodePanelBody(r, &body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误: "+err.Error())
		return
	}
	err := h.cfg.Relay.Pool().Reorder(body.Endpoint, body.Order)
	st := http.StatusOK
	if err != nil {
		st = http.StatusBadRequest
	}
	h.relayAudit("relay.key.reorder", body.Endpoint, st)
	panelJSON(w, st, map[string]any{"ok": err == nil, "err": errText(err), "endpoints": h.cfg.Relay.Pool().Status()})
}

// panelRelayKeyPriority 改单把 key 的优先级（1 起越小越优先，0 = 未排序）。
//
// 与方法 Reorder 的关系：Reorder 表达「完整顺序」（拖拽），本端点表达
// 「单点提权/降权」（表格里直接填数字），两者都只写 relay.json。
func (h *Handler) panelRelayKeyPriority(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Fingerprint string `json:"fingerprint"`
		Priority    int    `json:"priority"`
	}
	if err := decodePanelBody(r, &body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误: "+err.Error())
		return
	}
	if strings.TrimSpace(body.Fingerprint) == "" {
		writeOpenAIError(w, http.StatusBadRequest, "bad_request", "fingerprint 不能为空")
		return
	}
	if body.Priority < 0 {
		writeOpenAIError(w, http.StatusBadRequest, "bad_request", "priority 不能为负（0 表示未排序）")
		return
	}
	err := h.cfg.Relay.Pool().SetKeyPriority(body.Fingerprint, body.Priority)
	st := http.StatusOK
	if err != nil {
		// key 不存在按 404 回，面板据此给出「已被删除，请刷新」而不是「参数错误」。
		st = http.StatusBadRequest
		if strings.Contains(err.Error(), "不存在") {
			st = http.StatusNotFound
		}
	}
	h.relayAudit("relay.key.priority", body.Fingerprint, st)
	panelJSON(w, st, map[string]any{"ok": err == nil, "err": errText(err), "endpoints": h.cfg.Relay.Pool().Status()})
}

// panelRelayEndpointReorder 拖拽重排站点（写 1..N 连续优先级）。
func (h *Handler) panelRelayEndpointReorder(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Names []string `json:"names"`
	}
	if err := decodePanelBody(r, &body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误: "+err.Error())
		return
	}
	// 空数组必须拒绝：否则会把所有站点优先级洗成同一档，
	// 用户拖拽结果被静默丢弃，比报错更难排查。
	if len(body.Names) == 0 {
		writeOpenAIError(w, http.StatusBadRequest, "bad_request", "names 不能为空")
		return
	}
	err := h.cfg.Relay.Pool().ReorderEndpoints(body.Names)
	st := http.StatusOK
	if err != nil {
		st = http.StatusBadRequest
	}
	h.relayAudit("relay.endpoint.reorder", strings.Join(body.Names, ","), st)
	panelJSON(w, st, map[string]any{"ok": err == nil, "err": errText(err), "endpoints": h.cfg.Relay.Pool().Status()})
}

// panelRelayKeyTest 单 key 测试：走一次最小 chat 请求，回显状态码与摘要。
func (h *Handler) panelRelayKeyTest(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Fingerprint string `json:"fingerprint"`
		Model       string `json:"model"`
	}
	if err := decodePanelBody(r, &body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误: "+err.Error())
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 30*time.Second)
	defer cancel()
	status, msg := h.cfg.Relay.TestKey(ctx, body.Fingerprint, body.Model)
	panelJSON(w, http.StatusOK, map[string]any{
		"ok": status >= 200 && status < 300, "status": status, "message": msg,
		"endpoints": h.cfg.Relay.Pool().Status(),
	})
}

// decodePanelBody 读取并解析面板 JSON body（限 1MB）。
func decodePanelBody(r *http.Request, out any) error {
	return json.NewDecoder(io.LimitReader(r.Body, 1<<20)).Decode(out)
}

// panelRelayQuotaCredential POST /api/panel/relay/quota/credential
//
// body {"name","user","pass"}：设置站点额度查询账号。
//
// 密码只进不出：写入 relay.json（0600）后，任何响应都不回显。
// pass 留空表示"保留原密码"——面板编辑站点时不回传密码，避免明文在页面上往返。
func (h *Handler) panelRelayQuotaCredential(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Name string `json:"name"`
		User string `json:"user"`
		Pass string `json:"pass"`
	}
	if err := json.NewDecoder(io.LimitReader(r.Body, 1<<16)).Decode(&body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误")
		return
	}
	name := strings.TrimSpace(body.Name)
	if name == "" {
		writeOpenAIError(w, http.StatusBadRequest, "bad_request", "name 不能为空")
		return
	}
	if strings.TrimSpace(body.User) == "" {
		writeOpenAIError(w, http.StatusBadRequest, "bad_request", "user 不能为空")
		return
	}
	if err := h.cfg.Relay.Pool().SetQuotaCredential(name, body.User, body.Pass); err != nil {
		if strings.Contains(err.Error(), "不存在") {
			writeOpenAIError(w, http.StatusNotFound, "not_found", err.Error())
			return
		}
		writeOpenAIError(w, http.StatusInternalServerError, "save_failed", err.Error())
		return
	}
	panelJSON(w, http.StatusOK, map[string]any{"ok": true, "name": name, "user": strings.TrimSpace(body.User)})
}

// panelRelayQuotaClear POST /api/panel/relay/quota/clear
// body {"name"}：清除额度凭据与缓存（不删站点、不删 key）。
func (h *Handler) panelRelayQuotaClear(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Name string `json:"name"`
	}
	if err := json.NewDecoder(io.LimitReader(r.Body, 1<<16)).Decode(&body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误")
		return
	}
	name := strings.TrimSpace(body.Name)
	if name == "" {
		writeOpenAIError(w, http.StatusBadRequest, "bad_request", "name 不能为空")
		return
	}
	if err := h.cfg.Relay.Pool().ClearQuotaCredential(name); err != nil {
		if strings.Contains(err.Error(), "不存在") {
			writeOpenAIError(w, http.StatusNotFound, "not_found", err.Error())
			return
		}
		writeOpenAIError(w, http.StatusInternalServerError, "save_failed", err.Error())
		return
	}
	panelJSON(w, http.StatusOK, map[string]any{"ok": true, "name": name})
}

// panelRelayQuotaRefresh POST /api/panel/relay/quota/refresh
// body {"name"}：立即取回一次额度（面板「刷新额度」按钮）。
//
// 同步执行：登录 + 查询通常 <3s，比引入异步任务与轮询简单得多；
// 前端按钮期间禁用即可。超时由 QuotaClient 的 20s 兜底。
func (h *Handler) panelRelayQuotaRefresh(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Relay == nil {
		h.relayNotWired(w)
		return
	}
	var body struct {
		Name string `json:"name"`
	}
	if err := json.NewDecoder(io.LimitReader(r.Body, 1<<16)).Decode(&body); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_json", "参数错误")
		return
	}
	name := strings.TrimSpace(body.Name)
	if name == "" {
		writeOpenAIError(w, http.StatusBadRequest, "bad_request", "name 不能为空")
		return
	}
	// 站点存在性先判，避免「未配置账号」与「站点不存在」混为一谈。
	if !h.cfg.Relay.Pool().QuotaConfigured(name) {
		// 区分"站点不存在"和"没配账号"
		found := false
		for _, ep := range h.cfg.Relay.Pool().Status() {
			if ep["name"] == name {
				found = true
				break
			}
		}
		if !found {
			writeOpenAIError(w, http.StatusNotFound, "not_found", "站点不存在: "+name)
			return
		}
		writeOpenAIError(w, http.StatusBadRequest, "quota_not_configured",
			"站点 "+name+" 未配置额度查询账号（需要该站点的用户账号，不是 sk key）")
		return
	}
	q, err := h.cfg.Relay.Pool().RefreshQuota(r.Context(), name)
	if err != nil {
		writeOpenAIError(w, http.StatusBadGateway, "quota_fetch_failed", err.Error())
		return
	}
	// 返回视图而不是裸结构体：面板要靠 exhausted / *_reset_in 实时值渲染，
	// 裸结构体只有落盘字段（相对秒数），前端还得自己算一遍，容易两边口径不一致。
	panelJSON(w, http.StatusOK, map[string]any{
		"ok": true, "name": name,
		"quota": relay.QuotaViewOf(&q, time.Now()),
	})
}
