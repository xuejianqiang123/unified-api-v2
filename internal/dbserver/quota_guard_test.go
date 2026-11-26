package dbserver

import (
	"strings"
	"testing"
)

// TestParseQuotaDirectResponseGuard 锁定纯 HTTP 链路也检查业务码：
// 旧链路 HTTP 200 + 710012001 + data:null 时不得返回 0 额度冒充成功。
func TestParseQuotaDirectResponseGuard(t *testing.T) {
	_, errMsg := parseQuotaDirectResponse([]byte(`{"data":null,"code":710012001,"msg":"登录已过期，请重新登录"}`))
	if !strings.Contains(errMsg, "710012001") || !strings.Contains(errMsg, "登录已过期") {
		t.Fatalf("error=%q want login expired code", errMsg)
	}
	sum, errMsg := parseQuotaDirectResponse([]byte(`{"data":{"x":{"window_limits":[{"total_amount":"1100","used_amount":"0"}]}},"code":0}`))
	if errMsg != "" || sum.Total != 1100 {
		t.Fatalf("sum=%+v err=%q", sum, errMsg)
	}
}

// TestParseQuotaBrowserResponse 锁定浏览器链路的响应解析：
// 业务 code 非 0 / data 为空时必须透传 error，绝不返回 0 额度冒充成功。
func TestParseQuotaBrowserResponse(t *testing.T) {
	cases := []struct {
		name      string
		raw       string
		wantErr   string
		wantTotal float64
	}{
		{
			name:    "登录过期透传",
			raw:     `{"account":"a","status":200,"data":null,"error":"上游业务码 710012001: 登录已过期，请重新登录"}`,
			wantErr: "710012001",
		},
		{
			name:    "sidecar 级错误透传",
			raw:     `{"account":"a","error":"页面 fetch 失败: timeout"}`,
			wantErr: "页面 fetch 失败",
		},
		{
			name:      "正常额度",
			raw:       `{"account":"a","status":200,"data":{"g":{"window_limits":[{"total_amount":"4800","used_amount":"200"}]}},"error":""}`,
			wantTotal: 4800,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			st, errMsg := parseQuotaBrowserResponse([]byte(tc.raw))
			if tc.wantErr != "" {
				if !strings.Contains(errMsg, tc.wantErr) {
					t.Fatalf("error=%q want contain %q", errMsg, tc.wantErr)
				}
				return
			}
			if errMsg != "" {
				t.Fatalf("unexpected error %q", errMsg)
			}
			if st.Total != tc.wantTotal {
				t.Fatalf("total=%v want %v", st.Total, tc.wantTotal)
			}
		})
	}
}
