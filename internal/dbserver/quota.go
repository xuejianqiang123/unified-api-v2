package dbserver

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// quotaBrowserTimeout 浏览器链路查询额度的超时。
// 热态页面内 fetch 约 0.2s，但冷启动首次需 launch Edge + 建 context + 导航豆包页面
// （实测 >8s，chat 侧 pageFor 导航超时给到 60s）。取 20s 覆盖冷启动，超时如实报错，
// 不阻塞其它账号；面板侧超时同步放宽，否则仍会在 8s 处掐断。
const quotaBrowserTimeout = 20 * time.Second

// quotaGroup 一个额度窗口（如「活动赠送额度」）。
type quotaGroup struct {
	Name    string  `json:"name"`
	Total   float64 `json:"total"`
	Used    float64 `json:"used"`
	Percent float64 `json:"percent"`
	EndTime int64   `json:"end_time"`
}

// quotaResult 剩余额度汇总。
type quotaResult struct {
	Account   string       `json:"account"`
	Total     float64      `json:"total"`
	Used      float64      `json:"used"`
	Remaining float64      `json:"remaining"`
	Percent   float64      `json:"percent"`
	Groups    []quotaGroup `json:"groups"`
	Error     string       `json:"error,omitempty"`
}

// quotaSummary parseQuota* 的公共返回：汇总额度 + 错误。
type quotaSummary struct {
	Total  float64
	Used   float64
	Groups []quotaGroup
}

func (s quotaSummary) result(account string) quotaResult {
	out := quotaResult{Account: account, Total: s.Total, Used: s.Used, Groups: s.Groups}
	out.Remaining = s.Total - s.Used
	if out.Remaining < 0 {
		out.Remaining = 0
	}
	if s.Total > 0 {
		out.Percent = float64(int(s.Used/s.Total*1000)) / 10
	}
	return out
}

// parseQuotaBrowserResponse 解析 sidecar /quota 的响应。
// 关键守卫：sidecar 透传的 error 非空、或 data 为空，都必须当作失败，
// 绝不返回 Total=0 冒充成功（那正是面板显示"0"的根因）。
func parseQuotaBrowserResponse(raw []byte) (quotaSummary, string) {
	var env struct {
		Status int             `json:"status"`
		Data   json.RawMessage `json:"data"`
		Error  string          `json:"error"`
	}
	if err := json.Unmarshal(raw, &env); err != nil {
		return quotaSummary{}, "解析 sidecar 响应失败: " + err.Error()
	}
	if env.Error != "" {
		return quotaSummary{}, env.Error
	}
	if env.Status != 0 && env.Status != http.StatusOK {
		return quotaSummary{}, "上游 HTTP " + strconv.Itoa(env.Status)
	}
	if len(env.Data) == 0 || string(env.Data) == "null" {
		return quotaSummary{}, "上游 data 为空（额度不可用）"
	}
	var payload map[string]any
	if err := json.Unmarshal(env.Data, &payload); err != nil {
		return quotaSummary{}, "解析上游 data 失败: " + err.Error()
	}
	// data 内部也可能自带业务 code（双保险：sidecar 已检查一层，这里再兜底）。
	if code := numOf(payload["code"]); code != 0 {
		msg, _ := payload["msg"].(string)
		return quotaSummary{}, "上游业务码 " + strconv.FormatFloat(code, 'f', -1, 64) + ": " + msg
	}
	var out quotaSummary
	collectQuota(payload, &out)
	return out, ""
}

// parseQuotaDirectResponse 解析纯 HTTP 直连豆包 commerce 的原始响应（旧链路）。
// 与浏览器链路同口径：业务 code 非 0 / data 为空 → error，不返回 0 额度。
func parseQuotaDirectResponse(raw []byte) (quotaSummary, string) {
	var payload map[string]any
	if err := json.Unmarshal(raw, &payload); err != nil {
		return quotaSummary{}, "解析失败: " + err.Error()
	}
	if code := numOf(payload["code"]); code != 0 {
		msg, _ := payload["msg"].(string)
		if msg == "" {
			msg, _ = payload["message"].(string)
		}
		return quotaSummary{}, "上游业务码 " + strconv.FormatFloat(code, 'f', -1, 64) + ": " + msg
	}
	data, ok := payload["data"].(map[string]any)
	if !ok {
		return quotaSummary{}, "上游 data 为空（额度不可用）"
	}
	var out quotaSummary
	collectQuota(data, &out)
	return out, ""
}

