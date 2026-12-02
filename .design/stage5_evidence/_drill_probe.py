import json, os, urllib.request
BASE="http://127.0.0.1:8900"
KEY=os.environ["WB2A_DRILL_KEY"]
MODEL=os.environ["WB2A_DRILL_MODEL"]
OUT=os.environ["WB2A_DRILL_OUT"]
hdr={"Authorization":"Bearer "+KEY,"Content-Type":"application/json"}
def post(path, body, stream=False):
    h=dict(hdr)
    if stream: h["Accept"]="text/event-stream"
    req=urllib.request.Request(BASE+path, data=json.dumps(body).encode(), headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status, r.read().decode("utf-8","replace")
# non-stream chat
try:
    st,txt=post("/v1/chat/completions",{"model":MODEL,"messages":[{"role":"user","content":"用中文解释什么是 HTTP 状态码 404，一句话"}],"stream":False})
    d=json.loads(txt); c=d["choices"][0]; content=c["message"]["content"]
    print("CHAT http=%d choices=%d finish=%s content_nonempty=%s usage_tokens=%s id_ok=%s"%(
        st,len(d["choices"]),c.get("finish_reason"),bool(content.strip()) and content.strip()!="OK",
        d.get("usage",{}).get("total_tokens",0),"chatcmpl-" in d.get("id","")))
    print("CONTENT_PREVIEW="+content[:80].replace("\n"," "))
except Exception as e:
    print("CHAT_FAIL=%s"%e)
# stream SSE
try:
    st,txt=post("/v1/chat/completions",{"model":MODEL,"messages":[{"role":"user","content":"数到五，逐字输出"}],"stream":True},stream=True)
    ls=[l for l in txt.splitlines() if l.startswith("data: ")]
    frames=[json.loads(l[6:]) for l in ls if "[DONE]" not in l]
    text="".join(f["choices"][0]["delta"].get("content","") for f in frames)
    fr=[f["choices"][0].get("finish_reason") for f in frames]
    print("SSE http=%d frames=%d text_nonempty=%s finish_count=%s last=%s model_ok=%s leak=%s"%(
        st,len(frames),bool(text),sum(1 for x in fr if x is not None),ls[-1].strip() if ls else "NONE",
        all(f.get("model")==MODEL for f in frames),"__SHADOW_INTERNAL__" in txt))
except Exception as e:
    print("SSE_FAIL=%s"%e)
