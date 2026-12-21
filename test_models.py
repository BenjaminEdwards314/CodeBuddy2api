"""批量测试 CodeBuddy2api 代理透传的模型名是否真实可用。"""
import json
import time
import urllib.request

BASE = "http://127.0.0.1:8001/codebuddy/v1/chat/completions"
PASSWORD = "cb_local_pwd"

# 候选模型名
CANDIDATES = [
    "hy4std", "hy4flash-free", "hy4flash", "minimax-m4", "qwen4-max",
    "minimax-m4-highspeed", "deepseek-v4.1-flash", "glm-5.4", "glm-5.3",
    "glm-5.3-flash", "glm-5.2", "space-bunny", "minimax-m3.1-flash",
    "kimi-k3.1-pro", "kimi-k3-1", "kimi-k2.8-preview", "deepseek-v4-pro",
    "step-5", "mimo-v2.6-pro",
]

PROMPT = "你好，请用一句话回复：1+1等于几。"


def test_model(model):
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": PROMPT}],
        "stream": False,
        "max_tokens": 64,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(BASE, data=data, method="POST")
    req.add_header("Authorization", f"Bearer {PASSWORD}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            obj = json.loads(body)
            if "error" in obj:
                return False, f"error: {obj['error'].get('message', '')[:120]}"
            msg = obj.get("choices", [{}])[0].get("message", {})
            content = msg.get("content", "")
            return True, content[:80]
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")[:200]
        return False, f"HTTP {e.code}: {detail}"
    except Exception as e:
        return False, f"exc: {type(e).__name__}: {str(e)[:120]}"


def main():
    results = []
    for m in CANDIDATES:
        ok, info = test_model(m)
        results.append((m, ok, info))
        tag = "OK  " if ok else "FAIL"
        print(f"[{tag}] {m:28s} {info}")
        time.sleep(0.3)
    ok_models = [m for m, ok, _ in results if ok]
    print("\n==== 可用模型 ====")
    print(", ".join(ok_models))
    print(f"\n总计: {len(ok_models)}/{len(CANDIDATES)} 可用")


if __name__ == "__main__":
    main()
