package relay

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

// FailKind 失败类别，决定冷却时长。与 server 的 FailClass 语义对齐但独立，
// 避免 relay 包反向依赖 server（server 会依赖 relay 的客户端）。
type FailKind string

const (
	FailAuth      FailKind = "auth"      // 401/403：key 无效或被封，长冷却
	FailRate      FailKind = "rate"      // 429：短冷却 + 指数退避
	FailQuota     FailKind = "quota"     // 额度耗尽（4xx 文案命中）：中长冷却
	FailTransient FailKind = "transient" // 5xx / 网络错误：短冷却
)

// Lease 一次选号的结果。client 拿它发请求；请求结束后用 NoteSuccess/NoteFail 回写。
type Lease struct {
	Endpoint string // endpoint.name
	BaseURL  string
	ModelMap map[string]string
	Fp       string // key 指纹
	Key      string // 明文 key（仅进程内，不落日志）
}

// Pool 多站点多 key 的运行时状态机。所有公开方法并发安全。
type Pool struct {
	mu     sync.RWMutex
	state  StateFile
	opts   Options
	seq    uint64 // 全局轮换游标：跨请求 round-robin
	states map[string]*keyRuntime
	// quotaClients 每站点一个额度取回器（内含 token 缓存），按站点名索引。
	// 懒创建：只有配置了额度账号的站点才会在这里出现。
	quotaClients map[string]*QuotaClient
}

// keyRuntime 每把 key 的运行态（连续失败次数，驱动 429 指数退避）。
// 从 KeyState 拆出是因为它是纯内存计数，重启清零即可，不必落盘。
type keyRuntime struct {
	rateStreak int
}

// New 构造池：有 state.json 则从它恢复（权威），否则用 config 种子初始化并落盘。
func New(opts Options) (*Pool, error) {
	o, err := opts.normalize()
	if err != nil {
		return nil, err
	}
	p := &Pool{opts: o, states: map[string]*keyRuntime{}}
	if o.StateFile != "" {
		raw, rerr := os.ReadFile(o.StateFile)
		if rerr == nil {
			var st StateFile
			if jerr := json.Unmarshal(raw, &st); jerr != nil {
				return nil, fmt.Errorf("relay state %s 解析失败: %w", o.StateFile, jerr)
			}
			p.state = st
		} else if !os.IsNotExist(rerr) {
			return nil, fmt.Errorf("relay state %s 读取失败: %w", o.StateFile, rerr)
		}
	}
	if len(p.state.Endpoints) == 0 && len(o.Seed) > 0 {
		p.state = stateFromSeed(o.Seed)
		if err := p.saveLocked(); err != nil {
			return nil, err
		}
	}
	if err := p.validateLocked(); err != nil {
		return nil, err
	}
	for _, e := range p.state.Endpoints {
		for _, k := range e.Keys {
			p.states[k.Fingerprint] = &keyRuntime{}
		}
	}
	return p, nil
}

// stateFromSeed 把 config 种子转成初始 state（补指纹、校验由 validateLocked 做）。
func stateFromSeed(seed []EndpointSeed) StateFile {
	out := StateFile{Endpoints: make([]EndpointState, 0, len(seed))}
	for _, s := range seed {
		e := EndpointState{Name: s.Name, BaseURL: strings.TrimRight(strings.TrimSpace(s.BaseURL), "/"), ModelMap: s.ModelMap, Priority: s.Priority}
		for _, ks := range s.Keys {
			e.Keys = append(e.Keys, KeyState{
				Fingerprint: fingerprint(ks.Key), Key: ks.Key,
				Name: ks.Name, Priority: ks.Priority,
			})
		}
		out.Endpoints = append(out.Endpoints, e)
	}
	return out
}

// validateLocked 校验站点名唯一、key 指纹唯一（避免面板按指纹操作时命中歧义）。
func (p *Pool) validateLocked() error {
	epNames := map[string]bool{}
	fps := map[string]string{}
	for _, e := range p.state.Endpoints {
		if err := validateEndpoint(e); err != nil {
			return err
		}
		if epNames[e.Name] {
			return fmt.Errorf("relay endpoint 名称重复: %q", e.Name)
		}
		epNames[e.Name] = true
		for _, k := range e.Keys {
			fp := k.Fingerprint
			if fp == "" {
				fp = fingerprint(k.Key)
			}
			if prev, dup := fps[fp]; dup {
				return fmt.Errorf("relay key 重复（指纹 %s，位于 %q 与 %q）", fp, prev, e.Name)
			}
			fps[fp] = e.Name
		}
	}
	return nil
}

// healthy 一把 key 此刻是否可选。
func (p *Pool) healthy(k KeyState, now time.Time) bool {
	if k.Disabled || strings.TrimSpace(k.Key) == "" {
		return false
	}
	return !now.Before(k.CoolUntil)
}

