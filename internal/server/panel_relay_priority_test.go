// 中转站优先级面板接口回归测试（Validation-First）。
//
// 用户反馈：「中转站没有优先级控制」。前端要能改站点顺序、改 key 优先级，
// 后端必须有两个端点兜住：
//   - POST /relay/endpoint/reorder：拖拽站点顺序 → 写 1..N 连续优先级
//   - POST /relay/key/priority：单把 key 改优先级
//
// 判据：端点存在（不是 404）、写入生效（status 里读得到）、非法入参给 400
// 而不是 500 或静默成功。
package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"unified-api-v2/internal/pool"
	"unified-api-v2/internal/relay"
)

func relayPriorityHandler(t *testing.T) (*Handler, *relay.Pool) {
	t.Helper()
	rp, err := relay.New(relay.Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []relay.EndpointSeed{
			{Name: "s1", BaseURL: "https://s1.example.com/v1", Keys: []relay.KeySeed{{Key: "sk-1111111111111111", Priority: 2}}},
			{Name: "s2", BaseURL: "https://s2.example.com/v1", Keys: []relay.KeySeed{{Key: "sk-2222222222222222"}}},
		},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	h := NewHandler(Config{Pool: pool.New(""), PanelEnabled: true, Relay: relay.NewClient(rp)})
	h.providers["relay"] = &ProviderEntry{Name: "relay", AliasHeader: true, Order: 60, Relay: rp}
	return h, rp
}

// relayStatus 拉一次状态，返回按 name 索引的优先级。
func relayStatus(t *testing.T, h *Handler) (map[string]int, []map[string]any) {
	t.Helper()
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/panel/relay/status", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status 接口 = %d；body=%s", rec.Code, rec.Body.String())
	}
	var out struct {
		Endpoints []map[string]any `json:"endpoints"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatalf("status JSON 解析失败: %v", err)
	}
	prio := map[string]int{}
	for _, e := range out.Endpoints {
		if n, _ := e["name"].(string); n != "" {
			if v, ok := e["priority"].(float64); ok {
				prio[n] = int(v)
			}
		}
	}
	return prio, out.Endpoints
}

// 拖拽站点顺序：端点必须存在并写入连续优先级。
func TestPanelRelayEndpointReorder(t *testing.T) {
	h, _ := relayPriorityHandler(t)
	rec := postJSON(h, "/api/panel/relay/endpoint/reorder", `{"names":["s2","s1"]}`)
	if rec.Code == http.StatusNotFound {
		t.Fatal("缺少 /relay/endpoint/reorder 端点（面板拖拽会 404）")
	}
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d；body=%s", rec.Code, rec.Body.String())
	}
	prio, _ := relayStatus(t, h)
	if prio["s2"] != 1 || prio["s1"] != 2 {
		t.Fatalf("重排后优先级 %v，want s2=1 s1=2", prio)
	}
}

// 重排入参非法（空数组）：必须 400，不能静默成功把顺序清空。
func TestPanelRelayEndpointReorderRejectsEmpty(t *testing.T) {
	h, _ := relayPriorityHandler(t)
	rec := postJSON(h, "/api/panel/relay/endpoint/reorder", `{"names":[]}`)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("空 names 状态 = %d，want 400", rec.Code)
	}
}

// 改单把 key 的优先级。
func TestPanelRelayKeyPriority(t *testing.T) {
	h, rp := relayPriorityHandler(t)
	// 先查指纹
	_, eps := relayStatus(t, h)
	var fp string
	for _, e := range eps {
		if e["name"] == "s1" {
			keys, _ := e["keys"].([]any)
			if len(keys) > 0 {
				if m, ok := keys[0].(map[string]any); ok {
					fp, _ = m["fingerprint"].(string)
				}
			}
		}
	}
	if fp == "" {
		t.Fatal("没取到 s1 的 key 指纹")
	}
	rec := postJSON(h, "/api/panel/relay/key/priority", `{"fingerprint":"`+fp+`","priority":1}`)
	if rec.Code == http.StatusNotFound {
		t.Fatal("缺少 /relay/key/priority 端点")
	}
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d；body=%s", rec.Code, rec.Body.String())
	}
	if l, ok := rp.KeyForTest(fp); !ok || l.Fp != fp {
		t.Fatal("改完优先级后 key 查不回来")
	}
	rec2 := httptest.NewRecorder()
	h.ServeHTTP(rec2, httptest.NewRequest(http.MethodGet, "/api/panel/relay/status", nil))
	var out struct {
		Endpoints []struct {
			Name string `json:"name"`
			Keys []struct {
				Fingerprint string `json:"fingerprint"`
				Priority    int    `json:"priority"`
			} `json:"keys"`
		} `json:"endpoints"`
	}
	if err := json.Unmarshal(rec2.Body.Bytes(), &out); err != nil {
		t.Fatalf("解析失败: %v", err)
	}
	found := false
	for _, e := range out.Endpoints {
		for _, k := range e.Keys {
			if k.Fingerprint == fp {
				found = true
				if k.Priority != 1 {
					t.Errorf("key priority 读回 %d，want 1", k.Priority)
				}
			}
		}
	}
	if !found {
		t.Error("status 里找不到刚改过优先级的 key")
	}
}

// 未知指纹必须 400/404，不能 200。
func TestPanelRelayKeyPriorityUnknownFingerprint(t *testing.T) {
	h, _ := relayPriorityHandler(t)
	rec := postJSON(h, "/api/panel/relay/key/priority", `{"fingerprint":"deadbeefdeadbeef","priority":1}`)
	if rec.Code == http.StatusOK {
		t.Fatal("对不存在的 key 改优先级却返回 200")
	}
}