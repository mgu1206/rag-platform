# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Korean-language RAG (Retrieval-Augmented Generation) system for internal document Q&A. Indexes local documents (PDF, DOCX, PPTX, XLSX, MD), performs hybrid search, and generates answers with citations via an external LLM server.

## Commands

```bash
# Build setup.exe (Windows)
scripts/build_setup.bat          # Build setup.exe (electron-builder portable)

# Manual setup
python -m venv .venv && .venv\Scripts\activate
pip install -r requirements.txt
python run_web.py                # Server starts in setup mode if .env missing

# CLI setup (alternative to web wizard)
python scripts/setup.py          # Interactive CLI wizard → generates .env

# Indexing (also available via web admin panel)
python scripts/build_index.py --full    # Full rebuild
python scripts/build_index.py           # Incremental (changed files only)
python scripts/build_index.py --phase 1 # Text extraction only
python scripts/build_index.py --phase 2 # Embedding only (uses phase1 delta)

# Run
python run_web.py                # Web server at http://localhost:7860
start.bat / stop.bat             # Windows background start/stop

# Utilities
python scripts/query.py "질문"    # CLI query
python scripts/check_index.py    # Check index status
```

No test framework is configured. No linter/formatter setup exists.

## Architecture

### RAG Pipeline Flow

```
Query → Retriever (Dense + BM25 + RRF) → Reranker (Cross-Encoder) → Generator (LLM) → Answer + Citations
```

### Core Modules (`src/`)

- **config.py** — All settings via env vars / `.env`. Central constants for paths, models, thresholds.
- **scanner.py** — Walks `SOURCE_ROOT`, categorizes by top-level folder, applies `.ragignore` exclusions.
- **loader.py** — Extracts text from documents. PDF uses PyPDF2 → Tesseract OCR fallback → Gemini CLI fallback.
- **chunker.py** — Two-stage: section-aware splitting (headings/numbered sections), then token-based splitting (CHUNK_SIZE=2400).
- **indexer.py** — Dual indexing into Chroma (dense vectors via BGE-m3-ko) and BM25 (sparse keyword index).
- **manifest.py** — Tracks file hashes (partial SHA256) for incremental indexing. Maps files to chunk IDs.
- **retriever.py** — Hybrid search: Chroma dense + BM25 sparse, combined via RRF (k=60). Expands queries using `config/synonyms.json`. Expands results with ±N adjacent chunks (CONTEXT_WINDOW).
- **reranker.py** — Cross-Encoder rescoring. Adaptive mode: score threshold + gap detection with min/max k bounds. Fixed mode: simple top-k.
- **generator.py** — Classifies question type (factual/procedural/comparative), builds multi-tier prompts, calls OpenAI-compatible LLM API, extracts citations.
- **pipeline.py** — Orchestrates retriever → reranker → generator. Supports sync `query()` and streaming `query_stream()` (SSE).
- **event_bus.py** — Daemon thread subscribing to external SSE events, routing to per-session queues.

### Web Layer (`web/`)

- **server.py** — FastAPI with dual-mode routing: serves `setup.html` when unconfigured, `index.html` when ready. Includes setup APIs (`/api/setup/*`), admin APIs (`/api/admin/*`), and chat APIs. Background indexing via subprocess with SSE progress streaming. Pipeline hot-reload after indexing.
- **static/setup.html + setup.js + setup.css** — 4-step web setup wizard (document path → embedding model → categories → indexing with progress). LLM config is handled by the Electron setup app.
- **static/index.html + admin.js** — Chat UI with admin panel overlay (index status, reindexing, settings management).
- **static/** — Vanilla JS (no framework). Uses marked.js for markdown, LocalStorage for persistence.

### Indexing Pipeline (`scripts/build_index.py`)

Two-phase design for separating CPU-heavy extraction from GPU-heavy embedding:
- **Phase 1**: Scan → hash → diff against manifest → extract text → chunk → save `chunks.jsonl` + `phase1_delta.json` to `index/_build/`
- **Phase 2**: Read chunks → embed in batches (GPU) → upsert Chroma + BM25 → update manifest → move to `index/_pending/`
- Server swaps `_pending/` into live index on next startup (zero-downtime).

### Electron Apps (`scripts/`)

- **setup-app/** — Unified setup.exe (install + uninstall) built with electron-builder portable target. Auto-detects installed state (`~/rag-platform/.venv` + `node_modules` existence). Install: 9-step flow (env check → copy files → venv → GPU/PyTorch → pip deps → npm → OpenCode auth → LLM model selection → tray registration). Uninstall: 4-step flow (stop server → remove startup → remove shortcuts → delete folder). Build via `scripts/build_setup.bat`.
- **electron/** — System tray app. Green/gray 16x16 icon. Manages OpenCode + RAG server lifecycle. Context menu: start/stop/open browser/quit. Auto-starts on Windows login via Startup folder `.bat`. Also has `--uninstall` mode (used by desktop shortcut).

## Key Design Decisions

- **Hybrid search (Dense + BM25)** ensures both semantic and keyword matching, critical for Korean technical documents with mixed Korean/English terminology.
- **BM25 tokenization** uses Korean character n-grams (2-4 chars) + English lowercasing, not morphological analysis.
- **Query expansion** via `config/synonyms.json` maps Korean terms to English equivalents for BM25.
- **Adaptive reranking** uses score thresholds and gap detection rather than fixed top-k, producing variable result counts bounded by RERANK_MIN_K/RERANK_MAX_K.
- **GPU concurrency** limited by `asyncio.Semaphore(2)` in the web server to prevent OOM.
- **Models run in float16** for memory efficiency.

## Language

The codebase, documentation, and prompts are primarily in Korean. Variable names and code comments use English.

## OpenCode LLM Server

Bundled via `package.json` (`opencode-ai` npm package). Installed alongside the Python environment during setup.

### Key API Endpoints (base: `http://localhost:4096`)
- `GET /global/health` → `{ healthy: true, version: string }`
- `GET /global/event` → SSE event stream (for event_bus.py)
- `GET /config/providers` → `{ providers: {...}, default: {...} }` — available models
- `GET /provider` → `{ all: Provider[], default: {...}, connected: string[] }` — auth status
- `POST /session` → `{ id: string }` — create session
- `GET /session/:id` → session details
- `DELETE /session/:id` → delete session
- `POST /session/:id/message` → send message, body: `{ model: { providerID, modelID }, parts: [{ type: "text", text, role }] }`
- `POST /provider/{id}/oauth/authorize` → OAuth flow

### Model Reference Format
```json
{ "providerID": "openai", "modelID": "gpt-5.2" }
```

Full docs: https://opencode.ai/docs/ko/server/