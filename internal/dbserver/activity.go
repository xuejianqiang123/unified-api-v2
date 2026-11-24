// activity.go 豆包 provider 侧的请求记录环形缓冲。
//
// 为什么放在 dbserver：豆包请求在 dbserver 内就写完响应（统一层的 dispatchUnifiedAlias
// 直接 return），统一层拿不到它的状态码与所选账号；而账号名与模型在此处天然可得。
// 记录经 loopback 管理端点 /admin/activity 暴露，仅统一面板读取，不对外。
//
// 只存元数据，不落请求体 / Cookie / api key。
//
// 持久化：配置 ActivityFile 后每次请求追加 JSONL、启动时回放，进程重启不清零；
// 未配置时保持纯内存语义（测试零回归）。
package dbserver

import (
	"bufio"
	"encoding/json"
	"log"
	"net/http"
	"os"
	"sort"
	"strconv"
	"sync"
	"time"
)

const dbActivityCap = 200

type dbActivityEntry struct {
	At      time.Time `json:"at"`
	Account string    `json:"account"`
	Model   string    `json:"model"`
	// ModelName 是 Model 内部 key 的可读名（例：auto 的 key "9" → "auto"）。
	// 面板「实际所用模型」以它为准，避免把内部数字 key 当模型名展示。
	ModelName string `json:"model_name,omitempty"`
	Alias     string `json:"alias,omitempty"`
	Status    int    `json:"status"`
	MS        int64  `json:"ms"`
	Stream    bool   `json:"stream"`
	Tokens    int    `json:"tokens"` // -1 = 未采集（豆包侧不回 usage 时保持 -1）
	// Superseded=true 表示这条是被 failover 替换掉的失败尝试，不是最终响应。
	Superseded bool `json:"superseded,omitempty"`
}

type dbActivityStore struct {
	mu    sync.Mutex
	items []dbActivityEntry
	next  int
	path  string
	// appendMu 独立于 mu，磁盘 IO 不阻塞面板读取。
	appendMu sync.Mutex
	writes   int
}

var dbActivity = &dbActivityStore{items: make([]dbActivityEntry, dbActivityCap)}

// MarkSuperseded 把 since 之后的最近一条豆包记录标为「已被 failover 替换」。
// 由统一层在切候选时通过 Config 回调调用：只改内存标记，不新增记录、不双计。
func MarkSuperseded(since time.Time) {
	dbActivity.mu.Lock()
	defer dbActivity.mu.Unlock()
	for i := 1; i <= len(dbActivity.items); i++ {
		e := dbActivity.items[(dbActivity.next-i+len(dbActivity.items))%len(dbActivity.items)]
		if e.At.IsZero() || e.At.Before(since) {
			break
		}
		e.Superseded = true
		dbActivity.items[(dbActivity.next-i+len(dbActivity.items))%len(dbActivity.items)] = e
		return
	}
}

// SetActivityFile 开启豆包请求日志落盘并从文件回放。空 path 表示不启用。
// 由 cmd/server 在装配 dbserver 时调用一次，不在请求路径上执行。
func SetActivityFile(path string) {
	if path == "" {
		return
	}
	dbActivity.mu.Lock()
	dbActivity.path = path
	dbActivity.mu.Unlock()
	dbActivity.replay()
}

func (s *dbActivityStore) replay() {
	s.mu.Lock()
	path := s.path
	s.mu.Unlock()
	if path == "" {
		return
	}
	f, err := os.Open(path)
	if err != nil {
		return
	}
	defer f.Close()
	var rows []dbActivityEntry
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 16<<10), 512<<10)
	for sc.Scan() {
		if len(sc.Bytes()) == 0 {
			continue
		}
		var e dbActivityEntry
		if json.Unmarshal(sc.Bytes(), &e) != nil || e.At.IsZero() {
			continue
		}
		rows = append(rows, e)
	}
	if len(rows) == 0 {
		return
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i].At.Before(rows[j].At) })
	if len(rows) > len(s.items) {
		rows = rows[len(rows)-len(s.items):]
	}
	s.mu.Lock()
	for _, e := range rows {
		s.items[s.next] = e
		s.next = (s.next + 1) % len(s.items)
	}
	s.mu.Unlock()
}

func recordDBActivity(e dbActivityEntry) {
	if e.At.IsZero() {
		e.At = time.Now()
	}
	dbActivity.mu.Lock()
	dbActivity.items[dbActivity.next] = e
	dbActivity.next = (dbActivity.next + 1) % len(dbActivity.items)
	path := dbActivity.path
	dbActivity.mu.Unlock()
	if path == "" {
		return
	}
	b, err := json.Marshal(e)
	if err != nil {
		return
	}
	dbActivity.appendMu.Lock()
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
	if err == nil {
		_, err = f.Write(append(b, '\n'))
		if cerr := f.Close(); err == nil {
			err = cerr
		}
	}
	dbActivity.appendMu.Unlock()
	if err != nil {
		log.Printf("豆包请求日志落盘失败（不影响请求）: %v", err)
		return
	}
	dbActivity.appendMu.Lock()
	dbActivity.writes++
	needCompact := dbActivity.writes >= len(dbActivity.items)*2
	if needCompact {
		dbActivity.writes = 0
	}
	dbActivity.appendMu.Unlock()
	if needCompact {
		dbActivity.compact(path)
	}
}

// compact 把文件重写为最近 cap 条，防无限增长。
func (s *dbActivityStore) compact(path string) {
	s.appendMu.Lock()
	defer s.appendMu.Unlock()
	rows := s.snapshot(len(s.items))
	if len(rows) == 0 {
		return
	}
	tmp := path + ".tmp"
	f, err := os.OpenFile(tmp, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600)
	if err != nil {
		return
	}
	w := bufio.NewWriter(f)
	for i := len(rows) - 1; i >= 0; i-- {
		b, merr := json.Marshal(rows[i])
		if merr != nil {
			continue
		}
		_, _ = w.Write(append(b, '\n'))
	}
	_ = w.Flush()
	_ = f.Close()
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
	}
}

// snapshot 最近 n 条（新的在前）；未写满时遇到零值槽位即止，不伪造历史。
func (s *dbActivityStore) snapshot(n int) []dbActivityEntry {
	s.mu.Lock()
	defer s.mu.Unlock()
	if n <= 0 || n > len(s.items) {
		n = len(s.items)
	}
	out := make([]dbActivityEntry, 0, n)
	for i := 1; i <= len(s.items) && len(out) < n; i++ {
		e := s.items[(s.next-i+len(s.items))%len(s.items)]
		if e.At.IsZero() {
			break
		}
		out = append(out, e)
	}
	return out
}

// adminActivity GET /admin/activity?limit=N 最近请求记录（loopback 面板专用）。
func (s *Server) adminActivity(w http.ResponseWriter, r *http.Request) {
	limit := dbActivityCap
	if v := r.URL.Query().Get("limit"); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 {
			limit = n
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{"entries": dbActivity.snapshot(limit), "capacity": dbActivityCap})
}
