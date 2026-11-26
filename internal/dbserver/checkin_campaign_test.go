package dbserver

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"unified-api-v2/internal/browserbridge"
)

// newCheckinBrowserTestServer 同时承载两条链路：
//   - /alice/ug/campaign/v3/detail/ → 纯 Go 只读守卫（rewriteTransport 改写到本服务）
//   - /checkin                      → mock sidecar（browserbridge 直连本服务）
func newCheckinBrowserTestServer(t *testing.T, h http.Handler) *Server {
	t.Helper()
	ts := httptest.NewServer(h)
	t.Cleanup(ts.Close)
	s := newTestServerWithUpstream(t, "http://127.0.0.1:1", nil)
	u, err := url.Parse(ts.URL)
	if err != nil {
		t.Fatal(err)
	}
	s.http = &http.Client{Transport: rewriteTransport{target: u}}
	s.browser = browserbridge.New(ts.URL)
	t.Setenv("DOUBAO2API_USAGE", filepath.Join(t.TempDir(), "usage.jsonl"))
	return s
}

// rewriteTransport 把发往 www.doubao.com 的请求改写到 httptest 服务，
// 让签到守卫判据能在本机复现 detail / checkin 两种响应，不碰真实上游。
type rewriteTransport struct{ target *url.URL }

func (rt rewriteTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	clone := req.Clone(req.Context())
	clone.URL.Scheme = rt.target.Scheme
	clone.URL.Host = rt.target.Host
	clone.Host = rt.target.Host
	return http.DefaultTransport.RoundTrip(clone)
}

func newCheckinTestServer(t *testing.T, h http.Handler) *Server {
	t.Helper()
	ts := httptest.NewServer(h)
	t.Cleanup(ts.Close)
	s := newTestServerWithUpstream(t, "http://127.0.0.1:1", nil)
	u, err := url.Parse(ts.URL)
	if err != nil {
		t.Fatal(err)
	}
	s.http = &http.Client{Transport: rewriteTransport{target: u}}
	t.Setenv("DOUBAO2API_USAGE", filepath.Join(t.TempDir(), "usage.jsonl"))
	return s
}

func detailPayload(workStatus, signStatus int, checkedIn bool) string {
	return `{"code":0,"data":{"tasks":[` +
		`{"campaign_code":"select_work_fields","task_kind":"chat_activity","task_status":` + itoa(workStatus) + `},` +
		`{"campaign_code":"daily_signin","task_kind":"daily_signin","task_status":` + itoa(signStatus) + `,` +
		`"daily_checkin":{"checked_in_today":` + boolStr(checkedIn) + `,"continuous_days":2,"reward":{"reward_amount":200}}}` +
		`]}}`
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	neg := n < 0
	if neg {
		n = -n
	}
	var b [8]byte
	i := len(b)
	for n > 0 {
		i--
		b[i] = byte('0' + n%10)
		n /= 10
	}
	if neg {
		i--
		b[i] = '-'
	}
	return string(b[i:])
}

func boolStr(b bool) string {
	if b {
		return "true"
	}
	return "false"
}

// TestCheckinAlreadySkipsWrite 已签账号必须只读详情，不发领取请求。
func TestCheckinAlreadySkipsWrite(t *testing.T) {
	var writes int32
	s := newCheckinTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/alice/ug/campaign/v3/detail/") {
			_, _ = w.Write([]byte(detailPayload(3, 3, true)))
			return
		}
		atomic.AddInt32(&writes, 1)
		_, _ = w.Write([]byte(`{"code":0,"data":{"checked_in":true,"continuous_days":2,"idempotent":true}}`))
	}))

	got := s.doCheckin("a1", "sessionid=x; msToken=m", "")
	if got.Status != "already" {
		t.Errorf("status=%q want already, msg=%q", got.Status, got.Message)
	}
	if n := atomic.LoadInt32(&writes); n != 0 {
		t.Errorf("已签账号不应发领取请求，实际 %d 次", n)
	}
	if got.Days != 2 {
		t.Errorf("days=%d want 2（详情回读）", got.Days)
	}
}

