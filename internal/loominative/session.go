// Package loominative 对接 Loomy 桌面端的 OpenAI 兼容网关（loomyad.xunfei.cn/api/v1）。
//
// 与 internal/loomy（网页聊天后端）的差别：这里是原生 messages[] 协议，
// tools / 图片 / reasoning / 长上下文全部由上游原生支持，不需要压成单条 content、
// 多轮灌入或模拟工具。协议依据来自 loomy2api 逆向的官方桌面客户端 0.9.39。
package loominative

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"time"
)

// Session 是桌面端 auth-session.json 的只读快照。
// 不复制凭据到别处、不写回原文件；只保留进程内字段供请求使用。
type Session struct {
	Session   string `json:"session"`
	UserID    string `json:"userid"`
	Phone     string `json:"phone"`
	UpdatedAt int64  `json:"updatedAt"`
}

const sessionLifetime = 14 * 24 * time.Hour

// IsExpired 判断登录态是否超过上游签发的 14 天有效期。
// updatedAt 缺失（0）时保守判为过期，避免拿一个不知道什么时候的 token 打上游。
func (s Session) IsExpired(now time.Time) bool {
	if s.Session == "" || s.UpdatedAt <= 0 {
		return true
	}
	return now.Sub(time.UnixMilli(s.UpdatedAt)) >= sessionLifetime
}

// DefaultRoot 返回本机 Loomy 的配置根目录；非 Windows 返回空串（桌面端只支持 Windows）。
func DefaultRoot() string {
	if runtime.GOOS != "windows" {
		return ""
	}
	return filepath.Join(os.Getenv("PUBLIC"), "Loomy")
}

// DiscoverSession 在 root 下寻找 auth-session.json，兼容两种布局：
//   - 新版（0.9.38+）：<root>/<hash>/userData/auth-session.json
//   - 旧版（社区文档）：<root>/userData/auth-session.json
//
// 旧版直接命中即返回；新版按目录名字典序取第一个有效文件（通常只有一个用户目录）。
// 找不到时返回 error，调用方据此回退 web 链路。
func DiscoverSession(root string) (Session, error) {
	if root == "" {
		return Session{}, errors.New("Loomy 配置根目录未知（仅 Windows 支持）")
	}
	legacy := filepath.Join(root, "userData", "auth-session.json")
	if s, err := readSession(legacy); err == nil {
		return s, nil
	}

	entries, err := os.ReadDir(root)
	if err != nil {
		return Session{}, fmt.Errorf("读取 %s: %w", root, err)
	}
	for _, e := range entries {
		if !e.IsDir() || e.Name() == "userData" || e.Name() == ".migration" {
			continue
		}
		path := filepath.Join(root, e.Name(), "userData", "auth-session.json")
		if s, err := readSession(path); err == nil {
			return s, nil
		}
	}
	return Session{}, fmt.Errorf("未在 %s 下找到 auth-session.json", root)
}

func readSession(path string) (Session, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return Session{}, err
	}
	var s Session
	if err := json.Unmarshal(raw, &s); err != nil {
		return Session{}, fmt.Errorf("解析 %s: %w", path, err)
	}
	if s.Session == "" {
		return Session{}, fmt.Errorf("%s 的 session 为空", path)
	}
	return s, nil
}
