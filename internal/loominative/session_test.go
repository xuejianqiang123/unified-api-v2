package loominative

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

// TestDiscoverSessionNewPath 守卫新版 Loomy 客户端的带 hash 用户子目录布局。
// 现场证据：C:\Users\Public\Loomy\e7d3e769f3f5\userData\auth-session.json，
// 社区文档只写旧路径，按旧路径判断「本机没登录」会误判。
func TestDiscoverSessionNewPath(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "e7d3e769f3f5", "userData")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	writeSession(t, filepath.Join(dir, "auth-session.json"), "newpathsession", 2611220000000000)

	got, err := DiscoverSession(root)
	if err != nil {
		t.Fatalf("DiscoverSession: %v", err)
	}
	if got.Session != "newpathsession" {
		t.Errorf("session=%q，期望 newpathsession", got.Session)
	}
	if got.UserID == "" {
		t.Error("userid 未读出")
	}
}

// TestDiscoverSessionLegacyPath 守卫社区文档里的旧布局（无 hash 子目录）。
func TestDiscoverSessionLegacyPath(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "userData")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	writeSession(t, filepath.Join(dir, "auth-session.json"), "legacysession", time.Now().UnixMilli())

	got, err := DiscoverSession(root)
	if err != nil {
		t.Fatalf("DiscoverSession: %v", err)
	}
	if got.Session != "legacysession" {
		t.Errorf("session=%q，期望 legacysession", got.Session)
	}
}

// TestSessionExpired 守卫 14 天有效期判断：过期 session 不应启用原生链路。
func TestSessionExpired(t *testing.T) {
	now := time.Now()
	old := Session{Session: "s", UpdatedAt: now.Add(-15 * 24 * time.Hour).UnixMilli()}
	if !old.IsExpired(now) {
		t.Error("15 天前的 session 应判为过期")
	}
	fresh := Session{Session: "s", UpdatedAt: now.Add(-time.Hour).UnixMilli()}
	if fresh.IsExpired(now) {
		t.Error("1 小时前的 session 不应判为过期")
	}
}

func writeSession(t *testing.T, path, session string, updatedAt int64) {
	t.Helper()
	body := `{"session":"` + session + `","userid":"261122000000001","phone":"138****0000","updatedAt":` +
		itoa(updatedAt) + `}`
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
}

func itoa(v int64) string {
	if v == 0 {
		return "0"
	}
	neg := v < 0
	if neg {
		v = -v
	}
	var buf [24]byte
	i := len(buf)
	for v > 0 {
		i--
		buf[i] = byte('0' + v%10)
		v /= 10
	}
	if neg {
		i--
		buf[i] = '-'
	}
	return string(buf[i:])
}
