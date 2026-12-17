# KTale Architecture & File Map

A categorized directory of every module in KTale after splitting the backend/frontend monoliths, designed so both developers and coding agents can locate and edit specific features without scanning unrelated files.

---

## 1. Entry Points, Config & Data

| File | Purpose | Notes |
| --- | --- | --- |
| `run_backend.bat` | Starts the Flask backend from `backend/` | Runs `python app_new.py` |
| `data/ktale.db` | Single canonical SQLite database | Always resolved via `<repo_root>/data/ktale.db` regardless of working directory |
| `.env` / `.env.example` | Secrets & runtime settings (`DB_PATH`, Firebase, `DATA_ENCRYPTION_KEY`, CORS, rate limits) | `.env` is git-ignored |
| `.python-version` / `runtime.txt` | Pins target Python runtime (`3.12` / `python-3.12.8`) | Keeps C-extension wheels stable in deployment |
| `requirements.txt` | Python dependencies | Installed in active Python environment |

---

## 2. Backend Core (`backend/`)

| File | Lines | Purpose |
| --- | --- | --- |
| `backend/_paths.py` | 24 | Registers backend subfolders on `sys.path`; exports `REPO_ROOT`, `DEFAULT_DB_PATH`, `resolve_repo_path()` |
| `backend/app_new.py` | 231 | Flask app creation, CORS, global `/api/*` JSON error handlers, auth `before_request` / security `after_request`, Blueprint registration, frontend static routes, server entrypoint |
| `backend/app_state.py` | 386 | Shared runtime state & helpers: `.env` loading, SQLite PRAGMA setup (`WAL`, `NORMAL`, `busy_timeout=5000`), `tasks` registry, rate-limit buckets/decorators, `_resolve_llm_config()`, `_resolve_prompt()`, URL safety validation, download & report path helpers |
| `backend/db.py` | 1105 | SQLite persistence layer (tables: `users`, `user_api_configs`, `saved_prompts`, `projects`, `chunks`, `glossaries`, `quality_issues`, `settings`) with `user_uid` ownership checks |
| `backend/auth.py` | 201 | Firebase Admin SDK initialization (`FIREBASE_SERVICE_ACCOUNT_PATH` resolved via `REPO_ROOT`), ID token verification, `optional_auth`, web config endpoint helper |
| `backend/crypto.py` | 54 | Fernet encryption/decryption and masking (`****1234`) for saved user API keys |

---

## 3. Backend Flask Blueprints (`backend/routes/`)

Extracted from the original `app_new.py` monolith into domain-focused Blueprints registered on `app` in `backend/app_new.py`:

| Blueprint File | Lines | Routes Owned |
| --- | --- | --- |
| `backend/routes/auth_bp.py` | 393 | `/api/auth/config`, `/api/auth/me`, `/api/settings`, `/api/api-configs/*`, `/api/prompts/*`, `/api/models/list`, `/api/models/test` |
| `backend/routes/projects_bp.py` | 260 | `/api/health`, `/api/upload`, `/api/projects`, `/api/projects/<id>`, `/api/projects/<id>/resume`, `/api/projects/<id>/glossary`, `/api/download/*`, `/api/download-result/<id>` |
| `backend/routes/glossary_bp.py` | 570 | `/api/extract_glossary`, `/api/review_glossary`, `/api/glossary-review-round1`, `/api/glossary-review-round2`, `/api/glossary-apply-manual-edits`, `/api/glossary-unify-traditional`, `/api/glossary` (+ `_start_extract_task`, `_start_review_task`) |
| `backend/routes/translate_bp.py` | 609 | `/api/translate`, `/api/progress/<id>`, `/api/tasks/<id>/stop`, `/api/jobs/<id>/stop`, `/api/tasks/<id>/resume`, `/api/jobs/<id>/resume` (+ `_start_translation_job`, `_resume_in_memory_or_project_task`) |
| `backend/routes/quality_bp.py` | 460 | `/api/quality-report/<id>`, `/api/retry-paragraph`, `/api/batch-retry`, `/api/update-translation` |

---

## 4. Backend Translation & Processing Engines

### EPUB & TXT Pipelines
| File | Lines | Purpose |
| --- | --- | --- |
| `backend/quality/smart_translator.py` | 814 | `SmartTranslator`: prompt-caching-friendly static `STAGE3_SYSTEM_PROMPT`, per-batch glossary filtering, `1800`-char soft batch cap, pooled `httpx`, `429` backoff, stop/resume |
| `backend/quality/epub_quality_report.py` | 462 | Extracted from `smart_translator.py`: 6-layer `evaluate_translation_quality()`, `build_quality_report_v2()`, `generate_epub_quality_report()`, atomic `apply_epub_quality_edits()` |
| `backend/quality/adaptive_chunker.py` | 239 | Dynamic chunk sizing helper for `SmartTranslator` |
| `backend/quality/quality_checker.py` | 252 | `QualityChecker` text heuristics used during translation |
| `backend/epub/enhanced_epub_parser.py` | 390 | Full XHTML/NCX node extraction & CSS-preserving replacement for EPUB |
| `backend/epub/translator.py` | 286 | Legacy/fallback streaming EPUB translator (`translate_epub_streaming`, `translate_batch`) used when `use_smart_translator=False` or by `txt_translator.py` |
| `backend/txt/smart_translator_txt.py` | 192 | Smart TXT translation pipeline with pooled `httpx`, SQLite chunk checkpoint/resume, and v2 quality report output |
| `backend/txt/txt_translator.py` | 224 | TXT paragraph parser/writer + streaming fallback (`TxtTranslator`, `translate_txt_streaming`) |

