package relay

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"time"
)

const (
	relayMaxBody    = 32 << 20 // 32 MiB，与网关其它入口同级
	relayHeaderTO   = 3 * time.Minute
	relayIdleTO     = 10 * time.Minute
	relayErrBodyCap = 4 << 10 // 失败响应只读前 4KB 做分类
)

// Client relay provider 的 OpenAI 兼容反代客户端。
// Chat 可作为 ProviderEntry.Chat 注入统一网关的 provider 注册表。
type Client struct {
	pool *Pool
	http *http.Client
}

// NewClient 构造客户端。pool 为 nil 时 Chat 直接回 503。
func NewClient(pool *Pool) *Client {
	return &Client{
		pool: pool,
		http: &http.Client{
			Transport: &http.Transport{
				ResponseHeaderTimeout: relayHeaderTO,
				IdleConnTimeout:       relayIdleTO,
				MaxIdleConnsPerHost:   16,
			},
		},
	}
}

// Pool 暴露底层池（面板管理与健康展示用）。
func (c *Client) Pool() *Pool { return c.pool }

// applyModelMap 按站点的 model_map 改写请求体顶层 model 字段。
// model_map 为空或未命中时原样返回。用 RawMessage 保留其它字段精度。
func applyModelMap(body []byte, mp map[string]string) ([]byte, error) {
	if len(mp) == 0 {
		return body, nil
	}
	var obj map[string]json.RawMessage
	if err := json.Unmarshal(body, &obj); err != nil {
		return nil, err
	}
	var model string
	if raw, ok := obj["model"]; ok {
		_ = json.Unmarshal(raw, &model)
	}
	if target, ok := mp[model]; ok && target != "" {
		v, err := json.Marshal(target)
		if err != nil {
			return nil, err
		}
		obj["model"] = v
		return json.Marshal(obj)
	}
	return body, nil
}

// classifyResponse 按 HTTP 状态与错误正文判断失败类别。
func classifyResponse(status int, errBody []byte) FailKind {
	switch {
	case status == http.StatusUnauthorized || status == http.StatusForbidden:
		return FailAuth
	case status == http.StatusTooManyRequests:
		return FailRate
	case status == http.StatusPaymentRequired:
		return FailQuota
	}
	lower := strings.ToLower(string(errBody))
	for _, kw := range []string{"insufficient_quota", "quota", "balance", "余额", "额度", "exhausted", "credit"} {
		if strings.Contains(lower, kw) {
			return FailQuota
		}
	}
	if status >= 500 {
		return FailTransient
	}
	return FailTransient
}

// nonRetryable 判断是否是「请求本身有问题」——换 key 也无用，立即止损交回上层。
// 400/404/422 属于此类；ants 这类中转站对未知模型也常回 400。
func nonRetryable(status int) bool {
	return status == http.StatusBadRequest || status == http.StatusNotFound ||
		status == http.StatusUnprocessableEntity
}

