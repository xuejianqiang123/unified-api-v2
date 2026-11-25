package dbserver

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// fakeDoubaoTool 复刻实抓中的 10019 file_operation_block 序列：
// 进行中帧（只有 summary，重复推送多次）→ 完成帧（带 operation/result/exit_code）。
type fakeDoubaoTool struct{ srv *httptest.Server }

func newFakeDoubaoTool(t *testing.T) *fakeDoubaoTool {
	f := &fakeDoubaoTool{}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		frames := []string{
			`event: SSE_ACK` + "\n" + `data: {"ack_client_meta":{"conversation_id":"c-tool","section_id":"s-tool"}}` + "\n\n",
			`event: STREAM_CHUNK` + "\n" + `data: {"patch_op":[{"patch_value":{"content_block":[{"block_type":10019,"block_id":"b1","content":{"file_operation_block":{"header":{"summary":"继续处理任务中"},"scene":1}},"is_finish":false}]}}]}` + "\n\n",
			`event: STREAM_CHUNK` + "\n" + `data: {"patch_op":[{"patch_value":{"content_block":[{"block_type":10019,"block_id":"b1","content":{"file_operation_block":{"header":{"summary":"继续处理任务中"},"scene":1}},"is_finish":false}]}}]}` + "\n\n",
			`event: STREAM_CHUNK` + "\n" + `data: {"patch_op":[{"patch_value":{"content_block":[{"block_type":10019,"block_id":"b1","content":{"file_operation_block":{"file_type":"shell","header":{"summary":"继续处理任务"},"display_content":{"operation":"Get-Location","result":"C:\\tmp\r\n","exit_code":0}}},"is_finish":true}]}}]}` + "\n\n",
			`event: CHUNK_DELTA` + "\n" + `data: {"text":"完成。"}` + "\n\n",
			`event: SSE_REPLY_END` + "\n" + `data: {"end_type":1,"msg_finish_attr":{"brief":"完成。"}}` + "\n\n",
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

// TestToolEventsVisibleToClient 锁定：工具事件必须以 [工具] 前缀的 content 增量发给客户端，
// 且重复推送只出现一次；正文内容本身不能被工具文本污染。
func TestToolEventsVisibleToClient(t *testing.T) {
	f := newFakeDoubaoTool(t)
	s := newTestServer(t, f.srv.URL)

	rec := post(t, s, `{"model":"deepseek","stream":true,"messages":[{"role":"user","content":"跑一下"}]}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("code=%d body=%s", rec.Code, rec.Body.String())
	}
	body := rec.Body.String()

	if n := strings.Count(body, "继续处理任务中"); n != 1 {
		t.Fatalf("进行中事件应只出现 1 次，实际 %d 次：\n%s", n, body)
	}
	for _, want := range []string{
		`"content":"[工具] 继续处理任务中"`,
		`"content":"[工具] 继续处理任务 · Get-Location → exit=0"`,
		`"content":"C:\\tmp"`,
		`"content":"完成。"`,
	} {
		if !strings.Contains(body, want) {
			t.Fatalf("缺少 %s\n%s", want, body)
		}
	}

	// 非流式：工具文本应进入 content，且不影响 DONE 收尾。
	rec2 := post(t, s, `{"model":"deepseek","messages":[{"role":"user","content":"跑一下"}]}`)
	if rec2.Code != http.StatusOK {
		t.Fatalf("nonstream code=%d", rec2.Code)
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
	got := out.Choices[0].Message.Content
	if !strings.Contains(got, "[工具] 继续处理任务中") || !strings.Contains(got, "Get-Location") {
		t.Fatalf("非流式 content 缺工具事件：%s", got)
	}
}