// Pick 选下一把健康 key。
//
// 选号分两层，语义与 internal/pool 的账号 priority 一致（1 起，越小越优先；
// 0 = 未排序，视为最低优先级、排在所有已排序之后）：
//  1. 站点级：只在「当前有健康 key 且优先级最高」的一档站点里选。所以给智能网关
//     设 1、其它设 2/3 就是主备关系——主站还有可用 key 时绝不碰备用站；
//     主站 key 全冷却、停用或额度耗尽时，才自动落到下一档。
//  2. key 级：在选中的站点里，只挑当前优先级最高的一档 key。
//
// 全部未排序（全是 0）时两层各只有一档，退化为「按列表顺序轮转」——
// 即本次改动前的行为，保证老 relay.json 升级后不改变既有选号结果。
func (p *Pool) Pick() (Lease, bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	now := time.Now()

	// 候选先用结构体装好，便于按两级 priority 过滤。
	type cand struct {
		ep, ki   int
		epPrio   int
		keyPrio  int
	}
	var cands []cand
	for ei := range p.state.Endpoints {
		e := &p.state.Endpoints[ei]
		// 额度耗尽的站点整站跳过：否则每轮都先撞一次失败才切走，
		// 白费一次往返，日志里还会多出无谓的「已切换」。
		// 只跳过「确知耗尽」的站点；额度未知（未配置/取回失败）照常参与，
		// 否则一次网络抖动就会把整个站点摘掉。
		if e.Quota != nil && e.Quota.Exhausted() {
			continue
		}
		for ki := range e.Keys {
			if p.healthy(e.Keys[ki], now) {
				cands = append(cands, cand{ei, ki, rankOf(e.Priority), rankOf(e.Keys[ki].Priority)})
			}
		}
	}
	if len(cands) == 0 {
		return Lease{}, false
	}

	// 第一层：站点优先级。取当前候选里最小（最优先）的一档。
	epBest := cands[0].epPrio
	for _, c := range cands[1:] {
		if c.epPrio < epBest {
			epBest = c.epPrio
		}
	}
	var siteTier []cand
	for _, c := range cands {
		if c.epPrio == epBest {
			siteTier = append(siteTier, c)
		}
	}

	// 第二层：key 优先级。同样只留最小的一档。
	keyBest := siteTier[0].keyPrio
	for _, c := range siteTier[1:] {
		if c.keyPrio < keyBest {
			keyBest = c.keyPrio
		}
	}
	picks := siteTier[:0:0] // 新建切片，避免复用 siteTier 底层数组
	for _, c := range siteTier {
		if c.keyPrio == keyBest {
			picks = append(picks, c)
		}
	}

	// 游标取模定位健康 key：
	//   - round_robin：每次 Pick 都推进，跨请求轮流使用（原行为）；
	//   - sticky：游标不动，成功请求持续用同一把；NoteFail 才推进换 key。
	// 冷却/停用的 key 已被剔除，取模天然跳过。
	idx := int(p.seq % uint64(len(picks)))
	if p.opts.SelectionMode == "round_robin" {
		p.seq++
	}
	chosen := picks[idx]
	e := p.state.Endpoints[chosen.ep]
	k := e.Keys[chosen.ki]
	k.LastUsed = now
	p.state.Endpoints[chosen.ep].Keys[chosen.ki] = k
	_ = p.saveLocked() // 更新 last_used；写失败不影响本次请求，仅损失排序精度
	return Lease{
		Endpoint: e.Name, BaseURL: e.BaseURL, ModelMap: e.ModelMap,
		Fp: k.Fingerprint, Key: k.Key,
	}, true
}

// rankOf 把「面板填的 priority」映射成可比较的排序值：1 起越小越优先，
// 0（未排序）视为最低优先级，排在所有已排序之后。
//
// 为什么 0 不能当 1 用：面板新增 key 时优先级默认 0，若把 0 当最高档，
// 每加一把新 key 都会抢走既有主 key 的流量——那是反直觉的。
func rankOf(priority int) int {
	if priority <= 0 {
		return math.MaxInt
	}
	return priority
}

// NoteSuccess 成功回写：清连续失败与冷却，累计成功数。
func (p *Pool) NoteSuccess(fp string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	now := time.Now()
	eidx, kidx, ok := p.findLocked(fp)
	if !ok {
		return
	}
	k := &p.state.Endpoints[eidx].Keys[kidx]
	k.CoolUntil = time.Time{}
	k.CoolKind = ""
	k.ConsecFails = 0
	k.ErrTotal = 0
	k.LastErr = ""
	k.SuccessCount++
	k.LastSuccess = now
	if rt := p.states[fp]; rt != nil {
		rt.rateStreak = 0
	}
	_ = p.saveLocked()
}

// HealQuotaCooldown 额度恢复后解除「额度类」冷却，让 key 立刻回到选号池。
//
// 要解决的问题（2026-11-28 排查智能网关时发现的死锁）：账户余额为负时上游回
// 「用户额度不足」，被归为 FailQuota 并冷却 CooldownMax/2（1 小时）。而冷却
// 只能由成功请求的 NoteSuccess 清除，key 冷却中又不会被 Pick 选中 —— 用户
// 充值后仍要干等 1 小时，或手动「停用→启用」走 ToggleKey 才能恢复。
//
// 只解除确知额度已恢复的站点上的额度类冷却：
//   - Quota 为空或仍耗尽 → 不动（不知道就别乱动，也避免白撞上游）；
//   - CoolKind 不是 quota → 不动（401 失效 key 放回来只会白撞；
//     429 的指数退避是防封号手段，不能被额度刷新顺手清掉）。
// looksLikeQuotaErr 判断一条错误文案是否属于「额度/余额耗尽」。
// 仅用于兼容没有 CoolKind 的历史冷却记录；新记录一律以 CoolKind 为准。
// 必须同时排除认证类字样：new-api 的 401 文案里也可能出现「额度」二字。
func looksLikeQuotaErr(msg string) bool {
	lower := strings.ToLower(msg)
	if lower == "" {
		return false
	}
	for _, bad := range []string{"401", "403", "unauthorized", "invalid token", "invalid api key", "令牌", "无效的 key", "无效key"} {
		if strings.Contains(lower, bad) {
			return false
		}
	}
	for _, kw := range []string{"insufficient_quota", "quota", "balance", "余额", "额度不足", "额度已用", "exhausted", "credit"} {
		if strings.Contains(lower, kw) {
			return true
		}
	}
	return false
}

