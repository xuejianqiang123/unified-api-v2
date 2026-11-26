package browserbridge

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// TestQuotaPostsToSidecar 锁定：Quota 把账号/cookie/device_id 交给 sidecar /quota，
// 并把 sidecar 的 JSON 原样返回给上层解析（含业务错误）。
func TestQuotaPostsToSidecar(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/quota" {
			t.Errorf("path=%s", r.URL.Path)
		}
		var body struct {
			Account  string `json:"account"`
			Cookie   string `json:"cookie"`
			DeviceID string `json:"device_id"`
		}
		if err := decode(r.Body, &body); err != nil {
			t.Errorf("decode: %v", err)
		}
		if body.Account != "acct" || body.Cookie != "sessionid=x" || body.DeviceID != "dev1" {
			t.Errorf("body=%+v", body)
		}
		io.WriteString(w, `{"account":"acct","status":200,"data":{"quota":{}},"error":""}`)
	}))
	defer srv.Close()

	b := New(srv.URL)
	raw, err := b.Quota(context.Background(), "acct", "sessionid=x", "dev1")
	if err != nil {
		t.Fatalf("Quota: %v", err)
	}
	if !strings.Contains(string(raw), `"data"`) {
		t.Fatalf("raw=%s", raw)
	}
}

// TestQuotaErrorStatus 锁定：sidecar 非 200 时返回可读错误，不把错误体当额度数据。
func TestQuotaErrorStatus(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadGateway)
		io.WriteString(w, `{"error":"page fetch failed"}`)
	}))
	defer srv.Close()
	b := New(srv.URL)
	_, err := b.Quota(context.Background(), "acct", "cookie", "")
	if err == nil || !strings.Contains(err.Error(), "page fetch failed") {
		t.Fatalf("want error containing page fetch failed, got %v", err)
	}
}
