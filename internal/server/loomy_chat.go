package server

import (
	"context"
	"crypto/rand"
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"strings"
	"sync"
	"time"

	"unified-api-v2/internal/loominative"
	loomypkg "unified-api-v2/internal/loomy"
)

// LoomyProvider 是 loomy 的进程内 provider。
//
// 与 doubao/trae 的差别：loomy 没有独立进程，也没有它自己的鉴权层——账号
// cookie 由网关直接管理（loomy/accounts.json），所以这里只做「OpenAI 请求
// → 单 content → SSE 透传」的转换。
type LoomyProvider struct {
	client *loomypkg.Client
	convs  *loomypkg.ConversationStore
	// accountsPath 指向 loomy/accounts.json，每次请求读一次以支持热更新导入。
	accountsPath string

	// native 非 nil 时优先走桌面端原生网关（loomyad.xunfei.cn/api/v1）：
	// 原生收 messages[]、tools、图片、长上下文，无需压成单条 content。
	// nil 或原生调用失败时回退下面的 web 链路。
	native *loominative.Client
	// nativeAccount 是桌面 session 的脱敏标识，写进活动记录的账号列。
	nativeAccount string

	// mu/rr 保护轮询游标：多账号按顺序分流，避免总是压在一个号上。
	mu sync.Mutex
	rr int
}

// NewLoomyProvider 构造 provider。convsPath 为空时用默认位置。
func NewLoomyProvider(convsPath string) *LoomyProvider {
	if convsPath == "" {
		convsPath = "loomy/conversations.json"
	}
	return &LoomyProvider{
		client:       loomypkg.NewClient(""),
		convs:        loomypkg.NewConversationStore(convsPath, 6*time.Hour),
		accountsPath: loomyAccountsPath(),
	}
}

// Conversations 暴露会话存储（面板展示用）。
func (p *LoomyProvider) Conversations() *loomypkg.ConversationStore { return p.convs }

// EnableNative 启用桌面端原生网关链路。session 由 cmd/server 启动期探测，
// userid 只保留前 6 位用于面板账号列展示，避免完整账号出现在日志面板里。
func (p *LoomyProvider) EnableNative(s loominative.Session) {
	if s.Session == "" {
		return
	}
	account := "loomy-native"
	if len(s.UserID) >= 6 {
		account += ":" + s.UserID[:6]
	} else if s.UserID != "" {
		account += ":" + s.UserID
	}
	p.native = loominative.NewClient(s.Session, loominative.DefaultBaseURL)
	p.nativeAccount = account
}

type loomyChatRequest struct {
	Model    string             `json:"model"`
	Messages []loomypkg.Message `json:"messages"`
	Stream   bool               `json:"stream"`
}