func (p *Pool) HealQuotaCooldown() {
	p.mu.Lock()
	defer p.mu.Unlock()
	now := time.Now()
	changed := false
	for ei := range p.state.Endpoints {
		e := &p.state.Endpoints[ei]
		// 只处理「确知额度已恢复」的站点：Quota 为空（没配凭据/从未取回）
		// 时不能动，否则一次网络抖动就顺手把冷却清了，又会去撞上游。
		if e.Quota == nil || e.Quota.Exhausted() {
			continue
		}
		for ki := range e.Keys {
			k := &e.Keys[ki]
			if !now.Before(k.CoolUntil) {
				continue
			}
			// 只解除额度类冷却：401 失效 key 被放回池子会白撞，
			// 429 的指数退避也要保留（那是防封号的手段）。
			//
			// CoolKind 为空的历史数据（该字段 r50 才加）：冷却时长相同但不能
			// 直接当额度类处理——升级后若不解，用户充值了仍要干等 1 小时，
			// 等于修复无效。这里退一步用错误文案判定额度类（与
			// classifyResponse 同一批关键词），并且要求**不含**认证类字样，
			// 避免把 401 老记录误放回池子。
			if k.CoolKind != "" && k.CoolKind != string(FailQuota) {
				continue
			}
			if k.CoolKind == "" && !looksLikeQuotaErr(k.LastErr) {
				continue
			}
			k.CoolUntil = time.Time{}
			k.CoolKind = ""
			k.ConsecFails = 0
			k.LastErr = ""
			changed = true
		}
	}
	if changed {
		_ = p.saveLocked()
	}
}

// NoteFail 失败回写：按类别打冷却。auth 长冷却、rate 指数退避、quota 中长、transient 短。
func (p *Pool) NoteFail(fp string, kind FailKind, errMsg string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	now := time.Now()
	eidx, kidx, ok := p.findLocked(fp)
	if !ok {
		return
	}
	k := &p.state.Endpoints[eidx].Keys[kidx]
	k.ConsecFails++
	k.ErrTotal++
	k.LastErr = summarizeUpstreamErr(errMsg, 240)
	rt := p.states[fp]
	if rt == nil {
		rt = &keyRuntime{}
		p.states[fp] = rt
	}
	var cd time.Duration
	switch kind {
	case FailAuth:
		// key 无效/被封：长冷却（封顶），不在请求内反复撞。
		cd = p.opts.CooldownMax
	case FailRate:
		rt.rateStreak++
		shift := rt.rateStreak - 1
		if shift > 8 {
			shift = 8
		}
		cd = p.opts.CooldownBase * (1 << shift)
		if cd > p.opts.CooldownMax {
			cd = p.opts.CooldownMax
		}
	case FailQuota:
		cd = p.opts.CooldownMax / 2
		if cd < p.opts.CooldownBase {
			cd = p.opts.CooldownBase
		}
	default:
		cd = p.opts.CooldownBase
	}
	k.CoolUntil = now.Add(cd)
	k.CoolKind = string(kind)
	// sticky 模式下失败才推进游标：本次请求内若还有重试机会，下一次 Pick
	// 会取下一把健康 key；成功路径不推进，保证长任务不跨站点切换。
	if p.opts.SelectionMode == "sticky" {
		p.seq++
	}
	_ = p.saveLocked()
}

