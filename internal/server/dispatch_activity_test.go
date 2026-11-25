// dispatch_activity_test.go 分发层 activity 埋点判据。
//
// 三条判据：
//  1. codearts / loomy 的请求必须进窗口（此前两家无埋点，面板长期空）。
//  2. 被 failover 替换的失败尝试必须带 Superseded，与最终成功请求可区分。
//  3. 已有埋点的 provider（workbuddy / trae / 豆包）不得被分发层重复记账。
package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"unified-api-v2/internal/pool"
)

// dispatchActivityHandler 构造「codearts 主、loomy 备」的 failover 别名。
func dispatchActivityHandler(t *testing.T, caFn, lmFn func(http.ResponseWriter, *http.Request)) *Handler {
	t.Helper()
	return NewHandler(Config{
		Pool: pool.New(""),
		Aliases: map[string]UnifiedAlias{
			"auto": {
				Providers: []string{"codearts", "loomy"},
				Failover:  true,
				Model:     "deepseek-v4-flash",
			},
		},
		CodeArtsChat: caFn,
		LoomyChat:    lmFn,
	})
}

func okChat(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"ok"}}],"model":"deepseek-v4-flash"}`))
}

func TestDispatchRecordsCodeArtsAndLoomy(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	h := dispatchActivityHandler(t, okChat, func(http.ResponseWriter, *http.Request) {})

	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, chatReq())
	if rec.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}
	rows := wbActivity.snapshot(10)
	var ca int
	for _, e := range rows {
		if e.Provider == "codearts" && !e.Superseded {
			ca++
		}
	}
	if ca != 1 {
		t.Fatalf("codearts 成功请求记录 %d 条，want 1（此前两家完全无埋点）", ca)
	}
	for _, e := range rows {
		if e.Provider != "codearts" {
			continue
		}
		if e.Model != "deepseek-v4-flash" || e.Alias != "auto" || e.Tokens != -1 {
			t.Fatalf("记录字段不符：%+v", e)
		}
		return
	}
	t.Fatal("未找到 codearts 记录")
}

func TestFailoverSupersededMarked(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	// 主 codearts 429 可重试 → 切 loomy 成功。
	h := dispatchActivityHandler(t,
		func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write([]byte(`{"error":{"message":"rate limited"}}`))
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
		t.Fatalf("窗口记录 %d 条，want 2（失败尝试 + 最终成功）", len(rows))
	}
	// snapshot 新的在前：rows[0]=loomy 最终成功，rows[1]=codearts 被替换。
	if rows[0].Provider != "loomy" || rows[0].Superseded {
		t.Fatalf("最终成功记录有误：%+v", rows[0])
	}
	if rows[1].Provider != "codearts" || !rows[1].Superseded {
		t.Fatalf("失败尝试未标记 Superseded：%+v", rows[1])
	}
	if rows[1].Status != http.StatusTooManyRequests {
		t.Fatalf("失败尝试状态=%d want 429", rows[1].Status)
	}
}

func TestDispatchNoDoubleCountForWorkbuddy(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	// workbuddy 单 provider 路径：chatStat.done() 已记，分发层不得再记。
	h := NewHandler(Config{
		Pool: pool.New(""),
		Aliases: map[string]UnifiedAlias{
			"wb-only": {Provider: "workbuddy", Model: "x"},
		},
	})
	body := `{"model":"wb-only","messages":[{"role":"user","content":"hi"}]}`
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	h.ServeHTTP(httptest.NewRecorder(), req)
	rows := wbActivity.snapshot(10)
	if len(rows) != 1 {
		t.Fatalf("workbuddy 记录 %d 条，want 1（双计会得到 2）", len(rows))
	}
	if rows[0].Provider != "workbuddy" {
		t.Fatalf("provider=%q want workbuddy", rows[0].Provider)
	}
}

// 判据 1：provider 写入的账号标签必须出现在活动记录里（修复前为空）。
func TestDispatchAccountLabelRecorded(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	h := dispatchActivityHandler(t,
		func(w http.ResponseWriter, r *http.Request) {
			if p := accountProbeFrom(r.Context()); p != nil {
				p.set("codearts-main")
			}
			okChat(w, r)
		},
		func(http.ResponseWriter, *http.Request) {},
	)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, chatReq())
	if rec.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}
	rows := wbActivity.snapshot(10)
	if len(rows) != 1 {
		t.Fatalf("窗口记录 %d 条，want 1", len(rows))
	}
	if rows[0].Account != "codearts-main" {
		t.Fatalf("Account=%q want %q（账号标签未进入埋点）", rows[0].Account, "codearts-main")
	}
}

// 判据 2：failover 的每次尝试各有独立账号标签，不串号。
func TestFailoverAccountLabelsDistinct(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	h := dispatchActivityHandler(t,
		func(w http.ResponseWriter, r *http.Request) {
			if p := accountProbeFrom(r.Context()); p != nil {
				p.set("codearts-A")
			}
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write([]byte(`{"error":{"message":"rate limited"}}`))
		},
		func(w http.ResponseWriter, r *http.Request) {
			if p := accountProbeFrom(r.Context()); p != nil {
				p.set("loomy-B")
			}
			okChat(w, r)
		},
	)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, chatReq())
	rows := wbActivity.snapshot(10)
	if len(rows) != 2 {
		t.Fatalf("窗口记录 %d 条，want 2", len(rows))
	}
	if rows[0].Provider != "loomy" || rows[0].Account != "loomy-B" || rows[0].Superseded {
		t.Fatalf("最终成功记录账号有误：%+v", rows[0])
	}
	if rows[1].Provider != "codearts" || rows[1].Account != "codearts-A" || !rows[1].Superseded {
		t.Fatalf("失败尝试账号有误：%+v", rows[1])
	}
}

// 判据 3：并发请求各自持有 probe，账号标签不串。
func TestAccountProbeConcurrentIsolation(t *testing.T) {
	const n = 32
	probes := make([]*accountProbe, n)
	ctxs := make([]context.Context, n)
	for i := 0; i < n; i++ {
		probes[i] = &accountProbe{}
		ctxs[i] = withAccountProbe(context.Background(), probes[i])
	}
	var wg sync.WaitGroup
	for i := 0; i < n; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			accountProbeFrom(ctxs[i]).set(fmt.Sprintf("account-%02d", i))
		}(i)
	}
	wg.Wait()
	for i := 0; i < n; i++ {
		want := fmt.Sprintf("account-%02d", i)
		if got := probes[i].get(); got != want {
			t.Fatalf("probe[%d]=%q want %q（并发串号）", i, got, want)
		}
	}
}

// 判据 4：provider 没写账号时保持空，前端回退 `—`，不编造标签。
func TestNoProbeLeavesAccountEmpty(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	h := dispatchActivityHandler(t, okChat, func(http.ResponseWriter, *http.Request) {})
	h.ServeHTTP(httptest.NewRecorder(), chatReq())
	rows := wbActivity.snapshot(10)
	if len(rows) != 1 {
		t.Fatalf("窗口记录 %d 条，want 1", len(rows))
	}
	if rows[0].Account != "" {
		t.Fatalf("Account=%q want 空（不得编造账号）", rows[0].Account)
	}
}

func TestSupersededSurvivesJSONRoundTrip(t *testing.T) {
	e := activityEntry{At: time.Now(), Provider: "codearts", Status: 429, Superseded: true}
	b, err := json.Marshal(e)
	if err != nil {
		t.Fatal(err)
	}
	var got activityEntry
	if err := json.Unmarshal(b, &got); err != nil {
		t.Fatal(err)
	}
	if !got.Superseded {
		t.Fatal("superseded 字段未随 JSON 落盘/回放保留")
	}
}
