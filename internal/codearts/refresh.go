package codearts

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
	"unified-api-v2/internal/vault"
)

// RefreshLeadTime 是「该去续期」的剩余时间阈值。
//
// 2026-11-25 实测：单次 STS 有效期只有 2 小时（21:16:27 落盘 → 23:16:26 到期），
// 原 2 小时阈值等于整个寿命：凭据刚导入就处于待刷新状态，一旦那次刷新失败，
// 再没有第二次机会，直接掉到过期（面板 healthy=0）。改为 30 分钟，配合 5 分钟
// 检查周期可重试 6 次；到期时间未知时不主动打扰。
const RefreshLeadTime = 30 * time.Minute

// refreshBackoffs 连续失败退避阶梯；refresh_token 失效属终态，单独按 24h 处理。
var refreshBackoffs = []time.Duration{time.Minute, 5 * time.Minute, 30 * time.Minute}

// needsRefreshAt 判断凭据是否临近或已经过期。
func needsRefreshAt(cred Credential) bool {
	if cred.ExpiresAt == "" {
		return false
	}
	t, err := time.Parse(time.RFC3339, cred.ExpiresAt)
	if err != nil {
		return false
	}
	return time.Until(t) < RefreshLeadTime
}

// NeedsIDERefresh 判断是否需要续期。读不到凭据返回 true。
//
// 注意：这是**建议性**判断，调用方仍应容忍刷新失败并保留旧凭据 ——
// IDE 可能没开、可能换了 Windows 用户，那时不该把还能用的旧凭据丢掉。
func (c *Client) NeedsIDERefresh() bool {
	if c == nil || c.credPath == "" {
		return false
	}
	cred, err := c.Credential()
	if err != nil {
		return true
	}
	return needsRefreshAt(cred)
}

// EnsureFresh 在凭据临近/已经过期时同步续期，返回当前生效的凭据。
//
// 三个关键点（对应 2026-11-25 面板"异常"事故）：
//  1. 由健康判定、聊天入口与后台检查共用，发现过期立即续期，不再等 ticker；
//  2. refreshMu 单飞 + 锁内二次检查：refresh_token 一次性轮换，并发刷新会
//     让第二路拿到 "has been used" 并被误判成终态；
//  3. 失败按 1m → 5m → 30m 退避，终态 24h，避免面板 15 秒轮询打爆上游。
//
// 刷新失败时返回旧凭据与错误：旧凭据还能用就不清空（现有策略不变）。
func (c *Client) EnsureFresh(ctx context.Context, takeover bool) (Credential, error) {
	if c == nil || c.credPath == "" {
		return Credential{}, ErrNoCredential
	}
	cred, err := c.Credential()
	if err != nil || !needsRefreshAt(cred) {
		return cred, err
	}

	c.refreshMu.Lock()
	defer c.refreshMu.Unlock()

	// 锁内二次检查：等锁期间可能已被另一路刷新成功。
	cred, err = c.Credential()
	if err != nil || !needsRefreshAt(cred) {
		return cred, err
	}
	if remaining := time.Until(c.refreshAfter); remaining > 0 {
		return cred, fmt.Errorf("codearts: 续期退避中，%s 后重试", remaining.Round(time.Second))
	}

	// 进程内单飞不够：重载时 watchdog 与部署脚本可能同时拉起两个网关，
	// 两个进程各持一把内存锁，仍然会串行消费同一枚 refresh_token
	// （实测 2026-11-25 23:37:29 的 STS5.1806 has been used）。
	release, ok := c.acquireRefreshFileLock(ctx)
	if !ok {
		return cred, fmt.Errorf("codearts: 另一个进程正在续期，本次跳过")
	}
	defer release()

	// 等文件锁期间另一进程可能已换票成功，再查一次，避免无谓轮换。
	cred, err = c.Credential()
	if err != nil || !needsRefreshAt(cred) {
		return cred, err
	}

	if takeover {
		err = c.RefreshOwn(ctx)
	} else {
		err = c.RefreshFromIDE()
	}
	if err != nil {
		c.refreshFailures++
		i := c.refreshFailures - 1
		if i >= len(refreshBackoffs) {
			i = len(refreshBackoffs) - 1
		}
		d := refreshBackoffs[i]
		if errors.Is(err, ErrRefreshTerminal) {
			d = 24 * time.Hour
		}
		c.refreshAfter = time.Now().Add(d)
		return cred, err
	}
	c.refreshFailures = 0
	c.refreshAfter = time.Time{}
	return c.Credential()
}