// Chat 实现 /v1/chat/completions 的 loomy 分支。
func (p *LoomyProvider) Chat(w http.ResponseWriter, r *http.Request) {
	raw, err := io.ReadAll(io.LimitReader(r.Body, 8<<20))
	if err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_request", "读取请求体失败: "+err.Error())
		return
	}
	var req loomyChatRequest
	if err := json.Unmarshal(raw, &req); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "bad_request", "请求体不是合法 JSON: "+err.Error())
		return
	}
	if strings.TrimSpace(req.Model) == "" {
		writeOpenAIError(w, http.StatusBadRequest, "bad_request", "缺少 model")
		return
	}

	// 原生优先：桌面端 session 可用时直连 loomyad.xunfei.cn/api/v1。
	// 原生失败（鉴权过期、上游 5xx、业务码）在**未写出任何响应前**回退 web，
	// 保证调用方只看到一次成功响应；写出后不能再回退，只能收尾。
	if p.native != nil && p.tryNative(w, r, raw) {
		return
	}

	// 带图请求：解析阶段已把 image_url part 提取进 Messages[].Images。
	// 超上限截断（上游附件与会话绑定，多图按首张的 conversationId 归并）。
	var images []*loomypkg.ImageInput
	for _, m := range req.Messages {
		images = append(images, m.Images...)
	}
	if len(images) > maxImagesPerRequest {
		images = images[:maxImagesPerRequest]
	}

	// 会话键：网关已按请求头族统一生成并注入 X-Session-Id；缺失时用首条
	// 用户消息派生，保证同一对话能续上 conversationId。
	sess := strings.TrimSpace(r.Header.Get(HeaderSessionID))
	if sess == "" {
		sess = loomyLocalSessionKey(req.Messages)
	}

	// 多账号轮询 + 单次故障转移：账号级失败（凭证失效、瞬态过载）换下一个号
	// 重试一次，而不是整轮报错。conversationId 按账号分键，换号自然开新会话。
	tried := map[string]bool{}
	var accName, cookie, conv string
	var resp *http.Response
	var openErr error
	// hadAccount 必须单独记：pickAccount 在「唯一账号已被排除」时返回空串，
	// 若拿它当「有没有账号」的判据，就会把**上游调用失败**误报成
	// 「未导入账号」——用户明明是登录着的（面板能看到账号与积分）。
	hadAccount := false
	for attempt := 0; attempt <= 1; attempt++ {
		name, ck := p.pickAccount(tried)
		if ck == "" {
			break
		}
		hadAccount = true
		accName, cookie = name, ck
		openErr = nil // 换号重试必须清掉上一账号的失败，否则残留错误会被当成最终结果
		resp = nil
		// 面板「实时使用」的账号列：本次轮询实际选中的账号。
		// 换号重试时会再次写入，最终留下真正承接请求的那一个。
		if probe := accountProbeFrom(r.Context()); probe != nil {
			probe.set(accName)
		}
		// 同一账号内的 transient 重试：上游偶发 200+JSON（900000/Athena、
		// conversation_busy）时，换号无意义（往往只有一个号）、failover 也只是
		// 把 502 推给下一家。图片上传与多轮灌入都纳入整体重试。
		for retry := 0; retry <= loomyTransientMaxRetries; retry++ {
			if retry > 0 {
				time.Sleep(loomyTransientBackoff << (retry - 1))
			}
			resp, conv, openErr = p.openWithTurns(r.Context(), cookie, req.Model, sess, accName, req.Messages, images)
			if openErr == nil {
				break
			}
			if loomypkg.IsTransient(openErr) && retry < loomyTransientMaxRetries {
				log.Printf("loomy transient 重试（账号 %s，第 %d 次）：%v", accName, retry+1, openErr)
				continue
			}
			break
		}
		if openErr == nil {
			break
		}
		// 上游错误原文写入网关日志：此前 502 被 failover 吞掉，用户与运维都
		// 看不到究竟是 TPM 限流、Athena 还是 cookie 失效，无法定位。
		log.Printf("loomy 上游调用失败（账号 %s）：%v", accName, openErr)
		tried[accName] = true
	}
	if !hadAccount {
		writeOpenAIError(w, http.StatusServiceUnavailable, "loomy_not_logged_in",
			"未导入 Loomy 账号：面板 → 账号 → Loomy ▾ → 导入本机 Loomy")
		return
	}
	if openErr != nil {
		// 有账号但调用失败：把上游原因原样说出来（模型 id 不对、cookie 失效、
		// 额度用尽都在这条），不要再指向「没登录」。
		writeOpenAIError(w, http.StatusBadGateway, "loomy_upstream",
			"Loomy 上游调用失败（账号 "+accName+"）："+openErr.Error())
		return
	}
	defer resp.Body.Close()

	if req.Stream {
		p.stream(w, resp.Body, sess, req.Model, accName, conv)
		return
	}
	p.nonStream(w, resp.Body, sess, req.Model, accName, conv)
}

