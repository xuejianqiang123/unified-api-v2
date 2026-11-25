package dbserver

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// TestAdminAccountsExposesPriority 锁定：账号列表接口必须回传 priority。
// 面板优先级列读 /accounts → doubao.accounts[].priority；后端漏传该字段时
// 面板只能显示「—」，且拖拽排序写入优先级后仍永远看不到变化（截图现象）。
func TestAdminAccountsExposesPriority(t *testing.T) {
	s := newTestServer(t, "http://127.0.0.1:1")

	// 用真实排序端点把 a2 设为第一优先级（1），a1 为第二（2）。
	req := httptest.NewRequest(http.MethodPost, "/admin/accounts/order",
		strings.NewReader(`{"names":["a2","a1"]}`))
	req.RemoteAddr = "127.0.0.1:0"
	rec := httptest.NewRecorder()
	s.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("order status=%d body=%s", rec.Code, rec.Body.String())
	}

	// 再读账号列表，确认 priority 已随列表返回给面板。
	req2 := httptest.NewRequest(http.MethodGet, "/admin/accounts", nil)
	req2.RemoteAddr = "127.0.0.1:0"
	rec2 := httptest.NewRecorder()
	s.ServeHTTP(rec2, req2)
	if rec2.Code != http.StatusOK {
		t.Fatalf("list status=%d body=%s", rec2.Code, rec2.Body.String())
	}
	var resp struct {
		Accounts []struct {
			Name     string `json:"name"`
			Priority int    `json:"priority"`
		} `json:"accounts"`
	}
	if err := json.Unmarshal(rec2.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode list: %v, body=%s", err, rec2.Body.String())
	}
	want := map[string]int{"a1": 2, "a2": 1}
	for _, a := range resp.Accounts {
		if w, ok := want[a.Name]; ok && a.Priority != w {
			t.Errorf("account %s priority=%d, want %d", a.Name, a.Priority, w)
		}
	}
}
