package dbserver

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// checkinBrowserTimeout 浏览器链路签到的超时（冷启动需 launch Edge + 建 context + 导航，
// 与 quota 同量级；签到是低频操作，给足 30s）。
const checkinBrowserTimeout = 30 * time.Second

// 豆包签到：POST /alice/ug/campaign/landing/checkin，body 只有 scene。
//
// 2026-11-26 修正（推翻 11-23 的三条旧结论）：
//
//  1. body 不要 biz_params；社区 issue #32 抓包实测只有 {"scene":"..."}。
//  2. 参数对齐 DoubaoDesktop webview（pc_version=2.32.6 / doubao_pc_version=5.72.66 /
//     web_tab_id=0 / device_id=空）；不要用 PC 客户端 aid=1044603 那套。
//  3. 710010702 不是「缺 msToken」的专属错误码：实测 Web 粘贴 Cookie 即使用
//     社区精确参数也返回它，而桌面客户端导入的 Cookie 能签成功。根因是凭据来源，
//     不是请求参数。msToken 仍从 Cookie 透传，但不再把它当成万能解释。
const landingCheckinPath = "/alice/ug/campaign/landing/checkin"

// checkinPayload 是 landing/checkin 的 data 段（纯 Go 与 browser 两条链路共用）。
type checkinPayload struct {
	CheckedIn      bool   `json:"checked_in"`
	CheckinDate    string `json:"checkin_date"`
	ContinuousDays int    `json:"continuous_days"`
	Idempotent     bool   `json:"idempotent"`
	RewardAmount   int    `json:"reward_amount"`
	RewardCode     string `json:"reward_code"`
}

// landingResp 是纯 HTTP 直连时 landing/checkin 的响应体。
type landingResp struct {
	Code int             `json:"code"`
	Msg  string          `json:"msg"`
	Data *checkinPayload `json:"data"`
}

// checkinState 是从活动详情解析出的领取资格。
// task_status 口径（实测）：1=未激活，2=进行中/未完成，3=已完成或可领。
// 只有 select_work_fields==3、daily_signin!=1、且 checked_in_today==false 才允许写。
type checkinState struct {
	hasSign      bool
	signStatus   int
	workStatus   int // -1 表示该活动里没有这个前置任务
	checkedIn    bool
	continuous   int
	rewardAmount int
}

func numberValue(v any) int {
	switch n := v.(type) {
	case float64:
		return int(n)
	case int:
		return n
	case json.Number:
		i, _ := n.Int64()
		return int(i)
	}
	return 0
}

func parseCheckinState(tasks []map[string]any) checkinState {
	st := checkinState{workStatus: -1}
	for _, raw := range tasks {
		code, _ := raw["campaign_code"].(string)
		switch code {
		case "select_work_fields":
			st.workStatus = numberValue(raw["task_status"])
		case "daily_signin":
			st.hasSign = true
			st.signStatus = numberValue(raw["task_status"])
			d, _ := raw["daily_checkin"].(map[string]any)
			if d == nil {
				continue
			}
			st.checkedIn, _ = d["checked_in_today"].(bool)
			st.continuous = numberValue(d["continuous_days"])
			if rw, ok := d["reward"].(map[string]any); ok {
				st.rewardAmount = numberValue(rw["reward_amount"])
			}
		}
	}
	return st
}

func rewardText(n int) string {
	if n <= 0 {
		return ""
	}
	return itoaSimple(n) + " 额度"
}

func cookieMap(cookie string) map[string]string {
	out := map[string]string{}
	for _, part := range strings.Split(cookie, "; ") {
		if i := strings.Index(part, "="); i > 0 {
			out[part[:i]] = part[i+1:]
		}
	}
	return out
}

// checkinDesktopUA 与社区抓包一致：桌面版 webview 指纹。
// 纯网页裸 UA 会被活动接口以 710010702 拒绝（社区 issue #32 实测）。
const checkinDesktopUA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) DoubaoDesktop/2.32.6 Chrome/147.0.7727.149 Safari/537.36"

