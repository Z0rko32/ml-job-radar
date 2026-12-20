# ML Job Radar Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (recommended for this project to avoid 4x custom subagent quota cost) or superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build an autonomous local Python service + personal Telegram bot that monitors HH.ru, Habr Career, and 8+ live Telegram channels for ML/DS/MLOps intern & junior roles, filters noise and scams, scores vacancies against Radion's resume via Ollama/OpenAI-compatible LLM, drafts tailored cover letters, and delivers actionable cards to Telegram.

**Architecture:** A single `asyncio` process managed by `uv` runs an `aiogram 3` Telegram bot alongside a periodic scan loop. Each scan invokes independent source collectors (`hh.py`, `habr.py`, `telegram_ch.py`), deduplicates against SQLite, runs a deterministic rule + anti-scam prefilter, scores passing items via an OpenAI-compatible LLM endpoint (defaulting to local Ollama with graceful fallback), and pushes cards with inline buttons (`Open`, `Copy Cover Letter`, `Applied`, `Skip`) to the owner's chat.

**Architecture Diagram:**

```mermaid
graph TD
    subgraph "Collectors"
        HH["hh.py (hh.ru search HTML/JSON)"]
        HABR["habr.py (career.habr.com RSS)"]
        TG["telegram_ch.py (Telethon read-only)"]
    end

    subgraph "Pipeline"
        DEDUP["dedup.py (URL + normalized key)"]
        PRE["prefilter.py (role/location + anti-scam)"]
        LLM["llm.py (Ollama / OpenAI API + fallback)"]
        RUN["runner.py (orchestrator)"]
    end

    subgraph "Storage & UI"
        DB["db.py (SQLite)"]
        BOT["bot/app.py (aiogram 3)"]
        MAIN["main.py (scheduler + bot)"]
    end

    HH --> RUN
    HABR --> RUN
    TG --> RUN
    RUN --> DEDUP --> DB
    RUN --> PRE --> LLM --> DB
    LLM --> BOT --> DB
    MAIN --> BOT
    MAIN --> RUN
```

**Tech Stack:** Python 3.11, `uv`, `httpx`, `beautifulsoup4`, `feedparser`, `aiogram 3`, `telethon`, `pydantic`, `pydantic-settings`, `pyyaml`, `sqlite3` (stdlib), `pytest`, `pytest-asyncio`.