// tryNative 尝试走桌面端原生网关。返回 true 表示响应已完整写出（含失败响应），
// 调用方应直接返回；返回 false 表示未写出任何字节，调用方应回退 web 链路。
//
// 关键约束：一旦写了状态码/响应头就不能再回退，所以所有可回退的判断
// （网络错误、上游状态码、业务码）都在写响应之前完成。
func (p *LoomyProvider) tryNative(w http.ResponseWriter, r *http.Request, raw []byte) bool {
	resp, err := p.native.Chat(r.Context(), raw)
	if err != nil {
		log.Printf("loomy 原生网关不可用，回退 web 链路：%v", err)
		return false
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 2048))
		log.Printf("loomy 原生网关 HTTP %d，回退 web 链路：%s", resp.StatusCode, body)
		return false
	}

	// 原生链路的账号标识：桌面 session 对应的 userid（脱敏，只留前 6 位）。
	if probe := accountProbeFrom(r.Context()); probe != nil {
		probe.set(p.nativeAccount)
	}

	ct := resp.Header.Get("Content-Type")
	for k, vs := range resp.Header {
		// Content-Length 必须丢弃：分发层会把响应里的 model 改写成客户端别名，
		// 长度随之变化（实测 deepseek-v4-flash-1017 → deepseek-v4-flash-loomy +5 字节）。
		// 透传原值会让 Go server 按旧长度截断，客户端拿到「有 Content-Length、body 0 字节」。
		// 去掉后由 net/http 按实际写出字节自动设值。
		if isHopByHop(k) || strings.EqualFold(k, "Content-Length") {
			continue
		}
		for _, v := range vs {
			w.Header().Add(k, v)
		}
	}
	if ct == "" {
		w.Header().Set("Content-Type", "application/json")
	}
	w.WriteHeader(resp.StatusCode)
	flushCopy(w, resp.Body)
	return true
}

// openWithTurns 向 Loomy 发起一次完整请求；超长 content 时在同一
// conversationId 内分多轮灌入，最后一段才带真实指令（与图片附件）。
//
// 实证依据（2026-11-25 直接对上游）：单条 54KB 即 422
// INVALID_MESSAGE_TOO_LARGE，但同一会话分两条 24KB（累计 48KB）均 200，
// 且模型能答出首轮记下的数字——限制在单条消息，不在会话上下文。
//
// 返回的 resp 是**最终一轮**的流，交由 stream/nonStream 输出给客户端；
// 前置轮次在此函数内完整消费并关闭，只保留 conversationId。
func (p *LoomyProvider) openWithTurns(ctx context.Context, cookie, model, sess, accName string, msgs []loomypkg.Message, images []*loomypkg.ImageInput) (*http.Response, string, error) {
	conv := p.convs.Get(sess, model, accName)
	full := loomypkg.BuildContentFull(msgs, conv != "")
	budget := loomypkg.MaxMessageBytes - loomyChunkPrefixReserve
	chunks := loomypkg.SplitContent(full, budget)

	if len(chunks) > loomyMaxTurns {
		log.Printf("loomy 上下文 %d 字节超过 %d 轮上限，回退到单条裁剪：account=%s",
			len(full), loomyMaxTurns, accName)
		return p.openSingle(ctx, cookie, model, accName, msgs, images, conv)
	}
	if len(chunks) <= 1 {
		return p.openSingle(ctx, cookie, model, accName, msgs, images, conv)
	}

	// 图片先上传：上传端点会新建 conversationId，必须让后续所有轮次都
	// 落在这个会话里，最后一轮再以 file_ref 携带附件。
	var ups []*loomypkg.UploadResult
	if len(images) > 0 {
		var err error
		ups, err = uploadAll(ctx, p.client, cookie, images)
		if err != nil {
			return nil, conv, fmt.Errorf("图片上传失败: %w", err)
		}
		conv = ups[0].ConversationID
	}

	total := len(chunks)
	for i, chunk := range chunks {
		var prefix string
		if i == total-1 {
			prefix = fmt.Sprintf("【长消息第 %d/%d 段，请结合前面全部背景资料，严格执行下面的当前用户消息】\n\n", i+1, total)
		} else {
			prefix = fmt.Sprintf("【长消息第 %d/%d 段，属于背景资料，请先记住，不要回答，等待后续指令】\n\n", i+1, total)
		}
		var content any = prefix + chunk
		if i == total-1 && len(ups) > 0 {
			content = loomypkg.ContentParts(prefix+chunk, ups)
		}
		resp, err := p.client.Open(ctx, loomypkg.Request{
			ConversationID: conv,
			MessageID:      loomypkg.NewMessageID(),
			Model:          model,
			Content:        content,
		}, cookie)
		if err != nil {
			return nil, conv, err
		}
		if i == total-1 {
			return resp, conv, nil
		}

		// 前置轮次必须完整消费，确认上游已处理完再发下一段；同时提取
		// conversationId，否则后续轮次会各开新会话，上下文就断了。
		next := conv
		err = loomypkg.ReadEvents(resp.Body, func(ev loomypkg.Event) error {
			if ev.ConversationID != "" {
				next = ev.ConversationID
			}
			return nil
		})
		_ = resp.Body.Close()
		if err != nil {
			return nil, conv, fmt.Errorf("背景资料第 %d/%d 轮读取失败: %w", i+1, total, err)
		}
		if next == "" {
			return nil, conv, fmt.Errorf("背景资料第 %d/%d 轮未返回 conversationId，无法继续灌入", i+1, total)
		}
		conv = next
		p.convs.Set(sess, model, accName, conv)
	}
	return nil, conv, fmt.Errorf("多轮灌入未产生最终响应")
}

