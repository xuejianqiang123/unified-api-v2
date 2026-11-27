package relay

import (
	"fmt"
	"net/url"
	"strings"
)

// chatCompletionsURL 把用户填写的 base_url 归一到标准 chat/completions 端点。
//
// 用户可能填 https://host/v1、https://host、https://host/openai/v1，
// 甚至直接填完整端点；直接追加 "/v1/chat/completions" 会产生 "/v1/v1/..."。
// 判定只看路径末段，避免误伤带自定义前缀的中转站。
func chatCompletionsURL(base string) (string, error) {
	raw := strings.TrimSpace(base)
	if raw == "" {
		return "", fmt.Errorf("base_url 不能为空")
	}
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return "", fmt.Errorf("base_url 非法（须为 http/https 完整地址）: %q", raw)
	}
	path := strings.TrimRight(u.Path, "/")
	switch {
	case strings.HasSuffix(path, "/v1/chat/completions"):
		// 用户已填完整端点，原样使用。
	case strings.HasSuffix(path, "/v1"):
		path += "/chat/completions"
	default:
		path += "/v1/chat/completions"
	}
	u.Path = path
	u.RawPath = ""       // 避免旧的转义路径覆盖新 Path
	u.RawQuery = ""      // base_url 上的 query 不属于端点，清掉
	u.Fragment = ""
	return u.String(), nil
}
