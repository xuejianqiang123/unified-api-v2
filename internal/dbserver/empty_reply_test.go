package dbserver

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// fakeDoubaoBriefOnly 复刻实抓中的"只有收尾帧"路径：
// FULL_MSG_NOTIFY 是用户输入回放，STREAM_MSG_NOTIFY 只有不可见 elapsed 块，
// 唯一答案在 SSE_REPLY_END(end_type=1).msg_finish_attr.brief。
type fakeDoubaoBriefOnly struct{ srv *httptest.Server }

func newFakeDoubaoBriefOnly(t *testing.T) *fakeDoubaoBriefOnly {
	f := &fakeDoubaoBriefOnly{}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		frames := []string{
			`event: SSE_ACK` + "\n" + `data: {"ack_client_meta":{"conversation_id":"c-brief","section_id":"s-brief"}}` + "\n\n",
			`event: FULL_MSG_NOTIFY` + "\n" + `data: {"message":{"conversation_id":"c-brief","content":"[\{\"block_type\":10000,\"content\":{\"text_block\":{\"text\":\"用户提问\"}}\}]"}}` + "\n\n",
			`event: STREAM_MSG_NOTIFY` + "\n" + `data: {"content":{"content_block":[{"block_type":10091,"content":{"elapsed_block":{"visible":false}}}]}}` + "\n\n",
			`event: SSE_REPLY_END` + "\n" + `data: {"end_type":1,"msg_finish_attr":{"brief":"收到"}}` + "\n\n",
			`event: SSE_REPLY_END` + "\n" + `data: {"end_type":2,"answer_finish_attr":{"has_suggest":false}}` + "\n\n",
		}
		for _, fr := range frames {
			_, _ = io.WriteString(w, fr)
			if fl, ok := w.(http.Flusher); ok {
				fl.Flush()
			}
		}
	}))
	t.Cleanup(f.srv.Close)
	return f
}

// TestBriefOnlyReplyNotEmpty 锁定：上游只送收尾帧时，msg_finish_attr.brief 必须
// 作为正文发给客户端，不能出现"(空响应)"或 502 empty_response。
func TestBriefOnlyReplyNotEmpty(t *testing.T) {
	f := newFakeDoubaoBriefOnly(t)
	s := newTestServer(t, f.srv.URL)

	rec := post(t, s, `{"model":"deepseek","stream":true,"messages":[{"role":"user","content":"你好"}]}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("code=%d body=%s", rec.Code, rec.Body.String())
	}
	body := rec.Body.String()
	if !strings.Contains(body, `"content":"收到"`) {
		t.Fatalf("流式缺 brief 正文：\n%s", body)
	}
	if strings.Contains(body, "(空响应)") {
		t.Fatalf("流式不应写空响应：\n%s", body)
	}

	rec2 := post(t, s, `{"model":"deepseek","messages":[{"role":"user","content":"你好"}]}`)
	if rec2.Code != http.StatusOK {
		t.Fatalf("nonstream code=%d body=%s", rec2.Code, rec2.Body.String())
	}
	var out struct {
		Choices []struct {
			Message struct {
				Content string `json:"content"`
			} `json:"message"`
		} `json:"choices"`
	}
	if err := json.Unmarshal(rec2.Body.Bytes(), &out); err != nil {
		t.Fatalf("parse: %v", err)
	}
	if got := out.Choices[0].Message.Content; got != "收到" {
		t.Fatalf("非流式 content=%q，期望 \"收到\"", got)
	}
}