// acquireRefreshFileLock 用 O_CREATE|O_EXCL 抢跨进程续期锁。
// refresh_token 一次性轮换：重载时两个网关进程同时启动，仅靠进程内 mutex
// 挡不住 STS5.1806 "has been used"。陈旧锁（进程崩溃遗留）超过 2 分钟由等待方接管。
func (c *Client) acquireRefreshFileLock(ctx context.Context) (func(), bool) {
	path := c.credPath + ".refresh.lock"
	const stale = 2 * time.Minute
	for {
		f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
		if err == nil {
			_, _ = f.WriteString(strconv.FormatInt(time.Now().UnixNano(), 10))
			_ = f.Close()
			return func() { _ = os.Remove(path) }, true
		}
		if !os.IsExist(err) {
			return nil, false
		}
		if b, rerr := os.ReadFile(path); rerr == nil && len(b) > 0 {
			if ns, perr := strconv.ParseInt(strings.TrimSpace(string(b)), 10, 64); perr == nil {
				if time.Since(time.Unix(0, ns)) > stale {
					_ = os.Remove(path)
					continue
				}
			}
		}
		select {
		case <-ctx.Done():
			return nil, false
		case <-time.After(200 * time.Millisecond):
		}
	}
}

// RefreshFromIDE 从本机 IDE 重新读凭据并写回账号文件。
//
// 只读 IDE、不写 IDE：IDE 自己负责续期，这里只是把它已经续好的那份抄过来。
// 这是「不碰 refresh_token」策略的延伸 —— 网关始终不持有续期权。
func (c *Client) RefreshFromIDE() error {
	if c == nil || c.credPath == "" {
		return fmt.Errorf("codearts: 未配置凭据路径")
	}
	cred, err := ImportFromIDE()
	if err != nil {
		return err
	}
	if err := SaveCredential(c.credPath, cred); err != nil {
		return err
	}
	// 让下一次 Credential() 立刻读到新值，而不是等文件轮询。
	c.mu.Lock()
	c.last = cred
	c.mu.Unlock()
	return nil
}

// SaveCredential 把一份凭据合并进账号文件：同名覆盖、按 STS 到期去重、保留其他账号。
//
// 为什么需要「按到期时间取最新」：历史版本曾因 name 未写回而把同一次登录追加成
// 多条，若按「第一个」读取会一直用到快过期那份（表现为「刚导入就报过期」）。
func SaveCredential(path string, cred Credential) error {
	if cred.Name == "" {
		cred.Name = credentialName(cred)
	}
	if cred.Name == "" {
		cred.Name = "codearts"
	}

	var accounts []Credential
	if raw, err := vault.ReadFile(path); err == nil {
		var doc struct {
			Accounts []Credential `json:"accounts"`
		}
		if json.Unmarshal(raw, &doc) == nil {
			accounts = doc.Accounts
		}
	}

	replaced := false
	for i := range accounts {
		if credentialName(accounts[i]) == cred.Name {
			accounts[i] = cred
			replaced = true
			break
		}
	}
	if !replaced {
		accounts = append(accounts, cred)
	}

	// 同名归并：只保留 STS 到期最晚的一条（RFC3339 可直接字典序比较）。
	best := map[string]Credential{}
	order := make([]string, 0, len(accounts))
	for _, a := range accounts {
		key := credentialName(a)
		if key == "" {
			key = "codearts"
		}
		cur, ok := best[key]
		if !ok {
			best[key] = a
			order = append(order, key)
			continue
		}
		if a.ExpiresAt > cur.ExpiresAt {
			best[key] = a
		}
	}
	out := make([]Credential, 0, len(order))
	for _, key := range order {
		out = append(out, best[key])
	}

	raw, err := json.MarshalIndent(struct {
		Accounts []Credential `json:"accounts"`
	}{out}, "", "  ")
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	// 0600：凭据等价于账号密码，同机其他用户不该能读。
	// 写盘即加密：此后该文件是密文，密钥在 data/.vaultkey。
	if err := vault.WriteFile(path, raw); err != nil {
		return err
	}
	// 覆盖写不会改权限（旧文件可能是 0644），显式收紧一次。
	if err := os.Chmod(path, 0o600); err != nil {
		log.Printf("codearts: 收紧凭据文件权限失败（不影响使用）: %v", err)
	}
	return nil
}

// credentialName 取账号显示名：优先 Name，空则从 refresh_token 解。
func credentialName(c Credential) string {
	if c.Name != "" {
		return c.Name
	}
	if n := IdentityFromCredential(c).Name; n != "" {
		return n
	}
	return c.UserName
}

// ecdsaGenerate 抽出生成逻辑，供登录时生成新 DPoP 密钥。
func ecdsaGenerate() (*ecdsa.PrivateKey, error) {
	return ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
}
