from __future__ import annotations

import logging
import re
from typing import Callable

from app.chat.schema import MemoryExtraction
from app.db.models import Member
from app.llm.client import LLMClient
from app.memory.service import MemoryService, infer_category

log = logging.getLogger(__name__)

KEY_PATTERN = re.compile(r"^[a-z_]+\.[^\s]{1,64}$")

_EXTRACTION_SYSTEM = (
    "你是家庭管家的记忆抽取器。根据用户说的一句话，判断其中是否表达了可长期沉淀的偏好。\n"
    "仅当用户给出了明确、稳定的偏好时才抽取，例如「以后主卧灯都调到70」「我习惯夏天空调26度」「不喜欢套自动开灯」。\n"
    "不要把一次性的设备指令（如「现在开灯」）当成偏好。\n"
    "综合场景预设（scene）：当用户定义了某个场景的固定动作组合且期望以后按此执行时，抽取为 scene.* 偏好，"
    "例如「睡觉模式开一盏弱光台灯然后关窗帘」「起床要把窗帘全开」→ scene.睡觉、scene.起床，"
    "value 用「场景动作的中文摘要」，value_type=text；不要把「准备睡觉」「我现在要睡」这类即时请求当成偏好。\n"
    "输出 memory_items 数组；没有可沉淀的偏好时输出空数组。\n"
    "规则：\n"
    "- key 形如 域.名称，全部小写、点分（如 climate.夏季空调温度, light.主卧亮度, scene.睡觉）。\n"
    "- value：给用户原始表述的中文摘要；value_json：与 value_type 一致的结构化值。\n"
    "- value_type：number 用数字；number_range 用 [最小,最大]；boolean 用 true/false；text 用普通文本。\n"
    "- confidence 0~1，越明确越接近 1；scope 默认 member。\n"
    "- category 必须从以下 8 类里选：member(成员身份/关系)、lifestyle(生活偏好，如饮食/咖啡)、"
    "routine(作息习惯，如几点起床睡觉)、environment(环境偏好，如空调温度/灯光亮度)、"
    "space(空间归属/房间用途)、event(重要事件/纪念日)、device(设备使用习惯/场景)、"
    "energy(用能/定时习惯)；无法归类填空字符串。\n"
    "- 用户表示要取消某条偏好时，intent 填 withdraw 并只填 key。"
)


def _build_extraction_messages(user_text: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": _EXTRACTION_SYSTEM},
        {"role": "user", "content": f"请分析这句话：{user_text}"},
    ]


async def extract_and_store_memory(
    client: LLMClient,
    session_factory,
    member: Member,
    user_text: str,
    *,
    candidate_sink: Callable | None = None,
) -> None:
    """对话慢路径后的后台记忆抽取：尽最大努力，失败不阻塞也不抛错。

    candidate_sink：可选常识积累候选回调，接收 (member_id, item)，declare 条目写记忆后调用；
    回调自身必须有容错（失败静默），绝不向上抛影响对话。
    """
    try:
        result = await client.structured_with_fallback(
            _build_extraction_messages(user_text),
            MemoryExtraction,
            schema_name="memory_extraction",
            temperature=0,
            max_tokens=400,
            # 记忆抽取产出的是习惯/偏好摘要，按 L2b 习惯摘要类走隐私硬规则
            data_class="habit_summary",
        )
        if not result.parsed_ok or not result.data:
            return
        extraction = MemoryExtraction.model_validate(result.data)
    except Exception:  # noqa: BLE001 - 抽取失败不影响对话
        log.exception("chat.memory_extract_llm_failed")
        return

    items = extraction.memory_items or []
    if not items:
        return

    async with session_factory() as session:
        service = MemoryService(session)
        for item in items:
            try:
                if item.intent == "withdraw":
                    await service.delete_preference_by_key(member.id, item.key)
                    continue
                if not KEY_PATTERN.match(item.key):
                    log.warning("chat.memory_extract_bad_key", key=item.key)
                    continue
                value = item.value.strip() or item.key
                value_json = item.value_json
                if item.value_type not in ("text",) and value_json is None:
                    # 没有可信结构化值时，回退为纯文本，避免写入校验不过的脏数据
                    value_json = None
                await service.upsert_preference(
                    member.id,
                    item.key,
                    value,
                    value_type=item.value_type,
                    value_json=value_json,
                    source="llm",
                    confidence=item.confidence,
                    scope=item.scope,
                    category=infer_category(item.key, item.category),
                )
                # 常识积累候选：declare 条目标注来源写入后走候选池（回调自身容错）
                if candidate_sink is not None and item.intent == "declare":
                    await candidate_sink(member.id, item)
            except Exception:  # noqa: BLE001 - 单条失败跳过
                log.exception("chat.memory_extract_store_failed", key=item.key)