**Spec:** [2026-12-09-ml-job-radar-design.md](file:///d:/Projects/Job-search/docs/superpowers/specs/2026-12-09-ml-job-radar-design.md)

## Global Constraints

- Python 3.11+, managed via `uv` (`pyproject.toml`, no Docker required, Windows one-click `run.bat`).
- Zero auto-applying on HH or sending DMs from personal Telegram account (read-only Telethon + personal Bot API).
- Candidate profile: Intern / Junior ML, DS, MLOps, AI/LLM Engineer; remote (Russia/anywhere) OR Rostov-on-Don office/hybrid.
- Optional `TELEGRAM_PROXY` (HTTP/SOCKS5) supported for both `aiogram` and `telethon`.
- Graceful degradation: if Ollama/LLM is unavailable, pipeline still delivers prefilter-passed vacancies with a warning badge and fallback cover letter; if Telethon credentials are omitted, HH + Habr still run; if one collector fails, others continue.
- Anti-scam: deterministic hard-block for obvious scams (crypto/casino/arbitrage, prepayment, Gosuslugi/passport requests, executable/archive test tasks) and `🚨 ОСТОРОЖНО` warning flags for suspicious signals (unrealistic intern salary, shortened links).
- `.antigravityignore` excludes `.venv`, `data`, `logs`, `*.session`, `__pycache__`.

## Review Focus

1. **Malformed or changed HH HTML structure:** HH search page lacks `HH-Lux-InitialState` or changes markup → `hh.py` falls back to DOM card parsing and returns partial/empty list with logged warning instead of crashing.
2. **Duplicate cross-source reposts:** Same vacancy appears on Habr Career and reposted in `@datajob` → `dedup.py` catches both exact canonical URL match and normalized `(company, title)` / embedded URL match.
3. **LLM returns invalid JSON or Ollama is offline:** `httpx.ConnectError`, timeout, or non-JSON prose from a small local model → `llm.py` catches cleanly, extracts JSON block if wrapped in markdown fences, and falls back to `score=None` + template cover letter.
4. **Resume posts and scam posts in mixed TG channels:** `#резюме` in `@python_jobs` / `@devops_jobs_feed` or scam "скачай архив .zip / Госуслуги" → `prefilter.py` rejects before LLM and before bot delivery.
5. **Telegram Bot message length & HTML escaping:** Vacancy descriptions containing `<`, `>`, `&` or long cover letters (>4096 chars) → `bot/app.py` escapes HTML entities and truncates safely so `aiogram` never raises `TelegramBadRequest`.

---

### Task 1: Project Scaffolding, Config & Data Models

**Files:**
- Create: `pyproject.toml`
- Create: `.antigravityignore`
- Create: `.gitignore`
- Create: `.env.example`
- Create: `config/profile.yaml`
- Create: `src/job_radar/__init__.py`
- Create: `src/job_radar/models.py`
- Create: `src/job_radar/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces:
  - `Vacancy(source: str, external_id: str, title: str, company: str, url: str, description: str, location: str = "", salary: str = "", contact: str = "", published_at: str = "")`
  - `PrefilterResult(passed: bool, reason: str = "", scam_flags: list[str] = [])`
  - `ScoredVacancy(vacancy: Vacancy, score: int | None, summary: list[str], cover_letter: str, scam_flags: list[str], llm_used: bool)`
  - `RunStats(collected: int, new: int, prefiltered: int, sent: int, errors: list[str])`
  - `Settings` (`pydantic_settings.BaseSettings`) and `ProfileConfig` (`pydantic.BaseModel`), loaded via `load_settings(env_file: Path | None = None) -> Settings` and `load_profile(path: Path) -> ProfileConfig`.

- [ ] **Step 1: Initialize project metadata and ignore files**

Create `pyproject.toml` (Python `>=3.11`, deps: `httpx[socks]`, `beautifulsoup4`, `feedparser`, `aiogram>=3.15`, `telethon`, `pydantic>=2`, `pydantic-settings`, `pyyaml`; dev deps: `pytest`, `pytest-asyncio`), `.antigravityignore`, `.gitignore`, `.env.example`, and `config/profile.yaml` populated with Radion's resume summary, HH/Habr queries, 8 verified Telegram channels, include/exclude keywords, and anti-scam patterns.

- [ ] **Step 2: Write failing config/model tests**

Create `tests/test_config.py` asserting:
- `load_profile(Path("config/profile.yaml"))` returns `ProfileConfig` with at least 8 Telegram channels, non-empty `hh_queries`, `habr_queries`, `resume_text`, and `scam_hard_block_patterns`.
- `Settings` loads defaults (`scan_interval_minutes=30`, `min_score=6`, `llm_base_url="http://localhost:11434/v1"`, `telethon_enabled` property `False` when `tg_api_id` is `None`).

- [ ] **Step 3: Sync environment and run failing test**

Run: `uv sync --extra dev` then `uv run pytest tests/test_config.py -v`  
Expected: FAIL (`ModuleNotFoundError: No module named 'job_radar'`)

- [ ] **Step 4: Implement `models.py` and `config.py`**

Implement Pydantic models in `src/job_radar/models.py` and settings/YAML loader in `src/job_radar/config.py`.

- [ ] **Step 5: Verify tests pass**

Run: `uv run pytest tests/test_config.py -v`  
Expected: PASS

---

### Task 2: SQLite Storage & Cross-Source Deduplication

**Files:**
- Create: `src/job_radar/storage/__init__.py`
- Create: `src/job_radar/storage/db.py`
- Create: `src/job_radar/pipeline/__init__.py`
- Create: `src/job_radar/pipeline/dedup.py`
- Test: `tests/test_storage_dedup.py`

**Interfaces:**
- Consumes: `Vacancy`, `ScoredVacancy`, `RunStats` from `job_radar.models`.
- Produces:
  - `compute_fingerprint(vacancy: Vacancy) -> str` and `extract_canonical_urls(text: str, url: str) -> set[str]` in `dedup.py`.
  - `JobDatabase(db_path: Path)`:
    - `init() -> None`
    - `is_duplicate(vacancy: Vacancy) -> bool`
    - `save_vacancy(scored: ScoredVacancy, status: str = "new") -> int`
    - `update_status(vacancy_id: int, status: str) -> None`
    - `get_vacancy(vacancy_id: int) -> dict | None`
    - `get_channel_cursor(channel: str) -> int` / `set_channel_cursor(channel: str, last_msg_id: int) -> None`
    - `record_run(stats: RunStats) -> None`
    - `get_stats() -> dict[str, int]`

- [ ] **Step 1: Write failing tests in `tests/test_storage_dedup.py`**

Test:
- Saving a vacancy and retrieving it by ID + updating status (`sent` → `applied`, `skipped`).
- Exact duplicate (`source` + `external_id`) detected.
- Cross-source duplicate: vacancy from Habr (`https://career.habr.com/vacancies/1000169411`) vs TG repost in `@datajob` whose description contains that Habr link → `is_duplicate` returns `True`.
- Cross-source duplicate by normalized `(company, title)` (case/punctuation insensitive) → `is_duplicate` returns `True`.
- Channel cursor persistence (`get_channel_cursor` defaults to `0`, updates cleanly).
- `get_stats()` returns accurate counts by status.

- [ ] **Step 2: Run test to verify failure**

Run: `uv run pytest tests/test_storage_dedup.py -v`  
Expected: FAIL

- [ ] **Step 3: Implement `dedup.py` and `storage/db.py`**

Use SQLite with `vacancies`, `vacancy_urls`, `channel_cursors`, and `runs` tables. Normalize URLs by stripping UTM query parameters (`utm_*`, `hhtmFrom`, `query`).

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run pytest tests/test_storage_dedup.py -v`  
Expected: PASS

---

### Task 3: Rule Prefilter & Anti-Scam Detector

**Files:**
- Create: `src/job_radar/pipeline/prefilter.py`
- Test: `tests/test_prefilter.py`

**Interfaces:**
- Consumes: `Vacancy`, `PrefilterResult`, `ProfileConfig`.
- Produces:
  - `evaluate_vacancy(vacancy: Vacancy, profile: ProfileConfig) -> PrefilterResult`

- [ ] **Step 1: Write failing tests in `tests/test_prefilter.py`**

Test all cases from spec + Review Focus:
- Passes: Junior ML Engineer (remote), Intern Data Scientist (Rostov-on-Don office/hybrid), MLOps Intern (Python/Docker).
- Rejects `#резюме` / `#cv` posts from `@python_jobs` and `@devops_jobs_feed`.
- Rejects Senior / Team Lead / Staff / Principal / `опыт от 3 лет` / `5+ years`.
- Rejects office-only roles in Moscow/SPb/Almaty without remote mention.
- Rejects non-ML/DS roles (e.g., Frontend React, PHP, 1C, Designer, HR).
- **Anti-scam hard-block:** rejects posts mentioning «Госуслуги», «оплатить обучение», «крипто-арбитраж/казино», «скачать архив .exe/.apk/.bat», «прислать фото паспорта».
- **Anti-scam warning flags:** passes with `scam_flags` populated if intern/no-experience role promises suspiciously high salary (`>= 250 000 ₽`) or uses suspicious URL shorteners (`bit.ly`, `clck.ru`, `u.to`).

- [ ] **Step 2: Run test to verify failure**

Run: `uv run pytest tests/test_prefilter.py -v`  
Expected: FAIL

- [ ] **Step 3: Implement `src/job_radar/pipeline/prefilter.py`**

Deterministic regex-based checks in order: resume/ad check → anti-scam hard-block → role relevance → seniority check → location/remote check → anti-scam soft warnings.

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run pytest tests/test_prefilter.py -v`  
Expected: PASS

---

### Task 4: Source Collectors (HH.ru, Habr RSS, Telegram Telethon)

**Files:**
- Create: `src/job_radar/collectors/__init__.py`
- Create: `src/job_radar/collectors/hh.py`
- Create: `src/job_radar/collectors/habr.py`
- Create: `src/job_radar/collectors/telegram_ch.py`
- Test: `tests/test_collectors.py`

**Interfaces:**
- Consumes: `Vacancy`, `ProfileConfig`, `Settings`, `JobDatabase`.
- Produces:
  - `parse_hh_html(html: str) -> list[Vacancy]` and `async def collect_hh(profile: ProfileConfig, client: httpx.AsyncClient) -> list[Vacancy]`
  - `parse_habr_rss(xml_text: str) -> list[Vacancy]` and `async def collect_habr(profile: ProfileConfig, client: httpx.AsyncClient) -> list[Vacancy]`
  - `extract_tg_contact(text: str, links: list[str]) -> str` and `async def collect_telegram(profile: ProfileConfig, settings: Settings, db: JobDatabase) -> list[Vacancy]`

- [ ] **Step 1: Write failing unit tests in `tests/test_collectors.py`**

Test offline with realistic fixtures (no live network dependency in unit tests):
- `parse_hh_html` extracts vacancies from embedded `HH-Lux-InitialState` JSON AND falls back to DOM `data-qa="serp-item__title"` when JSON template is absent; returns `[]` cleanly on broken HTML (Review Focus #1).
- `parse_habr_rss` parses `<item>` entries into `Vacancy` objects with cleaned HTML descriptions.
- `extract_tg_contact` extracts `@hr_username` or `https://t.me/...` contact links from TG post text.
- `collect_telegram` returns `[]` cleanly without error when `settings.telethon_enabled` is `False`.

- [ ] **Step 2: Run test to verify failure**

Run: `uv run pytest tests/test_collectors.py -v`  
Expected: FAIL

- [ ] **Step 3: Implement `hh.py`, `habr.py`, `telegram_ch.py`**

- `hh.py`: queries `https://hh.ru/search/vacancy` with `experience=noExperience` and `order_by=publication_time`, polite 1.5s delay between queries, realistic browser `User-Agent`.
- `habr.py`: fetches `https://career.habr.com/vacancies/rss?q=...&type=all` via `httpx` and parses with `feedparser`.
- `telegram_ch.py`: uses `telethon.TelegramClient` (strictly `iter_messages`, read-only, respects `channel_cursors` in `db`, optional SOCKS5/HTTP proxy parsed from `settings.telegram_proxy`).

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run pytest tests/test_collectors.py -v`  
Expected: PASS

---

### Task 5: LLM Scorer, Cover Letter Generator & Pipeline Runner

**Files:**
- Create: `src/job_radar/pipeline/llm.py`
- Create: `src/job_radar/pipeline/runner.py`
- Test: `tests/test_pipeline.py`

**Interfaces:**
- Consumes: `Vacancy`, `ScoredVacancy`, `RunStats`, `Settings`, `ProfileConfig`, `JobDatabase`, `evaluate_vacancy`, collectors.
- Produces:
  - `async def score_vacancy(vacancy: Vacancy, profile: ProfileConfig, settings: Settings, scam_flags: list[str], client: httpx.AsyncClient) -> ScoredVacancy`
  - `build_fallback_cover_letter(vacancy: Vacancy, profile: ProfileConfig) -> str`
  - `async def run_scan_cycle(settings: Settings, profile: ProfileConfig, db: JobDatabase, on_match: Callable[[int, ScoredVacancy], Awaitable[None]] | None = None) -> RunStats`

- [ ] **Step 1: Write failing tests in `tests/test_pipeline.py`**

Test:
- `score_vacancy` parses valid JSON response AND JSON wrapped in ` ```json ... ``` ` markdown fences into `ScoredVacancy(score=8, summary=[...], cover_letter=..., llm_used=True)`.
- `score_vacancy` merges LLM-detected scam flags with prefilter `scam_flags`.
- `score_vacancy` gracefully falls back (`score=None`, `llm_used=False`, non-empty `cover_letter`) on `httpx.ConnectError` or malformed JSON (Review Focus #3).
- `run_scan_cycle` runs mocked collectors, isolates a failing collector without aborting others, deduplicates, filters, saves to DB, and calls `on_match` only for items with `score >= settings.min_score` (or `score is None` in fallback mode).

- [ ] **Step 2: Run test to verify failure**

Run: `uv run pytest tests/test_pipeline.py -v`  
Expected: FAIL

- [ ] **Step 3: Implement `llm.py` and `runner.py`**

`llm.py` calls `{llm_base_url}/chat/completions` with a strict Russian prompt instructing the model to score 1–10 against Radion's actual projects (Whisper+Ollama FastAPI/Docker, Dota 2 MLP, SQL/EDA), check for scam red flags, and draft a concise 3–5 sentence Russian cover letter without clichés.

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run pytest tests/test_pipeline.py -v`  
Expected: PASS

---

### Task 6: Telegram Bot (`aiogram 3`), Main Scheduler, `run.bat` & `README.md`

**Files:**
- Create: `src/job_radar/bot/__init__.py`
- Create: `src/job_radar/bot/app.py`
- Create: `src/job_radar/main.py`
- Create: `run.bat`
- Create: `README.md`
- Test: `tests/test_bot_format.py`

**Interfaces:**
- Consumes: `Settings`, `ProfileConfig`, `JobDatabase`, `ScoredVacancy`, `run_scan_cycle`.
- Produces:
  - `format_vacancy_card(vacancy_id: int, scored: ScoredVacancy) -> str`
  - `build_vacancy_keyboard(vacancy_id: int, url: str, contact: str) -> InlineKeyboardMarkup`
  - `create_bot_and_dispatcher(settings: Settings, profile: ProfileConfig, db: JobDatabase) -> tuple[Bot, Dispatcher]`
  - CLI entrypoint `python -m job_radar.main` (`--once` flag for single dry/live scan without polling, default runs bot + periodic scheduler).

- [ ] **Step 1: Write failing tests in `tests/test_bot_format.py`**

Test:
- `format_vacancy_card` escapes `<script>&>` HTML entities cleanly and stays under 4000 chars even with huge descriptions (Review Focus #5).
- `format_vacancy_card` renders `🚨 ОСТОРОЖНО` warning block when `scam_flags` is non-empty and `⚠️ Без LLM-оценки` when `llm_used=False`.
- `build_vacancy_keyboard` includes URL button (`Открыть` / `Написать HR`), `📝 Письмо` (`letter:{id}`), `✅ Откликнулся` (`apply:{id}`), `❌ Скрыть` (`skip:{id}`).

- [ ] **Step 2: Run test to verify failure**

Run: `uv run pytest tests/test_bot_format.py -v`  
Expected: FAIL

- [ ] **Step 3: Implement `bot/app.py`, `main.py`, `run.bat`, and `README.md`**

- `bot/app.py`: restrict commands/callbacks strictly to `settings.tg_owner_id` (ignores strangers); implement `/start`, `/scan`, `/stats`, `/status`, `/pause`, `/resume` and callbacks `letter:*`, `apply:*`, `skip:*`.
- `main.py`: loads config/profile, initializes SQLite, starts background scan loop + `dp.start_polling(bot)`, supports `--once` and `--check-sources` flags for easy verification.
- `run.bat`: activates/runs `uv run python -m job_radar.main`.
- `README.md`: concise 3-minute setup guide (`@BotFather`, `@userinfobot`, optional `my.telegram.org` for Telethon, Ollama model pull, and anti-scam safety checklist).

- [ ] **Step 4: Run full test suite and live smoke check**

Run: `uv run pytest -v`  
Expected: All tests PASS.  
Run: `uv run python -m job_radar.main --check-sources`  
Expected: Successfully fetches sample items from HH.ru and Habr Career RSS and prints prefilter summary without crashes.
