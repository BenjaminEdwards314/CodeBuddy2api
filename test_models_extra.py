"""补充探测：针对新发现的可用模型及其近邻变体。"""
import json
import time
import urllib.request

BASE = "http://127.0.0.1:8001/codebuddy/v1/chat/completions"
PASSWORD = "cb_local_pwd"

CANDIDATES = [
    "hy4std", "hy4flash-free", "hy4flash", "minimax-m4", "qwen4-max",
    "minimax-m4-highspeed", "deepseek-v4.1-flash", "glm-5.4", "glm-5.3",
    "glm-5.3-flash", "glm-5.2", "space-bunny", "minimax-m3.1-flash",
    "kimi-k3.1-pro", "kimi-k3-1", "kimi-k2.8-preview", "deepseek-v4-pro",
    "step-5", "mimo-v2.6-pro",
]

PROMPT = "用一句话回复：1+1=?"


def test_model(model):
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": PROMPT}],
        "stream": False,
        "max_tokens": 32,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(BASE, data=data, method="POST")
    req.add_header("Authorization", f"Bearer {PASSWORD}")
    req.add_header("Content-Type", "application/json")
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            obj = json.loads(body)
            if "error" in obj:
                return False, f"err:{obj['error'].get('message','')[:80]}"
            content = obj.get("choices", [{}])[0].get("message", {}).get("content", "")
            return True, content[:60]
    except urllib.error.HTTPError as e:
        return False, f"HTTP{e.code}:{e.read().decode('utf-8','ignore')[:100]}"
    except Exception as e:
        return False, f"exc:{type(e).__name__}"


def main():
    for m in CANDIDATES:
        ok, info = test_model(m)
        print(f"[{'OK  ' if ok else 'FAIL'}] {m:28s} {info}  ({time.time()-start:.1f}s)" if False else f"[{'OK  ' if ok else 'FAIL'}] {m:28s} {info}")
        time.sleep(0.2)
    print("\ndone")


if __name__ == "__main__":
    main()
