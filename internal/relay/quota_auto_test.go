// 额度自动刷新的回归测试（Validation-First）。
//
// 缺口（本轮自查发现）：额度快照只有面板手动点「刷新额度」才会更新。
// 但「额度耗尽 → 自动避让」是靠这张快照判定的，于是：
//   - 额度在后台用光时，网关仍以为有余量，继续往该站点发请求，直到上游报错；
//   - 窗口重置后，网关仍以为已耗尽，白白把流量切到备用站点。
// 两者都让「自动切换」名不副实，必须由后台定时取回。
//
// 判据：
//  1. 启动自动刷新后，无需人工干预，快照会被更新（FetchedAt 前移）；
//  2. 站点被删/凭据被清后，自动刷新不得再为它发请求（不留僵尸 goroutine）；
//  3. 单站点取回失败不影响其它站点（互相隔离）。
package relay

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strconv"
	"sync/atomic"
	"testing"
	"time"
)

// quotaFake 造一个假的 new-api 站点：登录 + free-call，都能计数。
func quotaFakeServer(t *testing.T, windowUsed float64, hits *int32) *httptest.Server {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/user/login", func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(hits, 1)
		_, _ = w.Write([]byte(`{"success":true,"data":{"access_token":"tok-1"}}`))
	})
	mux.HandleFunc("/api/user/free-call", func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(hits, 1)
		_, _ = w.Write([]byte(`{"success":true,"data":{"enabled":true,"mode":"amount","window_hours":5,
			"window_used":` + strconv.FormatFloat(windowUsed, 'f', -1, 64) + `,"weekly_used":1,"window_reset_in":3600,"week_reset_in":86400,
			"level":{"level":1,"name":"白银权益","window_limit":1,"weekly_limit":5},
			"next_level":{"level":2,"name":"黄金权益","min_spend_quota":25000000,"window_limit":2}}}`))
	})
	return httptest.NewServer(mux)
}

func autoRefreshPool(t *testing.T, srv *httptest.Server) *Pool {
	t.Helper()
	p, err := New(Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []EndpointSeed{{
			Name:    "s1",
			BaseURL: srv.URL + "/v1", // 注意带 /v1：额度接口在站点根，取回时要剥掉
			Keys:    []KeySeed{{Key: "sk-1111111111111111"}},
		}},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	if err := p.SetQuotaCredential("s1", "me@example.com", "pw"); err != nil {
		t.Fatalf("设置凭据失败: %v", err)
	}
	return p
}

// 后台刷新必须自己把快照更新掉，不需要任何人调 RefreshQuota。
func TestAutoRefreshUpdatesQuotaWithoutManualCall(t *testing.T) {
	var hits int32
	srv := quotaFakeServer(t, 0.4, &hits)
	defer srv.Close()
	p := autoRefreshPool(t, srv)

	if q := p.Quota("s1"); !q.FetchedAt.IsZero() {
		t.Fatal("前提不成立：构造时不该已有快照")
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go p.RunQuotaAutoRefresh(ctx, 30*time.Millisecond)

	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if q := p.Quota("s1"); !q.FetchedAt.IsZero() && q.WindowUsed > 0 {
			if atomic.LoadInt32(&hits) == 0 {
				t.Fatal("快照有值但站点没被打过——数据来源不明")
			}
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("等待期内后台从未取回额度：额度仍靠手动刷新，自动避让会基于过期快照")
}

// 站点凭据被清掉后，后台不得再为它发请求。
func TestAutoRefreshStopsForClearedCredential(t *testing.T) {
	var hits int32
	srv := quotaFakeServer(t, 0.4, &hits)
	defer srv.Close()
	p := autoRefreshPool(t, srv)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go p.RunQuotaAutoRefresh(ctx, 20*time.Millisecond)
	// 等第一轮跑完
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) && p.Quota("s1").FetchedAt.IsZero() {
		time.Sleep(10 * time.Millisecond)
	}
	if err := p.ClearQuotaCredential("s1"); err != nil {
		t.Fatalf("清凭据失败: %v", err)
	}
	// 清掉后再等几轮，命中数不应继续增长（token 缓存被一并清掉）
	time.Sleep(60 * time.Millisecond)
	base := atomic.LoadInt32(&hits)
	time.Sleep(200 * time.Millisecond)
	if got := atomic.LoadInt32(&hits); got > base {
		t.Errorf("凭据已清空，后台仍发了 %d 次请求（僵尸刷新）", got-base)
	}
}

// ctx 取消后必须退出，不留 goroutine。
func TestAutoRefreshStopsOnContextCancel(t *testing.T) {
	var hits int32
	srv := quotaFakeServer(t, 0.4, &hits)
	defer srv.Close()
	p := autoRefreshPool(t, srv)

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { p.RunQuotaAutoRefresh(ctx, 20*time.Millisecond); close(done) }()
	time.Sleep(50 * time.Millisecond)
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("context 取消后自动刷新没有退出")
	}
}

// 单站点取回失败不能阻塞其它站点。
func TestAutoRefreshIsolatesFailures(t *testing.T) {
	var okHits int32
	okSrv := quotaFakeServer(t, 0.4, &okHits)
	defer okSrv.Close()
	badSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer badSrv.Close()

	p, err := New(Options{
		StateFile: t.TempDir() + "/relay.json",
		Seed: []EndpointSeed{
			{Name: "bad", BaseURL: badSrv.URL + "/v1", Keys: []KeySeed{{Key: "sk-1111111111111111"}}},
			{Name: "ok", BaseURL: okSrv.URL + "/v1", Keys: []KeySeed{{Key: "sk-2222222222222222"}}},
		},
	})
	if err != nil {
		t.Fatalf("准备号池失败: %v", err)
	}
	_ = p.SetQuotaCredential("bad", "u", "p")
	_ = p.SetQuotaCredential("ok", "u", "p")

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go p.RunQuotaAutoRefresh(ctx, 20*time.Millisecond)

	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if q := p.Quota("ok"); !q.FetchedAt.IsZero() {
			if q.Err != "" {
				t.Errorf("正常站点被写成失败: %s", q.Err)
			}
			// 失败站点要有 Err 记录，不能静默
			for time.Now().Before(deadline) {
				if bq := p.Quota("bad"); bq.Err != "" {
					return
				}
				time.Sleep(10 * time.Millisecond)
			}
			t.Error("失败站点没有记录 Err，问题会被藏起来")
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("坏站点拖累了正常站点：正常站点始终没取回")
}