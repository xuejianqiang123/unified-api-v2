// 站点额度取回（登录 → /api/user/free-call）的回归测试。
//
// 设计约束：
//  1. 密码只在请求上游时用，**不落盘**；落盘只有 access_token 与额度缓存，
//     且 token 属敏感信息，只能在对应用户可读的文件里（复用 relay.json 的 0600）。
//  2. base_url 通常带 /v1，而额度接口在站点根路径 —— 必须正确剥路径，
//     否则会打到 /v1/api/user/free-call 得到 404。
//  3. 上游失败不覆盖上一次成功的缓存（exists 时保留并记 Err），
//     面板展示「上次值 + 取回失败原因」比清空更有用。
package relay

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// rootOfBaseURL 提取站点根（剥掉 /v1 之类路径），供额度/登录接口拼 URL。
func TestRootOfBaseURL(t *testing.T) {
	cases := []struct{ in, want string }{
		{"https://api.ai778899.top/v1", "https://api.ai778899.top"},
		{"https://api.ai778899.top/v1/", "https://api.ai778899.top"},
		{"https://api.ai778899.top", "https://api.ai778899.top"},
		{"https://api.ai778899.top/", "https://api.ai778899.top"},
		{"https://x.top/openai/v1", "https://x.top/openai"},
		{"http://127.0.0.1:3000/v1", "http://127.0.0.1:3000"},
	}
	for _, c := range cases {
		if got := rootOfBaseURL(c.in); got != c.want {
			t.Errorf("rootOfBaseURL(%q) = %q，want %q", c.in, got, c.want)
		}
	}
}

// 完整链路：登录拿 token → 用 token 拉 free-call → 得到额度。
func TestFetchQuotaLoginFlow(t *testing.T) {
	var gotUser, gotPass, gotAuth string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/user/login":
			var body struct {
				Username string `json:"username"`
				Password string `json:"password"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			gotUser, gotPass = body.Username, body.Password
			_, _ = w.Write([]byte(`{"data":{"access_token":"tok-123"},"success":true}`))
		case "/api/user/free-call":
			gotAuth = r.Header.Get("Authorization")
			_, _ = w.Write([]byte(freeCallSample))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	c := NewQuotaClient(srv.URL + "/v1")
	q, err := c.Fetch("user@example.com", "secret")
	if err != nil {
		t.Fatalf("取回失败: %v", err)
	}
	if gotUser != "user@example.com" || gotPass != "secret" {
		t.Errorf("登录参数 = %q/%q", gotUser, gotPass)
	}
	if gotAuth != "Bearer tok-123" {
		t.Errorf("额度请求 Authorization = %q，want Bearer tok-123", gotAuth)
	}
	if !q.WindowExhausted() {
		t.Errorf("未判定窗口耗尽：%+v", q)
	}
	if q.FetchedAt.IsZero() {
		t.Error("FetchedAt 未设置——重置时间将无法换算")
	}
}

// 已有 token 时不该重复登录（额度会被频繁查询，每次登录徒增风控风险）。
func TestFetchQuotaReusesToken(t *testing.T) {
	loginCount := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/user/login":
			loginCount++
			_, _ = w.Write([]byte(`{"data":{"access_token":"tok-1"},"success":true}`))
		case "/api/user/free-call":
			_, _ = w.Write([]byte(freeCallSample))
		}
	}))
	defer srv.Close()

	c := NewQuotaClient(srv.URL)
	for i := 0; i < 3; i++ {
		if _, err := c.Fetch("u", "p"); err != nil {
			t.Fatalf("第 %d 次取回失败: %v", i+1, err)
		}
	}
	if loginCount != 1 {
		t.Errorf("登录 %d 次，want 1（token 应复用）", loginCount)
	}
}

// token 失效（401）时必须重新登录一次并重试，而不是把 401 直接抛给用户。
func TestFetchQuotaReloginsOn401(t *testing.T) {
	loginCount, quotaCount := 0, 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/user/login":
			loginCount++
			_, _ = w.Write([]byte(`{"data":{"access_token":"fresh"}}`))
		case "/api/user/free-call":
			quotaCount++
			if r.Header.Get("Authorization") != "Bearer fresh" {
				w.WriteHeader(http.StatusUnauthorized)
				_, _ = w.Write([]byte(`{"code":"AUTH_UNAUTHORIZED"}`))
				return
			}
			_, _ = w.Write([]byte(freeCallSample))
		}
	}))
	defer srv.Close()

	c := NewQuotaClient(srv.URL)
	// 先塞一个坏 token，模拟过期
	c.setToken("stale")
	if _, err := c.Fetch("u", "p"); err != nil {
		t.Fatalf("应自动重登成功，却失败: %v", err)
	}
	if loginCount != 1 {
		t.Errorf("重登 %d 次，want 1", loginCount)
	}
	if quotaCount < 2 {
		t.Errorf("额度接口调用 %d 次，want ≥2（先失败后重试）", quotaCount)
	}
}

// 登录失败要给可操作信息，不能只说「失败」。
func TestFetchQuotaLoginFailureMessage(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"success":false,"message":"用户名或密码错误"}`))
	}))
	defer srv.Close()

	c := NewQuotaClient(srv.URL)
	_, err := c.Fetch("u", "bad")
	if err == nil {
		t.Fatal("登录失败却返回 nil")
	}
	if !strings.Contains(err.Error(), "用户名或密码错误") {
		t.Errorf("错误信息应透出上游原因，实际: %v", err)
	}
}

// 缓存语义：取回失败不得清空已有缓存。
func TestEndpointQuotaKeepsCacheOnError(t *testing.T) {
	p := &Pool{state: StateFile{Endpoints: []EndpointState{{Name: "s1", BaseURL: "http://x/v1"}}}, states: map[string]*keyRuntime{}}
	good := FreeCallQuota{Enabled: true, WindowLimit: 1, WeeklyLimit: 5, WindowUsed: 0.5, FetchedAt: time.Now()}
	p.setQuota("s1", good)

	// 模拟一次失败
	p.setQuotaErr("s1", "网络超时")

	got := p.quotaOf("s1")
	if got.WindowLimit != 1 || got.WindowUsed != 0.5 {
		t.Errorf("失败后缓存被清空: %+v", got)
	}
	if got.Err != "网络超时" {
		t.Errorf("Err=%q，want 网络超时", got.Err)
	}
}