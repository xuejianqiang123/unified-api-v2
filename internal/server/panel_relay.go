package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"time"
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
		"ok": true, "checked_at": time.Now().Unix(),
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