// NoteNonRetryable 参数/模型类失败（400/404/422）：不罚 key、不打冷却，
// 但 sticky 模式要推进游标，避免后续请求反复撞同一家不支持该模型的站点。
func (p *Pool) NoteNonRetryable(fp string) {
	if p.opts.SelectionMode != "sticky" {
		return
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if _, _, ok := p.findLocked(fp); ok {
		p.seq++
	}
}

// findLocked 按指纹定位 (endpoint 下标, key 下标)。调用方持锁。
func (p *Pool) findLocked(fp string) (int, int, bool) {
	for ei := range p.state.Endpoints {
		for ki := range p.state.Endpoints[ei].Keys {
			if p.state.Endpoints[ei].Keys[ki].Fingerprint == fp {
				return ei, ki, true
			}
		}
	}
	return 0, 0, false
}

// viewOf 转成面板只读视图（脱敏、不含明文 key）。
func viewOf(k KeyState, now time.Time) map[string]any {
	cool := 0
	if k.CoolUntil.After(now) {
		cool = int(time.Until(k.CoolUntil).Seconds())
	}
	return map[string]any{
		"fingerprint": k.Fingerprint, "name": k.Name, "masked": maskKey(k.Key),
		"disabled": k.Disabled, "cooling": cool > 0, "cool_remaining_sec": cool,
		// cool_kind 让面板区分「因欠费冷却」与「因 key 失效冷却」——
		// 前者充值后可自愈，后者必须换 key，处理方式完全不同。
		"cool_kind": k.CoolKind,
		"priority":  k.Priority, "consec_fails": k.ConsecFails, "err_total": k.ErrTotal,
		"success_count": k.SuccessCount, "last_err": k.LastErr,
		"last_success": k.LastSuccess, "last_used": k.LastUsed,
	}
}

// Status 面板只读快照：按 endpoint 顺序、key 顺序输出，全脱敏。
func (p *Pool) Status() []map[string]any {
	p.mu.RLock()
	defer p.mu.RUnlock()
	now := time.Now()
	out := make([]map[string]any, 0, len(p.state.Endpoints))
	for _, e := range p.state.Endpoints {
		keys := make([]map[string]any, 0, len(e.Keys))
		for _, k := range e.Keys {
			keys = append(keys, viewOf(k, now))
		}
		out = append(out, map[string]any{
			"name": e.Name, "base_url": e.BaseURL, "model_map": e.ModelMap, "keys": keys,
			// priority 供面板渲染站点级「优先级」与拖拽排序（0 = 未排序）。
			"priority": e.Priority,
			// 额度：user 脱敏回显（面板要显示"给谁查的"），password 永不下发。
			"quota_user": e.QuotaUser, "quota_configured": e.QuotaUser != "" && e.QuotaPass != "",
			"quota": quotaView(e.Quota, now),
		})
	}
	return out
}

// LabelOf 把 key 指纹翻译成与面板账号页一致的可读标签「站点名 / 脱敏key」。
//
// 为什么需要：请求日志此前只记 sha256 指纹（如 relay:fc89db99637031db），而账号页
// 显示「智能网关 / sk-***kz0n」，两套标识无法互相对应，用户看不出是哪个站点在跑
// （2026-11-28 实测反馈）。这里提供唯一的翻译入口，日志与账号页共用同一套命名。
//
// 查不到（key 已被删/被替换）时返回空串，由调用方决定降级形式——本方法不猜。
func (p *Pool) LabelOf(fp string) string {
	if p == nil || fp == "" {
		return ""
	}
	p.mu.RLock()
	defer p.mu.RUnlock()
	for _, e := range p.state.Endpoints {
		for _, k := range e.Keys {
			if k.Fingerprint == fp {
				if e.Name == "" {
					return maskKey(k.Key)
				}
				return e.Name + " / " + maskKey(k.Key)
			}
		}
	}
	return ""
}

// quotaView 额度对外视图：脱敏 + 把相对重置秒数换算成绝对时刻。
//
// 为什么在视图层换算：落盘的 WindowResetIn 是「取回瞬间还剩多少秒」，
// 直接展示会在几小时后仍然显示同一个数字。这里用 FetchedAt 换算成
// 绝对时间，再给出「还剩多少秒」的实时值，面板才能显示准确倒计时。
func QuotaViewOf(q *FreeCallQuota, now time.Time) map[string]any {
	return quotaView(q, now)
}

func quotaView(q *FreeCallQuota, now time.Time) map[string]any {
	if q == nil {
		return nil
	}
	out := map[string]any{
		"enabled": q.Enabled, "mode": q.Mode, "window_hours": q.WindowHours,
		"window_used": q.WindowUsed, "weekly_used": q.WeeklyUsed,
		"level_name": q.LevelName, "window_limit": q.WindowLimit, "weekly_limit": q.WeeklyLimit,
		"next_level_name": q.NextLevelName, "next_level_at": q.NextLevelAt,
		"fetched_at": q.FetchedAt, "err": q.Err,
		"window_exhausted": q.WindowExhausted(), "weekly_exhausted": q.WeeklyExhausted(),
		"exhausted": q.Exhausted(),
	}
	// 剩余秒数按「取回时刻 + 上游给的倒计时」实时算，负数收敛到 0（已重置）。
	//
	// 字段**恒输出**（无数据时给 0）：前端按字段存在性渲染，缺字段会变成
	// "undefined 后重置" 这种残缺文案；0 的语义是「已重置/未知」，可读且不误导。
	out["window_reset_in"] = int64(0)
	out["week_reset_in"] = int64(0)
	if at := q.WindowResetAt(); !at.IsZero() {
		out["window_reset_at"] = at
		out["window_reset_in"] = maxInt64(0, int64(at.Sub(now).Seconds()))
	}
	if at := q.WeekResetAt(); !at.IsZero() {
		out["week_reset_at"] = at
		out["week_reset_in"] = maxInt64(0, int64(at.Sub(now).Seconds()))
	}
	return out
}

func maxInt64(a, b int64) int64 {
	if a > b {
		return a
	}
	return b
}

// quotaOf 返回站点额度缓存副本（无则零值）。
func (p *Pool) quotaOf(name string) FreeCallQuota {
	p.mu.RLock()
	defer p.mu.RUnlock()
	for _, e := range p.state.Endpoints {
		if e.Name == name && e.Quota != nil {
			return *e.Quota
		}
	}
	return FreeCallQuota{}
}

// setQuota 写入一次成功的额度结果（清掉上次的 Err）。
func (p *Pool) setQuota(name string, q FreeCallQuota) {
	p.mu.Lock()
	defer p.mu.Unlock()
	for i := range p.state.Endpoints {
		if p.state.Endpoints[i].Name == name {
			q.Err = ""
			cp := q
			p.state.Endpoints[i].Quota = &cp
			_ = p.saveLocked()
			return
		}
	}
}

// setQuotaErr 记录取回失败：保留上次成功值，只把原因写进 Err。
// 清空会让面板从「有数据」变成「空白」，反而看不出「之前是多少」。
func (p *Pool) setQuotaErr(name, msg string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	for i := range p.state.Endpoints {
		if p.state.Endpoints[i].Name == name {
			if p.state.Endpoints[i].Quota == nil {
				p.state.Endpoints[i].Quota = &FreeCallQuota{}
			}
			p.state.Endpoints[i].Quota.Err = msg
			return // 失败不落盘：Err 是瞬时状态，重启后重新取即可
		}
	}
}

// SetQuotaForTest 仅供测试注入额度快照（生产路径走 RefreshQuota）。
func (p *Pool) SetQuotaForTest(name string, q FreeCallQuota) {
	p.setQuota(name, q)
}

// Quota 返回站点额度（供分发层判断是否耗尽）。
func (p *Pool) Quota(name string) FreeCallQuota {
	return p.quotaOf(name)
}

// QuotaConfigured 该站点是否配置了额度查询账号。
func (p *Pool) QuotaConfigured(name string) bool {
	p.mu.RLock()
	defer p.mu.RUnlock()
	for _, e := range p.state.Endpoints {
		if e.Name == name {
			return e.QuotaUser != "" && e.QuotaPass != ""
		}
	}
	return false
}

// SetQuotaCredential 设置站点的额度查询账号。
//
// 只改凭据不动其它字段；传空密码表示"保留原密码"（面板编辑站点时不回传密码，
// 留空即不改），要清除请用 ClearQuotaCredential。
func (p *Pool) SetQuotaCredential(name, user, pass string) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	for i := range p.state.Endpoints {
		e := &p.state.Endpoints[i]
		if e.Name != name {
			continue
		}
		e.QuotaUser = strings.TrimSpace(user)
		if strings.TrimSpace(pass) != "" {
			e.QuotaPass = pass
			e.QuotaToken = "" // 密码变了，旧 token 可能对应旧会话，清掉重登
		}
		if e.QuotaUser == "" {
			e.QuotaPass = ""
			e.QuotaToken = ""
		}
		return p.saveLocked()
	}
	return fmt.Errorf("站点不存在: %s", name)
}

