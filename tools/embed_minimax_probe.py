"""MiniMax /v1/embeddings 原始契约诊断：打印真实 HTTP status + body 结构，绝不回显 key。

用法（key 仅经环境变量注入）：
  MINIMAX_API_KEY=xxx backend/.venv/Scripts/python.exe tools/embed_minimax_probe.py
"""
from __future__ import annotations

import json
import os
import sys

import httpx

KEY = os.environ.get("MINIMAX_API_KEY", "")
if not KEY:
    print("缺少 MINIMAX_API_KEY 环境变量", file=sys.stderr)
    sys.exit(2)

URL = "https://api.minimax.cn/v1/embeddings"


def main() -> int:
    payload = {
        "model": "embo-01",
        "texts": ["晚上十点后客厅灯保持低亮度"],
        "type": "query",
    }
    headers = {
        "Authorization": f"Bearer {KEY}",
        "Content-Type": "application/json",
    }
    try:
        with httpx.Client(timeout=httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0)) as c:
            resp = c.post(URL, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        print(f"HTTP ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"HTTP {resp.status_code}")
    print(f"Content-Type: {resp.headers.get('content-type')}")
    text = resp.text
    try:
        body = resp.json()
        summary = {
            "顶层 keys": list(body.keys()),
            "base_resp": body.get("base_resp"),
            "data 类型": type(body.get("data")).__name__,
            "data 每项 keys": list(body["data"][0].keys()) if isinstance(body.get("data"), list) and body["data"] else None,
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    except ValueError:
        pass
    print("Body 前 1200 字符（可能暴露输入文本，但不含 key）：")
    print(text[:1200])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())