// openSingle 是单条（未超限或超限兜底）路径：保留原有的有损裁剪语义，
// 供多轮不可用的极端场景使用。
func (p *LoomyProvider) openSingle(ctx context.Context, cookie, model, accName string, msgs []loomypkg.Message, images []*loomypkg.ImageInput, conv string) (*http.Response, string, error) {
	var content any = loomypkg.BuildContent(msgs, conv != "")
	if len(images) > 0 {
		ups, err := uploadAll(ctx, p.client, cookie, images)
		if err != nil {
			return nil, conv, fmt.Errorf("图片上传失败: %w", err)
		}
		conv = ups[0].ConversationID
		content = loomypkg.ContentParts(loomypkg.BuildContent(msgs, false), ups)
	}
	resp, err := p.client.Open(ctx, loomypkg.Request{
		ConversationID: conv,
		MessageID:      loomypkg.NewMessageID(),
		Model:          model,
		Content:        content,
	}, cookie)
	return resp, conv, err
}

// stream 把上游 SSE 转成 OpenAI SSE 写给客户端。
//
// 上游本身就是 OpenAI 格式，所以只做三件事：过滤空 delta、记录
// conversationId、补 [DONE]。
func (p *LoomyProvider) stream(w http.ResponseWriter, body io.Reader, sess, model, account, conv string) {
	flusher, ok := w.(http.Flusher)
	if !ok {
		writeOpenAIError(w, http.StatusInternalServerError, "no_flusher", "响应不支持流式")
		return
	}
	w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
	w.WriteHeader(http.StatusOK)

	id := "chatcmpl-" + randomID()
	created := time.Now().Unix()
	roleSent := false
	wrote := false

	writeChunk := func(delta map[string]any, finish any) {
		payload := map[string]any{
			"id": id, "object": "chat.completion.chunk", "created": created,
			"model":   model,
			"choices": []map[string]any{{"index": 0, "delta": delta, "finish_reason": finish}},
		}
		b, _ := json.Marshal(payload)
		fmt.Fprintf(w, "data: %s\n\n", b)
		flusher.Flush()
	}

	err := loomypkg.ReadEvents(body, func(ev loomypkg.Event) error {
		if ev.ConversationID != "" && ev.ConversationID != conv {
			conv = ev.ConversationID
			p.convs.Set(sess, model, account, conv)
		}
		if !roleSent {
			writeChunk(map[string]any{"role": "assistant"}, nil)
			roleSent = true
		}
		if ev.Delta != "" {
			writeChunk(map[string]any{"content": ev.Delta}, nil)
			wrote = true
		}
		if ev.FinishReason != "" {
			writeChunk(map[string]any{}, ev.FinishReason)
		}
		return nil
	})
	if err != nil && !wrote {
		// 一个字节都没发出去时可以改用错误响应；已发就只能在流里收尾。
		writeChunk(map[string]any{"content": "[上游中断] " + err.Error()}, nil)
	}
	fmt.Fprint(w, "data: [DONE]\n\n")
	flusher.Flush()
}

