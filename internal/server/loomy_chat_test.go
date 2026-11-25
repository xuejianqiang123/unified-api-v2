package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	loomypkg "unified-api-v2/internal/loomy"
)

// tinyPNG 1x1 像素 PNG，仅用于 data URL 物化。
const tinyPNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="

// TestLoomyChatWithImageEndToEnd 守卫带图请求全链路：image_url part → 上传
// （multipart）→ content 换成数组形态携带 file_ref → conversationId 改用
// 上传返回的会话（2026-11-24 上游实测：附件绑定该会话，模型才看得见图）。
func TestLoomyChatWithImageEndToEnd(t *testing.T) {
	dir := t.TempDir()
	t.Chdir(dir)
	if err := os.MkdirAll(filepath.Join(dir, "loomy"), 0o755); err != nil {
		t.Fatal(err)
	}
	accounts := `{"accounts":[{"name":"local","cookie":"loomy_web_session=test-cookie"}]}`
	if err := os.WriteFile(filepath.Join(dir, "loomy", "accounts.json"), []byte(accounts), 0o600); err != nil {
		t.Fatal(err)
	}

	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/workspace/chat/files", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"success":true,"data":{"conversation_id":"conv-1","list":[{"file_id":"upl_1","file_name":"image.png","media_type":"image/png","size":70,"status":"ready"}]}}`))
	})
	mux.HandleFunc("POST /web/api/chat/completions", func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			ConversationID string `json:"conversationId"`
			Content        []struct {
				Type    string          `json:"type"`
				FileRef json.RawMessage `json:"file_ref"`
			} `json:"content"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Errorf("chat body 解析失败: %v", err)
		}
		if body.ConversationID != "conv-1" {
			t.Errorf("conversationId = %q，期望上传返回的 conv-1", body.ConversationID)
		}
		hasText, hasRef := false, false
		for _, p := range body.Content {
			switch p.Type {
			case "text":
				hasText = true
			case "file_ref":
				hasRef = len(p.FileRef) > 0
			}
		}
		if !hasText || !hasRef {
			t.Errorf("content 应含 text 与 file_ref part，实际 %+v", body.Content)
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"role\":\"assistant\"}}],\"loomy\":{\"conversation_id\":\"conv-1\"}}\n\n" +
			"data: {\"choices\":[{\"delta\":{\"content\":\"红色\"},\"finish_reason\":\"stop\"}]}\n\n" +
			"data: [DONE]\n\n"))
	})
	ts := httptest.NewServer(mux)
	defer ts.Close()

	p := &LoomyProvider{
		client: loomypkg.NewClient(ts.URL + "/web/api/chat/completions"),
		convs:  loomypkg.NewConversationStore(filepath.Join(dir, "convs.json"), time.Hour),
	}
	body := `{"model":"GLM-5.3-Flash","stream":false,"messages":[{"role":"user","content":[
		{"type":"text","text":"图中什么颜色"},
		{"type":"image_url","image_url":{"url":"data:image/png;base64,` + tinyPNG + `"}}
	]}]}`
	rec := httptest.NewRecorder()
	p.Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body)))
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d，期望 200；body=%s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), "红色") {
		t.Errorf("响应应含模型回复，实际: %s", rec.Body.String())
	}
}

// TestLoomyChatOversizedSystemKeepsFullContext 守卫 IDE 大上下文不再触发
// 上游 422，且不再出现有损截断标记。
// 现场证据（2026-11-25 22:40）：连续 8 次 loomy 502，错误原文均为
// INVALID_MESSAGE_TOO_LARGE（单条消息 >32KB），随后网关 failover 到 trae。
func TestLoomyChatOversizedSystemKeepsFullContext(t *testing.T) {
	dir := t.TempDir()
	t.Chdir(dir)
	if err := os.MkdirAll(filepath.Join(dir, "loomy"), 0o755); err != nil {
		t.Fatal(err)
	}
	accounts := `{"accounts":[{"name":"local","cookie":"loomy_web_session=test-cookie"}]}`
	if err := os.WriteFile(filepath.Join(dir, "loomy", "accounts.json"), []byte(accounts), 0o600); err != nil {
		t.Fatal(err)
	}

	contentLen := 0
	truncated := false
	mux := http.NewServeMux()
	mux.HandleFunc("POST /web/api/chat/completions", func(w http.ResponseWriter, r *http.Request) {
		var got struct {
			Content json.RawMessage `json:"content"`
		}
		if err := json.NewDecoder(r.Body).Decode(&got); err != nil {
			t.Errorf("chat body 解析失败: %v", err)
		}
		contentLen = len(got.Content)
		if contentLen > 32*1024 {
			t.Errorf("上游 content %d 字节，超过 32KB 上限", contentLen)
		}
		if strings.Contains(string(got.Content), "【内容过长，已截断】") {
			truncated = true
		}
		// 真实上游每轮都会回 conversation_id；多轮灌入依赖它续接会话。
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"已收到\"},\"finish_reason\":\"stop\"}]," +
			"\"loomy\":{\"conversation_id\":\"conv-full-1\"}}\n\ndata: [DONE]\n\n"))
	})
	ts := httptest.NewServer(mux)
	defer ts.Close()

	p := &LoomyProvider{
		client: loomypkg.NewClient(ts.URL + "/web/api/chat/completions"),
		convs:  loomypkg.NewConversationStore(filepath.Join(dir, "convs.json"), time.Hour),
	}
	body, err := json.Marshal(map[string]any{
		"model": "GLM-5.3-Flash", "stream": false,
		"messages": []map[string]any{
			{"role": "system", "content": strings.Repeat("上下文", 12000)},
			{"role": "user", "content": "只回复 OK"},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	rec := httptest.NewRecorder()
	p.Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(body))))
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d，期望 200；body=%s", rec.Code, rec.Body.String())
	}
	if contentLen == 0 {
		t.Error("上游未收到请求")
	}
	if truncated {
		t.Error("超长上下文不应出现有损截断标记")
	}
	if !strings.Contains(rec.Body.String(), "已收到") {
		t.Errorf("响应应含模型回复，实际: %s", rec.Body.String())
	}
}

// TestLoomyChatFeedsLongContextInTurns 守卫超长上下文走多轮灌入而非有损截断。
// 现场实证：同一 conversationId 分两条 24KB 消息累计 48KB 均 200，且模型
// 仍能答出首轮记下的数字——32KB 是单条消息限制，不是会话上下文限制。
func TestLoomyChatFeedsLongContextInTurns(t *testing.T) {
	dir := t.TempDir()
	t.Chdir(dir)
	if err := os.MkdirAll(filepath.Join(dir, "loomy"), 0o755); err != nil {
		t.Fatal(err)
	}
	accounts := `{"accounts":[{"name":"local","cookie":"loomy_web_session=test-cookie"}]}`
	if err := os.WriteFile(filepath.Join(dir, "loomy", "accounts.json"), []byte(accounts), 0o600); err != nil {
		t.Fatal(err)
	}

	type seen struct {
		content string
		conv    string
	}
	var calls []seen
	mux := http.NewServeMux()
	mux.HandleFunc("POST /web/api/chat/completions", func(w http.ResponseWriter, r *http.Request) {
		var got struct {
			ConversationID string `json:"conversationId"`
			Content        string `json:"content"`
		}
		if err := json.NewDecoder(r.Body).Decode(&got); err != nil {
			t.Errorf("chat body 解析失败: %v", err)
		}
		calls = append(calls, seen{content: got.Content, conv: got.ConversationID})
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"\"},\"finish_reason\":\"stop\"}]," +
			"\"loomy\":{\"conversation_id\":\"conv-multi-1\"}}\n\ndata: [DONE]\n\n"))
	})
	ts := httptest.NewServer(mux)
	defer ts.Close()

	p := &LoomyProvider{
		client: loomypkg.NewClient(ts.URL + "/web/api/chat/completions"),
		convs:  loomypkg.NewConversationStore(filepath.Join(dir, "convs.json"), time.Hour),
	}
	msgs := []map[string]any{
		{"role": "system", "content": strings.Repeat("上下文", 12000)},
		{"role": "user", "content": "只回复 OK"},
	}
	body, err := json.Marshal(map[string]any{"model": "GLM-5.3-Flash", "stream": false, "messages": msgs})
	if err != nil {
		t.Fatal(err)
	}
	rec := httptest.NewRecorder()
	p.Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(body))))
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d，期望 200；body=%s", rec.Code, rec.Body.String())
	}
	if len(calls) < 2 {
		t.Fatalf("超长上下文应分多轮灌入，实际只调用上游 %d 次", len(calls))
	}
	for i, c := range calls {
		if len(c.content) > 32*1024 {
			t.Errorf("第 %d 轮 content %d 字节，超过 32KB", i+1, len(c.content))
		}
	}
	for i := 0; i < len(calls)-1; i++ {
		if !strings.Contains(calls[i].content, "背景资料") {
			t.Errorf("第 %d 轮应标记为背景资料段，实际前 80 字节=%q", i+1, calls[i].content[:min(80, len(calls[i].content))])
		}
	}
	last := calls[len(calls)-1].content
	if !strings.Contains(last, "只回复 OK") {
		t.Error("末轮必须带当前用户消息")
	}
	if !strings.Contains(last, "背景资料") {
		t.Error("末轮应声明结合前面的背景资料")
	}
	for i, c := range calls {
		if i > 0 && c.conv != "conv-multi-1" {
			t.Errorf("第 %d 轮 conversationId=%q，期望沿用 conv-multi-1", i+1, c.conv)
		}
	}
}

// TestLoomyTransientRetriesSameAccount 守卫偶发 transient 不再直接 502。
//
// 现场：用户带图请求偶发上游 200+JSON（900000/Athena），网关此前未接
// IsTransient，账号级重试在唯一账号下立即放弃 → 502 → failover。
// 修复后同一账号内重试，第二次 SSE 成功则返回 200。
func TestLoomyTransientRetriesSameAccount(t *testing.T) {
	dir := t.TempDir()
	t.Chdir(dir)
	if err := os.MkdirAll(filepath.Join(dir, "loomy"), 0o755); err != nil {
		t.Fatal(err)
	}
	accounts := `{"accounts":[{"name":"local","cookie":"loomy_web_session=test-cookie"}]}`
	if err := os.WriteFile(filepath.Join(dir, "loomy", "accounts.json"), []byte(accounts), 0o600); err != nil {
		t.Fatal(err)
	}

	calls := 0
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/workspace/chat/files", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"success":true,"data":{"conversation_id":"conv-1","list":[{"file_id":"upl_1","file_name":"image.png","media_type":"image/png","size":70,"status":"ready"}]}}`))
	})
	mux.HandleFunc("POST /web/api/chat/completions", func(w http.ResponseWriter, _ *http.Request) {
		calls++
		w.Header().Set("Content-Type", "application/json")
		if calls == 1 {
			_, _ = w.Write([]byte(`{"code":900000,"message":"Athena"}`))
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"成功\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n"))
	})
	ts := httptest.NewServer(mux)
	defer ts.Close()

	p := &LoomyProvider{
		client: loomypkg.NewClient(ts.URL + "/web/api/chat/completions"),
		convs:  loomypkg.NewConversationStore(filepath.Join(dir, "convs.json"), time.Hour),
	}
	body := `{"model":"GLM-5.3-Flash","stream":false,"messages":[{"role":"user","content":[
		{"type":"text","text":"你好"},
		{"type":"image_url","image_url":{"url":"data:image/png;base64,` + tinyPNG + `"}}
	]}]}`
	rec := httptest.NewRecorder()
	p.Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body)))
	if rec.Code != http.StatusOK {
		t.Fatalf("transient 后同账号重试应返回 200，实际 %d；body=%s；calls=%d", rec.Code, rec.Body.String(), calls)
	}
	if calls != 2 {
		t.Errorf("上游调用次数 = %d，期望 2（首次 transient + 重试）", calls)
	}
}

// TestLoomyChatAcceptsArrayContent 守卫：纯文本数组形态 content 不再 400。
// 此前 Message.Content 定义为 string，CodeBuddy/Claude Code 等客户端的数组
// 形态会直接解析失败（400 请求体不是合法 JSON）。
func TestLoomyChatAcceptsArrayContent(t *testing.T) {
	dir := t.TempDir()
	t.Chdir(dir)
	p := NewLoomyProvider(filepath.Join(dir, "convs.json"))
	body := `{"model":"GLM-5.3-Flash","messages":[{"role":"user","content":[{"type":"text","text":"只回复：可用"}]}]}`
	rec := httptest.NewRecorder()
	p.Chat(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body)))
	if rec.Code == http.StatusBadRequest && strings.Contains(rec.Body.String(), "请求体不是合法 JSON") {
		t.Fatalf("数组形态 content 不应再判为非法 JSON: %s", rec.Body.String())
	}
}
