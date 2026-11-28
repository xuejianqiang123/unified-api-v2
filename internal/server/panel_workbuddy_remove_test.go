// WorkBuddy 账号删除能力回归测试（Validation-First）。
//
// 背景：面板「账号」页 WorkBuddy 行只有「停用」，没有「删除」（其余 provider 都有），
// 根因是后端没有任何 WorkBuddy 删除端点。用户明确要求补齐。
//
// 设计约束（破坏性操作，必须守住的三条）：
//  1. 只删 auths/workbuddy-*.json，且只删**目标 uid 对应的那一个**文件；不接受任意路径。
//  2. 删之前先备份到 <auth_dir>/.trash/（凭证含 refresh token，误删要重走 OAuth）。
//  3. 删完必须把池子对齐——否则文件没了、进程内还在，重启才消失（等于假删除）。
package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"unified-api-v2/internal/auth"
	"unified-api-v2/internal/pool"
)

// wbDeleteFixture 造一个真实 auths 目录 + 池子里的对应账号。
// 返回 handler、auth 目录、目标 uid。
func wbDeleteFixture(t *testing.T) (*Handler, string, string) {
	t.Helper()
	dir := t.TempDir()
	uid := "user-abc"

	a := &auth.Auth{
		UID:          uid,
		AccessToken:  "at-secret",
		RefreshToken: "rt-secret",
		Nickname:     "tester",
		FilePath:     filepath.Join(dir, "workbuddy-"+uid+".json"),
	}
	if err := a.SaveAtomic(); err != nil {
		t.Fatalf("准备 auth 文件失败: %v", err)
	}

	p := pool.New("")
	p.Add(a)
	h := NewHandler(Config{Pool: p, AuthDir: dir, PanelEnabled: true})
	return h, dir, uid
}

func postJSON(h *Handler, path, body string) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	h.ServeHTTP(rec, req)
	return rec
}

// 端点必须存在：路由没注册时面板按钮点了只会 404。
func TestPanelWorkBuddyRemoveEndpointExists(t *testing.T) {
	h, _, uid := wbDeleteFixture(t)
	rec := postJSON(h, "/api/panel/workbuddy/remove", `{"uid":"`+uid+`"}`)
	if rec.Code == http.StatusNotFound {
		t.Fatalf("删除端点未注册（404）：body=%s", rec.Body.String())
	}
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d，期望 200；body=%s", rec.Code, rec.Body.String())
	}
}

// 成功删除：文件消失、池子剔除、有备份、响应带剩余数量。
func TestPanelWorkBuddyRemoveDeletesFileAndPoolEntry(t *testing.T) {
	h, dir, uid := wbDeleteFixture(t)
	path := filepath.Join(dir, "workbuddy-"+uid+".json")

	rec := postJSON(h, "/api/panel/workbuddy/remove", `{"uid":"`+uid+`"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d，期望 200；body=%s", rec.Code, rec.Body.String())
	}

	// 1) 原文件必须消失
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Errorf("凭证文件仍存在（err=%v），删除未生效", err)
	}
	// 2) 池子里必须不再有该 uid —— 否则"文件删了但还能用"，是假删除
	if got := h.cfg.Pool.AuthByUID(uid); got != nil {
		t.Errorf("池中仍残留 uid=%s（假删除：需重启才消失）", uid)
	}
	if n := len(h.cfg.Pool.List()); n != 0 {
		t.Errorf("删除后账号数 = %d，期望 0", n)
	}
	// 3) 必须留备份：凭证含 refresh token，直接 os.Remove 不可接受
	trash := filepath.Join(dir, ".trash")
	ents, err := os.ReadDir(trash)
	if err != nil || len(ents) == 0 {
		t.Fatalf("未找到备份（%s，err=%v）——误删后只能重走 OAuth", trash, err)
	}
	raw, err := os.ReadFile(filepath.Join(trash, ents[0].Name()))
	if err != nil {
		t.Fatalf("读备份失败: %v", err)
	}
	if !strings.Contains(string(raw), "rt-secret") {
		t.Errorf("备份内容不完整，缺少 refresh token")
	}
	// 4) 响应体给出剩余可核对的数量
	var out struct {
		OK      bool   `json:"ok"`
		Removed string `json:"removed"`
		Total   int    `json:"total"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatalf("响应不是合法 JSON: %v（%s）", err, rec.Body.String())
	}
	if !out.OK || out.Removed != uid || out.Total != 0 {
		t.Errorf("响应 = %+v，期望 ok=true removed=%s total=0", out, uid)
	}
}

// 只删目标账号：同目录其它账号不能被误伤。
func TestPanelWorkBuddyRemoveKeepsOtherAccounts(t *testing.T) {
	dir := t.TempDir()
	keep := &auth.Auth{
		UID: "user-keep", AccessToken: "at2",
		FilePath: filepath.Join(dir, "workbuddy-user-keep.json"),
	}
	drop := &auth.Auth{
		UID: "user-drop", AccessToken: "at3",
		FilePath: filepath.Join(dir, "workbuddy-user-drop.json"),
	}
	if err := keep.SaveAtomic(); err != nil {
		t.Fatal(err)
	}
	if err := drop.SaveAtomic(); err != nil {
		t.Fatal(err)
	}
	p := pool.New("")
	p.Add(keep)
	p.Add(drop)
	h := NewHandler(Config{Pool: p, AuthDir: dir, PanelEnabled: true})

	rec := postJSON(h, "/api/panel/workbuddy/remove", `{"uid":"user-drop"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d；body=%s", rec.Code, rec.Body.String())
	}
	if _, err := os.Stat(filepath.Join(dir, "workbuddy-user-keep.json")); err != nil {
		t.Errorf("其它账号文件被误删: %v", err)
	}
	if h.cfg.Pool.AuthByUID("user-keep") == nil {
		t.Errorf("其它账号被误从池中剔除")
	}
	if h.cfg.Pool.AuthByUID("user-drop") != nil {
		t.Errorf("目标账号仍在池中")
	}
}

// uid 不存在 / 为空 / 试图穿越路径：都必须拒绝，且不产生副作用。
func TestPanelWorkBuddyRemoveRejectsBadInput(t *testing.T) {
	cases := []struct {
		name string
		body string
		want int
	}{
		{"空 uid", `{"uid":""}`, http.StatusBadRequest},
		{"uid 不存在", `{"uid":"no-such-user"}`, http.StatusNotFound},
		{"路径穿越", `{"uid":"../../etc/passwd"}`, http.StatusBadRequest},
		{"非法 JSON", `not-json`, http.StatusBadRequest},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			h, dir, uid := wbDeleteFixture(t)
			rec := postJSON(h, "/api/panel/workbuddy/remove", tc.body)
			if rec.Code != tc.want {
				t.Errorf("状态 = %d，期望 %d；body=%s", rec.Code, tc.want, rec.Body.String())
			}
			// 拒绝路径不得动到真实账号
			if _, err := os.Stat(filepath.Join(dir, "workbuddy-"+uid+".json")); err != nil {
				t.Errorf("拒绝请求时误删了合法账号文件: %v", err)
			}
			if h.cfg.Pool.AuthByUID(uid) == nil {
				t.Errorf("拒绝请求时误从池中剔除了合法账号")
			}
		})
	}
}