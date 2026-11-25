package doubaoprotocol

import (
	"io"
	"strings"
	"testing"
)

type toolEvent struct {
	summary   string
	operation string
	result    string
	exitCode  int
	finish    bool
}

// recordingSink 记录 Pump 回调，用于验证 10019 file_operation_block 不再被丢弃。
type recordingSink struct {
	texts []string
	tools []toolEvent
}

func (s *recordingSink) OnText(t string)               { s.texts = append(s.texts, t) }
func (s *recordingSink) OnReasoning(string)            {}
func (s *recordingSink) OnConversation(string, string) {}
func (s *recordingSink) OnFinish(int, string)          {}
func (s *recordingSink) OnTool(summary, operation, result string, exitCode int, finish bool) {
	s.tools = append(s.tools, toolEvent{summary, operation, result, exitCode, finish})
}

// activitySink 测试实现：分别统计心跳与 STREAM_CHUNK 活跃信号。
type activityRecordingSink struct {
	recordingSink
	heartbeats int
	activities int
}

func (s *activityRecordingSink) OnHeartbeat() { s.heartbeats++ }
func (s *activityRecordingSink) OnActivity()  { s.activities++ }

// TestPumpHeartbeatVsActivity 锁定：心跳只触发 OnHeartbeat，STREAM_CHUNK 只触发
// OnActivity。stall 检测依赖这个区分——心跳不算进展，chunk 算。
func TestPumpHeartbeatVsActivity(t *testing.T) {
	const stream = `event: SSE_HEARTBEAT
data: 1

event: STREAM_CHUNK
data: {"patch_op":[{"patch_value":{"content_block":[{"block_type":10024,"content":{"generic_tool_block":{"status":4,"tool_name":"search_memory"}}}]}}]}

event: SSE_HEARTBEAT
data: 2

`
	var s activityRecordingSink
	if err := Pump(strings.NewReader(stream), &s); err != nil && err != io.EOF {
		t.Fatalf("Pump: %v", err)
	}
	if s.heartbeats != 2 || s.activities != 1 {
		t.Fatalf("heartbeats=%d activities=%d，期望 2/1", s.heartbeats, s.activities)
	}
}

// TestPumpFileOperationBlock 锁定：10019 的 summary 与 display_content 必须回调 OnTool。
// 同一 block_id 重复推送相同内容时只回调一次（实抓一帧内会出现多次）。
func TestPumpFileOperationBlock(t *testing.T) {
	const inProgress = `event: STREAM_CHUNK
data: {"patch_op":[{"patch_type":1,"patch_value":{"content_block":[{"block_type":10019,"block_id":"b1","content":{"file_operation_block":{"operation_type":1,"header":{"summary":"继续处理任务中"},"scene":1}},"is_finish":false}]}}]}

`
	const finished = `event: STREAM_CHUNK
data: {"patch_op":[{"patch_type":1,"patch_value":{"content_block":[{"block_type":10019,"block_id":"b1","content":{"file_operation_block":{"operation_type":1,"file_type":"shell","header":{"summary":"继续处理任务"},"scene":1,"display_content":{"operation":"Get-Location","result":"C:\\tmp\r\n","exit_code":0}}},"is_finish":true}]}}]}

`
	stream := inProgress + inProgress + finished + finished
	var s recordingSink
	if err := Pump(strings.NewReader(stream), &s); err != nil && err != io.EOF {
		t.Fatalf("Pump: %v", err)
	}
	if len(s.tools) != 2 {
		t.Fatalf("OnTool 调用 %d 次，期望 2（进行中 + 完成态，各去重一次）：%+v", len(s.tools), s.tools)
	}
	if s.tools[0].summary != "继续处理任务中" || s.tools[0].finish {
		t.Fatalf("第 1 个工具事件错：%+v", s.tools[0])
	}
	last := s.tools[1]
	if !last.finish || last.summary != "继续处理任务" || last.operation != "Get-Location" ||
		last.exitCode != 0 || !strings.Contains(last.result, `C:\tmp`) {
		t.Fatalf("完成态工具事件字段错：%+v", last)
	}
}
