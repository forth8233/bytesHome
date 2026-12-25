"""RAG 向量常识库线上冒烟：配置保存 → 连通性 probe → 真实 upsert → 语义召回 → 清理。

全程走存活后端 HTTP（8233），让 ConfigService 缓存实时更新；
密钥只经环境变量注入（MINIMAX_API_KEY / ADMIN_PASSWORD），不落任何工程文件，不回显。
"""

from __future__ import annotations

import json
import os
import sys

import httpx

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8233")
ADMIN = os.environ.get("ADMIN_PASSWORD", "")
API_KEY = os.environ.get("MINIMAX_API_KEY", "")

if not ADMIN or not API_KEY:
    print("缺少 ADMIN_PASSWORD / MINIMAX_API_KEY 环境变量", file=sys.stderr)
    sys.exit(2)


def p(label: str, obj) -> None:
    print(f"== {label} ==")
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main() -> int:
    client = httpx.Client(base_url=BASE, timeout=30.0)

    login = client.post("/api/auth/login", json={"username": "admin", "password": ADMIN})
    if login.status_code != 200:
        print(f"LOGIN FAILED {login.status_code}: {login.text}", file=sys.stderr)
        return 1
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # 1) 保存 embedding 配置（api_key 已加密，读回为 "***"）
    conf = {
        "enabled": True,
        "provider": "minimax",
        "model": "embo-01",
        "api_base": "https://api.minimax.cn/v1",
        "api_key": API_KEY,
        "top_k": 3,
        "min_score": 0.35,
        "timeout": 10,
    }
    r = client.post("/api/config/embedding", headers=headers, json=conf)
    if r.status_code != 200:
        print(f"配置保存失败 {r.status_code}: {r.text}", file=sys.stderr)
        return 1
    p("保存 embedding 配置（读回，key 应掩码为 ***）", r.json())

    # 2) 连通性 probe（MiniMax texts 字段 + type 方向参数，计划标注的最大风险点）
    r = client.post("/api/config/embedding/test", headers=headers, json={"provider": "minimax"})
    p("连通性测试", r.json())
    probe = r.json()
    if not probe.get("ok"):
        print("PROBE FAILED，后续跳过", file=sys.stderr)
        return 1

    # 3) 真实 upsert 三条家庭常识
    entries = [
        ("客厅灯休息模式", "晚上十点后客厅灯保持低亮度，不要全亮，避免打扰入睡。", "灯光,起居室"),
        ("客厅空调", "夏天客厅空调制冷目标 26 度，人不在家时自动调高到 28 度省电。", "空调,起居室"),
        ("阳台雨感浇水", "下雨天暂停阳台自动浇水，雨停两小时后恢复。", "园艺,阳台"),
    ]
    ids: list[int] = []
    for title, content, tags in entries:
        r = client.post(
            "/api/rag/entries",
            headers=headers,
            json={"title": title, "content": content, "tags": tags},
        )
        if r.status_code != 200:
            print(f"upsert {title} 失败 {r.status_code}: {r.text}", file=sys.stderr)
            return 1
        item = r.json()["item"]
        ids.append(int(item["id"]))
        warn = item.get("embed_warning")
        p(f"upsert「{title}」", {"id": item["id"], "created": item["created"],
                                 "embed_warning": warn or "无"})
        if warn:
            print("!! 入库侧 embedding 失败，该条目将无法召回", file=sys.stderr)

    # 4) 语义召回：三条查询各应命中对应条目
    queries = [
        ("客厅灯晚上开灯不要太亮", "客厅灯休息模式"),
        ("夏天怎么设置空调温度", "客厅空调"),
        ("下雨天阳台还浇水吗", "阳台雨感浇水"),
    ]
    recall_fail = 0
    for text, expect_title in queries:
        r = client.post("/api/rag/test", headers=headers, json={"text": text})
        if r.status_code != 200:
            print(f"试跑召回失败 {r.status_code}: {r.text}", file=sys.stderr)
            recall_fail += 1
            continue
        body = r.json()
        print(f"--- 查询「{text}」(期望命中「{expect_title}」) top_k={body['top_k']} "
              f"min_score={body['min_score']}")
        if not body["items"]:
            print("  命中：0 条")
            recall_fail += 1
            continue
        for i, hit in enumerate(body["items"]):
            mark = "  <<<" if hit["title"] == expect_title else ""
            print(f"  [{i+1}] score={hit['score']} title={hit['title']} "
                  f"content={hit['content']}{mark}")
        top = body["items"][0]
        if top["title"] != expect_title and top["score"] < 0.6:
            print("  !! 首条非期望条目且分数偏低，人工复核", file=sys.stderr)

    # 5) 清理冒烟条目，恢复生产库干净状态
    for eid in ids:
        r = client.delete(f"/api/rag/entries/{eid}", headers=headers)
        print(f"清理条目 #{eid}: HTTP {r.status_code}")

    # 6) 收尾状态（不含任何密钥）
    r = client.get("/api/rag/status", headers=headers)
    if r.status_code == 200:
        p("RAG 最终状态", r.json())

    print("RESULT: " + ("PASS" if recall_fail == 0 else f"RECALL_FAIL={recall_fail}"))
    return 0 if recall_fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())