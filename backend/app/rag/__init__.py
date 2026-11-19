"""RAG 服务：常识条目 CRUD + 余弦相似度语义检索。"""

from app.rag.service import RagService
from app.rag.vectors import cos_sim, pack_vec, unpack_vec

__all__ = ["RagService", "cos_sim", "pack_vec", "unpack_vec"]