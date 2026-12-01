"""
向量库存储封装
- VectorStoreClient 门面：按 settings.VECTOR_STORE_BACKEND 分发到
  sqlite（默认，utils.vector_store_sqlite，多进程安全）或
  milvus（原 Milvus Lite 实现，保留作回退兜底）
- 对外接口与历史 MilvusClient 完全一致，调用方无感知
- MilvusClient 类保持原实现不变：Collection 管理 / 入库 / 相似度搜索
"""
import logging
from typing import List, Optional

from django.conf import settings

logger = logging.getLogger(__name__)


class MilvusClient:
    """
    Milvus 向量库客户端。
    唯一向量事实源；首次向量操作时懒连接，失败自动降级重试。
    """

    # 集合名由 settings.MILVUS_COLLECTION 提供，便于新分块/新 Embedding 先写新集合、
    # 评测通过后一条 env 切换（回滚同理），旧集合保留不动。
    COLLECTION_NAME = getattr(settings, 'MILVUS_COLLECTION', 'campus_knowledge')
    # 向量维度唯一事实源：settings.EMBED_VECTOR_DIM（由 EMBED_BACKEND 派生，可 env 覆盖）。
    # 禁止在各处硬编码维度——Embedding 后端与集合维度不一致时插入必然失败。
    VECTOR_DIM = getattr(settings, 'EMBED_VECTOR_DIM', 768)

    def __init__(self):
        self._connected = False

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------
    def connect(self) -> bool:
        """连接 Milvus Lite（幂等）。失败保持未连接状态，下次调用重试。"""
        if self._connected:
            return True
        try:
            from pymilvus import connections
            connections.connect(
                alias='default',
                uri=str(getattr(settings, 'MILVUS_URI', '.campus_milvus.db')),
            )
            self._connected = True
            logger.info('Milvus connected')
            return True
        except ImportError:
            logger.warning('pymilvus not installed')
            self._connected = False
            return False
        except Exception as e:
            logger.warning(f'Milvus connection failed: {e}')
            self._connected = False
            return False

    @property
    def connected(self) -> bool:
        return self._connected

    def get_collection_dim(self) -> Optional[int]:
        """读取现有 collection 的向量维度；集合不存在或读取失败时返回 None。

        供维度一致性校验使用（ensure_collection 守卫、reindex_all --if-empty 守卫）。
        """
        try:
            from pymilvus import Collection, utility

            if not utility.has_collection(self.COLLECTION_NAME):
                return None
            for field in Collection(name=self.COLLECTION_NAME).schema.fields:
                if field.name == 'embedding':
                    return int(field.params.get('dim', 0)) or None
        except Exception as e:
            logger.warning(f'读取 Milvus 集合维度失败: {e}')
        return None

    # ------------------------------------------------------------------
    # Collection 管理
    # ------------------------------------------------------------------
    def ensure_collection(self) -> bool:
        if not self._connected:
            self.connect()
        return self._ensure_milvus_collection()

    def _ensure_milvus_collection(self) -> bool:
        try:
            from pymilvus import Collection, CollectionSchema, FieldSchema, DataType, utility

            if utility.has_collection(self.COLLECTION_NAME):
                existing_dim = self.get_collection_dim()
                if existing_dim is not None and existing_dim != self.VECTOR_DIM:
                    # 集合是旧 Embedding 配置下创建的，直接插入会报
                    # "expected dim X, got Y"。明确拒绝并给出修复动作，
                    # 避免文档索引静默卡死在 embedding 阶段。
                    logger.error(
                        'Milvus 集合 "%s" 维度为 %d，与当前 Embedding 配置的 %d 维不一致；'
                        '请运行 python scripts/reindex_all.py 重建向量库',
                        self.COLLECTION_NAME, existing_dim, self.VECTOR_DIM,
                    )
                    return False
                return True

            fields = [
                FieldSchema(name='id', dtype=DataType.INT64, is_primary=True, auto_id=True),
                FieldSchema(name='vector_id', dtype=DataType.VARCHAR, max_length=128),
                FieldSchema(name='doc_id', dtype=DataType.INT64),
                FieldSchema(name='chunk_index', dtype=DataType.INT32),
                FieldSchema(name='chunk_text', dtype=DataType.VARCHAR, max_length=8192),
                FieldSchema(name='page_number', dtype=DataType.INT32),
                FieldSchema(name='seq_order', dtype=DataType.INT32),
                FieldSchema(name='parent_index', dtype=DataType.INT32),
                FieldSchema(name='embedding', dtype=DataType.FLOAT_VECTOR, dim=self.VECTOR_DIM),
            ]
            schema = CollectionSchema(fields, description='校园知识库向量集合')
            collection = Collection(name=self.COLLECTION_NAME, schema=schema)

            # Lite vs Standalone 索引类型：
            #   Lite: FLAT（milvus-lite 不支持 BRUTE_FORCE，FLAT 同为精确检索）
            #   Standalone: AUTOINDEX（Milvus 2.4+ 推荐，自动选最优索引）
            milvus_uri = str(getattr(settings, 'MILVUS_URI', ''))
            is_standalone = milvus_uri.startswith(('http://', 'https://'))
            if is_standalone:
                index_type = 'AUTOINDEX'
                index_params = {
                    'metric_type': 'COSINE',
                    'index_type': 'AUTOINDEX',
                    'params': {},
                }
            else:
                index_type = 'FLAT'
                index_params = {
                    'metric_type': 'COSINE',
                    'index_type': 'FLAT',
                    'params': {},
                }
            logger.info(f'Milvus index type: {index_type} (uri={milvus_uri[:50]})')
            collection.create_index(field_name='embedding', index_params=index_params)
            collection.load()
            logger.info(f'Milvus collection "{self.COLLECTION_NAME}" created')
            return True
        except Exception as e:
            logger.error(f'Failed to create Milvus collection: {e}')
            return False

    # ------------------------------------------------------------------
    # 向量入库
    # ------------------------------------------------------------------
    def insert_chunks(self, chunks: List[dict], embeddings: List[List[float]]) -> List[str]:
        """
        批量插入 chunk 向量。
        参数:
            chunks: [{'vector_id': str, 'doc_id': int, 'chunk_index': int,
                      'chunk_text': str, 'page_number': int, 'seq_order': int}, ...]
            embeddings: [[0.1, 0.2, ...], ...]
        返回 vector_id 列表
        """
        if not self.ensure_collection():
            # 集合不可用（连接失败 / 维度与 Embedding 配置不匹配）：快速失败，
            # 让 index_document_task 记录明确原因而不是插入时的裸 MilvusException。
            raise RuntimeError(
                'Milvus 集合不可用：连接失败，或集合维度与当前 Embedding 配置不一致'
                '（请运行 python scripts/reindex_all.py 重建向量库）'
            )
        if embeddings and len(embeddings[0]) != self.VECTOR_DIM:
            raise ValueError(
                f'Embedding 后端产出 {len(embeddings[0])} 维向量，与配置的集合维度 '
                f'{self.VECTOR_DIM} 维不一致：请检查 EMBED_BACKEND / EMBED_VECTOR_DIM 配置，'
                '或运行 python scripts/reindex_all.py 重建向量库'
            )
        if not self._connected:
            self.connect()
        return self._insert_milvus(chunks, embeddings)

    def _insert_milvus(self, chunks: List[dict], embeddings: List[List[float]]) -> List[str]:
        from pymilvus import Collection
        collection = Collection(name=self.COLLECTION_NAME)
        data = [
            [c['vector_id'] for c in chunks],
            [c['doc_id'] for c in chunks],
            [c['chunk_index'] for c in chunks],
            [c.get('chunk_text', '') for c in chunks],
            [c.get('page_number', 0) for c in chunks],
            [c.get('seq_order', 0) for c in chunks],
            [c.get('parent_index', -1) for c in chunks],
            embeddings,
        ]
        collection.insert(data)
        collection.flush()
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
        向量相似度搜索（支持按 doc_id 范围硬过滤）。

        Args:
            query_embedding: 查询向量
            top_k: 返回数量
            filter_ids: 限定 doc_id 范围（来自 SQL 硬过滤，为空/None 时不过滤）

        Returns:
            [{'vector_id': str, 'doc_id': int, 'chunk_index': int,
              'chunk_text': str, 'page_number': int, 'seq_order': int,
              'score': float}, ...]
        """
        # 集合不可用（不存在且创建失败）时降级为空结果，交由上层关键词检索兜底，
        # 避免 Milvus 为空/损坏时把 SchemaNotReadyException 等裸异常抛给调用方。
        if not self.ensure_collection():
            return []
        return self._search_milvus(query_embedding, top_k, filter_ids)

    def _search_milvus(
        self,
        query_embedding: List[float],
        top_k: int,
        filter_ids: Optional[List[int]],
    ) -> List[dict]:
        from pymilvus import Collection
        try:
            collection = Collection(name=self.COLLECTION_NAME)
            collection.load()

            expr = None
            if filter_ids:
                valid_ids = [d for d in filter_ids if d > 0]
                if valid_ids:
                    expr = f'doc_id in {valid_ids}'

            results = collection.search(
                data=[query_embedding],
                anns_field='embedding',
                param={'metric_type': 'COSINE'},
                limit=top_k,
                expr=expr,
                output_fields=['vector_id', 'doc_id', 'chunk_index',
                               'chunk_text', 'page_number', 'seq_order', 'parent_index'],
            )
            hits = []
            for hit in results[0]:
                hits.append({
                    'vector_id': hit.entity.get('vector_id'),
                    'doc_id': hit.entity.get('doc_id'),
                    'chunk_index': hit.entity.get('chunk_index'),
                    'chunk_text': hit.entity.get('chunk_text', ''),
                    'page_number': hit.entity.get('page_number', 0),
                    'seq_order': hit.entity.get('seq_order', 0),
                    'parent_index': hit.entity.get('parent_index', -1),
                    'score': hit.score,
                })
            return hits
        except Exception as e:
            # 检索异常（collection 不存在/未加载等）降级为空结果，不阻断上层关键词兜底
            logger.warning('Milvus 搜索失败，降级为空结果: %s', e)
            return []

    # ------------------------------------------------------------------
    # 删除向量
    # ------------------------------------------------------------------
    def delete_by_doc(self, doc_id: int) -> bool:
        """删除某文档的所有向量"""
        if not self._connected:
            self.connect()
        if not self._connected:
            return False
        from pymilvus import Collection
        collection = Collection(name=self.COLLECTION_NAME)
        collection.delete(f'doc_id == {doc_id}')
        return True

    # ------------------------------------------------------------------
    # 集合级维护（供 reindex_all 重建/判空，与 SQLite 后端接口对齐）
    # ------------------------------------------------------------------
    def drop_collection(self) -> bool:
        """删除整个集合（不存在时视为成功）。"""
        if not self._connected:
            self.connect()
        if not self._connected:
            return False
        from pymilvus import utility
        try:
            if utility.has_collection(self.COLLECTION_NAME):
                utility.drop_collection(self.COLLECTION_NAME)
                logger.info(f'Milvus collection "{self.COLLECTION_NAME}" dropped')
            return True
        except Exception as e:
            logger.error(f'删除 Milvus 集合失败: {e}')
            return False

    def count_entities(self) -> int:
        """集合内向量总数；集合不存在或异常时返回 0（按空处理）。"""
        if not self._connected:
            self.connect()
        if not self._connected:
            return 0
        try:
            from pymilvus import Collection, utility
            if not utility.has_collection(self.COLLECTION_NAME):
                return 0
            return int(Collection(name=self.COLLECTION_NAME).num_entities)
        except Exception as e:
            logger.warning(f'读取 Milvus 向量数失败，按空处理: {e}')
            return 0


class VectorStoreClient:
    """
    向量库门面：按 settings.VECTOR_STORE_BACKEND 选择后端。

    - sqlite（默认）：numpy + SQLite(WAL) 自研实现，多进程读写安全，
      解决 Milvus Lite 单进程 flock 锁导致 celery 索引任务永远连不上的问题。
    - milvus：原 Milvus Lite 实现，保留作回退兜底（.env 设
      VECTOR_STORE_BACKEND=milvus 即可切回，不改代码）。

    对外接口与历史 MilvusClient 完全一致；VECTOR_DIM 保持类属性可直接访问，
    COLLECTION_NAME 透传到实际后端（兼容 eval_retrieval 的运行时切换）。
    """

    VECTOR_DIM = getattr(settings, 'EMBED_VECTOR_DIM', 768)

    @property
    def COLLECTION_NAME(self):
        return self._impl.COLLECTION_NAME

    @COLLECTION_NAME.setter
    def COLLECTION_NAME(self, name):
        # scripts/eval_retrieval.py 会在运行时切换集合名做评测
        self._impl.COLLECTION_NAME = name

    def __init__(self):
        backend = getattr(settings, 'VECTOR_STORE_BACKEND', 'sqlite')
        if backend == 'milvus':
            self._impl = MilvusClient()
            self.backend_name = 'milvus'
        else:
            if backend != 'sqlite':
                logger.warning(f'未知 VECTOR_STORE_BACKEND={backend}，按 sqlite 处理')
            from utils.vector_store_sqlite import SQLiteVectorBackend
            self._impl = SQLiteVectorBackend()
            self.backend_name = 'sqlite'
        logger.info(f'向量库后端: {self.backend_name}')

    @property
    def connected(self) -> bool:
        return self._impl.connected

    def connect(self) -> bool:
        return self._impl.connect()

    def get_collection_dim(self) -> Optional[int]:
        return self._impl.get_collection_dim()

    def ensure_collection(self) -> bool:
        return self._impl.ensure_collection()

    def insert_chunks(self, chunks: List[dict], embeddings: List[List[float]]) -> List[str]:
        return self._impl.insert_chunks(chunks, embeddings)

    def search(
        self,
        query_embedding: List[float],
        top_k: int = 10,
        filter_ids: Optional[List[int]] = None,
    ) -> List[dict]:
        return self._impl.search(query_embedding, top_k=top_k, filter_ids=filter_ids)

    def delete_by_doc(self, doc_id: int) -> bool:
        return self._impl.delete_by_doc(doc_id)

    def drop_collection(self) -> bool:
        return self._impl.drop_collection()

    def count_entities(self) -> int:
        return self._impl.count_entities()


# 全局单例
milvus_client = VectorStoreClient()
