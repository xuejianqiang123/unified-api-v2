package server

import (
	"context"
	"sync"
)

// accountProbe 是 per-request 的账号标签记录器。
//
// 存在意义：codearts / loomy 的实际账号由 provider 内部决定（后者还做多账号
// 轮询），分发层无法凭配置推断。probe 随每次 provider 尝试的 capture 创建，
// 经 request context 注入 Chat，由真正知道账号的一方写入，再由埋点读取。
//
// 并发安全：每个请求/每次 failover 尝试各有自己的 probe，天然隔离；锁只用于
// 防止同一请求内换号重试时的读写竞争。
type accountProbe struct {
	mu   sync.Mutex
	name string
}

func (p *accountProbe) set(name string) {
	if p == nil || name == "" {
		return
	}
	p.mu.Lock()
	p.name = name
	p.mu.Unlock()
}

func (p *accountProbe) get() string {
	if p == nil {
		return ""
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.name
}

type ctxKeyAccountProbe struct{}

// withAccountProbe 把 probe 注入 provider 请求的 context。
func withAccountProbe(ctx context.Context, p *accountProbe) context.Context {
	return context.WithValue(ctx, ctxKeyAccountProbe{}, p)
}

// accountProbeFrom 取回当前请求的 probe；未注入时返回 nil（调用方须容忍）。
func accountProbeFrom(ctx context.Context) *accountProbe {
	p, _ := ctx.Value(ctxKeyAccountProbe{}).(*accountProbe)
	return p
}