// Chat 处理聊天请求：内部按 key 轮换重试，只对「最终成功」或「最终失败」写一次 w。
//
// 与统一网关 streamCaptureWriter 的协作：
//   - 成功（2xx）：把响应头与流式 body 写进 w，外层捕获器首字节即提交、实时透传；
//   - 失败（全部 key 耗尽）：把最后一次失败响应写进 w，外层捕获器对 4xx/5xx 不提交，
//     交给 provider 级 failover 切下一家（如 workbuddy）。
//
// 因此 relay 内部换 key 对上游分发层完全透明。
func (c *Client) Chat(w http.ResponseWriter, r *http.Request) {
	if c.pool == nil {
		writeRelayError(w, http.StatusServiceUnavailable, "relay_unavailable", "relay 号池未接线")
		return
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, relayMaxBody))
	if err != nil {
		writeRelayError(w, http.StatusBadRequest, "bad_request", "读取请求体失败: "+err.Error())
		return
	}

	attempts := 0
	var lastStatus int
	var lastHeader http.Header
	var lastBody []byte
	var lastFp string
	maxAttempts := c.pool.opts.MaxAttempts

	for attempts < maxAttempts {
		lease, ok := c.pool.Pick()
		if !ok {
			break
		}
		attempts++

		upBody, err := applyModelMap(body, lease.ModelMap)
		if err != nil {
			c.pool.NoteFail(lease.Fp, FailTransient, "model_map 改写失败: "+err.Error())
			continue
		}
		upURL, err := chatCompletionsURL(lease.BaseURL)
		if err != nil {
			c.pool.NoteFail(lease.Fp, FailTransient, "base_url 非法: "+err.Error())
			continue
		}
		req, err := http.NewRequestWithContext(r.Context(), http.MethodPost, upURL, bytes.NewReader(upBody))
		if err != nil {
			c.pool.NoteFail(lease.Fp, FailTransient, err.Error())
			continue
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", r.Header.Get("Accept"))
		req.Header.Set("Authorization", "Bearer "+lease.Key)

		resp, err := c.http.Do(req)
		if err != nil {
			if r.Context().Err() != nil {
				return // 客户端断开，不再重试
			}
			c.pool.NoteFail(lease.Fp, FailTransient, err.Error())
			continue
		}

		if resp.StatusCode >= 200 && resp.StatusCode < 300 {
			// JSON 响应（非流式）：先攒完判空壳，假成功也换 key；
			// SSE/其它：首字节即透传，与外层 streamCaptureWriter 语义一致。
			ct := strings.ToLower(resp.Header.Get("Content-Type"))
			if strings.Contains(ct, "application/json") {
				full, _ := io.ReadAll(io.LimitReader(resp.Body, relayMaxBody))
				resp.Body.Close()
				if relayEmptyCompletion(full) {
					c.pool.NoteFail(lease.Fp, FailTransient, "200 空 choices（假成功）")
					lastStatus, lastHeader, lastBody, lastFp = resp.StatusCode, resp.Header.Clone(), full, lease.Fp
					continue
				}
				c.pool.NoteSuccess(lease.Fp)
				for k, vals := range resp.Header {
					if isHopByHopRelay(k) || isBodyDerivedRelay(k) {
						continue
					}
					for _, v := range vals {
						w.Header().Add(k, v)
					}
				}
				// body 已在内存重组，长度/编码头必须按实际写出内容重新生成：
				// 上游 Content-Length 可能含 gzip 压缩前后差异或多级反代残留，
				// 透传会让客户端等待不存在的字节直到超时（2026-11-27 实测）。
				// 不设 Content-Length，由 net/http 按 w.Write(full) 的实际字节数生成。
				w.Header().Set("X-Relay-Key", lease.Fp)
				w.WriteHeader(resp.StatusCode)
				_, _ = w.Write(full)
				return
			}
			c.pool.NoteSuccess(lease.Fp)
			for k, vals := range resp.Header {
				// 流式 body 逐块写出，声明长度同样不可信；Go http.Client 已按
				// 自动解压后的内容处理编码头，透传会误导下游二次解压。
				if isHopByHopRelay(k) || isBodyDerivedRelay(k) {
					continue
				}
				for _, v := range vals {
					w.Header().Add(k, v)
				}
			}
			w.Header().Set("X-Relay-Key", lease.Fp)
			w.WriteHeader(resp.StatusCode)
			flushCopyRelay(w, resp.Body)
			resp.Body.Close()
			return
		}

		// 失败：读一点错误正文做分类，然后冷却这把 key 换下一把。
		errBody, _ := io.ReadAll(io.LimitReader(resp.Body, relayErrBodyCap))
		lastStatus, lastHeader, lastBody, lastFp = resp.StatusCode, resp.Header.Clone(), errBody, lease.Fp
		resp.Body.Close()
		kind := classifyResponse(resp.StatusCode, errBody)
		if nonRetryable(resp.StatusCode) {
			// 参数/模型问题：不罚 key，立即把最终失败写回，避免白烧其它 key。
			// sticky 模式下仍推进游标，防止后续请求反复撞同一家不支持该模型的站点。
			c.pool.NoteNonRetryable(lease.Fp)
			// 指纹头让分发层日志能标出是哪把 key 被上游拒绝（成功分支也已写此头）。
			writeRelayResponse(w, lastStatus, lastHeader, lastBody, "", lease.Fp)
			return
		}
		c.pool.NoteFail(lease.Fp, kind, string(errBody))
	}

	// 全部 key 耗尽（或无健康 key）：把最后一次失败写回，让外层 provider failover 接手。
	if lastStatus == 0 {
		writeRelayError(w, http.StatusServiceUnavailable, "relay_exhausted",
			"relay 无健康 key：请检查站点的 key 是否全部失效或被冷却")
		return
	}
	writeRelayResponse(w, lastStatus, lastHeader, lastBody, "", lastFp)
}

