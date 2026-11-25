package codearts

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"encoding/base64"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func refreshTestCredential(expiresAt time.Time) Credential {
	priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		panic(err)
	}
	b64 := base64.RawURLEncoding.EncodeToString
	return Credential{
		Name:            "acct",
		AccessKeyID:     "old",
		SecretAccessKey: "s",
		SecurityToken:   "t",
		RefreshToken:    "r",
		DpopPrivateJWK: &DpopJWK{
			Kty: "EC", Crv: "P-256",
			X: b64(priv.X.Bytes()), Y: b64(priv.Y.Bytes()), D: b64(priv.D.Bytes()),
		},
		ExpiresAt: expiresAt.Format(time.RFC3339),
	}
}

func jsonResponse(status int, body string) *http.Response {
	return &http.Response{
		StatusCode: status,
		Body:       io.NopCloser(strings.NewReader(body)),
		Header:     make(http.Header),
	}
}

// TestEnsureFreshRefreshesExpiredCredential STS 过期时必须立即续期并写回新凭据，
// 不能再等 30 分钟 ticker —— 这是面板"异常"却长时间不恢复的根因。
func TestEnsureFreshRefreshesExpiredCredential(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "accounts.json")
	if err := SaveCredential(path, refreshTestCredential(time.Now().Add(-time.Hour))); err != nil {
		t.Fatal(err)
	}
	cli := NewClient(path)

	next := time.Now().Add(2 * time.Hour).Format(time.RFC3339)
	var calls atomic.Int32
	cli.http = &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		calls.Add(1)
		if r.URL.String() != stsTokenEndpoint {
			t.Errorf("URL = %s, want %s", r.URL.String(), stsTokenEndpoint)
		}
		return jsonResponse(200, fmt.Sprintf(
			`{"credentials":{"access_key_id":"new","secret_access_key":"s","security_token":"t","expiration":%q},"refresh_token":"r2"}`,
			next)), nil
	})}

	cred, err := cli.EnsureFresh(context.Background(), true)
	if err != nil {
		t.Fatalf("EnsureFresh: %v", err)
	}
	if calls.Load() != 1 {
		t.Errorf("续期请求次数 = %d, want 1", calls.Load())
	}
	if cred.AccessKeyID != "new" || cred.ExpiresAt != next {
		t.Errorf("未写回新凭据: %+v", cred)
	}
	// 再读一次磁盘，确认落盘而不只是内存。
	if disk, err := cli.Credential(); err != nil || disk.AccessKeyID != "new" {
		t.Errorf("磁盘凭据未更新: %+v err=%v", disk, err)
	}
}

// TestEnsureFreshSingleFlight 并发请求只能消费一次一次性 refresh_token。
func TestEnsureFreshSingleFlight(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "accounts.json")
	if err := SaveCredential(path, refreshTestCredential(time.Now().Add(-time.Hour))); err != nil {
		t.Fatal(err)
	}
	cli := NewClient(path)
	next := time.Now().Add(2 * time.Hour).Format(time.RFC3339)
	var calls atomic.Int32
	cli.http = &http.Client{Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
		calls.Add(1)
		return jsonResponse(200, fmt.Sprintf(
			`{"credentials":{"access_key_id":"new","secret_access_key":"s","security_token":"t","expiration":%q},"refresh_token":"r2"}`,
			next)), nil
	})}

	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, err := cli.EnsureFresh(context.Background(), true); err != nil {
				t.Errorf("EnsureFresh: %v", err)
			}
		}()
	}
	wg.Wait()
	if got := calls.Load(); got != 1 {
		t.Errorf("并发续期请求次数 = %d, want 1（refresh_token 一次性）", got)
	}
}

// TestEnsureFreshBackoffOnFailure 续期失败要退避，不能让面板每 15 秒打一次上游。
func TestEnsureFreshBackoffOnFailure(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "accounts.json")
	if err := SaveCredential(path, refreshTestCredential(time.Now().Add(-time.Hour))); err != nil {
		t.Fatal(err)
	}
	cli := NewClient(path)
	var calls atomic.Int32
	cli.http = &http.Client{Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
		calls.Add(1)
		return jsonResponse(400, `{"error":"invalid_request","error_code":"STS5.0001","error_msg":"temporary failure"}`), nil
	})}

	if _, err := cli.EnsureFresh(context.Background(), true); err == nil {
		t.Fatal("第一次续期失败应返回错误")
	}
	if _, err := cli.EnsureFresh(context.Background(), true); err == nil {
		t.Fatal("冷却中的续期应返回错误")
	}
	if got := calls.Load(); got != 1 {
		t.Errorf("失败后续期请求次数 = %d, want 1（退避生效）", got)
	}
}

// TestEnsureFreshCrossProcessLock 两个进程（用两个 Client 实例模拟）不能同时消费
// 同一枚 refresh_token。2026-11-25 重载时 watchdog 与部署脚本各起一个进程，
// 进程内单飞挡不住，上游回 STS5.1806 "has been used"。
func TestEnsureFreshCrossProcessLock(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "accounts.json")
	lockPath := path + ".refresh.lock"
	cred := refreshTestCredential(time.Now().Add(-time.Hour))
	if err := SaveCredential(path, cred); err != nil {
		t.Fatal(err)
	}

	releaseUpstream := make(chan struct{})
	first := NewClient(path)
	first.http = &http.Client{Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
		<-releaseUpstream
		return jsonResponse(400, `{"error_code":"STS5.0001","error_msg":"fail"}`), nil
	})}
	done := make(chan error, 1)
	go func() {
		_, err := first.EnsureFresh(context.Background(), true)
		done <- err
	}()

	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if _, err := os.Stat(lockPath); err == nil {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if _, err := os.Stat(lockPath); err != nil {
		t.Fatalf("续期锁未创建: %v", err)
	}
	t.Cleanup(func() { _ = os.Remove(lockPath) })

	second := NewClient(path)
	var secondCalls atomic.Int32
	second.http = &http.Client{Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
		secondCalls.Add(1)
		return jsonResponse(200, `{}`), nil
	})}
	ctx, cancel := context.WithTimeout(context.Background(), 600*time.Millisecond)
	defer cancel()
	if _, err := second.EnsureFresh(ctx, true); err == nil {
		t.Error("另一进程持锁时应返回错误")
	}
	if got := secondCalls.Load(); got != 0 {
		t.Errorf("另一进程发起了 %d 次续期，want 0", got)
	}

	close(releaseUpstream)
	<-done
	if _, err := os.Stat(lockPath); err == nil {
		t.Error("续期结束后锁文件未释放")
	}
}

// TestNeedsIDERefreshLeadTime 实测 STS 只有 2 小时，旧 2 小时阈值等于整个寿命：
// 剩 45 分钟也会被判定"需刷新"，每次刷新都轮换一次性 token，反而加速失效。
// 新阈值 30 分钟下这段应当不打扰，把重试窗口留给最后 30 分钟。
func TestNeedsIDERefreshLeadTime(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "accounts.json")
	if err := SaveCredential(path, refreshTestCredential(time.Now().Add(45*time.Minute))); err != nil {
		t.Fatal(err)
	}
	if NewClient(path).NeedsIDERefresh() {
		t.Errorf("剩 45 分钟不应判定需续期 (阈值 %s)", RefreshLeadTime)
	}
}