// TestCheckinUnsignedWithWorkRewardPendingStillClaims
// select_work_fields=2 只是另一个 +100 任务「已选领域未领奖」，不是签到前置；
// daily_signin=1 就是「今天未签」的正常状态。两者都不该阻止签到写请求。
func TestCheckinUnsignedWithWorkRewardPendingStillClaims(t *testing.T) {
	var writes int32
	var state atomic.Value
	state.Store(false)

	s := newCheckinTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/alice/ug/campaign/v3/detail/") {
			_, _ = w.Write([]byte(detailPayload(2, 1, state.Load().(bool))))
			return
		}
		atomic.AddInt32(&writes, 1)
		state.Store(true)
		_, _ = w.Write([]byte(`{"code":0,"data":{"checked_in":true,"continuous_days":2,"reward_amount":200}}`))
	}))

	got := s.doCheckin("a1", "sessionid=x; msToken=m", "")
	if got.Status != "ok" {
		t.Errorf("status=%q want ok, msg=%q", got.Status, got.Message)
	}
	if n := atomic.LoadInt32(&writes); n != 1 {
		t.Errorf("未签账号应发且只发 1 次领取请求，实际 %d 次", n)
	}
}

// TestCheckinClaimRequestMatchesCommunity 签到写请求必须对齐社区抓包形状：
// body 只带 scene（不带 biz_params），UA 为桌面 webview，查询参数带 web_tab_id/device_id/region。
func TestCheckinClaimRequestMatchesCommunity(t *testing.T) {
	var body string
	var reqPath, reqUA string
	var q url.Values
	var state atomic.Value
	state.Store(false)

	s := newCheckinTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/alice/ug/campaign/v3/detail/") {
			_, _ = w.Write([]byte(detailPayload(3, 1, state.Load().(bool))))
			return
		}
		b := make([]byte, 4096)
		n, _ := r.Body.Read(b)
		body = string(b[:n])
		reqPath, reqUA, q = r.URL.Path, r.Header.Get("User-Agent"), r.URL.Query()
		state.Store(true)
		_, _ = w.Write([]byte(`{"code":0,"data":{"checked_in":true,"continuous_days":2,"reward_amount":200}}`))
	}))

	got := s.doCheckin("a1", "sessionid=x; msToken=m", "")
	if got.Status != "ok" {
		t.Fatalf("status=%q want ok, msg=%q", got.Status, got.Message)
	}
	if reqPath != landingCheckinPath {
		t.Errorf("path=%q want %q", reqPath, landingCheckinPath)
	}
	if !strings.Contains(body, `"scene":"pc_incentive_task_mvp_v3"`) {
		t.Errorf("body should contain scene, got %q", body)
	}
	if strings.Contains(body, "biz_params") {
		t.Errorf("body should not contain biz_params, got %q", body)
	}
	if !strings.Contains(reqUA, "DoubaoDesktop") {
		t.Errorf("UA should be desktop webview, got %q", reqUA)
	}
	for _, k := range []string{"web_tab_id", "device_id", "region", "sys_region", "msToken"} {
		if _, ok := q[k]; !ok {
			t.Errorf("query missing %s: %v", k, q)
		}
	}
}

// TestCheckinClaimThenVerify 领取成功后必须回读详情确认；确认成功才算 ok。
func TestCheckinClaimThenVerify(t *testing.T) {
	var writes, details int32
	var state atomic.Value
	state.Store(false)

	s := newCheckinTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/alice/ug/campaign/v3/detail/") {
			atomic.AddInt32(&details, 1)
			_, _ = w.Write([]byte(detailPayload(3, 3, state.Load().(bool))))
			return
		}
		atomic.AddInt32(&writes, 1)
		state.Store(true)
		_, _ = w.Write([]byte(`{"code":0,"data":{"checked_in":true,"continuous_days":3,"reward_amount":200}}`))
	}))

	got := s.doCheckin("a1", "sessionid=x; msToken=m", "")
	if got.Status != "ok" {
		t.Errorf("status=%q want ok, msg=%q", got.Status, got.Message)
	}
	if n := atomic.LoadInt32(&writes); n != 1 {
		t.Errorf("领取请求应恰好 1 次，实际 %d 次", n)
	}
	if n := atomic.LoadInt32(&details); n != 2 {
		t.Errorf("详情应读 2 次（写前+回读），实际 %d 次", n)
	}
	if got.Reward != "200 额度" {
		t.Errorf("reward=%q want 200 额度", got.Reward)
	}
}

// TestCheckinUnconfirmedIsPending 领取回执成功但详情未确认时，不得当作成功，也不得重试。
func TestCheckinUnconfirmedIsPending(t *testing.T) {
	var writes int32
	s := newCheckinTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/alice/ug/campaign/v3/detail/") {
			_, _ = w.Write([]byte(detailPayload(3, 3, false)))
			return
		}
		atomic.AddInt32(&writes, 1)
		_, _ = w.Write([]byte(`{"code":0,"data":{"checked_in":true,"continuous_days":3,"reward_amount":200}}`))
	}))

	got := s.doCheckin("a1", "sessionid=x; msToken=m", "")
	if got.Status != "confirming" {
		t.Errorf("status=%q want confirming, msg=%q", got.Status, got.Message)
	}
	if n := atomic.LoadInt32(&writes); n != 1 {
		t.Errorf("未确认时不得重试，实际领取请求 %d 次", n)
	}
}

