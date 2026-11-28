package relay

import (
	"encoding/json"
	"fmt"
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
		e := EndpointState{Name: s.Name, BaseURL: strings.TrimRight(strings.TrimSpace(s.BaseURL), "/"), ModelMap: s.ModelMap}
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

// Pick 选下一把健康 key（跨请求 round-robin，跳过 disabled/冷却）。
// 没有健康 key 时返回 ok=false——调用方应把请求交给 provider 层 failover。
func (p *Pool) Pick() (Lease, bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	now := time.Now()
	type ref struct{ ep, ki int }
	var cands []ref
	for ei := range p.state.Endpoints {
		for ki := range p.state.Endpoints[ei].Keys {
			if p.healthy(p.state.Endpoints[ei].Keys[ki], now) {
				cands = append(cands, ref{ei, ki})
			}
		}
	}
	if len(cands) == 0 {
		return Lease{}, false
	}
	// 游标取模定位健康 key：
	//   - round_robin：每次 Pick 都推进，跨请求轮流使用（原行为）；
	//   - sticky：游标不动，成功请求持续用同一把；NoteFail 才推进换 key。
	// 冷却/停用的 key 已被 cands 剔除，取模天然跳过。
	idx := int(p.seq % uint64(len(cands)))
	if p.opts.SelectionMode == "round_robin" {
		p.seq++
	}
	chosen := cands[idx]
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
	k.LastErr = truncate(errMsg, 120)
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
		"priority": k.Priority, "consec_fails": k.ConsecFails, "err_total": k.ErrTotal,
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