// ClearQuotaCredential 清除站点额度凭据与缓存。
func (p *Pool) ClearQuotaCredential(name string) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	for i := range p.state.Endpoints {
		e := &p.state.Endpoints[i]
		if e.Name != name {
			continue
		}
		e.QuotaUser, e.QuotaPass, e.QuotaToken, e.Quota = "", "", "", nil
		// 连内存里的 token 缓存一起清：只清表单字段的话，后台自动刷新仍会
		// 拿着旧 token 继续请求（凭据"清了还在跑"），用户看到的与实际不符。
		if c := p.quotaClients[name]; c != nil {
			c.setToken("")
		}
		return p.saveLocked()
	}
	return fmt.Errorf("站点不存在: %s", name)
}

// RefreshQuota 取回并保存某站点的额度。
//
// 每站点一个 QuotaClient（缓存 token）；取回失败写 Err 但保留旧值。
func (p *Pool) RefreshQuota(ctx context.Context, name string) (FreeCallQuota, error) {
	p.mu.RLock()
	var ep EndpointState
	found := false
	for _, e := range p.state.Endpoints {
		if e.Name == name {
			ep, found = e, true
			break
		}
	}
	clients := p.quotaClients
	p.mu.RUnlock()

	if !found {
		return FreeCallQuota{}, fmt.Errorf("站点不存在: %s", name)
	}
	if ep.QuotaUser == "" || ep.QuotaPass == "" {
		return FreeCallQuota{}, fmt.Errorf("站点 %s 未配置额度查询账号", name)
	}

	c := clients[name]
	if c == nil {
		c = NewQuotaClient(ep.BaseURL)
		p.mu.Lock()
		if p.quotaClients == nil {
			p.quotaClients = map[string]*QuotaClient{}
		}
		p.quotaClients[name] = c
		p.mu.Unlock()
	}
	if ep.QuotaToken != "" {
		c.setToken(ep.QuotaToken)
	}

	q, err := c.Fetch(ep.QuotaUser, ep.QuotaPass)
	if err != nil {
		p.setQuotaErr(name, err.Error())
		return FreeCallQuota{}, err
	}
	// token 可能刚被刷新：落盘以便下次复用，避免重复登录触发风控。
	if tok := c.Token(); tok != "" && tok != ep.QuotaToken {
		p.mu.Lock()
		for i := range p.state.Endpoints {
			if p.state.Endpoints[i].Name == name {
				p.state.Endpoints[i].QuotaToken = tok
				break
			}
		}
		p.mu.Unlock()
	}
	p.setQuota(name, q)
	return q, nil
}

// DefaultQuotaRefreshInterval 额度后台刷新周期。
//
// 为什么不按「窗口重置还有 5 分钟」精细调度：额度耗尽的那一刻几乎不可预测
// （一次请求能吃满整个窗口），只能靠固定周期把快照维持在「不太旧」的状态。
// 2 分钟对 5 小时窗口（一次重置倒计时约 0-5 小时）足够：最差情况是耗尽后
// 2 分钟内被察觉，期间只会白跑几次请求，不会持续错发。可想过更短，但每次
// 刷新都要登录/请求站点，太密会触发风控。
const DefaultQuotaRefreshInterval = 2 * time.Minute

