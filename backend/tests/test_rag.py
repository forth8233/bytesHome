"""RAG 向量常识库测试：服务层 + 双流注入 + API 鉴权/CRUD。

全用确定性 FakeEmbedder（本地散列向量），feed 失败用 fail=True 模式，
任何用例都不触发真实 embedding 网络请求。

注意：embedding 相关 API 测试会改写 DB 里 llm.embedding 配置，autouse
fixture _clean_rag 每个用例后把配置复位为默认（关闭态）。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select

from app.agent.context import ContextBuilder
from app.chat.prompt import build_messages as chat_build_messages
from app.db.models import Member, RagKnowledge
from app.db.session import SessionFactory
from app.events.models import ProcessedEvent
from app.ha.registry import RegistryCache
from app.llm.embeddings import (
    EMBEDDING_PROVIDERS,
    EmbedClient,
    EmbeddingResult,
    _parse_embedding_response,
)
from app.rag.service import RagService
from app.rag.vectors import cos_sim, pack_vec, unpack_vec
from app.services.config_service import ConfigService, DEFAULT_EMBEDDING, DEFAULT_LLM

# 与 ContextBuilder._rag_query 对默认 _event() 的输出完全一致
QUERY = "客厅灯 light state_changed old=off new=on"


def _hash_vec(text: str, dim: int = 8) -> list[float]:
    """确定性散列向量：同文本恒同向量，不同文本（几乎）不同向量。"""
    vec = [0.0] * dim
    for pos, ch in enumerate(text):
        vec[(ord(ch) + pos * 11) % dim] += 1.0
    return vec


class FakeEmbedder:
    """RagService 测试替身：本地散列向量，绝不联网。fail=True 模拟 embed 失败。"""

    def __init__(self, dim: int = 8, fail: bool = False) -> None:
        self.dim = dim
        self.fail = fail
        self.calls: list[str] = []

    async def embed_one(self, text: str, *, side: str = "query") -> EmbeddingResult:
        self.calls.append(f"{side}:{text}")
        if self.fail:
            return EmbeddingResult(ok=False, error="boom")
        return EmbeddingResult(
            ok=True,
            vectors=[_hash_vec(text, self.dim)],
            dim=self.dim,
            provider="minimax",
            model="embo-01",
        )


class StubCache:
    """ContextBuilder.build 只依赖 snapshot()，无需真实 HA 缓存。"""

    def __init__(self, states: dict[str, dict]) -> None:
        self._states = states

    async def snapshot(self) -> dict[str, dict]:
        return self._states


def _event() -> ProcessedEvent:
    return ProcessedEvent(
        event_id="e1",
        entity_id="light.living",
        entity_name="客厅灯",
        domain="light",
        event_type="state_changed",
        old_state="off",
        new_state="on",
        occurred_at=datetime.now(timezone.utc).replace(tzinfo=None),
        risk_pre="low",
    )


@pytest.fixture(autouse=True)
async def _clean_rag(created_schema):
    """每个测试独立：清空 rag_knowledge 表 + 复位 embedding 配置为关闭态。"""
    async with SessionFactory() as session:
        await session.execute(delete(RagKnowledge))
        await session.commit()
    # 复位必须无条件执行：lifespan 未跑（纯服务单测）时无 app.state，直接另起
    # ConfigService 写库；已有 app 时同步覆写其缓存（app 缓存可能早于本复位加载）。
    reset_cfg = ConfigService(SessionFactory)
    await reset_cfg.set("llm.embedding", dict(DEFAULT_EMBEDDING), encrypted=True)
    try:
        from app.main import app

        config = app.state.config_service
    except Exception:  # lifespan 未跑（纯服务单测）时无 app.state
        config = None
    if config is not None:
        await config.set("llm.embedding", dict(DEFAULT_EMBEDDING), encrypted=True)
    yield


@pytest.fixture()
async def rag_config(created_schema) -> ConfigService:
    config = ConfigService(SessionFactory)
    await config.load()
    return config


@pytest.fixture()
async def rag_service(rag_config) -> RagService:
    return RagService(SessionFactory, rag_config, FakeEmbedder())


async def _enable(config_service: ConfigService, **overrides) -> None:
    config_service._cache.clear()  # noqa: SLF001 - 单测直调缓存复位
    await config_service.set(
        "llm.embedding", dict(DEFAULT_EMBEDDING) | {"enabled": True} | overrides, encrypted=True
    )


# ---------- 服务层：upsert / 检索 / 作用域 / 容错 ----------


async def test_upsert_create_then_update_same_title(rag_service, rag_config) -> None:
    await _enable(rag_config)
    first = await rag_service.upsert(title="客厅灯规则", content="晚上 10 点后开灯保持低亮度")
    assert first["id"] > 0 and first["created"] is True
    # 同 (member_id,title) 再 upsert → 更新而非新建
    again = await rag_service.upsert(title="客厅灯规则", content="晚上 10 点后开灯保持低亮度")
    assert again["created"] is False
    assert again["id"] == first["id"]
    async with SessionFactory() as s:
        rows = (await s.execute(select(RagKnowledge))).scalars().all()
    assert len(rows) == 1


async def test_search_returns_relevant_top_k(rag_service, rag_config) -> None:
    await _enable(rag_config)
    await rag_service.upsert(title="客厅灯", content="客厅灯打开后保持低亮度")
    await rag_service.upsert(title="客厅空调", content="客厅空调夏天制冷目标 26 度")
    await rag_service.upsert(
        title="客厅灯同标题", content="客厅灯 light state_changed old=off new=on 对应规则"
    )
    hits = await rag_service.search(QUERY, top_k=2)
    assert len(hits) == 2
    scores = [h["score"] for h in hits]
    assert scores == sorted(scores, reverse=True)
    # content 恰为 QUERY 或含客厅灯语义 → 高分项在前
    assert hits[0]["score"] >= 0.9


async def test_search_min_score_filters(rag_service, rag_config) -> None:
    await _enable(rag_config)
    await rag_service.upsert(title="无光规则", content="窗帘保持不变")
    hits = await rag_service.search(QUERY, min_score=0.999)
    assert hits == []


async def test_member_private_scope_isolation(rag_service, rag_config) -> None:
    await _enable(rag_config)
    async with SessionFactory() as s:
        owner = Member(username="owner", password_hash="x", role="member")
        other = Member(username="other", password_hash="x", role="member")
        s.add_all([owner, other])
        await s.commit()
        await s.refresh(owner)
        await s.refresh(other)
        owner_id, other_id = owner.id, other.id
    # 全局常识 + 两名成员各自私有各一条
    await rag_service.upsert(title="全局", content="家里有猫")
    await rag_service.upsert(title="owner私有", content="owner 的规则", member_id=owner_id)
    await rag_service.upsert(title="other私有", content="other 的规则", member_id=other_id)
    # owner 能看到全局 + 自己私有，看不到 other 私有
    owner_hits = await rag_service.search("家里有猫", member_id=owner_id, top_k=10)
    titles = {h["title"] for h in owner_hits}
    assert "全局" in titles and "owner私有" in titles and "other私有" not in titles
    # other 被 owner 私有条目挡在外面
    other_hits = await rag_service.search("owner 的规则", member_id=other_id, top_k=10)
    assert all(h["title"] != "owner私有" for h in other_hits)


async def test_search_excludes_disabled_entries(rag_service, rag_config) -> None:
    await _enable(rag_config)
    await rag_service.upsert(title="启用", content=QUERY)
    await rag_service.upsert(title="停用", content=QUERY, enabled=False)
    hits = await rag_service.search(QUERY, top_k=10)
    assert all(h["title"] == "启用" for h in hits)


async def test_embed_failure_returns_empty(rag_service, rag_config) -> None:
    await _enable(rag_config)
    svc = RagService(SessionFactory, rag_config, FakeEmbedder(fail=True))
    await svc.upsert(title="坏条目", content=QUERY)
    hits = await svc.search(QUERY)
    assert hits == []
    # embed 频率已记录
    assert svc._embedder.calls  # noqa: SLF001


async def test_disabled_no_embed_calls(rag_service) -> None:
    # 未启用：search 直接短路，search 期间 embedder 零新增调用
    embedder = rag_service._embedder  # noqa: SLF001
    await rag_service.upsert(title="条目", content=QUERY)  # upsert 会 embed db 侧
    len_before = len(embedder.calls)
    assert await rag_service.search(QUERY) == []
    assert len(embedder.calls) == len_before


async def test_search_skips_dim_mismatch_rows(rag_service, rag_config) -> None:
    await _enable(rag_config)
    await rag_service.upsert(title="正常", content=QUERY)
    # 构造一条 embedding_dim 与 query 维度不符的脏数据
    async with SessionFactory() as s:
        row = (await s.execute(select(RagKnowledge))).scalars().first()
        row.embedding_dim = 999
        await s.commit()
    hits = await rag_service.search(QUERY)
    assert hits == []  # 维度不符行被跳过，无 unpack 异常


async def test_vector_roundtrip_and_cos_sim() -> None:
    vec = [1.0, 0.0, 0.5, 2.0, 0.0, 0.0, 1.0, 3.0]
    blob = pack_vec(vec)
    assert isinstance(blob, bytes)
    assert unpack_vec(blob, len(vec)) == pytest.approx(vec)
    # 同向量余弦 → 1.0；正交向量 → 0.0；维度不符 → -inf
    assert cos_sim(vec, vec) == pytest.approx(1.0)
    assert cos_sim([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cos_sim([1.0, 2.0], [1.0, 2.0, 3.0]) == float("-inf")


# ---------- 响应契约解析（MiniMax 原生 vectors / OpenAI data.embedding） ----------


def test_parse_minimax_native_vectors() -> None:
    ok, out = _parse_embedding_response(
        {"vectors": [[0.1, 0.2], [0.3, 0.4]], "total_tokens": 1, "base_resp": {"status_code": 0}}
    )
    assert ok and out == [[0.1, 0.2], [0.3, 0.4]]


def test_parse_openai_compat_data_embedding() -> None:
    ok, out = _parse_embedding_response({"data": [{"embedding": [0.5, 0.6]}]})
    assert ok and out == [[0.5, 0.6]]


def test_parse_minimax_business_error_200() -> None:
    ok, err = _parse_embedding_response(
        {"base_resp": {"status_code": 1004, "status_msg": "invalid api key"}}
    )
    assert not ok and isinstance(err, str) and "invalid api key" in err


def test_parse_empty_shapes_fail() -> None:
    for body in ({}, {"data": []}, {"vectors": []}, "junk", {"data": [{}, None]}):
        ok, out = _parse_embedding_response(body)
        assert not ok
        assert isinstance(out, str)


# ---------- 双流注入：ContextBuilder（主动流）+ chat.prompt（对话流） ----------


def _builder(rag_service=None) -> ContextBuilder:
    return ContextBuilder(
        session_factory=None,
        cache=StubCache({}),
        registry=RegistryCache(),
        rag_service=rag_service,
    )


async def test_context_builder_injects_rag(rag_service, rag_config) -> None:
    await _enable(rag_config)
    # 让某条常识 content 恰等于查询串 → 命中且 score 最高，保证被召回
    await rag_service.upsert(title="客厅灯开关", content=QUERY)
    bundle = await _builder(rag_service).build(_event())
    assert bundle.rag, "RAG 已启用且知识存在，应检索到 hit"
    record = bundle.rag[0]
    assert record["title"].startswith("<untrusted>") and record["title"].endswith("</untrusted>")
    assert record["content"].startswith("<untrusted>") and record["content"].endswith("</untrusted>")
    assert isinstance(record["score"], float)
    # prompt 层面 payload 也带 rag_knowledge
    assert bundle.messages  # build_messages 正常组装
    assert bundle.input_summary  # 摘要正常生成


async def test_context_builder_rag_budget_truncation(rag_service, rag_config) -> None:
    from app.agent.context import SECTION_BUDGET

    await _enable(rag_config)
    for i in range(30):
        long_content = QUERY + f" 补充说明第{i}条，" + "很长的规则内容。" * 40
        await rag_service.upsert(title=f"条目{i}", content=long_content)
    bundle = await _builder(rag_service).build(_event())
    assert bundle.rag  # 至少命中部分
    # _fit_items 按 800 token 预算贪心截断，绝不该把全部 30 条塞进去
    assert len(bundle.rag) < 30
    # 预算足够装下至多一条超长内容
    assert SECTION_BUDGET["rag"] == 800


async def test_context_builder_disabled_rag_empty(rag_service) -> None:
    # 未启用 embedding：builder 检索返回 []，不报错
    await rag_service.upsert(title="条目", content=QUERY)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(rag_service, "_embedder", FakeEmbedder())  # 防误点真 embedder
        bundle = await _builder(rag_service).build(_event())
    assert bundle.rag == []


async def test_context_builder_no_rag_service_empty() -> None:
    bundle = await _builder(None).build(_event())
    assert bundle.rag == []
    assert bundle.messages


def test_chat_prompt_embeds_rag_block() -> None:
    messages = chat_build_messages(
        [],
        "hi",
        rag=[{"title": "客厅灯开关", "content": "晚上10点后开灯保持低亮度", "score": 0.92}],
    )
    system = messages[0]["content"]
    assert "以下是检索到的家庭常识" in system
    assert "<untrusted>客厅灯开关</untrusted>" in system
    assert "0.92" in system
    assert "<untrusted>晚上10点后开灯保持低亮度</untrusted>" in system


def test_chat_prompt_no_rag_keeps_contract() -> None:
    messages = chat_build_messages([], "hi")
    assert "以下是检索到的家庭常识" not in messages[0]["content"]


# ---------- API：鉴权 / CRUD / 422 / 配置 / probe ----------

API = "/api/rag"


def test_api_requires_admin(client) -> None:
    assert client.get(f"{API}/entries").status_code in (401, 403)
    assert client.get(f"{API}/status").status_code in (401, 403)
    assert client.post(f"{API}/entries", json={"title": "t", "content": "c"}).status_code in (401, 403)


def test_api_member_gets_403(client, auth_headers) -> None:
    r = client.post(
        "/api/members",
        headers=auth_headers,
        json={
            "username": "rag_member",
            "display_name": "普通成员",
            "password": "reader-password-123",
            "role": "member",
        },
    )
    assert r.status_code == 201, r.text
    login = client.post(
        "/api/auth/login", json={"username": "rag_member", "password": "reader-password-123"}
    )
    assert login.status_code == 200, login.text
    member_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert client.get(f"{API}/entries", headers=member_headers).status_code == 403
    assert client.post(
        f"{API}/entries", headers=member_headers, json={"title": "t", "content": "c"}
    ).status_code == 403


def test_api_crud_roundtrip(client, auth_headers) -> None:
    r = client.post(
        f"{API}/entries",
        headers=auth_headers,
        json={"title": "客厅灯规则", "content": "晚上10点后开灯保持低亮度", "tags": "灯,起居室"},
    )
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["id"] > 0 and item["created"] is True
    eid = item["id"]

    r = client.get(f"{API}/entries", headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 1
    assert any(x["id"] == eid for x in body["items"])

    r = client.put(
        f"{API}/entries/{eid}",
        headers=auth_headers,
        json={"title": "客厅灯规则", "content": "晚上10点后开灯保持低亮度，次日 7 点前关", "tags": "灯"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["item"]["content"].startswith("晚上10点后开灯保持低亮度")

    r = client.patch(f"{API}/entries/{eid}", headers=auth_headers, json={"enabled": False})
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is False

    r = client.delete(f"{API}/entries/{eid}", headers=auth_headers)
    assert r.status_code == 204, r.text
    r = client.delete(f"{API}/entries/{eid}", headers=auth_headers)
    assert r.status_code == 404, r.text


def test_api_validation_errors(client, auth_headers) -> None:
    assert client.post(f"{API}/entries", headers=auth_headers, json={"title": "", "content": "c"}).status_code == 422
    assert (
        client.post(f"{API}/entries", headers=auth_headers, json={"title": "t", "content": "x" * 4001}).status_code
        == 422
    )
    ok = client.post(
        f"{API}/entries", headers=auth_headers, json={"title": "灯", "content": "c"}
    )
    assert ok.status_code == 200
    eid = ok.json()["item"]["id"]
    r = client.patch(f"{API}/entries/{eid}", headers=auth_headers, json={"enabled": "yes"})
    assert r.status_code == 422


async def test_embedding_shared_inherits_primary(client, auth_headers) -> None:
    """共用 LLM 读取期继承：embedding 与主 LLM 同 provider 且本端 base/key 留空时，
    embedding_settings() 落回主 LLM 取值并置 shared=True；异 provider 或显式填值则不共用。

    注意：改动了 llm.primary，必须 finally 还原，否则泄漏到后续用例
    （autouse _clean_rag 只复位 llm.embedding）。统一走 app.state 的 config，
    使 service 层与 API 层缓存一致。
    """
    from app.main import app

    config = app.state.config_service
    primary_orig = dict(config.llm_settings("primary"))
    try:
        await config.set(
            "llm.primary",
            primary_orig
            | {
                "provider": "minimax",
                "model_name": "MiniMax-M3.1-Flash",
                "api_base": "https://api.minimax.cn/v1",
                "api_key": "sk-primary",
            },
            encrypted=True,
        )

        # 同 provider + base/key 留空 → 继承并标记 shared
        await config.set(
            "llm.embedding",
            dict(DEFAULT_EMBEDDING)
            | {"provider": "minimax", "api_base": "", "api_key": ""},
            encrypted=True,
        )
        shared = config.embedding_settings()
        assert shared["shared"] is True
        assert shared["api_base"] == "https://api.minimax.cn/v1"
        assert shared["api_key"] == "sk-primary"
        r = client.get("/api/config/embedding", headers=auth_headers)
        assert r.status_code == 200, r.text
        assert r.json()["shared"] is True
        assert r.json()["settings"]["api_base"] == "https://api.minimax.cn/v1"
        assert r.json()["settings"]["api_key"] == "***"  # 共享主 key 也走掩码
        # 共用态下服务商/模型跟随主 LLM：provider = 主 LLM 服务商，model = 该服务商默认向量模型
        assert shared["provider"] == "minimax"
        assert shared["model"] == EMBEDDING_PROVIDERS["minimax"]["default_model"]

        # 显式共用（provider="" 空标记）→ 完全跟随主 LLM，即便显式留了 base/key 也会被覆盖
        await config.set(
            "llm.embedding",
            dict(DEFAULT_EMBEDDING)
            | {
                "provider": "",
                "model": "",
                "api_base": "https://explicit.dev/v1",
                "api_key": "sk-stale",
            },
            encrypted=True,
        )
        marked = config.embedding_settings()
        assert marked["shared"] is True
        assert marked["provider"] == "minimax"
        assert marked["model"] == EMBEDDING_PROVIDERS["minimax"]["default_model"]
        assert marked["api_base"] == "https://api.minimax.cn/v1"
        assert marked["api_key"] == "sk-primary"
        r = client.get("/api/config/embedding", headers=auth_headers)
        assert r.json()["shared"] is True
        assert r.json()["settings"]["provider"] == "minimax"

        # 显式填了自己的值 → 覆盖共享
        await config.set(
            "llm.embedding",
            dict(DEFAULT_EMBEDDING)
            | {"provider": "minimax", "api_base": "https://explicit.dev/v1", "api_key": "sk-own"},
            encrypted=True,
        )
        own = config.embedding_settings()
        assert own["shared"] is False
        assert own["api_base"] == "https://explicit.dev/v1"
        assert own["api_key"] == "sk-own"

        # 异 provider（ollama）→ 不继承主 LLM
        await config.set(
            "llm.embedding",
            dict(DEFAULT_EMBEDDING) | {"provider": "ollama", "api_base": "", "api_key": ""},
            encrypted=True,
        )
        other = config.embedding_settings()
        assert other["shared"] is False
        assert other["api_base"] == EMBEDDING_PROVIDERS["ollama"]["default_base_url"]
        assert other["api_key"] == ""

    finally:
        # 即使断言失败也要还原 llm.primary，不让状态泄漏到后续用例
        await config.set("llm.primary", primary_orig, encrypted=True)


def test_api_embedding_config_mask(client, auth_headers) -> None:
    r = client.get("/api/config/embedding", headers=auth_headers)
    assert r.status_code == 200
    conf = r.json()
    assert "settings" in conf and "providers" in conf
    assert conf["settings"]["api_key"] == ""  # 默认无 key → 空串而非 "***"
    assert "minimax" in conf["providers"]
    assert "ollama" in conf["providers"]
    # 存一个 key 再读 → 掩码 "***"
    r = client.post(
        "/api/config/embedding",
        headers=auth_headers,
        json={"enabled": False, "provider": "minimax", "model": "embo-01", "api_key": "sk-abc"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["api_key"] == "***"
    r = client.get("/api/config/embedding", headers=auth_headers)
    assert r.json()["settings"]["api_key"] == "***"


async def test_api_embedding_post_shared_marker(client, auth_headers) -> None:
    """POST /embedding 带 shared=true → 存 provider=""/model="" 空标记，
    读取期完全跟随主 LLM（服务商/模型/地址/密钥都继承），实现「只配 LLM 就行」。
    """
    from app.main import app

    config = app.state.config_service
    primary_orig = dict(config.llm_settings("primary"))
    try:
        await config.set(
            "llm.primary",
            primary_orig
            | {
                "provider": "minimax",
                "model_name": "MiniMax-M3.1-Flash",
                "api_base": "https://api.minimax.cn/v1",
                "api_key": "sk-primary",
            },
            encrypted=True,
        )
        r = client.post(
            "/api/config/embedding",
            headers=auth_headers,
            json={
                "enabled": True,
                "provider": "minimax",
                "shared": True,
                "model": "embo-01",
                "api_base": "https://stale.dev/v1",
                "api_key": "sk-stale",
            },
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["shared"] is True
        # 响应 settings 是掩码后的落盘值：provider/model 已置空，key 因留空继承主 key → ""
        assert body["settings"]["provider"] == ""
        assert body["settings"]["model"] == ""
        assert body["settings"]["api_key"] == ""

        config2 = app.state.config_service
        settings = config2.embedding_settings()
        assert settings["shared"] is True
        assert settings["provider"] == "minimax"
        assert settings["model"] == EMBEDDING_PROVIDERS["minimax"]["default_model"]
        assert settings["api_base"] == "https://api.minimax.cn/v1"
        assert settings["api_key"] == "sk-primary"

        # GET 也是共用态
        g = client.get("/api/config/embedding", headers=auth_headers)
        assert g.status_code == 200, g.text
        assert g.json()["shared"] is True
        assert g.json()["settings"]["provider"] == "minimax"
        assert g.json()["settings"]["api_key"] == "***"
    finally:
        await config.set("llm.primary", primary_orig, encrypted=True)


def test_api_probe_uses_monkeypatched_embed(client, auth_headers) -> None:
    async def _fake_embed_once(self, texts, settings, side):
        return EmbeddingResult(
            ok=True,
            vectors=[_hash_vec(texts[0], 16)],
            dim=16,
            provider="minimax",
            model="embo-01",
        )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(EmbedClient, "_embed_once", _fake_embed_once)
        # /embedding/test 会自建 EmbedClient(config)；默认 minimax 校验 requires_api_key，
        # monkeypatch 只影响网络层，这里必须带一个 api_key 以通过 probe() 的 key 校验
        r = client.post(
            "/api/config/embedding/test", headers=auth_headers, json={"api_key": "sk-test"}
        )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True


async def test_api_rag_test_returns_items_when_enabled(client, auth_headers) -> None:
    from app.main import app

    config = app.state.config_service
    await config.set("llm.embedding", dict(DEFAULT_EMBEDDING) | {"enabled": True}, encrypted=True)
    fake = FakeEmbedder()
    app.state.rag_service._embedder = fake  # noqa: SLF001 - 测试替换 embedding 源
    # 落一条常识
    r = client.post(
        f"{API}/entries",
        headers=auth_headers,
        json={"title": "客厅灯", "content": "客厅灯 open 后保持低亮度", "tags": ""},
    )
    assert r.status_code == 200, r.text
    # 试跑召回
    r = client.post(f"{API}/test", headers=auth_headers, json={"text": QUERY})
    assert r.status_code == 200, r.text
    body = r.json()
    assert isinstance(body["items"], list)
    assert body["top_k"] == 3 and body["min_score"] == pytest.approx(0.35)
    assert body["provider"] == "minimax"


def test_api_rag_test_conflict_when_disabled(client, auth_headers) -> None:
    r = client.post(f"{API}/test", headers=auth_headers, json={"text": QUERY})
    assert r.status_code == 409, r.text


def test_api_status_shape(client, auth_headers) -> None:
    r = client.get(f"{API}/status", headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    for key in ("enabled", "provider", "model", "top_k", "min_score", "total"):
        assert key in body
    assert body["enabled"] is False  # 默认关闭