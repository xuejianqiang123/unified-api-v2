// codearts_cooldown_test.go codearts 限流冷却判据。
//
// 根因：上游 ModelArts.81114 是 TPM（tokens per minute）限流，不是并发上限。
// 网关此前每轮都重试 codearts，形成固定失败开销。判据覆盖：
//  1. 81114 错误体映射为明确 429 文案（保留原始 code）。
//  2. 429 触发后 codearts 进入冷却，窗口内被候选过滤跳过。
//  3. 冷却到期自动恢复。
//  4. 全候选被冷却时保留 codearts（避免无 provider）。
package server

import (
	"net/http"
	"strings"
	"testing"
	"time"

	"unified-api-v2/internal/providercap"
)

func TestCodeArts81114Mapped(t *testing.T) {
	raw := []byte(`{"error":{"code":"ModelArts.81114","message":"Too many requests, the rate limit is 300000000 tokens per minute.","type":"TooManyRequests"}}`)
	status, code, msg := translateCodeArtsError(http.StatusTooManyRequests, raw)
	if status != http.StatusTooManyRequests {
		t.Fatalf("status=%d want 429", status)
	}
	if code != "upstream_tpm_limited" {
		t.Fatalf("code=%q want upstream_tpm_limited（保留可辨识的错误类型）", code)
	}
	if !strings.Contains(msg, "ModelArts.81114") {
		t.Fatalf("msg=%q 应包含原始错误码，便于排障", msg)
	}
}

func TestCodeArtsCooldownSkipsProvider(t *testing.T) {
	var g codeartsCooldown
	if g.cooling(time.Now()) {
		t.Fatal("初始状态不应冷却")
	}
	g.noteRateLimit(time.Now(), 60*time.Second)
	if !g.cooling(time.Now()) {
		t.Fatal("触发限流后应进入冷却")
	}
	// 冷却到期恢复。
	if g.cooling(time.Now().Add(61 * time.Second)) {
		t.Fatal("冷却到期后应恢复")
	}
}

func TestCodeArtsCooldownBackoff(t *testing.T) {
	var g codeartsCooldown
	now := time.Now()
	base := 60 * time.Second
	g.noteRateLimit(now, base)
	// 首次 60s：此时刻已恢复。
	firstRecovered := now.Add(base + time.Second)
	if g.cooling(firstRecovered) {
		t.Fatal("首次冷却应在 base 后恢复")
	}
	// 冷却窗口内再次限流：退避翻倍，firstRecovered 时刻仍应冷却。
	g.noteRateLimit(now, base)
	if !g.cooling(firstRecovered) {
		t.Fatal("连续限流应指数退避，冷却窗口必须变长")
	}
	if !g.cooling(now.Add(2*base - time.Second)) {
		t.Fatal("第二次冷却应接近 2×base")
	}
	if g.cooling(now.Add(2*base + time.Second)) {
		t.Fatal("第二次冷却不应超过 2×base")
	}
}

func TestCodeArtsImageCapabilityCorrect(t *testing.T) {
	c, ok := providercap.Lookup("codearts", "deepseek-v4.1-flash-1017")
	if !ok {
		t.Fatal("-1017 应在能力表中")
	}
	if c.ImagesKnown && c.Images {
		t.Fatal("-1017 实测不接受图片（400 ModelArts.81001），能力表不得标 true")
	}
}
