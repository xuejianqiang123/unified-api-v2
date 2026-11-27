package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

// callCodeArtsPanelCheckin 走面板「立即签到」按钮的真实端点。
func callCodeArtsPanelCheckin(t *testing.T, h *Handler) (int, string) {
	t.Helper()
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/api/panel/codearts/checkin", nil))
	return rec.Code, rec.Body.String()
}

// 当天已成功签到后，重复点击必须直接回 already，且一次都不能打到上游。
func TestCodeArtsCheckinGuardSameDayAlready(t *testing.T) {
	now := time.Now()
	st := NewCheckinHistoryStore("")
	st.Append(CheckinReport{
		Total: 1, OK: 1,
		Results: []CheckinResult{{UID: "codearts:test", Nickname: "test", Provider: "codearts", Status: "ok"}},
	}, now.Add(-time.Minute), now)

	calls := 0
	h := NewHandler(Config{
		PanelEnabled:   true,
		CheckinHistory: st,
		CodeArtsCheckin: func(ctx context.Context) (string, int64, string, error) {
			calls++
			return "claimed", 100, "领奖成功", nil
		},
	})
	code, body := callCodeArtsPanelCheckin(t, h)
	if code != http.StatusOK {
		t.Fatalf("code=%d want 200, body=%s", code, body)
	}
	var got map[string]any
	if err := json.Unmarshal([]byte(body), &got); err != nil {
		t.Fatalf("unmarshal: %v body=%s", err, body)
	}
	if calls != 0 {
		t.Errorf("当天已签仍打到上游：calls=%d want 0", calls)
	}
	if got["kind"] != "already-claimed" {
		t.Errorf("kind=%v want already-claimed; body=%s", got["kind"], body)
	}
}

// 首次成功后 30s 内连点必须被冷却挡住（历史尚未落盘时也要挡）。
func TestCodeArtsCheckinGuardCooldown(t *testing.T) {
	calls := 0
	h := NewHandler(Config{
		PanelEnabled: true,
		CodeArtsCheckin: func(ctx context.Context) (string, int64, string, error) {
			calls++
			return "claimed", 100, "领奖成功", nil
		},
	})
	_, first := callCodeArtsPanelCheckin(t, h)
	_, second := callCodeArtsPanelCheckin(t, h)
	if calls != 1 {
		t.Errorf("30s 内连点打到上游 %d 次，want 1", calls)
	}
	var got map[string]any
	if err := json.Unmarshal([]byte(second), &got); err != nil {
		t.Fatalf("unmarshal: %v body=%s", err, second)
	}
	if got["kind"] != "already-claimed" {
		t.Errorf("第二次 kind=%v want already-claimed; first=%s second=%s", got["kind"], first, second)
	}
}

// 当天失败记录不该吃掉重试机会；昨天的成功记录也不该挡今天的签到。
func TestCodeArtsCheckinGuardAllowsRetry(t *testing.T) {
	now := time.Now()
	for _, tc := range []struct {
		name   string
		status string
		at     time.Time
	}{
		{"today-fail", "fail", now.Add(-time.Minute)},
		{"yesterday-ok", "ok", now.Add(-24 * time.Hour)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			st := NewCheckinHistoryStore("")
			st.Append(CheckinReport{
				Total:   1,
				Results: []CheckinResult{{UID: "codearts:test", Provider: "codearts", Status: tc.status}},
			}, tc.at, tc.at)
			calls := 0
			h := NewHandler(Config{
				PanelEnabled:   true,
				CheckinHistory: st,
				CodeArtsCheckin: func(ctx context.Context) (string, int64, string, error) {
					calls++
					return "claimed", 100, "", nil
				},
			})
			_, body := callCodeArtsPanelCheckin(t, h)
			if calls != 1 {
				t.Errorf("%s 被误挡：calls=%d want 1; body=%s", tc.name, calls, body)
			}
		})
	}
}

// 单 provider 签到端点与「全部账号」面板入口也必须走同一道闸，不能留旁路。
func TestCodeArtsCheckinGuardCoversOtherPanelEntries(t *testing.T) {
	calls := 0
	h := NewHandler(Config{
		PanelEnabled: true,
		CodeArtsCheckin: func(ctx context.Context) (string, int64, string, error) {
			calls++
			return "claimed", 100, "", nil
		},
	})
	code, body := callCodeArtsPanelCheckin(t, h)
	if code != 200 {
		t.Fatalf("首次签到 code=%d body=%s", code, body)
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/api/panel/checkin/codearts", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("provider 端点 code=%d body=%s", rec.Code, rec.Body)
	}
	rec2 := httptest.NewRecorder()
	h.ServeHTTP(rec2, httptest.NewRequest(http.MethodPost, "/api/panel/checkin", nil))
	if rec2.Code != http.StatusOK {
		t.Fatalf("全部账号端点 code=%d body=%s", rec2.Code, rec2.Body)
	}
	if calls != 1 {
		t.Errorf("旁路绕过冷却：总调用 %d 次 want 1（provider=%s, all=%s）", calls, rec.Body, rec2.Body)
	}
}