// RunQuotaAutoRefresh 后台定时取回所有已配置凭据站点的额度，直到 ctx 取消。
//
// 背景（本轮自查发现的缺口）：额度快照原本只在面板手动点「刷新额度」时更新，
// 于是「耗尽自动避让」会一直基于过期快照——用光了仍在发、重置了仍不敢用，
// 「自动切换」名不副实。这里把它变成自维持的。
//
// 设计约束：
//   - 只刷新「已配置账号密码」的站点：没配凭据的站点无从查起，跳过而不是报错；
//   - 单站点失败只写该站点的 Err（保留上次成功值），不中断整轮；
//   - 串行执行：站点数量是个位数，省掉并发的复杂度，也避免同时登录多站点触发风控；
//   - ctx 取消后立刻返回，不留 goroutine（测试断言了这一点）。
//
// interval <= 0 时用 DefaultQuotaRefreshInterval。
func (p *Pool) RunQuotaAutoRefresh(ctx context.Context, interval time.Duration) {
	if interval <= 0 {
		interval = DefaultQuotaRefreshInterval
	}
	// 启动先刷一轮：进程重启后快照可能是几小时前的，不该等下个周期才纠正。
	p.refreshAllQuotas(ctx)

	t := time.NewTicker(interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			p.refreshAllQuotas(ctx)
		}
	}
}

// refreshAllQuotas 逐个刷新已配置凭据的站点。
func (p *Pool) refreshAllQuotas(ctx context.Context) {
	for _, name := range p.quotaCredentialSites() {
		if ctx.Err() != nil {
			return
		}
		// 每站点独立超时：一个站点 hang 住不能拖住整轮（否则其它站点会一直不更新）。
		c, cancel := context.WithTimeout(ctx, 20*time.Second)
		_, _ = p.RefreshQuota(c, name)
		cancel()
	}
	// 刷新后立刻尝试解除额度类冷却：这是「用户充值 → 自动恢复」的唯一通路。
	// 放在整轮末尾而不是每个站点后，避免中途解除后又有站点把游标推走。
	p.HealQuotaCooldown()
}

// quotaCredentialSites 返回当前配了账号密码的站点名。
// 每次重新取而不是缓存：面板随时可能新增/清除凭据，缓存会让自动化用到旧名单。
func (p *Pool) quotaCredentialSites() []string {
	p.mu.RLock()
	defer p.mu.RUnlock()
	out := make([]string, 0, len(p.state.Endpoints))
	for _, e := range p.state.Endpoints {
		if e.QuotaUser != "" && e.QuotaPass != "" {
			out = append(out, e.Name)
		}
	}
	return out
}

// ExhaustedSites 返回当前额度已耗尽的站点名集合（自动切换用）。
// 未配置额度的站点不在其中——「不知道」不等于「不可用」。
func (p *Pool) ExhaustedSites() map[string]bool {
	p.mu.RLock()
	defer p.mu.RUnlock()
	out := map[string]bool{}
	for _, e := range p.state.Endpoints {
		if e.Quota != nil && e.Quota.Exhausted() {
			out[e.Name] = true
		}
	}
	return out
}

// Health 返回 (健康 key 数, 总 key 数)，供 provider 状态表展示。
func (p *Pool) Health() (int, int) {
	p.mu.RLock()
	defer p.mu.RUnlock()
	now, healthyN, total := time.Now(), 0, 0
	for _, e := range p.state.Endpoints {
		for _, k := range e.Keys {
			total++
			if p.healthy(k, now) {
				healthyN++
			}
		}
	}
	return healthyN, total
}

// Enabled 是否配置了任何 key（决定是否接线 relay provider）。
func (p *Pool) Enabled() bool {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return len(p.state.Endpoints) > 0
}

// Save 手动触发落盘（面板变更后由调用方按需调用；变更方法内部已自动落盘）。
func (p *Pool) Save() error {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.saveLocked()
}

// saveLocked 原子落盘：tmp + rename + 0600。调用方持锁。
func (p *Pool) saveLocked() error {
	if p.opts.StateFile == "" {
		return nil
	}
	raw, err := json.MarshalIndent(p.state, "", "  ")
	if err != nil {
		return err
	}
	raw = append(raw, '\n')
	dir := filepath.Dir(p.opts.StateFile)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return fmt.Errorf("relay state 建目录失败: %w", err)
	}
	tmp := p.opts.StateFile + ".tmp"
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		return fmt.Errorf("relay state 写临时文件失败: %w", err)
	}
	_ = os.Chmod(tmp, 0o600)
	if err := os.Rename(tmp, p.opts.StateFile); err != nil {
		return fmt.Errorf("relay state 原子替换失败: %w", err)
	}
	return nil
}

// —— 面板变更方法 ——

