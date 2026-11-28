// 中转站失败原因「可诊断性」的回归测试（Validation-First）。
//
// 遗留问题（用户要求修）：`woken` 站点 last_err 只剩
//   `{"error":{"code":"model_not_found","message":"你启用的线路 GPT 标准,国产模型,...
// 截断在 120 字符处，最关键的后半句（到底哪个模型不存在、该线路下有哪些模型）
// 全被切掉，用户无法据此判断该改成什么模型名。
//
// 判据：
//  1. 面板读到的错误必须包含上游的 message 正文（不是只剩 code）；
//  2. 长错误不能被硬切成半截 JSON —— 要么完整保留，要么给出可读摘要；
//  3. 恢复健康（NoteSuccess）时必须清掉旧错误，否则「已修复」的状态里
//     仍留着历史报错，误导下一个排查的人（本轮 woken 就是这种情况）。
package relay

import (
	"strings"
	"testing"
)

// 长错误：必须能读到 message 里的关键信息（模型名 / 线路名）。
func TestNoteFailKeepsDiagnosableMessage(t *testing.T) {
	p := quotaPool(t)
	fp := fingerprint("sk-1111111111111111")

	// 真实形态：new-api 把长文案塞在 error.message 里
	longMsg := `{"error":{"code":"model_not_found","message":"你启用的线路 GPT 标准,国产模型,GPT 生图,GPT 旗舰,GPT 特惠,Gemini 标准,Gemini 旗舰,Claude 特惠 下模型 deepseek-v4.1-flash 不存在，请到站点后台启用对应线路或将本 key 的分组切换到包含该模型的线路"}}`
	p.NoteFail(fp, FailTransient, longMsg)

	got := lastErrOf(p, fp)
	if got == "" {
		t.Fatal("last_err 为空，用户无从排查")
	}
	// 关键：要么完整保留，要么至少能读出「哪个模型」与「怎么办」
	if !strings.Contains(got, "deepseek-v4.1-flash") {
		t.Errorf("last_err 丢失了模型名，用户不知道该改什么: %q", got)
	}
	if strings.Contains(got, "…") && !strings.Contains(got, "线路") {
		t.Errorf("last_err 被截断且丢掉了解法（线路），只剩半截: %q", got)
	}
}

// 成功之后必须清干净旧错误，不能留历史报错。
func TestNoteSuccessClearsStaleError(t *testing.T) {
	p := quotaPool(t)
	fp := fingerprint("sk-1111111111111111")
	p.NoteFail(fp, FailTransient, `{"error":{"code":"model_not_found","message":"旧错"}}`)
	p.NoteSuccess(fp)
	if got := lastErrOf(p, fp); got != "" {
		t.Errorf("成功后仍留着旧错误 %q —— 会让「已恢复」看起来仍在报错", got)
	}
}

// 短错误原样保留，不加省略号。
func TestNoteFailShortErrorVerbatim(t *testing.T) {
	p := quotaPool(t)
	fp := fingerprint("sk-1111111111111111")
	p.NoteFail(fp, FailAuth, "401 无效的令牌")
	if got := lastErrOf(p, fp); got != "401 无效的令牌" {
		t.Errorf("短错误被改动: %q", got)
	}
}

// lastErrOf 从 Status() 读某把 key 的 last_err —— 走的就是面板读的那条路，
// 保证断言的是用户真正看到的东西。
func lastErrOf(p *Pool, fp string) string {
	for _, e := range p.Status() {
		keys, _ := e["keys"].([]map[string]any)
		for _, k := range keys {
			if k["fingerprint"] == fp {
				s, _ := k["last_err"].(string)
				return s
			}
		}
	}
	return ""
}

// 面板必须能区分「欠费冷却」与「key 失效冷却」：处理方式完全不同
// （前者充值后自愈，后者必须换 key）。只给「冷却中」等于把两者混为一谈。
func TestStatusExposesCoolKind(t *testing.T) {
	p := quotaPool(t)
	quotaFp := fingerprint("sk-1111111111111111")
	authFp := fingerprint("sk-2222222222222222")
	p.NoteFail(quotaFp, FailQuota, `{"error":{"message":"用户额度不足"}}`)
	p.NoteFail(authFp, FailAuth, "401 无效的令牌")

	got := map[string]string{}
	for _, e := range p.Status() {
		keys, _ := e["keys"].([]map[string]any)
		for _, k := range keys {
			if fp, _ := k["fingerprint"].(string); fp != "" {
				got[fp], _ = k["cool_kind"].(string)
			}
		}
	}
	if got[quotaFp] != string(FailQuota) {
		t.Errorf("欠费冷却的 cool_kind=%q，want %q", got[quotaFp], FailQuota)
	}
	if got[authFp] != string(FailAuth) {
		t.Errorf("key 失效冷却的 cool_kind=%q，want %q", got[authFp], FailAuth)
	}
}