// 确保测试辅助函数里的 JSON 拼装格式正确，避免拼出坏 JSON 后误判为守卫生效。
func TestCheckinDetailPayloadValid(t *testing.T) {
	var doc map[string]any
	if err := json.Unmarshal([]byte(detailPayload(3, 3, true)), &doc); err != nil {
		t.Fatalf("detailPayload 不是合法 JSON: %v", err)
	}
}

// TestCheckinBrowserSuccess browser transport 下写请求走 sidecar 页面内 fetch。
// 关键断言：detail 仍走纯 Go，写请求打到 /checkin 且带上正确 scene/account/cookie。
func TestCheckinBrowserSuccess(t *testing.T) {
	var writes int32
	var state atomic.Value
	state.Store(false)
	var got struct {
		Account string `json:"account"`
		Cookie  string `json:"cookie"`
		Scene   string `json:"scene"`
	}

	s := newCheckinBrowserTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/alice/ug/campaign/v3/detail/") {
			_, _ = w.Write([]byte(detailPayload(3, 1, state.Load().(bool))))
			return
		}
		if r.URL.Path == "/checkin" {
			atomic.AddInt32(&writes, 1)
			_ = json.NewDecoder(r.Body).Decode(&got)
			state.Store(true)
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"account":"a1","status":200,"data":{"checked_in":true,"continuous_days":3,"reward_amount":200,"idempotent":false},"error":""}`))
			return
		}
		t.Errorf("意外请求路径: %s", r.URL.Path)
	}))

	res := s.doCheckin("a1", "sessionid=x; msToken=m", "dev1")
	if res.Status != "ok" {
		t.Fatalf("status=%q want ok, msg=%q", res.Status, res.Message)
	}
	if n := atomic.LoadInt32(&writes); n != 1 {
		t.Errorf("应只写 1 次，实际 %d", n)
	}
	if got.Account != "a1" || got.Cookie == "" || got.Scene != "pc_incentive_task_mvp_v3" {
		t.Errorf("sidecar 请求参数错误: %+v", got)
	}
	// 天数以写后详情回读为准（detailPayload 里是 2），不取写回执里的 3。
	if res.Days != 2 || res.Reward != "200 额度" {
		t.Errorf("回执汇总错误: days=%d reward=%q", res.Days, res.Reward)
	}
}

// TestCheckinBrowserBusinessError sidecar 透传的业务码必须如实报错，且不写成"客户端也失败"。
func TestCheckinBrowserBusinessError(t *testing.T) {
	var writes int32
	s := newCheckinBrowserTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/alice/ug/campaign/v3/detail/") {
			_, _ = w.Write([]byte(detailPayload(3, 1, false)))
			return
		}
		if r.URL.Path == "/checkin" {
			atomic.AddInt32(&writes, 1)
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"account":"a1","status":200,"data":null,"error":"上游业务码 710010702: 系统错误"}`))
			return
		}
	}))

	res := s.doCheckin("a1", "sessionid=x; msToken=m", "")
	if res.Status != "error" || !strings.Contains(res.Message, "710010702") {
		t.Fatalf("status=%q msg=%q want error with 710010702", res.Status, res.Message)
	}
	if strings.Contains(res.Message, "真实豆包客户端点击同样失败") {
		t.Errorf("旧的错误文案仍残留: %q", res.Message)
	}
	if n := atomic.LoadInt32(&writes); n != 1 {
		t.Errorf("不应重试，实际写 %d 次", n)
	}
}

// TestCheckinBrowserNon200 sidecar 非 200 转可读错误，不当成成功。
func TestCheckinBrowserNon200(t *testing.T) {
	s := newCheckinBrowserTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/alice/ug/campaign/v3/detail/") {
			_, _ = w.Write([]byte(detailPayload(3, 1, false)))
			return
		}
		w.WriteHeader(http.StatusBadGateway)
		_, _ = w.Write([]byte(`{"error":"页面 fetch 失败"}`))
	}))

	res := s.doCheckin("a1", "sessionid=x; msToken=m", "")
	if res.Status != "error" || !strings.Contains(res.Message, "浏览器签到请求失败") {
		t.Fatalf("status=%q msg=%q", res.Status, res.Message)
	}
}