// nonStream 聚合所有增量，返回一个 chat.completion。
func (p *LoomyProvider) nonStream(w http.ResponseWriter, body io.Reader, sess, model, account, conv string) {
	var sb strings.Builder
	finish := "stop"
	err := loomypkg.ReadEvents(body, func(ev loomypkg.Event) error {
		if ev.ConversationID != "" && ev.ConversationID != conv {
			conv = ev.ConversationID
			p.convs.Set(sess, model, account, conv)
		}
		sb.WriteString(ev.Delta)
		if ev.FinishReason != "" {
			finish = ev.FinishReason
		}
		return nil
	})
	if err != nil && sb.Len() == 0 {
		writeOpenAIError(w, http.StatusBadGateway, "loomy_stream", err.Error())
		return
	}
	panelJSON(w, http.StatusOK, map[string]any{
		"id":      "chatcmpl-" + randomID(),
		"object":  "chat.completion",
		"created": time.Now().Unix(),
		"model":   model,
		"choices": []map[string]any{{
			"index":         0,
			"message":       map[string]any{"role": "assistant", "content": sb.String()},
			"finish_reason": finish,
		}},
	})
}

// pickAccount 轮询取一个可用账号；exclude 用于故障转移时跳过已失败的号。
// 返回空表示没有可用账号（未导入或全部被排除）。
func (p *LoomyProvider) pickAccount(exclude map[string]bool) (name, cookie string) {
	f := loadLoomyAccountsAt(p.accountsPath)
	if len(f.Accounts) == 0 {
		return "", ""
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	for i := 0; i < len(f.Accounts); i++ {
		idx := (p.rr + i) % len(f.Accounts)
		a := f.Accounts[idx]
		if exclude[a.Name] || strings.TrimSpace(a.Cookie) == "" {
			continue
		}
		p.rr = (idx + 1) % len(f.Accounts)
		return a.Name, a.Cookie
	}
	return "", ""
}

// maxImagesPerRequest 单请求图片上限。上游按 conversationId 挂附件，多图
// 归并到首张上传返回的会话；量级对齐前端常见的多图发送场景。
const maxImagesPerRequest = 4

// loomyChunkPrefixReserve 给每轮的「背景资料 / 最终指令」前缀预留字节数。
// 前缀含中文（每字 3 字节），按 256 预留后单轮 content 一定低于上游 32KB。
const loomyChunkPrefixReserve = 256

// loomyMaxTurns 单次请求最多灌入的轮数。8 × 30KB ≈ 240KB 上下文；再多就
// 回退到单条有损裁剪，避免把一次请求放大成几十次上游调用（积分与延迟）。
const loomyMaxTurns = 8

// transient 重试预算：同账号内最多 2 次，退避 100ms / 200ms。
// 只针对上游明确标记的可重试信号（Athena/900000/conversation_busy 等），
// 认证失效、额度耗尽、参数错误不走重试，避免放大无效请求。
const loomyTransientMaxRetries = 2
const loomyTransientBackoff = 100 * time.Millisecond

// uploadAll 依次上传图片；任一失败整体报错（failover 换号时整批重传）。
func uploadAll(ctx context.Context, c *loomypkg.Client, cookie string, imgs []*loomypkg.ImageInput) ([]*loomypkg.UploadResult, error) {
	ups := make([]*loomypkg.UploadResult, 0, len(imgs))
	for _, img := range imgs {
		u, err := c.UploadImage(ctx, cookie, img)
		if err != nil {
			return nil, err
		}
		ups = append(ups, u)
	}
	return ups, nil
}

// loomyLocalSessionKey 在没有 X-Session-Id 时，用首条用户消息派生会话键。
func loomyLocalSessionKey(msgs []loomypkg.Message) string {
	for _, m := range msgs {
		text := m.Content.String()
		if m.Role == "user" && strings.TrimSpace(text) != "" {
			sum := sha1.Sum([]byte(text))
			return "local-" + hex.EncodeToString(sum[:8])
		}
	}
	return "local-default"
}

// randomID 生成短随机串（日志关联用）。
func randomID() string {
	var b [8]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}
