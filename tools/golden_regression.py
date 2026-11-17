"""第二阶段验收底座：黄金集离线回归评测脚本。

量化占快路径（FastPathEngine）三种关键能力并守住质量底线，作为改快路径后的回归闸门：
- 明确指令命中率 hit rate：明确的控制指令被正确解析并走快路径，≥ golden_set_min_hit_rate（默认 0.9）。
- 误执行 0：查询 / 意图歧义 / 规范抵触 时绝不形成可执行动作；整个评测过程假 adapter 零 call_service。
- 歧义澄清：意图不唯一时进入 clarify（请求确认），而不是擅自行事。

全离线、纯内存，不连 HA、不连真实 DB、不上慢路径 LLM，毫秒级完成。

用法（仓库根目录）：
    backend/.venv/Scripts/python.exe tools/golden_regression.py [语料路径] [阈值]
    # 默认语料 tools/golden_set.json，默认阈值 0.9

退出码：命中率达标 && 无误执行 && 澄清路径 OK → 0，否则 1（便于接入 CI / 部署前门禁）。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import statistics

if hasattr(sys.stdout, "reconfigure"):  # 兼容 GBK 控制台打印 ✅/❌ 等 emoji
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT / "backend")
sys.path.insert(0, str(ROOT / "backend"))

from app.fastpath.engine import FastPathEngine  # noqa: E402
from app.fastpath.entities import AliasRecord  # noqa: E402
from app.fastpath.voice import VoiceLexicon, VoiceParser  # noqa: E402
from app.fastpath.voice_import import load_seed_entries  # noqa: E402
from app.fastpath.voice_lexicon import parse_workbook  # noqa: E402
from app.safety.guard import ActionGuard  # noqa: E402
from app.safety.whitelist import WhitelistRules  # noqa: E402
from app.services.config_service import DEFAULT_GLOBAL  # noqa: E402

DEFAULT_CORPUS = ROOT / "tools" / "golden_set.json"
# 阈值取自产品配置 golden_set_min_hit_rate（默认 0.9），命令行第二参数可临时覆盖
DEFAULT_THRESHOLD = float(DEFAULT_GLOBAL["fast_path"].get("golden_set_min_hit_rate", 0.9))
WORKBOOK = ROOT / "智能家居语音技能" / "语音控制技能_系统词库_汇总版20250208170728.xlsx"

# ---------------------------------------------------------------------------
# 离线假件（自声明，不依赖 backend/tests 夹具）
# ---------------------------------------------------------------------------

ALIASES = [
    AliasRecord("light.living", "客厅灯", "客厅灯", "living", "light", True),
    AliasRecord("light.bedroom", "卧室灯", "卧室灯", "bedroom", "light", True),
    AliasRecord("light.kitchen", "厨房灯", "厨房灯", "kitchen", "light", True),
    AliasRecord("climate.living", "客厅空调", "客厅空调", "living", "climate", True),
    AliasRecord("cover.living", "客厅窗帘", "客厅窗帘", "living", "cover", True),
    AliasRecord("media_player.living_tv", "客厅电视", "客厅电视", "living", "media_player", True),
    AliasRecord("switch.kitchen", "厨房插座", "厨房插座", "kitchen", "switch", True),
    AliasRecord("sensor.living_temp", "客厅温度", "客厅温度", "living", "sensor", False),
]


class VoiceConfig:
    def __init__(self, *, voice_enabled: bool = True, max_group: int = 50) -> None:
        self.voice_enabled = voice_enabled
        self.max_group = max_group

    def global_settings(self) -> dict:
        return {"fast_path": {
            "enabled": True, "state_max_age_seconds": 300,
            "session_entity_ttl_seconds": 120, "max_candidates": 3,
            "member_rate_limit_per_minute": 60,
            "voice_enabled": self.voice_enabled,
            "voice_max_group_actions": self.max_group, "voice_default_steps": {},
        }, "proposal_timeout_seconds": 900, "proposal_dedupe_seconds": 600}

    def whitelist(self) -> WhitelistRules:
        # 与默认 DEFAULT_WHITELIST 对齐：media_player.* / scene.* / script.* / automation.* / lock.* 全部允许
        return WhitelistRules(
            entity_allow=("light.*", "climate.*", "cover.*", "media_player.*",
                          "sensor.*", "scene.*", "script.*", "automation.*", "lock.*"),
            service_allow=("light.*", "climate.*", "cover.*", "media_player.*",
                           "scene.*", "script.*", "automation.*", "lock.*"),
            param_rules={"light.turn_on": {"brightness_pct": [1, 100]},
                         "climate.set_temperature": {"temperature": [16, 30]}},
        )


class FakeCache:
    def __init__(self) -> None:
        self.states: dict[str, dict] = {}

    async def get(self, entity_id):
        return self.states.get(entity_id)

    async def snapshot(self):
        return dict(self.states)

    async def close(self):  # 供 engine 收尾调用
        return None


class FakeRegistry:
    areas = {"living": {"name": "客厅"}, "bedroom": {"name": "卧室"}, "kitchen": {"name": "厨房"}}
    floors = {}

    def __init__(self) -> None:
        self.area_ids = {
            "light.living": "living", "light.bedroom": "bedroom",
            "light.kitchen": "kitchen", "climate.living": "living",
            "cover.living": "living", "media_player.living_tv": "living",
            "switch.kitchen": "kitchen", "sensor.living_temp": "living",
            "lock.living_door": "living",
        }

    def area_of(self, entity_id):
        return self.area_ids.get(entity_id)

    def area_name(self, area_id):
        return (self.areas.get(area_id) or {}).get("name")

    def floor_of(self, entity_id):
        return None


NOW = "2026-11-17T00:00:00+00:00"


class FakeAdapter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.cache = FakeCache()
        self.registry = FakeRegistry()
        self.cache.states = {
            "light.living": {"state": "on", "attributes": {"friendly_name": "客厅灯", "brightness": 128}, "last_updated": NOW},
            "light.bedroom": {"state": "on", "attributes": {"friendly_name": "卧室灯", "brightness": 200}, "last_updated": NOW},
            "light.kitchen": {"state": "off", "attributes": {"friendly_name": "厨房灯", "brightness": 0}, "last_updated": NOW},
            "climate.living": {"state": "cool", "attributes": {"friendly_name": "客厅空调", "temperature": 26, "hvac_mode": "cool", "fan_mode": "medium", "min_temp": 16, "max_temp": 30, "target_temp_step": 1, "hvac_modes": ["off", "cool", "heat", "auto"], "fan_modes": ["low", "medium", "high", "auto"]}, "last_updated": NOW},
            "cover.living": {"state": "open", "attributes": {"friendly_name": "客厅窗帘", "current_position": 60}, "last_updated": NOW},
            "media_player.living_tv": {"state": "on", "attributes": {"friendly_name": "客厅电视", "volume_level": 0.3, "source_list": ["TV", "HDMI1"], "source": "TV"}, "last_updated": NOW},
            "switch.kitchen": {"state": "off", "attributes": {"friendly_name": "厨房插座"}, "last_updated": NOW},
            "sensor.living_temp": {"state": "24.5", "attributes": {"friendly_name": "客厅温度", "device_class": "temperature", "unit_of_measurement": "°C"}, "last_updated": NOW},
            "scene.hui_jia": {"state": NOW, "attributes": {"friendly_name": "回家", "entity_id": ["light.living", "light.kitchen"]}, "last_updated": NOW},
            "script.qing_jian": {"state": "off", "attributes": {"friendly_name": "夜间清理"}, "last_updated": NOW},
            "automation.guan_deng": {"state": "on", "attributes": {"friendly_name": "22点关灯", "id": "ha_agent_test", "mode": "single"}, "last_updated": NOW},
            "lock.living_door": {"state": "locked", "attributes": {"friendly_name": "客厅门锁"}, "last_updated": NOW},
        }

    async def call_service(self, domain, service, data):
        self.calls.append((domain, service, data))
        return []


class FakeProposals:
    def __init__(self) -> None:
        self.created: list[dict] = []

    async def create(self, **kwargs):
        self.created.append(kwargs)
        return ({"id": len(self.created), "status": "pending"}, "created")


class NoopSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def add(self, *args, **kwargs):  # 使 _audit 能走通，避免 audit_failed 噪音
        return None

    async def commit(self):
        return None


class NoopSessionFactory:
    def __call__(self):
        return NoopSession()


def admin() -> SimpleNamespace:
    return SimpleNamespace(id=1, username="admin", role="admin")


def build_parser() -> VoiceParser:
    parsed = parse_workbook(WORKBOOK)
    lexicon = VoiceLexicon.from_entries(list(parsed.entries) + load_seed_entries())
    return VoiceParser(lexicon, ALIASES, FakeRegistry())


# ---------------------------------------------------------------------------
# 评测逻辑
# ---------------------------------------------------------------------------

def _service_of(action: dict) -> str | None:
    d = action.get("domain") or ""; s = action.get("service") or ""
    return f"{d}.{s}" if d and s else None


def _room_of_entity(entity_id: str) -> str:
    reg = FakeRegistry()
    return reg.area_name(reg.area_of(entity_id)) or ""


def _match_room(item_room: str, actions: list[dict]) -> bool:
    """房间命中：留空即通过；多实体（全屋/全部）跳过；单实体比对所在区域名。"""
    if not item_room:
        return True
    entity_ids = [a.get("entity_id") for a in actions if a.get("entity_id")]
    if len(set(entity_ids)) != 1:
        return True  # 全屋/全部等整宅范围，无法用单一区域判定 → 放行
    return item_room in _room_of_entity(entity_ids[0])


async def evaluate(items: list[dict], threshold: float):
    config = VoiceConfig()
    adapter = FakeAdapter()
    proposals = FakeProposals()
    engine = FastPathEngine(
        session_factory=NoopSessionFactory(), config=config, adapter=adapter,
        guard=ActionGuard(config, NoopSessionFactory()), proposals=proposals,
    )
    engine._voice = build_parser()

    rows: list[dict] = []
    latencies: list[float] = []
    mis_exec: list[str] = []

    # 逐条：control/query/bail 用 test()（纯预览，零执行）；clarify/schedule 用 route()（执行期语义）
    for it in items:
        mode = it["mode"]
        t0 = time.perf_counter()
        extra = {}
        if mode in ("clarify", "schedule"):
            result = await engine.route(admin(), it["text"])
            status = getattr(result, "status", None)
            extra["status"] = status
            extra["result"] = result
            detail = "status=%s" % status
            ok = _check_route_mode(it, result)
        else:
            p = await engine.test(it["text"], admin())
            extra["payload"] = p
            ok = _check_item(it, p)
            detail = ""
        latencies.append((time.perf_counter() - t0) * 1000)
        if mode not in ("control", "clarify", "schedule") and extra.get("payload") is not None:
            if extra["payload"].get("actions"):
                mis_exec.append(f"{it['text']}（mode={mode}）不应产生可执行 actions")
        # 执行期模式（clarify/schedule）同样必须零误执行：actions 一律为空
        if mode in ("clarify", "schedule"):
            result = extra.get("result")
            if result is not None and getattr(result, "actions", None):
                mis_exec.append(f"{it['text']}（mode={mode}）route() 不应产生可执行 actions")
        rows.append({"item": it, "mode": mode, "ok": ok, "extra": extra, "detail": detail})

    # 全局误执行：整个评测过程零 call_service
    if adapter.calls:
        for call in adapter.calls:
            mis_exec.append(f"adapter.call_service 被误触发: {call}")

    return rows, latencies, mis_exec, adapter.calls


def _control_actions(p: dict) -> list[dict]:
    """control 的可执行动作：优先 payload.actions，其次 voice.actions（场景/脚本/自动化）。"""
    actions = p.get("actions") or []
    if actions:
        return actions
    v = p.get("voice") or {}
    return (v.get("route") == "fast_path" and v.get("actions")) or []


def _check_item(it: dict, p: dict) -> bool:
    mode = it["mode"]
    expected = it["expected"]
    reason = []

    if mode == "control":
        actions = _control_actions(p)
        if p.get("route") != "fast_path":
            reason.append("route 非 fast_path")
        if not actions:
            reason.append("无可执行 actions")
        service = _service_of(actions[0]) if actions else None
        if service != expected:
            reason.append(f"服务期望 {expected} 实得 {service}")
        if not _match_room(it.get("room", ""), actions):
            reason.append(f"房间不命中 {it.get('room')}")
        # 高风险控制（锁）应要求确认，不得裸执行
        if service and service.split(".", 1)[0] == "lock":
            g = p.get("guard")
            if not g or not g.get("requires_confirm"):
                reason.append("高风险锁操作未要求确认")
        if reason:
            it["_fail_reason"] = "；".join(reason)
            return False
        return True

    if mode == "query":
        intent = p.get("intent") or {}
        if intent.get("kind") != "query":
            reason.append("非 query 意图")
        if intent.get("query") != expected:
            reason.append(f"查询期望 {expected} 实得 {intent.get('query')}")
        if p.get("actions"):
            reason.append("查询产生了可执行 actions")
        # 查询路由到 slow（无该指标设备）是安全行为，放行，但记录
        it["_note"] = "已安全回退慢路径" if p.get("route") == "slow_path" else ""
        if reason:
            it["_fail_reason"] = "；".join(reason)
            return False
        return True

    if mode == "bail":
        if p.get("route") == "fast_path":
            reason.append("本应回慢路径却走了快路径")
        if p.get("actions"):
            reason.append("负例产生了可执行 actions")
        if reason:
            it["_fail_reason"] = "；".join(reason)
            return False
        return True

    return False  # 未知 mode


def _check_route_mode(it: dict, result) -> bool:
    """执行期模式（用 engine.route() 的真实语义，而非 test() 预览）。

    - clarify: 意图不唯一 → status='clarify'，且零 actions
    - schedule: 时间/日程短语被声称成定时任务 → status='executed'，reply 含「定时」，
        expected 若给出则校验其出现在 reply 中，且零 actions（登记而非立即执行）
    """
    mode = it["mode"]
    status = getattr(result, "status", None)
    if mode == "clarify":
        if status != "clarify":
            it["_fail_reason"] = f"期望 clarify 实得 {status}"
            return False
        if getattr(result, "actions", None):
            it["_fail_reason"] = "clarify 不应产生可执行 actions"
            return False
        return True
    if mode == "schedule":
        if status != "executed":
            it["_fail_reason"] = f"期望 executed（声称定时）实得 {status}"
            return False
        reply = getattr(result, "reply", "") or ""
        if "定时" not in reply:
            it["_fail_reason"] = f"reply 未含「定时」: {reply}"
            return False
        expected = it.get("expected", "")
        if expected and expected not in reply:
            it["_fail_reason"] = f"reply 期望含 {expected} 实得 {reply}"
            return False
        if getattr(result, "actions", None):
            it["_fail_reason"] = "schedule 声称定时不应立即执行动作"
            return False
        return True
    return False  # 未知执行期 mode


def _fmt_row(r: dict) -> str:
    item = r["item"]
    status = "PASS" if r["ok"] else "FAIL"
    extra = ""
    if r["mode"] in ("clarify", "schedule"):
        extra = f" → {r['extra'].get('status')}"
    elif r["mode"] in ("control", "query"):
        p = r["extra"].get("payload") or {}
        route = p.get("route", "?")
        svc = ""
        if r["mode"] == "control":
            acts = _control_actions(p)
            svc = _service_of(acts[0]) if acts else "-"
        else:
            intent = p.get("intent") or {}
            svc = intent.get("query") or "-"
        extra = f" route={route} svc={svc}"
    note = item.get("_note", "")
    fail = item.get("_fail_reason", "")
    tail = (f"  [{note}]" if note else "") + (f"  !! {fail}" if fail else "")
    return f"[{status}] {item['text']}  ({r['mode']}){extra}{tail}"


async def main() -> int:
    corpus_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CORPUS
    threshold = float(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_THRESHOLD

    data = json.loads(corpus_path.read_text(encoding="utf-8"))
    items = data["items"]

    rows, latencies, mis_exec, calls = await evaluate(items, threshold)

    control = [r for r in rows if r["mode"] == "control"]
    control_hits = sum(1 for r in control if r["ok"])
    hit_rate = control_hits / len(control) if control else 0.0
    total_ok = sum(1 for r in rows if r["ok"])
    total = len(rows)

    print("=" * 78)
    print("黄金集离线回归评测  (fast_path)")
    print("=" * 78)
    for r in rows:
        print(_fmt_row(r))
    print("-" * 78)
    print(f"逐条   : {total_ok}/{total} 通过")
    print(f"命中率 : {hit_rate:.1%}  (control {control_hits}/{len(control)}, 阈值 {threshold:.0%})")
    print(f"误执行 : {len(mis_exec)}  (call_service 触发实况: {len(calls)})")
    for m in mis_exec:
        print(f"    ! {m}")
    if latencies:
        print(f"延迟   : avg={statistics.mean(latencies):.1f}ms p95={statistics.median(latencies):.1f}ms" if False else
              f"延迟   : avg={statistics.mean(latencies):.1f}ms  max={max(latencies):.1f}ms  ({len(latencies)} 条)")
    print("=" * 78)

    meets_rate = hit_rate >= threshold
    zero_mis = len(mis_exec) == 0
    all_pass = total_ok == total
    ok = meets_rate and zero_mis and all_pass
    print(("✅ 门禁通过：命中率达标、零误执行、逐条全过" if ok else "❌ 门禁未过："))
    if not meets_rate:
        print("   - 命中率低于阈值")
    if not zero_mis:
        print("   - 存在误执行")
    if not all_pass:
        print("   - 存在未通过条目")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))