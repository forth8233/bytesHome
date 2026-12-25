"""向量编解码与余弦相似度：纯 Python 标准库 array 实现，不引入 numpy/faiss。"""

from __future__ import annotations

import array
from math import fsum
from typing import Sequence


def pack_vec(vector: Sequence[float]) -> bytes:
    """list[float] → array('f').tobytes()，供 SQLite BLOB 存储。"""
    return array.array("f", (float(v) for v in vector)).tobytes()


def unpack_vec(blob: bytes, dim: int) -> list[float]:
    """按 dim 拆包 BLOB；长度不符会抛 ValueError，调用方须先比对该行的 embedding_dim。"""
    values = array.array("f")
    values.frombytes(blob[: dim * 4])
    return list(values)


def cos_sim(a: Sequence[float], b: Sequence[float]) -> float:
    """余弦相似度。维度不一致返回 -inf（调用方据此跳过该行，防拆包异常）。"""
    if len(a) != len(b):
        return float("-inf")
    dot = fsum(x * y for x, y in zip(a, b, strict=True))
    na = fsum(x * x for x in a)
    nb = fsum(y * y for y in b)
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na**0.5 * nb**0.5)