### Glossary, Language & Upload Helpers
| File | Lines | Purpose |
| --- | --- | --- |
| `backend/glossary/glossary_extractor_llm.py` | 426 | Stage 1 LLM glossary extractor with stop/resume chunk checkpoints |
| `backend/glossary/glossary_review_engine.py` | 533 | Stage 2 two-round LLM glossary reviewer with stop/resume batch checkpoints |
| `backend/language/traditional_converter.py` | 385 | OpenCC-based Simplified/Traditional Chinese glossary & text normalization |
| `backend/utils/upload_handler.py` | 95 | Safe upload validation and temp file storage (`handle_upload`) |

---

## 5. Frontend (`frontend/`)

### Main Workspace (`index_final.html`)
`index_final.html` loads styles and scripts in this exact order:

1. `frontend/css/index_final.css` (1359 lines) — Warm editorial theme (`#FAF8F5` / `#2F5D50` / `#B4533C`, zero blue) extracted from `<style>`
2. `frontend/index_final.html` (812 lines) — Semantic workspace layout, modals, and 3-stage pipeline UI
3. `frontend/js/firebase_bridge.js` (88 lines) — ES module wrapping Firebase Auth (`window.ktaleFirebase`)
4. `frontend/default_prompts.js` (250 lines) — Default built-in prompts (plus optional uncommitted `default_prompts.local.js`)
5. `frontend/js/state.js` (106 lines) — `API_BASE_URL`, global `state`, and per-stage dropdown persistence helpers
6. `frontend/js/auth_and_keys.js` (816 lines) — `apiFetch()`, Firebase sign-in/out UI, sessionStorage guest keys, inline API save & `/api/models/test`
7. `frontend/js/projects_and_files.js` (742 lines) — App initialization, sidebar navigation, Saved Projects list/resume/delete, stop/resume controls, file upload
8. `frontend/js/glossary_stage.js` (591 lines) — Stage 1 extraction & Stage 2 glossary review/editing/sync
9. `frontend/js/translate_stage.js` (238 lines) — Stage 3 translation launch, progress polling, download & QC handoff
10. `frontend/js/settings_and_prompts.js` (832 lines) — SQLite `/api/settings`, Saved API Configs CRUD, Provider presets, `/api/models/list` discovery, Prompt Library CRUD, toast notifications

### Quality Checker Page
| File | Lines | Purpose |
| --- | --- | --- |
| `frontend/quality_checker.html` | 735 | Standalone Missed-Translation & Quality Checker page |
| `frontend/quality_checker.js` | 1113 | Report loading, issue-type filtering (`僅看漏翻`, `模型異常`, `術語不一致`), single/batch re-translation, stop/resume, EPUB/TXT writeback |

---

## 6. Test Suite (`backend/tests/`)

Run all tests cleanly from the repo root with:
```bash
python -m pytest backend/tests/ -v
```

| Test File | Scope |
| --- | --- |
| `backend/tests/conftest.py` | Shared offline synthetic `epub_path` fixture |
| `backend/tests/test_db_and_auth.py` | Encryption, Firebase auth/guest isolation, API configs, prompts, SQLite checkpoints, per-stage dropdown settings |
| `backend/tests/test_models_endpoint.py` | `/api/models/list` and `/api/models/test` normalization, OpenRouter headers, SSRF/guest protections |
| `backend/tests/test_stop_tasks.py` | Cooperative stop & resume across Stages 1, 2, 3 (Login & Guest) and ownership checks |
| `backend/tests/test_quality_checker.py` | `/api/*` JSON error handlers, EPUB report generation/upgrade/writeback, 6-layer confidence & glossary scoring |
| `backend/tests/test_translation_perf.py` | Per-batch glossary filtering, static `STAGE3_SYSTEM_PROMPT`, 1800-char splitting, `429` backoff, SQLite WAL PRAGMAs |
| `backend/tests/test_css_preservation.py` | HTML/CSS attribute preservation on synthetic & sample EPUBs |
| `backend/tests/test_enhanced_parser.py` | Enhanced EPUB node extraction |
| `backend/tests/test_epub_extract.py` | EPUB parsing + mocked offline LLM glossary extraction |
| `backend/tests/test_language_selection.py` | Simplified/Traditional Chinese glossary conversion |
