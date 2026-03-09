"""인덱스 상태 확인."""
import pickle
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import chromadb
from src.config import CHROMA_DIR, BM25_PATH

c = chromadb.PersistentClient(path=str(CHROMA_DIR))
col = c.get_collection("documents")
print(f"Chroma chunks: {col.count()}")

d = pickle.load(open(BM25_PATH, "rb"))
print(f"BM25 chunks: {len(d['texts'])}")

# 최대 문자수 확인
max_chars = max(len(ch["text"]) for ch in d["chunks"])
print(f"Max chunk chars: {max_chars}")

# 문서 수 확인
doc_ids = set(ch["metadata"]["doc_id"] for ch in d["chunks"])
print(f"Indexed docs: {len(doc_ids)}")
