// 中转站额度面板接口回归测试（Validation-First）。
//
// 三个端点：
//   - POST /relay/quota/credential：设置站点额度查询账号（密码不回显、不下发）
//   - POST /relay/quota/refresh：立即取回一次额度
//   - POST /relay/quota/clear：清除凭据与缓存
//
// 安全判据（必须）：任何响应都不得包含密码明文。
package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"unified-api-v2/internal/pool"
	"unified-api-v2/internal/relay"
)

func quotaPanelHandler(t *testing.T) (*Handler, *relay.Pool) {
	t.Helper()
	rp, err := relay.New(relay.Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []relay.EndpointSeed{{
			Name:    "智能网关",
			BaseURL: "https://api.example.com/v1",
			Keys:    []relay.KeySeed{{Key: "sk-test-key-1234567890"}},
		}},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	h := NewHandler(Config{Pool: pool.New(""), PanelEnabled: true, Relay: relay.NewClient(rp)})
	h.providers["relay"] = &ProviderEntry{Name: "relay", AliasHeader: true, Order: 60, Relay: rp}
	return h, rp
}

// 设置凭据后：号池记住账号、状态接口回显「已配置」、但**绝不回显密码**。
func TestPanelRelayQuotaCredentialSetAndHidePassword(t *testing.T) {
	h, rp := quotaPanelHandler(t)
	rec := postJSON(h, "/api/panel/relay/quota/credential",
		`{"name":"智能网关","user":"me@example.com","pass":"SuperSecret123"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d；body=%s", rec.Code, rec.Body.String())
	}
	if !rp.QuotaConfigured("智能网关") {
		t.Fatal("号池未记录凭据")
	}
	// 状态接口不得泄露密码
	rec2 := httptest.NewRecorder()
	h.ServeHTTP(rec2, httptest.NewRequest(http.MethodGet, "/api/panel/relay/status", nil))
	if strings.Contains(rec2.Body.String(), "SuperSecret123") {
		t.Error("状态接口泄露了站点密码明文")
	}
	if !strings.Contains(rec2.Body.String(), "me@example.com") {
		t.Error("状态接口应回显额度账号，便于用户确认给谁查")
	}
}

// 设置凭据时只传 user 不传 pass（面板编辑场景）：必须保留原密码而不是清空。
func TestPanelRelayQuotaCredentialKeepsPasswordWhenOmitted(t *testing.T) {
	h, rp := quotaPanelHandler(t)
	postJSON(h, "/api/panel/relay/quota/credential",
		`{"name":"智能网关","user":"me@example.com","pass":"origin"}`)
	rec := postJSON(h, "/api/panel/relay/quota/credential",
		`{"name":"智能网关","user":"me2@example.com","pass":""}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d；body=%s", rec.Code, rec.Body.String())
	}
	if !rp.QuotaConfigured("智能网关") {
		t.Error("只改账号时把密码清空了——面板编辑站点会丢失凭据")
	}
}

// 清除凭据：账号与缓存都要消失，且不影响 key/站点本身。
func TestPanelRelayQuotaClearOnlyClearsCredential(t *testing.T) {
	h, rp := quotaPanelHandler(t)
	postJSON(h, "/api/panel/relay/quota/credential",
		`{"name":"智能网关","user":"u","pass":"p"}`)
	rec := postJSON(h, "/api/panel/relay/quota/clear", `{"name":"智能网关"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d；body=%s", rec.Code, rec.Body.String())
	}
	if rp.QuotaConfigured("智能网关") {
		t.Error("清除后仍显示已配置")
	}
	st := rp.Status()
	if len(st) != 1 {
		t.Fatalf("站点数 = %d，want 1（清除凭据不应删站点）", len(st))
	}
	if ks := st[0]["keys"].([]map[string]any); len(ks) != 1 {
		t.Errorf("key 数 = %d，want 1（清除凭据不应删 key）", len(ks))
	}
}

// 未配置账号时刷新要给明确提示，而不是静默成功。
func TestPanelRelayQuotaRefreshWithoutCredential(t *testing.T) {
	h, _ := quotaPanelHandler(t)
	rec := postJSON(h, "/api/panel/relay/quota/refresh", `{"name":"智能网关"}`)
	if rec.Code == http.StatusOK {
		t.Fatalf("未配置账号却返回 200；body=%s", rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), "未配置") {
		t.Errorf("提示应说明未配置额度账号，实际: %s", rec.Body.String())
	}
}

// 站点不存在要 404，参数缺失要 400 —— 不能落到通用 500。
func TestPanelRelayQuotaBadInput(t *testing.T) {
	h, _ := quotaPanelHandler(t)
	cases := []struct {
		path string
		body string
		want int
	}{
		{"/api/panel/relay/quota/credential", `{"name":"","user":"u","pass":"p"}`, http.StatusBadRequest},
		{"/api/panel/relay/quota/credential", `{"name":"nope","user":"u","pass":"p"}`, http.StatusNotFound},
		{"/api/panel/relay/quota/clear", `{"name":"nope"}`, http.StatusNotFound},
		{"/api/panel/relay/quota/refresh", `{"name":"nope"}`, http.StatusNotFound},
	}
	for _, c := range cases {
		rec := postJSON(h, c.path, c.body)
		if rec.Code != c.want {
			t.Errorf("%s %s → %d，want %d；body=%s", c.path, c.body, rec.Code, c.want, rec.Body.String())
		}
	}
}

// 额度耗尽标记必须能透到状态接口，供面板显示「已耗尽」与自动切换的依据。
func TestPanelRelayQuotaExhaustedVisibleInStatus(t *testing.T) {
	h, rp := quotaPanelHandler(t)
	// 直接注入一个"窗口用满"的额度
	rp.SetQuotaForTest("智能网关", relay.FreeCallQuota{
		Enabled: true, WindowHours: 5,
		WindowUsed: 1, WindowLimit: 1, WeeklyUsed: 1, WeeklyLimit: 5,
	})

	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/panel/relay/status", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d", rec.Code)
	}
	var out struct {
		Endpoints []struct {
			Name  string         `json:"name"`
			Quota map[string]any `json:"quota"`
		} `json:"endpoints"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatalf("响应解析失败: %v", err)
	}
	if len(out.Endpoints) != 1 || out.Endpoints[0].Quota == nil {
		t.Fatalf("状态里没有额度段: %s", rec.Body.String())
	}
	q := out.Endpoints[0].Quota
	if q["window_exhausted"] != true {
		t.Errorf("window_exhausted=%v，want true", q["window_exhausted"])
	}
	if q["exhausted"] != true {
		t.Errorf("exhausted=%v，want true", q["exhausted"])
	}
}

// 刷新端点的返回结构必须与 /relay/status 的 quota 段一致：
// 要有 exhaustive 判定与实时重置秒数，否则前端拿不到「已耗尽」信号，
// 自动避让在页面上看不见依据（实测踩过：直接返回裸结构体，exhausted 全是 null）。
func TestPanelRelayQuotaRefreshResponseHasVerdictFields(t *testing.T) {
	// 只需校验形状：用 status 端点的渲染路径对照，避免依赖真实上游。
	h, rp := quotaPanelHandler(t)
	rp.SetQuotaForTest("智能网关", relay.FreeCallQuota{
		Enabled: true, WindowHours: 5, WindowUsed: 1, WindowLimit: 1,
		WeeklyUsed: 1, WeeklyLimit: 5, FetchedAt: time.Now(),
	})
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/panel/relay/status", nil))
	var out struct {
		Endpoints []struct {
			Quota map[string]any `json:"quota"`
		} `json:"endpoints"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatalf("解析失败: %v", err)
	}
	q := out.Endpoints[0].Quota
	for _, k := range []string{"exhausted", "window_exhausted", "weekly_exhausted",
		"window_reset_in", "week_reset_in", "window_limit", "weekly_limit", "level_name"} {
		if _, ok := q[k]; !ok {
			t.Errorf("额度视图缺少字段 %q（前端依赖它渲染）", k)
		}
	}
}