// adminQuota 查询账号额度：transport=browser 时在浏览器页面内 fetch，
// 否则保留纯 HTTP 直连（旧链路）。两条链路都检查业务错误码，如实透传。
func (s *Server) adminQuota(w http.ResponseWriter, r *http.Request) {
	wantName := r.URL.Query().Get("name")

	var name, cookie, dev string
	s.mu.Lock()
	if wantName != "" {
		if a, ok := s.accs[wantName]; ok {
			name, cookie, dev = a.Name, a.Cookie, a.DeviceID
		}
	} else {
		for n, a := range s.accs {
			name, cookie, dev = n, a.Cookie, a.DeviceID
			break
		}
	}
	s.mu.Unlock()

	if cookie == "" {
		writeJSON(w, http.StatusOK, quotaResult{Error: "没有可用账号"})
		return
	}
	if dev == "" {
		dev = shortHash(cookie)
	}

	// BrowserOnly：页面内 fetch，字节 JS 注入签名 + 浏览器登录态（根治纯 HTTP 登录过期）。
	if s.browser != nil {
		ctx, cancel := context.WithTimeout(r.Context(), quotaBrowserTimeout)
		defer cancel()
		raw, err := s.browser.Quota(ctx, name, cookie, dev)
		if err != nil {
			writeJSON(w, http.StatusOK, quotaResult{Account: name, Error: "浏览器额度查询失败: " + err.Error()})
			return
		}
		sum, errMsg := parseQuotaBrowserResponse(raw)
		out := sum.result(name)
		out.Error = errMsg
		writeJSON(w, http.StatusOK, out)
		return
	}

	// 纯 HTTP 回退（transport=http 或 sidecar 未启用）。
	u, err := url.Parse("https://www.doubao.com/alice/commerce/sale/subscription/quota/summary/")
	if err != nil {
		writeJSON(w, http.StatusOK, quotaResult{Account: name, Error: err.Error()})
		return
	}
	q := u.Query()
	for k, v := range s.cfg.Upstream.Query {
		q.Set(k, v)
	}
	q.Set("device_id", dev)
	u.RawQuery = q.Encode()

	req, err := http.NewRequestWithContext(r.Context(), http.MethodPost, u.String(), bytes.NewReader([]byte("{}")))
	if err != nil {
		writeJSON(w, http.StatusOK, quotaResult{Account: name, Error: err.Error()})
		return
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Referer", "https://www.doubao.com/")
	req.Header.Set("User-Agent", s.cfg.Upstream.UserAgent)
	req.Header.Set("Cookie", cookie)

	resp, err := s.http.Do(req)
	if err != nil {
		writeJSON(w, http.StatusOK, quotaResult{Account: name, Error: err.Error()})
		return
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode != http.StatusOK {
		writeJSON(w, http.StatusOK, quotaResult{Account: name,
			Error: "上游 " + resp.Status + ": " + truncate(string(raw), 120)})
		return
	}

	sum, errMsg := parseQuotaDirectResponse(raw)
	out := sum.result(name)
	out.Error = errMsg
	writeJSON(w, http.StatusOK, out)
}

// collectQuota 递归找出所有 window_limits 并累加。
func collectQuota(v any, out *quotaSummary) {
	switch t := v.(type) {
	case map[string]any:
		if limits, ok := t["window_limits"].([]any); ok {
			gname, _ := t["feature_group_name"].(string)
			for _, l := range limits {
				lm, ok := l.(map[string]any)
				if !ok {
					continue
				}
				total := numOf(lm["total_amount"])
				used := numOf(lm["used_amount"])
				if total <= 0 && used <= 0 {
					continue
				}
				out.Total += total
				out.Used += used
				out.Groups = append(out.Groups, quotaGroup{
					Name: gname, Total: total, Used: used,
					Percent: numOf(lm["used_percent"]),
					EndTime: int64(numOf(lm["end_time"])),
				})
			}
		}
		for _, child := range t {
			collectQuota(child, out)
		}
	case []any:
		for _, child := range t {
			collectQuota(child, out)
		}
	}
}

// numOf 兼容 JSON 数字与数字字符串。
func numOf(v any) float64 {
	switch t := v.(type) {
	case float64:
		return t
	case json.Number:
		f, _ := t.Float64()
		return f
	case string:
		clean := strings.NewReplacer(",", "", " ", "", "¥", "", "$", "").Replace(t)
		f, err := strconv.ParseFloat(strings.TrimSpace(clean), 64)
		if err == nil {
			return f
		}
	}
	return 0
}
