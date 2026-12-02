import json, os, urllib.request
B = "http://127.0.0.1:8900"
K = os.environ["WB2A_DRILL_KEY"]
M = os.environ["WB2A_DRILL_MODEL"]
H = {"Authorization": "Bearer " + K, "Content-Type": "application/json"}

def post(body, stream):
    h = dict(H)
    if stream:
        h["Accept"] = "text/event-stream"
    q = urllib.request.Request(B + "/v1/chat/completions", data=json.dumps(body).encode(), headers=h, method="POST")
    with urllib.request.urlopen(q, timeout=60) as r:
        return r.status, r.read().decode("utf-8", "replace")

try:
    st, t = post({"model": M, "messages": [{"role": "user", "content": "用中文解释什么是 HTTP 状态码 404，一句话"}], "stream": False}, False)
    d = json.loads(t); c = d["choices"][0]; ct = c["message"]["content"]
    print("CHAT http=%d n_choices=%d finish=%s nonempty=%s tokens=%s id_ok=%s" % (
        st, len(d["choices"]), c.get("finish_reason"),
        bool(ct.strip()) and ct.strip() != "OK",
        d.get("usage", {}).get("total_tokens", 0), "chatcmpl-" in d.get("id", "")))
    print("CONTENT=" + ct[:70].replace("\n", " "))
except Exception as e:
    print("CHAT_FAIL=" + repr(e))

try:
    st, t = post({"model": M, "messages": [{"role": "user", "content": "数到五，逐字输出"}], "stream": True}, True)
    ls = [l for l in t.splitlines() if l.startswith("data: ")]
    fr = [json.loads(l[6:]) for l in ls if "[DONE]" not in l]
    txt = "".join(f["choices"][0]["delta"].get("content", "") for f in fr)
    fin = [f["choices"][0].get("finish_reason") for f in fr]
    print("SSE http=%d frames=%d nonempty=%s finish_cnt=%s last=%s model_ok=%s leak=%s" % (
        st, len(fr), bool(txt), sum(1 for x in fin if x is not None),
        ls[-1].strip() if ls else "NONE",
        all(f.get("model") == M for f in fr), "__SHADOW_INTERNAL__" in t))
except Exception as e:
    print("SSE_FAIL=" + repr(e))
