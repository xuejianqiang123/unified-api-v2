package relay

import "testing"

func TestChatCompletionsURL(t *testing.T) {
	cases := []struct {
		name string
		base string
		want string
	}{
		{"base 已含 /v1", "https://api.example.com/v1", "https://api.example.com/v1/chat/completions"},
		{"base 含 /v1 与尾斜杠", "https://api.example.com/v1/", "https://api.example.com/v1/chat/completions"},
		{"base 不含 /v1", "https://api.example.com", "https://api.example.com/v1/chat/completions"},
		{"自定义路径含 /v1", "https://api.example.com/openai/v1", "https://api.example.com/openai/v1/chat/completions"},
		{"base 已是完整端点", "https://api.example.com/v1/chat/completions", "https://api.example.com/v1/chat/completions"},
		{"base 带 query 参数", "https://api.example.com/v1?foo=bar", "https://api.example.com/v1/chat/completions"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := chatCompletionsURL(tc.base)
			if err != nil {
				t.Fatalf("chatCompletionsURL(%q) 报错: %v", tc.base, err)
			}
			if got != tc.want {
				t.Fatalf("chatCompletionsURL(%q) = %q，期望 %q", tc.base, got, tc.want)
			}
		})
	}
}

func TestChatCompletionsURLRejectsBadBase(t *testing.T) {
	for _, base := range []string{"", "  ", "not-a-url", "ftp://api.example.com/v1"} {
		if _, err := chatCompletionsURL(base); err == nil {
			t.Fatalf("非法 base_url %q 应被拒绝", base)
		}
	}
}