// TestKey 面板「测试」用：用指定 key 发一个最小 chat 请求，返回状态码与摘要。
// 不经过轮换，不改 seq；结果仍回写健康态（让面板即时看到 key 是否有效）。
func (c *Client) TestKey(ctx context.Context, fp string, model string) (int, string) {
	lease, ok := c.pool.KeyForTest(fp)
	if !ok {
		return http.StatusNotFound, "key 不存在"
	}
	if model == "" {
		model = "deepseek-v4-flash"
	}
	payload := []byte(`{"model":"` + model + `","messages":[{"role":"user","content":"ping"}],"max_tokens":1,"stream":false}`)
	payload, err := applyModelMap(payload, lease.ModelMap)
	if err != nil {
		return http.StatusBadRequest, "model_map 改写失败: " + err.Error()
	}
	upURL, err := chatCompletionsURL(lease.BaseURL)
	if err != nil {
		return http.StatusBadRequest, "base_url 非法: " + err.Error()
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, upURL, bytes.NewReader(payload))
	if err != nil {
		return http.StatusBadRequest, err.Error()
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+lease.Key)
	resp, err := c.http.Do(req)
	if err != nil {
		c.pool.NoteFail(fp, FailTransient, err.Error())
		return http.StatusBadGateway, "上游不可达: " + err.Error()
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode >= 200 && resp.StatusCode < 300 {
		c.pool.NoteSuccess(fp)
		return resp.StatusCode, "OK"
	}
	c.pool.NoteFail(fp, classifyResponse(resp.StatusCode, raw), string(raw))
	// 与 last_err 用同一套摘要：面板「测试」看到的文案要和落盘的错误一致，
	// 否则用户按测试结果去站点改配置、却和 last_err 对不上。
	return resp.StatusCode, summarizeUpstreamErr(string(raw), 240)
}

// writeRelayResponse 把上游失败响应原样写回（脱敏：不透传可能含 key 的头）。
func writeRelayResponse(w http.ResponseWriter, status int, hdr http.Header, body []byte, extra, fp string) {
	for k, vals := range hdr {
		// 错误正文被 relayErrBodyCap 截断后写出，长度必然与上游声明不同；
		// 沿用 r39 的同口径：丢弃 body 派生头，由 net/http 按实际 body 生成。
		if isHopByHopRelay(k) || isBodyDerivedRelay(k) || strings.EqualFold(k, "Authorization") {
			continue
		}
		for _, v := range vals {
			w.Header().Add(k, v)
		}
	}
	if extra != "" {
		w.Header().Set("X-Relay-Note", extra)
	}
	if fp != "" {
		w.Header().Set("X-Relay-Key", fp)
	}
	w.WriteHeader(status)
	_, _ = w.Write(body)
}

// relayEmptyCompletion 判断 200 JSON 是否为空壳（choices 缺失/空数组）。
// 解析失败或含 data 字段（非 chat 响应）时不判空，宁可放过可疑响应，避免误切。
func relayEmptyCompletion(body []byte) bool {
	if len(bytes.TrimSpace(body)) == 0 {
		return true
	}
	var probe struct {
		Choices *[]json.RawMessage `json:"choices"`
		Data    *json.RawMessage   `json:"data"`
	}
	if err := json.Unmarshal(body, &probe); err != nil {
		return false
	}
	if probe.Data != nil {
		return false
	}
	if probe.Choices == nil {
		return true
	}
	return len(*probe.Choices) == 0
}

func writeRelayError(w http.ResponseWriter, status int, code, msg string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	raw, _ := json.Marshal(map[string]any{
		"error": map[string]any{"message": msg, "type": "relay_error", "code": code},
	})
	_, _ = w.Write(raw)
}

func isHopByHopRelay(k string) bool {
	switch http.CanonicalHeaderKey(k) {
	case "Connection", "Keep-Alive", "Proxy-Authenticate", "Proxy-Authorization",
		"Te", "Trailer", "Transfer-Encoding", "Upgrade", "Authorization":
		return true
	}
	return false
}

// isBodyDerivedRelay body 重组时必须丢弃的上游头：
//   - Content-Length：字节数可能变化（gzip 解压 / 多级反代残留），透传会误导客户端等待
//   - Content-Encoding：Go http.Client 已自动解压，透传会让客户端二次解压失败
func isBodyDerivedRelay(k string) bool {
	switch http.CanonicalHeaderKey(k) {
	case "Content-Length", "Content-Encoding":
		return true
	}
	return false
}

// flushCopyRelay 流式拷贝：能 flush 就每块写完立即下发。
func flushCopyRelay(w http.ResponseWriter, src io.Reader) {
	flusher, _ := w.(http.Flusher)
	buf := make([]byte, 32*1024)
	for {
		n, err := src.Read(buf)
		if n > 0 {
			if _, werr := w.Write(buf[:n]); werr != nil {
				return
			}
			if flusher != nil {
				flusher.Flush()
			}
		}
		if err != nil {
			return
		}
	}
}
