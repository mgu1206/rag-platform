"""청크 인덱싱 모듈 (Chroma + BM25)"""
import logging
import pickle
import re
from pathlib import Path

import torch
import chromadb
from rank_bm25 import BM25Okapi
from sentence_transformers import SentenceTransformer

logger = logging.getLogger(__name__)


class Indexer:
    def __init__(self, embedding_model: str, chroma_dir: Path, bm25_path: Path):
        """
        embedding_model: HuggingFace 모델명 (예: "dragonkue/BGE-m3-ko")
        chroma_dir: Chroma 저장 경로
        bm25_path: BM25 인덱스 저장 경로 (.pkl)
        """
        logger.info("임베딩 모델 로딩: %s", embedding_model)
        self.model = SentenceTransformer(
            embedding_model, model_kwargs={"torch_dtype": torch.float16}
        )
        logger.info("임베딩 모델 로딩 완료 (device=%s)", self.model.device)
        self.chroma_dir = Path(chroma_dir)
        self.bm25_path = Path(bm25_path)

    def build(self, chunks: list[dict]) -> dict:
        """
        청크 리스트를 받아 인덱싱.
        chunks: [{"text": str, "metadata": dict}, ...]

        반환: {"total_chunks": int, "chroma_count": int, "bm25_count": int}
        """
        if not chunks:
            logger.warning("인덱싱할 청크가 없습니다")
            return {"total_chunks": 0, "chroma_count": 0, "bm25_count": 0}

        texts = [c["text"] for c in chunks]
        metadatas = [c["metadata"] for c in chunks]
        ids = [f"chunk_{i}" for i in range(len(chunks))]

        # 1. Chroma 인덱싱
        logger.info("Chroma 인덱싱 시작 (%d 청크)", len(chunks))
        self.chroma_dir.mkdir(parents=True, exist_ok=True)
        client = chromadb.PersistentClient(path=str(self.chroma_dir))

        # 기존 컬렉션 삭제 후 재생성
        try:
            client.delete_collection("documents")
        except Exception:
            pass
        collection = client.create_collection("documents")

        # 임베딩 생성
        from src.config import EMBEDDING_BATCH_SIZE
        logger.info("임베딩 생성 중... (batch_size=%d)", EMBEDDING_BATCH_SIZE)
        embeddings = self.model.encode(
            texts, batch_size=EMBEDDING_BATCH_SIZE, show_progress_bar=True
        ).tolist()

        # Chroma는 한 번에 대량 추가 가능하나, 너무 크면 배치 분할
        batch_size = 5000
        for start in range(0, len(chunks), batch_size):
            end = min(start + batch_size, len(chunks))
            collection.add(
                ids=ids[start:end],
                embeddings=embeddings[start:end],
                documents=texts[start:end],
                metadatas=metadatas[start:end],
            )
        chroma_count = collection.count()
        logger.info("Chroma 인덱싱 완료: %d 청크 저장", chroma_count)

        # 2. BM25 인덱싱
        logger.info("BM25 인덱싱 시작")
        tokenized = [self._tokenize_for_bm25(t) for t in texts]
        bm25 = BM25Okapi(tokenized)

        self.bm25_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.bm25_path, "wb") as f:
            pickle.dump({"bm25": bm25, "texts": texts, "chunks": chunks}, f)
        bm25_count = len(texts)
        logger.info("BM25 인덱싱 완료: %d 청크 저장 → %s", bm25_count, self.bm25_path)

        return {
            "total_chunks": len(chunks),
            "chroma_count": chroma_count,
            "bm25_count": bm25_count,
        }

    def upsert_doc(self, doc_id: str, chunks: list[dict]) -> list[str]:
        """문서 단위 청크 upsert (Chroma).

        chunks: [{"text": str, "metadata": dict}, ...]
        chunk ID: {doc_id}_{chunk_index} 형식
        반환: chunk_ids 리스트
        """
        if not chunks:
            logger.info("upsert_doc: 청크가 없습니다 (doc_id=%s)", doc_id)
            return []

        texts = [c["text"] for c in chunks]
        metadatas = [c["metadata"] for c in chunks]
        chunk_ids = [f"{doc_id}_{c['metadata']['chunk_index']}" for c in chunks]

        from src.config import EMBEDDING_BATCH_SIZE
        logger.info("임베딩 생성 중 (%d 청크, doc_id=%s)", len(chunks), doc_id)
        embeddings = self.model.encode(
            texts, batch_size=EMBEDDING_BATCH_SIZE, show_progress_bar=False
        ).tolist()

        client = chromadb.PersistentClient(path=str(self.chroma_dir))
        collection = client.get_or_create_collection("documents")

        collection.upsert(
            ids=chunk_ids,
            embeddings=embeddings,
            documents=texts,
            metadatas=metadatas,
        )
        logger.info("Chroma upsert 완료: %d 청크 (doc_id=%s)", len(chunk_ids), doc_id)
        return chunk_ids

    def delete_doc(self, chunk_ids: list[str]):
        """chunk_ids로 Chroma에서 삭제."""
        if not chunk_ids:
            return

        client = chromadb.PersistentClient(path=str(self.chroma_dir))
        collection = client.get_or_create_collection("documents")
        collection.delete(ids=chunk_ids)
        logger.info("Chroma 삭제 완료: %d 청크", len(chunk_ids))

    def rebuild_bm25(self):
        """Chroma 전체 데이터로 BM25 인덱스를 재빌드."""
        client = chromadb.PersistentClient(path=str(self.chroma_dir))
        collection = client.get_or_create_collection("documents")

        # SQLite 변수 한도(999) 초과 방지: 페이지네이션으로 전체 청크 수집
        PAGE_SIZE = 5000
        texts: list[str] = []
        metadatas: list[dict] = []
        offset = 0
        while True:
            result = collection.get(
                limit=PAGE_SIZE,
                offset=offset,
                include=["documents", "metadatas"],
            )
            batch_docs = result["documents"] or []
            batch_meta = result["metadatas"] or []
            if not batch_docs:
                break
            texts.extend(batch_docs)
            metadatas.extend(batch_meta)
            offset += len(batch_docs)
            if len(batch_docs) < PAGE_SIZE:
                break
            logger.info("BM25 재빌드 데이터 수집: %d 청크...", offset)

        if not texts:
            logger.warning("BM25 재빌드: Chroma에 데이터가 없습니다")
            return

        chunks = [{"text": t, "metadata": m} for t, m in zip(texts, metadatas)]

        logger.info("BM25 재빌드 시작 (%d 청크)", len(texts))
        tokenized = [self._tokenize_for_bm25(t) for t in texts]
        bm25 = BM25Okapi(tokenized)

        self.bm25_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.bm25_path, "wb") as f:
            pickle.dump({"bm25": bm25, "texts": texts, "chunks": chunks}, f)
        logger.info("BM25 재빌드 완료: %d 청크 → %s", len(texts), self.bm25_path)

    def _tokenize_for_bm25(self, text: str) -> list[str]:
        """BM25용 간단한 토크나이저.

        한국어: 2~4글자 단위로 분리 + 공백 기반 단어
        영어: 소문자 변환 + 공백 분리
        특수문자 제거
        """
        # 특수문자 제거 (한글, 영문, 숫자, 공백만 남김)
        cleaned = re.sub(r"[^\w\s가-힣]", " ", text)
        # 공백 기반 단어 분리
        words = cleaned.split()

        tokens = []
        for word in words:
            # 한국어 글자가 포함된 단어
            if re.search(r"[가-힣]", word):
                # 원본 단어 추가
                tokens.append(word)
                # 2~4글자 n-gram 생성
                korean_chars = re.findall(r"[가-힣]+", word)
                for segment in korean_chars:
                    for n in range(2, 5):
                        for i in range(len(segment) - n + 1):
                            tokens.append(segment[i : i + n])
            else:
                # 영어/숫자: 소문자 변환
                tokens.append(word.lower())

        return tokens