// AddKey 向指定站点添加 key。返回指纹供前端回显。
func (p *Pool) AddKey(endpointName, key, name string, priority int) (string, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	key = strings.TrimSpace(key)
	if key == "" {
		return "", fmt.Errorf("key 不能为空")
	}
	fp := fingerprint(key)
	for ei := range p.state.Endpoints {
		if p.state.Endpoints[ei].Name != endpointName {
			continue
		}
		for _, existing := range p.state.Endpoints[ei].Keys {
			if existing.Fingerprint == fp {
				return "", fmt.Errorf("该 key 已存在（指纹 %s）", fp)
			}
		}
		p.state.Endpoints[ei].Keys = append(p.state.Endpoints[ei].Keys, KeyState{
			Fingerprint: fp, Key: key, Name: strings.TrimSpace(name), Priority: priority,
		})
		p.states[fp] = &keyRuntime{}
		if err := p.saveLocked(); err != nil {
			return "", err
		}
		return fp, nil
	}
	return "", fmt.Errorf("站点 %q 不存在", endpointName)
}

// RemoveKey 按指纹删除 key。
func (p *Pool) RemoveKey(fp string) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	for ei := range p.state.Endpoints {
		keys := p.state.Endpoints[ei].Keys
		for ki := range keys {
			if keys[ki].Fingerprint == fp {
				p.state.Endpoints[ei].Keys = append(keys[:ki], keys[ki+1:]...)
				delete(p.states, fp)
				return p.saveLocked()
			}
		}
	}
	return fmt.Errorf("key %q 不存在", fp)
}

// ToggleKey 启停 key（disabled=true 摘除，false 回池并清冷却）。
func (p *Pool) ToggleKey(fp string, disabled bool) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	eidx, kidx, ok := p.findLocked(fp)
	if !ok {
		return fmt.Errorf("key %q 不存在", fp)
	}
	k := &p.state.Endpoints[eidx].Keys[kidx]
	k.Disabled = disabled
	if !disabled {
		k.CoolUntil = time.Time{}
		k.ConsecFails = 0
	}
	return p.saveLocked()
}

// SetKeyPriority 改单把 key 的优先级（0 = 取消排序，降到未排序档）。
func (p *Pool) SetKeyPriority(fp string, priority int) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	eidx, kidx, ok := p.findLocked(fp)
	if !ok {
		return fmt.Errorf("key %q 不存在", fp)
	}
	p.state.Endpoints[eidx].Keys[kidx].Priority = priority
	p.seq = 0
	return p.saveLocked()
}

// Reorder 按给定指纹顺序重排某站点的 key（面板拖拽）。
func (p *Pool) Reorder(endpointName string, fps []string) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	for ei := range p.state.Endpoints {
		if p.state.Endpoints[ei].Name != endpointName {
			continue
		}
		byFp := map[string]KeyState{}
		for _, k := range p.state.Endpoints[ei].Keys {
			byFp[k.Fingerprint] = k
		}
		ordered := make([]KeyState, 0, len(byFp))
		used := map[string]bool{}
		for _, fp := range fps {
			if k, ok := byFp[fp]; ok && !used[fp] {
				ordered = append(ordered, k)
				used[fp] = true
			}
		}
		for _, k := range p.state.Endpoints[ei].Keys {
			if !used[k.Fingerprint] {
				ordered = append(ordered, k)
			}
		}
		p.state.Endpoints[ei].Keys = ordered
		p.seq = 0
		return p.saveLocked()
	}
	return fmt.Errorf("站点 %q 不存在", endpointName)
}

// EndpointRank 站点名 + 优先级，供面板渲染「优先级」列与拖拽排序。
type EndpointRank struct {
	Name     string `json:"name"`
	Priority int    `json:"priority"`
}

// EndpointPriorities 按当前列表顺序返回站点及其优先级。
//
// 返回的是**存储顺序**而非选号顺序：面板要按用户拖拽后的列表展示，
// 选号时的排序由 Priority 决定（见 Pick）。
func (p *Pool) EndpointPriorities() []EndpointRank {
	p.mu.RLock()
	defer p.mu.RUnlock()
	out := make([]EndpointRank, 0, len(p.state.Endpoints))
	for _, e := range p.state.Endpoints {
		out = append(out, EndpointRank{Name: e.Name, Priority: e.Priority})
	}
	return out
}

// SetEndpointPriority 设置单个站点的优先级（0 = 取消排序）。
func (p *Pool) SetEndpointPriority(name string, priority int) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	for i := range p.state.Endpoints {
		if p.state.Endpoints[i].Name != name {
			continue
		}
		p.state.Endpoints[i].Priority = priority
		p.seq = 0 // 优先级变了，游标归零避免首轮落点偏移
		return p.saveLocked()
	}
	return fmt.Errorf("站点 %q 不存在", name)
}

// ReorderEndpoints 按给定站点名顺序整体重排，写入 1..N 的连续优先级。
//
// 为什么整体重写而不是只改相对位置：用户拖拽表达的是「完整顺序」，
// 写成 1..N 能让面板显示与实际选号完全一致，也不会因中途手工改过某个
// priority 而留下空档/重复。未在 names 里出现的站点保持原优先级并排在后面
// （避免前端漏传某个站点就把它意外提权）。
func (p *Pool) ReorderEndpoints(names []string) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(p.state.Endpoints) == 0 {
		return fmt.Errorf("号池中还没有站点")
	}
	byName := make(map[string]int, len(names))
	for i, n := range names {
		byName[n] = i + 1
	}
	seen := map[string]bool{}
	for i := range p.state.Endpoints {
		e := &p.state.Endpoints[i]
		if pr, ok := byName[e.Name]; ok && !seen[e.Name] {
			e.Priority = pr
			seen[e.Name] = true
		}
	}
	next := len(seen) + 1
	for i := range p.state.Endpoints {
		e := &p.state.Endpoints[i]
		if seen[e.Name] {
			continue
		}
		e.Priority = next // 未参与本次排序的站点接在后面
		next++
	}
	// 列表本身也按新优先级稳定重排，保证面板顺序与选号顺序一致。
	sort.SliceStable(p.state.Endpoints, func(i, j int) bool {
		return rankOf(p.state.Endpoints[i].Priority) < rankOf(p.state.Endpoints[j].Priority)
	})
	p.seq = 0
	return p.saveLocked()
}

