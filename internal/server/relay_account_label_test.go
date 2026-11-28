// relay 请求日志账号列可读性回归测试（Validation-First）。
//
// 现象（用户 2026-11-28 截图反馈）：请求日志「账号」列显示 `relay:fc89db99637031db`，
// 账号页显示 `智能网关 / sk-***kz0n`。两者是**两套标识**：
//   - 日志里是 sha256(key)[:16] 指纹；
//   - 账号页是「站点名 / 脱敏 key」。
// 用户无法把「哪个站点在跑」对上，等于账号列对这个 provider 无效。
//
// 判据：日志账号列必须是同一套可读标识（站点名 / 脱敏 key），且不能泄露明文 key。
package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"unified-api-v2/internal/pool"
	"unified-api-v2/internal/relay"
)

// relayLabelHandler 造一个带真实 relay 号池的 handler，池内一把 key，
// 其指纹通过 X-Relay-Key 回传，用于验证「指纹 → 可读标签」的翻译。
func relayLabelHandler(t *testing.T) (*Handler, string, string) {
	t.Helper()
	poolPath := t.TempDir() + "/relay.json"
	rp, err := relay.New(relay.Options{
		StateFile: poolPath,
		Seed: []relay.EndpointSeed{{
			Name:    "智能网关",
			BaseURL: "https://api.example.com/v1",
			Keys:    []relay.KeySeed{{Key: "sk-abcdefghijklmnop-kz0n", Name: "main"}},
		}},
	})
	if err != nil {
		t.Fatalf("准备 relay 号池失败: %v", err)
	}
	status := rp.Status()
	if len(status) != 1 || len(status[0]["keys"].([]map[string]any)) != 1 {
		t.Fatalf("号池结构不符: %+v", status)
	}
	fp := status[0]["keys"].([]map[string]any)[0]["fingerprint"].(string)
	masked := status[0]["keys"].([]map[string]any)[0]["masked"].(string)

	h := NewHandler(Config{
		Pool: pool.New(""),
		Aliases: map[string]UnifiedAlias{
			"relay-only": {Provider: "relay", Model: "deepseek-v4-flash"},
		},
	})
	h.providers["relay"] = &ProviderEntry{
		Name: "relay",
		Chat: func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("X-Relay-Key", fp)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"ok"}}],"model":"deepseek-v4-flash"}`))
		},
		AliasHeader: true,
		Order:       10,
		Relay:       rp,
	}
	return h, fp, masked
}

func TestRelayActivityAccountIsHumanReadable(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	h, fp, masked := relayLabelHandler(t)

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"relay-only","messages":[{"role":"user","content":"hi"}]}`))
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}

	rows := wbActivity.snapshot(10)
	if len(rows) != 1 {
		t.Fatalf("活动记录 %d 条，want 1", len(rows))
	}
	got := rows[0].Account

	// 1) 必须能看出是哪个站点
	if !strings.Contains(got, "智能网关") {
		t.Errorf("账号列 %q 未包含站点名「智能网关」——用户无法把日志对上账号页", got)
	}
	// 2) 必须能看出是哪个 key（脱敏尾号即可）
	if !strings.Contains(got, "***") {
		t.Errorf("账号列 %q 未含脱敏 key，无法区分同站点的多把 key", got)
	}
	// 3) 不得泄露明文 key
	if strings.Contains(got, "sk-abcdefghijklmnop") {
		t.Errorf("账号列 %q 泄露了明文 key", got)
	}
	// 4) 不得退化成裸指纹（用户反馈的原始问题）
	if got == "relay:"+fp || strings.Contains(got, fp) {
		t.Errorf("账号列仍是裸指纹 %q（用户反馈「账号对应不上」的直接原因）", got)
	}
	_ = masked
}

// 号池里查不到该指纹时（key 已被删），必须优雅降级而不是 panic 或输出空串。
func TestRelayActivityUnknownFingerprintFallback(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	h := NewHandler(Config{
		Pool: pool.New(""),
		Aliases: map[string]UnifiedAlias{
			"relay-only": {Provider: "relay", Model: "deepseek-v4-flash"},
		},
	})
	h.providers["relay"] = &ProviderEntry{
		Name: "relay",
		Chat: func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("X-Relay-Key", "deadbeefdeadbeef")
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"ok"}}]}`))
		},
		AliasHeader: true,
		Order:       10,
		// Relay 为 nil：模拟未接线但仍有 X-Relay-Key 头
	}
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"relay-only","messages":[{"role":"user","content":"hi"}]}`))
	h.ServeHTTP(httptest.NewRecorder(), req)

	rows := wbActivity.snapshot(10)
	if len(rows) != 1 {
		t.Fatalf("活动记录 %d 条，want 1", len(rows))
	}
	if rows[0].Account == "" {
		t.Errorf("未知指纹时账号列为空，应保留可辨识的降级标签")
	}
}

// 历史记录兜底：写入口修复前落盘的行是裸指纹，读出口必须也能翻译，
// 否则用户升级后仍然看到一屏「relay:xxx」，只有新请求才正常。
func TestRelayActivityHistoryFingerprintTranslated(t *testing.T) {
	wbActivity = newActivityStore(activityCap)
	h, fp, _ := relayLabelHandler(t)

	// 直接注入一条「旧格式」记录（模拟写入口修复前落盘的 JSONL 回放结果）。
	recordActivity(activityEntry{
		At: time.Now(), Provider: "relay", Model: "deepseek-v4-flash",
		Account: "relay:" + fp, Status: http.StatusOK, Stream: false, Tokens: -1,
	})

	got := activitySnapshotMerged(h)
	if len(got) != 1 {
		t.Fatalf("快照 %d 条，want 1", len(got))
	}
	if strings.Contains(got[0].Account, fp) {
		t.Errorf("历史行账号列仍暴露裸指纹 %q（读出口未做兜底翻译）", got[0].Account)
	}
	if !strings.Contains(got[0].Account, "智能网关") {
		t.Errorf("历史行账号列 %q 未翻译成站点名", got[0].Account)
	}
}

// 非 relay / 已是可读标签 / 非 16 位 hex 的账号列必须原样保留，不能被误改。
func TestLabelRelayAccountLeavesOthersAlone(t *testing.T) {
	h, fp, _ := relayLabelHandler(t)
	cases := []struct{ provider, account, want string }{
		{"workbuddy", "tester(u1)", "tester(u1)"},
		{"doubao", "main", "main"},
		{"relay", "智能网关 / sk-***kz0n", "智能网关 / sk-***kz0n"},
		{"relay", "", ""},
		{"relay", "relay:not-a-hex-string!!", "relay:not-a-hex-string!!"},
		{"trae", "relay:" + fp, "relay:" + fp}, // 非 relay provider 不翻译
	}
	for _, c := range cases {
		if got := h.labelRelayAccount(c.provider, c.account); got != c.want {
			t.Errorf("labelRelayAccount(%q,%q) = %q，want %q", c.provider, c.account, got, c.want)
		}
	}
}