// checkinQuery 构造网页端签到参数（对齐社区 DoubaoDesktop 抓包）。
func checkinQuery(cm map[string]string) url.Values {
	q := url.Values{
		"version_code":           {"20800"},
		"language":               {"zh"},
		"device_platform":        {"web"},
		"doubao_device_platform": {"web"},
		"aid":                    {"497858"},
		"real_aid":               {"497858"},
		"pkg_type":               {"release_version"},
		"pc_version":             {"2.32.6"},
		"doubao_pc_version":      {"5.72.66"},
		"samantha_web":           {"1"},
		"web_platform":           {"desktop"},
		"use-olympus-account":    {"1"},
		"web_tab_id":             {"0"},
		"device_id":              {""},
		"region":                 {""},
		"sys_region":             {""},
	}
	// 这三个都从 Cookie 取；msToken 缺了直接失败，不猜、不自造。
	for _, k := range []string{"msToken", "web_id", "tea_uuid"} {
		if v := cm[k]; v != "" {
			q.Set(k, v)
		}
	}
	if fp := cm["s_v_web_id"]; fp != "" {
		q.Set("fp", fp)
	}
	return q
}

// doCheckin 走网页端 landing/checkin 签到。
func (s *Server) doCheckin(name, cookie, dev string) checkinResult {
	res := checkinResult{Name: name, TS: time.Now().Unix()}
	if cookie == "" {
		res.Status, res.Message = "error", "无 Cookie"
		return res
	}
	_ = dev

	cm := cookieMap(cookie)
	if cm["msToken"] == "" {
		// 明确说清原因：这个错误以前会被误判成「上游挂了」。
		res.Status, res.Message = "error",
			"Cookie 缺少 msToken（需在浏览器登录豆包后重新导出 Cookie）"
		return res
	}

	scene := s.cfg.Checkin.Scene
	if scene == "" {
		scene = "pc_incentive_task_mvp_v3"
	}

	// 写请求守卫：先读活动详情。已签/无任务/前置未完成一律不写，
	// 避免 710010702 的无效写（社区实测失败写可能吃掉当天领取资格）。
	tasks, derr := s.campaignDetail(cookie, scene)
	if derr != nil {
		res.Status, res.Message = "error", "签到详情读取失败，跳过领取（避免盲签）："+derr.Error()
		return res
	}
	st := parseCheckinState(tasks)
	if !st.hasSign {
		res.Status, res.Message = "no_campaign", "当前账号没有可领取的签到任务（详情未找到 daily_signin）"
		return res
	}
	if st.checkedIn {
		res.Status, res.Message = "already", "今日已签到（详情回读）"
		res.Days, res.Reward = st.continuous, rewardText(st.rewardAmount)
		return res
	}
	// 注意：select_work_fields 是独立的 +100 任务（status=2 表示已选领域但未手动领奖），
	// daily_signin.task_status=1 就是「今天未签」的正常状态。两者都不是签到前置条件，
	// 社区实现也只看 checked_in_today。这里不得再加任何 task_status 守卫。

	// 写请求：BrowserOnly transport 走 sidecar 页面内 fetch（字节 JS 注入签名），
	// 其余情况保留纯 Go 直连（transport=http / 单测）。
	// 只读守卫 campaignDetail 仍走纯 Go：它是只读接口，实测能稳定回读 checked_in_today，
	// 且保持原有守卫判据不变（已签/无任务一律不写）。
	var d *checkinPayload
	if s.browser != nil {
		ctx, cancel := context.WithTimeout(context.Background(), checkinBrowserTimeout)
		defer cancel()
		raw, berr := s.browser.Checkin(ctx, name, cookie, dev, scene)
		if berr != nil {
			res.Status, res.Message = "error", "浏览器签到请求失败: "+berr.Error()
			return res
		}
		var env struct {
			Status int             `json:"status"`
			Data   *checkinPayload `json:"data"`
			Error  string          `json:"error"`
		}
		if jerr := json.Unmarshal(raw, &env); jerr != nil {
			res.Status, res.Message = "error", "解析浏览器签到响应失败: "+jerr.Error()
			return res
		}
		if env.Error != "" {
			if strings.Contains(env.Error, "710010702") {
				res.Status, res.Message = "error", "签到被拒（710010702）：浏览器页面内 fetch 已带原生签名与动态参数仍被拒；网关不重试，避免消耗当天领取资格"
			} else {
				res.Status, res.Message = "error", "浏览器签到失败: "+env.Error
			}
			return res
		}
		if env.Status != 0 && env.Status != http.StatusOK {
			res.Status, res.Message = "error", "签到上游 HTTP "+itoaSimple(env.Status)
			return res
		}
		if env.Data == nil {
			res.Status, res.Message = "error", "签到上游 data 为空"
			return res
		}
		d = env.Data
	} else {
		body, _ := json.Marshal(map[string]any{"scene": scene})
		u := "https://www.doubao.com" + landingCheckinPath + "?" + checkinQuery(cm).Encode()

		req, err := http.NewRequest(http.MethodPost, u, bytes.NewReader(body))
		if err != nil {
			res.Status, res.Message = "error", err.Error()
			return res
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", "application/json, text/plain, */*")
		req.Header.Set("Referer", "https://www.doubao.com/pc/agent-explore")
		req.Header.Set("Origin", "https://www.doubao.com")
		req.Header.Set("User-Agent", checkinDesktopUA)
		req.Header.Set("Cookie", cookie)

		resp, err := s.http.Do(req)
		if err != nil {
			res.Status, res.Message = "error", err.Error()
			return res
		}
		defer resp.Body.Close()
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))

		var payload landingResp
		_ = json.Unmarshal(raw, &payload)

		if payload.Data == nil || payload.Code != 0 {
			code := payload.Code
			msg := payload.Msg
			if msg == "" {
				msg = truncate(string(raw), 160)
			}
			if code == 710010702 {
				// 2026-11-26 夜间抓包推翻旧结论：同账号真实客户端点击 code=0 签到成功，
				// 710010702 不是账号活动态问题，而是纯 Go 链路缺 a_bogus / 动态 msToken /
				// web_id / tea_uuid 且版本落后两代。改用 transport=browser（页面内 fetch）。
				res.Status, res.Message = "error", "签到被拒（710010702）：纯 HTTP 链路缺页面原生签名参数；请启用 BrowserOnly transport 后重试，网关不盲重试以免消耗当天资格"
				return res
			}
			res.Status, res.Message = "error", strings.TrimSpace(msg+" (code "+itoaSimple(code)+")")
			return res
		}
		d = payload.Data
	}

	res.Days = d.ContinuousDays
	if d.Idempotent {
		res.Status, res.Message = "already", "今日已签到（服务端幂等）"
		res.Reward = rewardText(st.rewardAmount)
		return res
	}
	if !d.CheckedIn {
		res.Status, res.Message = "confirming", "领取回执未确认签到成功，等待详情回读"
		res.Reward = rewardText(d.RewardAmount)
		return res
	}

	// 写后回读：只认官方详情的 checked_in_today，不把单个业务回执当最终成功。
	after, aerr := s.campaignDetail(cookie, scene)
	if aerr != nil {
		res.Status, res.Message = "confirming", "已提交领取，详情回读失败，稍后只读确认"
		res.Reward = rewardText(d.RewardAmount)
		return res
	}
	ast := parseCheckinState(after)
	if !ast.checkedIn {
		res.Status, res.Message = "confirming", "已提交领取，详情未确认今日已签，稍后只读回查"
		res.Reward = rewardText(d.RewardAmount)
		return res
	}
	res.Status, res.Message = "ok", "签到成功"
	res.Days = ast.continuous
	if ast.rewardAmount > 0 {
		res.Reward = rewardText(ast.rewardAmount)
	} else {
		res.Reward = rewardText(d.RewardAmount)
	}
	return res
}

// campaignDetail 拉一次活动详情，返回 tasks 原始数组。
func (s *Server) campaignDetail(cookie, group string) ([]map[string]any, error) {
	q := checkinQuery(cookieMap(cookie))
	q.Del("scene")
	body, _ := json.Marshal(map[string]any{"campaign_group_code": group})
	u := "https://www.doubao.com/alice/ug/campaign/v3/detail/?" + q.Encode()
	req, err := http.NewRequest(http.MethodPost, u, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/plain, */*")
	req.Header.Set("Referer", "https://www.doubao.com/pc/agent-explore")
	req.Header.Set("Origin", "https://www.doubao.com")
	req.Header.Set("User-Agent", checkinDesktopUA)
	req.Header.Set("Cookie", cookie)
	resp, err := s.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	var doc struct {
		Data struct {
			Tasks []map[string]any `json:"tasks"`
		} `json:"data"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return nil, err
	}
	return doc.Data.Tasks, nil
}
