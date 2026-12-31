"""<untrusted> 包裹：外部数据进入 prompt 前转义标签本身，防闭合逃逸。"""
from __future__ import annotations

import re
from typing import Any

_TAG_RE = re.compile(r"<(/?)untrusted>", re.IGNORECASE)


def escape_untrusted(value: Any) -> str:
    return _TAG_RE.sub(r"&lt;\1untrusted&gt;", str(value if value is not None else ""))


def wrap_untrusted(value: Any, limit: int | None = None) -> str:
    text = escape_untrusted(value)
    if limit is not None:
        text = text[:limit]
    return f"<untrusted>{text}</untrusted>"