// AddEndpoint 添加站点。
func (p *Pool) AddEndpoint(name, baseURL string, modelMap map[string]string) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	e := EndpointState{Name: strings.TrimSpace(name), BaseURL: strings.TrimRight(strings.TrimSpace(baseURL), "/"), ModelMap: modelMap}
	if err := validateEndpoint(e); err != nil {
		return err
	}
	for _, existing := range p.state.Endpoints {
		if existing.Name == e.Name {
			return fmt.Errorf("站点 %q 已存在", e.Name)
		}
	}
	p.state.Endpoints = append(p.state.Endpoints, e)
	return p.saveLocked()
}

// UpdateEndpoint 编辑站点（改名 / base_url / 模型映射），保留该站点全部 key 及其运行态。
func (p *Pool) UpdateEndpoint(name, newName, baseURL string, modelMap map[string]string) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	newName = strings.TrimSpace(newName)
	if newName == "" {
		newName = name
	}
	e := EndpointState{
		Name:     newName,
		BaseURL:  strings.TrimRight(strings.TrimSpace(baseURL), "/"),
		ModelMap: modelMap,
	}
	if err := validateEndpoint(e); err != nil {
		return err
	}
	for i := range p.state.Endpoints {
		if p.state.Endpoints[i].Name != name {
			continue
		}
		if newName != name {
			for _, other := range p.state.Endpoints {
				if other.Name == newName {
					return fmt.Errorf("站点 %q 已存在", newName)
				}
			}
		}
		e.Keys = p.state.Endpoints[i].Keys // 改名只换站点字段，key 与冷却/统计原样跟随
		p.state.Endpoints[i] = e
		return p.saveLocked()
	}
	return fmt.Errorf("站点 %q 不存在", name)
}

// RemoveEndpoint 删除站点（含其全部 key）。
func (p *Pool) RemoveEndpoint(name string) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	for ei := range p.state.Endpoints {
		if p.state.Endpoints[ei].Name == name {
			for _, k := range p.state.Endpoints[ei].Keys {
				delete(p.states, k.Fingerprint)
			}
			p.state.Endpoints = append(p.state.Endpoints[:ei], p.state.Endpoints[ei+1:]...)
			return p.saveLocked()
		}
	}
	return fmt.Errorf("站点 %q 不存在", name)
}

// KeyForTest 按指纹取一把 key 的明文与站点信息（仅面板「测试」用，进程内传递，不出网侧日志）。
func (p *Pool) KeyForTest(fp string) (Lease, bool) {
	p.mu.RLock()
	defer p.mu.RUnlock()
	eidx, kidx, ok := p.findLocked(fp)
	if !ok {
		return Lease{}, false
	}
	e := p.state.Endpoints[eidx]
	k := e.Keys[kidx]
	return Lease{Endpoint: e.Name, BaseURL: e.BaseURL, ModelMap: e.ModelMap, Fp: fp, Key: k.Key}, true
}

// sortedNames 辅助：按名称排序站点（面板稳定展示）。
func sortedNames(m map[string]bool) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func truncate(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n]) + "…"
}

// summarizeUpstreamErr 把上游错误压成「可诊断」的一行。
//
// 为什么不直接 truncate：new-api/中转站的错误是整段 JSON，真正有用的信息
// （哪个模型不存在、该线路下有哪些模型、余额多少）都在 error.message 末尾。
// 按字符硬切会把 message 切掉一半，用户只剩 "model_not_found" 和
// "你启用的线路 GPT 标准,国产模型,…" —— 完全不知道该怎么改。
// （2026-11-28 woken 站点的 last_err 就是这样被截成半截的。）
//
// 策略：
//   - 是 JSON 且带 error.message → 提取 code + message，丢掉无关字段；
//   - message 仍过长时保留**头部**（通常含「为什么」）并注明已省略；
//   - 非 JSON 原样，只在超长时保留头部。
func summarizeUpstreamErr(s string, n int) string {
	s = strings.TrimSpace(s)
	if s == "" {
		return ""
	}
	var env struct {
		Error struct {
			Code    string `json:"code"`
			Type    string `json:"type"`
			Message string `json:"message"`
		} `json:"error"`
		Message string `json:"message"`
	}
	if err := json.Unmarshal([]byte(s), &env); err == nil {
		code := env.Error.Code
		if code == "" {
			code = env.Error.Type
		}
		msg := env.Error.Message
		if msg == "" {
			msg = env.Message
		}
		if msg != "" || code != "" {
			out := msg
			if code != "" && !strings.Contains(msg, code) {
				out = "[" + code + "] " + msg
			}
			return clip(out, n)
		}
	}
	return clip(s, n)
}

// clip 保留头部，超长时补省略标记。
func clip(s string, n int) string {
	s = strings.TrimSpace(s)
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n]) + "…(已截断)"
}
