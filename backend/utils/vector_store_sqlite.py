"""
SQLite 向量存储后端（默认后端）
- 解决 Milvus Lite 单进程 flock 锁与 gunicorn（检索）/ celery（索引）多进程
  架构的根本冲突：Milvus Lite 数据文件同时只允许一个进程打开，索引任务永远
  连不上被 Web 进程持有的锁，导致所有新文档索引必败。
- SQLite WAL 模式：多进程并发读、单写安全，busy_timeout 兜底短暂写冲突。
- numpy 暴力余弦检索：精确召回（无近似）；数据量 <1 万 chunk 时单次检索
  <10ms，比 Milvus Lite 更轻。

接口与 utils.milvus.MilvusClient 完全一致，由 milvus.py 的门面按
settings.VECTOR_STORE_BACKEND 分发，调用方无感知。
"""
import logging
import os
import sqlite3
import threading
from typing import List, Optional

import numpy as np
from django.conf import settings

logger = logging.getLogger(__name__)


class SQLiteVectorBackend:
    """SQLite 向量库后端。首次向量操作时懒连接，失败自动降级重试。"""

    # 集合名与 MilvusClient 保持一致（settings.MILVUS_COLLECTION）；
    # SQLite 侧真正的数据隔离靠 VECTOR_STORE_PATH 文件路径。
    COLLECTION_NAME = getattr(settings, 'MILVUS_COLLECTION', 'campus_knowledge')
    # 向量维度唯一事实源：settings.EMBED_VECTOR_DIM（由 EMBED_BACKEND 派生，可 env 覆盖）。
    VECTOR_DIM = getattr(settings, 'EMBED_VECTOR_DIM', 768)

    def __init__(self):
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = threading.Lock()
        self._db_path = str(
            getattr(settings, 'VECTOR_STORE_PATH', None)
            or os.path.expanduser('~/.campus_vectors.db')
        )

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------
    def connect(self) -> bool:
        """打开 SQLite 连接（幂等）。失败保持未连接状态，下次调用重试。"""
        if self._conn is not None:
            return True
        try:
            parent = os.path.dirname(os.path.abspath(self._db_path))
            os.makedirs(parent, exist_ok=True)
            conn = sqlite3.connect(self._db_path, check_same_thread=False)
            # WAL：检索进程与索引进程可并发读写；busy_timeout 吸收短暂写锁冲突
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA busy_timeout=5000')
            self._conn = conn
            logger.info(f'SQLite 向量库已连接: {self._db_path}')
            return True
        except Exception as e:
            logger.warning(f'SQLite 向量库连接失败: {e}')
            self._conn = None
            return False

    @property
    def connected(self) -> bool:
        return self._conn is not None

    def get_collection_dim(self) -> Optional[int]:
        """读取已建集合的向量维度；集合不存在或读取失败时返回 None。"""
        if not self.connected and not self.connect():
            return None
        try:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key='dim'"
            ).fetchone()
            return int(row[0]) if row else None
        except Exception:
            return None

    # ------------------------------------------------------------------
    # 集合管理
    # ------------------------------------------------------------------
    def ensure_collection(self) -> bool:
        """建表并写入维度元信息；已存在时校验维度与当前 Embedding 配置一致。"""
        if not self.connected and not self.connect():
            return False
        try:
            with self._lock:
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chunks (
                        vector_id   TEXT PRIMARY KEY,
                        doc_id      INTEGER NOT NULL,
                        chunk_index INTEGER NOT NULL,
                        chunk_text  TEXT NOT NULL DEFAULT '',
                        page_number INTEGER NOT NULL DEFAULT 0,
                        seq_order   INTEGER NOT NULL DEFAULT 0,
                        parent_index INTEGER NOT NULL DEFAULT -1,
                        embedding   BLOB NOT NULL
                    )
                    """
                )
                # 兼容 parent_index 字段引入前创建的旧库：缺列时补列，避免检索报错
                cols = {r[1] for r in self._conn.execute('PRAGMA table_info(chunks)')}
                if 'parent_index' not in cols:
                    self._conn.execute(
                        'ALTER TABLE chunks ADD COLUMN parent_index INTEGER NOT NULL DEFAULT -1'
                    )
                self._conn.execute(
                    'CREATE INDEX IF NOT EXISTS idx_chunks_doc_id ON chunks(doc_id)'
                )
                self._conn.execute(
                    'CREATE TABLE IF NOT EXISTS meta ('
                    'key TEXT PRIMARY KEY, value TEXT NOT NULL)'
                )
                row = self._conn.execute(
                    "SELECT value FROM meta WHERE key='dim'"
                ).fetchone()
                if row is None:
                    self._conn.execute(
                        "INSERT INTO meta(key, value) VALUES('dim', ?)",
                        (str(self.VECTOR_DIM),),
                    )
                elif int(row[0]) != self.VECTOR_DIM:
                    # 集合是旧 Embedding 配置下创建的，直接插入会静默维度错配。
                    # 明确拒绝并给出修复动作，与 Milvus 版守卫语义一致。
                    logger.error(
                        'SQLite 向量库维度为 %s，与当前 Embedding 配置的 %d 维不一致；'
                        '请运行 python scripts/reindex_all.py 重建向量库',
                        row[0], self.VECTOR_DIM,
                    )
                    self._conn.rollback()
                    return False
                self._conn.commit()
            return True
        except Exception as e:
            logger.error(f'SQLite 向量库初始化失败: {e}')
            return False

    def drop_collection(self) -> bool:
        """删除整个向量集合（供 reindex_all 重建；不存在时视为成功）。"""
        if not self.connected and not self.connect():
            return False
        try:
            with self._lock:
                self._conn.execute('DROP TABLE IF EXISTS chunks')
                self._conn.execute('DROP TABLE IF EXISTS meta')
                self._conn.commit()
            logger.info('SQLite 向量集合已删除')
            return True
        except Exception as e:
            logger.error(f'删除 SQLite 向量集合失败: {e}')
            return False

    def count_entities(self) -> int:
        """集合内向量总数；集合不存在或异常时返回 0（按空处理）。"""
        if not self.connected and not self.connect():
            return 0
        try:
            row = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='chunks'"
            ).fetchone()
            if row is None:
                return 0
            return int(self._conn.execute('SELECT COUNT(*) FROM chunks').fetchone()[0])
        except Exception:
            return 0

    # ------------------------------------------------------------------
    # 向量入库
    # ------------------------------------------------------------------
    def insert_chunks(self, chunks: List[dict], embeddings: List[List[float]]) -> List[str]:
        """
        批量插入 chunk 向量（vector_id 确定性，INSERT OR REPLACE 保证重试幂等）。
        参数与返回同 MilvusClient.insert_chunks。
        """
        if not self.ensure_collection():
            raise RuntimeError(
                '向量集合不可用：连接失败，或集合维度与当前 Embedding 配置不一致'
                '（请运行 python scripts/reindex_all.py 重建向量库）'
            )
        if embeddings and len(embeddings[0]) != self.VECTOR_DIM:
            raise ValueError(
                f'Embedding 后端产出 {len(embeddings[0])} 维向量，与配置的集合维度 '
                f'{self.VECTOR_DIM} 维不一致：请检查 EMBED_BACKEND / EMBED_VECTOR_DIM 配置，'
                '或运行 python scripts/reindex_all.py 重建向量库'
            )
        rows = [
            (
                c['vector_id'],
                c['doc_id'],
                c['chunk_index'],
                c.get('chunk_text', ''),
                c.get('page_number', 0),
                c.get('seq_order', 0),
                int(c.get('parent_index', -1)),
                np.asarray(e, dtype=np.float32).tobytes(),
            )
            for c, e in zip(chunks, embeddings)
        ]
        with self._lock:
            self._conn.executemany(
                'INSERT OR REPLACE INTO chunks '
                '(vector_id, doc_id, chunk_index, chunk_text, page_number, seq_order, '
                'parent_index, embedding) '
                'VALUES (?,?,?,?,?,?,?,?)',
                rows,
            )
            self._conn.commit()
        return [c['vector_id'] for c in chunks]

    # ------------------------------------------------------------------
    # 向量搜索
    # ------------------------------------------------------------------
    def search(
        self,
        query_embedding: List[float],
        top_k: int = 10,
        filter_ids: Optional[List[int]] = None,
    ) -> List[dict]:
        """
        余弦相似度检索（score 越大越相似），支持按 doc_id 范围硬过滤。
        任何异常降级为空结果，交由上层关键词检索兜底——与 Milvus 版语义一致。
        """
        if not self.ensure_collection():
            return []
        try:
            sql = (
                'SELECT vector_id, doc_id, chunk_index, chunk_text, '
                'page_number, seq_order, parent_index, embedding FROM chunks'
            )
            params: tuple = ()
            if filter_ids:
                valid_ids = [int(d) for d in filter_ids if d > 0]
                if valid_ids:
                    placeholders = ','.join(['?'] * len(valid_ids))
                    sql += f' WHERE doc_id IN ({placeholders})'
                    params = tuple(valid_ids)
            with self._lock:
                rows = self._conn.execute(sql, params).fetchall()
            if not rows:
                return []

            mat = np.frombuffer(
                b''.join(r[7] for r in rows), dtype=np.float32
            ).reshape(len(rows), -1)
            q = np.asarray(query_embedding, dtype=np.float32)
            if mat.shape[1] != q.shape[0]:
                logger.warning(
                    f'查询向量 {q.shape[0]} 维与库内 {mat.shape[1]} 维不一致，降级为空结果'
                )
                return []

            q_norm = float(np.linalg.norm(q))
            m_norms = np.linalg.norm(mat, axis=1)
            denom = m_norms * q_norm
            scores = np.where(denom > 0, (mat @ q) / np.maximum(denom, 1e-12), 0.0)

            k = min(max(int(top_k), 1), len(rows))
            idx = np.argpartition(-scores, k - 1)[:k]
            idx = idx[np.argsort(-scores[idx])]
            return [
                {
                    'vector_id': rows[i][0],
                    'doc_id': rows[i][1],
                    'chunk_index': rows[i][2],
                    'chunk_text': rows[i][3],
                    'page_number': rows[i][4],
                    'seq_order': rows[i][5],
                    'parent_index': rows[i][6],
                    'score': float(scores[i]),
                }
                for i in idx
            ]
        except Exception as e:
            logger.warning(f'SQLite 向量检索失败，降级为空结果: {e}')
            return []

    # ------------------------------------------------------------------
    # 删除向量
    # ------------------------------------------------------------------
    def delete_by_doc(self, doc_id: int) -> bool:
        """删除某文档的所有向量"""
        if not self.connected and not self.connect():
            return False
        try:
            with self._lock:
                self._conn.execute('DELETE FROM chunks WHERE doc_id=?', (int(doc_id),))
                self._conn.commit()
            return True
        except Exception as e:
            logger.warning(f'SQLite 删除文档向量失败 doc_id={doc_id}: {e}')
            return False
