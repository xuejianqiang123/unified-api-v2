// relay_activity_test.go 守卫「relay 的每次分发尝试必须进面板请求日志」。
//
// 背景：recordDispatchAttempt 此前只放行 codearts / loomy，relay 被 relay.Client
// 内部消化成一次下游写入，分发层再不记，面板「最近请求」就完全看不到中转站。
// 判据：
//  1. relay 成功尝试进活动记录，账号列取 X-Relay-Key 指纹（不泄露明文 key）；
//  2. relay 失败并被 failover 替换时记 Superseded，状态保留上游错误码；
//  3. 单 provider 路径只记一条，不双计。
package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"unified-api-v2/internal/pool"
)

func relayActivityHandler(t *testing.T, relayFn, fallbackFn func(http.ResponseWriter, *http.Request)) *Handler {
	t.Helper()
	h := NewHandler(Config{
		Pool: pool.New(""),
		Aliases: map[string]UnifiedAlias{
			"auto": {
				Providers: []string{"relay", "codearts"},
				Failover:  true,
				Model:     "deepseek-v4-flash",
			},
		},
		CodeArtsChat: fallbackFn,
	})
	h.providers["relay"] = &ProviderEntry{
		Name:        "relay",
		Chat:        relayFn,
		AliasHeader: true,
		Order:       10,
	}
	return h
}

func relayOK(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("X-Relay-Key", "fc89db99")
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"ok"}}],"model":"deepseek-v4-flash"}`))
}

func TestRelaySuccessRecordedInActivity(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	fallbackCalled := false
	h := relayActivityHandler(t, relayOK, func(w http.ResponseWriter, r *http.Request) {
		fallbackCalled = true
		okChat(w, r)
	})
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, chatReq())
	if rec.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}
	if fallbackCalled {
		t.Fatal("relay 成功却调用了 failover 候选")
	}
	var rows = wbActivity.snapshot(10)
	if len(rows) != 1 {
		t.Fatalf("活动记录 %d 条，want 1（relay 请求完全不进日志会得到 0）", len(rows))
	}
	e := rows[0]
	if e.Provider != "relay" || e.Superseded {
		t.Fatalf("记录=%+v，want provider=relay 且非 Superseded", e)
	}
	if e.Account != "relay:fc89db99" {
		t.Fatalf("Account=%q，want %q（账号列看不到 key 指纹）", e.Account, "relay:fc89db99")
	}
	if e.Status != http.StatusOK || e.Alias != "auto" || e.Model != "deepseek-v4-flash" {
		t.Fatalf("记录字段不符：%+v", e)
	}
}

func TestRelayFailureSupersededRecordedInActivity(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	h := relayActivityHandler(t,
		func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("X-Relay-Key", "deadbeef")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":{"message":"model_not_found"}}`))
		},
		okChat,
	)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, chatReq())
	if rec.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}
	rows := wbActivity.snapshot(10)
	if len(rows) != 2 {
		t.Fatalf("活动记录 %d 条，want 2（失败尝试 + 最终成功）", len(rows))
	}
	if rows[0].Provider != "codearts" || rows[0].Superseded {
		t.Fatalf("最终成功记录有误：%+v", rows[0])
	}
	relay := rows[1]
	if relay.Provider != "relay" || !relay.Superseded {
		t.Fatalf("失败尝试未记为 relay/Superseded：%+v", relay)
	}
	if relay.Status != http.StatusBadRequest {
		t.Fatalf("失败状态=%d，want 400", relay.Status)
	}
	if relay.Account != "relay:deadbeef" {
		t.Fatalf("失败尝试 Account=%q，want %q", relay.Account, "relay:deadbeef")
	}
}

// 判据 4：客户端请求 stream=true 时，日志必须标「流式」。
// 此前 recordDispatchAttempt 把 Stream 写死 false，长流式任务在面板上
// 看起来像非流式请求，掩盖了真实链路形态。
func TestRelayStreamFlagRecorded(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	h := NewHandler(Config{
		Pool: pool.New(""),
		Aliases: map[string]UnifiedAlias{
			"relay-stream": {Provider: "relay", Model: "deepseek-v4-flash"},
		},
	})
	h.providers["relay"] = &ProviderEntry{Name: "relay", Chat: relayOK, AliasHeader: true, Order: 10}
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"relay-stream","messages":[{"role":"user","content":"hi"}],"stream":true}`))
	h.ServeHTTP(httptest.NewRecorder(), req)
	rows := wbActivity.snapshot(10)
	if len(rows) != 1 {
		t.Fatalf("活动记录 %d 条，want 1", len(rows))
	}
	if !rows[0].Stream {
		t.Fatalf("Stream=false，want true（面板会把流式请求显示成非流式）")
	}
}

func TestRelaySingleProviderNotDoubleCounted(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	h := NewHandler(Config{
		Pool: pool.New(""),
		Aliases: map[string]UnifiedAlias{
			"relay-only": {Provider: "relay", Model: "deepseek-v4-flash"},
		},
	})
	h.providers["relay"] = &ProviderEntry{Name: "relay", Chat: relayOK, AliasHeader: true, Order: 10}
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"relay-only","messages":[{"role":"user","content":"hi"}]}`))
	h.ServeHTTP(httptest.NewRecorder(), req)
	rows := wbActivity.snapshot(10)
	if len(rows) != 1 {
		t.Fatalf("活动记录 %d 条，want 1（双计会得到 2，漏记会得到 0）", len(rows))
	}
	if rows[0].Provider != "relay" {
		t.Fatalf("provider=%q want relay", rows[0].Provider)
	}
}
