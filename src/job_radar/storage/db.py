from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from job_radar.models import RunStats, ScoredVacancy, Vacancy
from job_radar.pipeline.dedup import compute_fingerprint, extract_canonical_urls

_VACANCY_MIGRATION_COLUMNS = {
    "applied_at": "TEXT NOT NULL DEFAULT ''",
    "apply_mode": "TEXT NOT NULL DEFAULT ''",
    "employer_reply_snippet": "TEXT NOT NULL DEFAULT ''",
    "last_event_at": "TEXT NOT NULL DEFAULT ''",
}


class JobDatabase:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.row_factory = sqlite3.Row
        return conn

    def init(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS vacancies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    title TEXT NOT NULL,
                    company TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    location TEXT NOT NULL DEFAULT '',
                    salary TEXT NOT NULL DEFAULT '',
                    contact TEXT NOT NULL DEFAULT '',
                    published_at TEXT NOT NULL DEFAULT '',
                    score INTEGER,
                    summary_json TEXT NOT NULL DEFAULT '[]',
                    cover_letter TEXT NOT NULL DEFAULT '',
                    scam_flags_json TEXT NOT NULL DEFAULT '[]',
                    llm_used INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'new',
                    applied_at TEXT NOT NULL DEFAULT '',
                    apply_mode TEXT NOT NULL DEFAULT '',
                    employer_reply_snippet TEXT NOT NULL DEFAULT '',
                    last_event_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(source, external_id)
                );

                CREATE INDEX IF NOT EXISTS idx_vacancies_fingerprint ON vacancies(fingerprint);
                CREATE INDEX IF NOT EXISTS idx_vacancies_status ON vacancies(status);

                CREATE TABLE IF NOT EXISTS vacancy_urls (
                    canonical_url TEXT PRIMARY KEY,
                    vacancy_id INTEGER NOT NULL,
                    FOREIGN KEY(vacancy_id) REFERENCES vacancies(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS channel_cursors (
                    channel TEXT PRIMARY KEY,
                    last_msg_id INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS processed_emails (
                    uid TEXT PRIMARY KEY,
                    sender TEXT NOT NULL DEFAULT '',
                    subject TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'other',
                    vacancy_id INTEGER,
                    processed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    collected INTEGER NOT NULL,
                    new_count INTEGER NOT NULL,
                    prefiltered INTEGER NOT NULL,
                    sent INTEGER NOT NULL,
                    errors_json TEXT NOT NULL DEFAULT '[]'
                );
                """
            )
            # Safe idempotent migration for existing databases
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(vacancies)").fetchall()
            }
            for col_name, col_def in _VACANCY_MIGRATION_COLUMNS.items():
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE vacancies ADD COLUMN {col_name} {col_def}")

    def is_duplicate(self, vacancy: Vacancy) -> bool:
        fp = compute_fingerprint(vacancy)
        urls = extract_canonical_urls(vacancy.description, vacancy.url)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM vacancies WHERE (source = ? AND external_id = ?) OR fingerprint = ? LIMIT 1",
                (vacancy.source, vacancy.external_id, fp),
            ).fetchone()
            if row is not None:
                return True
            if urls:
                placeholders = ",".join("?" for _ in urls)
                url_row = conn.execute(
                    f"SELECT 1 FROM vacancy_urls WHERE canonical_url IN ({placeholders}) LIMIT 1",
                    tuple(urls),
                ).fetchone()
                if url_row is not None:
                    return True
        return False

    def save_vacancy(self, scored: ScoredVacancy, status: str = "new") -> int:
        v = scored.vacancy
        fp = compute_fingerprint(v)
        urls = extract_canonical_urls(v.description, v.url)
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO vacancies (
                    source, external_id, fingerprint, title, company, url,
                    description, location, salary, contact, published_at,
                    score, summary_json, cover_letter, scam_flags_json,
                    llm_used, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    v.source,
                    v.external_id,
                    fp,
                    v.title,
                    v.company,
                    v.url,
                    v.description,
                    v.location,
                    v.salary,
                    v.contact,
                    v.published_at,
                    scored.score,
                    json.dumps(scored.summary, ensure_ascii=False),
                    scored.cover_letter,
                    json.dumps(scored.scam_flags, ensure_ascii=False),
                    int(scored.llm_used),
                    status,
                    now,
                ),
            )
            vacancy_id = int(cur.lastrowid)
            for canonical_url in urls:
                conn.execute(
                    "INSERT OR IGNORE INTO vacancy_urls (canonical_url, vacancy_id) VALUES (?, ?)",
                    (canonical_url, vacancy_id),
                )
            return vacancy_id

    def update_status(self, vacancy_id: int, status: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE vacancies SET status = ? WHERE id = ?", (status, vacancy_id))

    def mark_applied(
        self, vacancy_id: int, mode: str = "manual", status: str = "waiting_reply"
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE vacancies
                SET status = ?, applied_at = ?, apply_mode = ?, last_event_at = ?
                WHERE id = ?
                """,
                (status, now, mode, now, vacancy_id),
            )

    def mark_needs_manual(self, vacancy_id: int, reason: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE vacancies
                SET status = 'needs_manual', employer_reply_snippet = ?, last_event_at = ?
                WHERE id = ?
                """,
                (reason[:500], now, vacancy_id),
            )

    def record_employer_event(self, vacancy_id: int, new_status: str, snippet: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE vacancies
                SET status = ?, employer_reply_snippet = ?, last_event_at = ?
                WHERE id = ?
                """,
                (new_status, snippet[:800], now, vacancy_id),
            )

    def count_auto_applied_today(self) -> int:
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) as cnt
                FROM vacancies
                WHERE apply_mode IN ('auto', 'auto_tg_dm') AND applied_at LIKE ?
                """,
                (f"{today_prefix}%",),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def count_tg_dm_today(self) -> int:
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) as cnt
                FROM vacancies
                WHERE apply_mode = 'auto_tg_dm' AND applied_at LIKE ?
                """,
                (f"{today_prefix}%",),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def get_waiting_vacancies(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM vacancies
                WHERE status IN ('waiting_reply', 'applied', 'replied', 'test_task', 'interview')
                ORDER BY id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_pending_notifications(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM vacancies WHERE status = 'pending_notify' ORDER BY id ASC"
            ).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                d["summary"] = json.loads(d["summary_json"])
                d["scam_flags"] = json.loads(d["scam_flags_json"])
                result.append(d)
            return result

    def is_email_processed(self, uid: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM processed_emails WHERE uid = ? LIMIT 1", (uid,)
            ).fetchone()
            return row is not None

    def mark_email_processed(
        self,
        uid: str,
        sender: str,
        subject: str,
        category: str,
        vacancy_id: int | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO processed_emails
                    (uid, sender, subject, category, vacancy_id, processed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (uid, sender[:200], subject[:300], category, vacancy_id, now),
            )

    def get_vacancy(self, vacancy_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM vacancies WHERE id = ?", (vacancy_id,)).fetchone()
            if row is None:
                return None
            data = dict(row)
            data["summary"] = json.loads(data["summary_json"])
            data["scam_flags"] = json.loads(data["scam_flags_json"])
            return data

    def get_channel_cursor(self, channel: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_msg_id FROM channel_cursors WHERE channel = ?", (channel,)
            ).fetchone()
            return int(row["last_msg_id"]) if row else 0

    def set_channel_cursor(self, channel: str, last_msg_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO channel_cursors (channel, last_msg_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(channel) DO UPDATE SET
                    last_msg_id = excluded.last_msg_id,
                    updated_at = excluded.updated_at
                """,
                (channel, last_msg_id, now),
            )

    def record_run(self, stats: RunStats) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (started_at, collected, new_count, prefiltered, sent, errors_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    stats.collected,
                    stats.new,
                    stats.prefiltered,
                    stats.sent,
                    json.dumps(stats.errors, ensure_ascii=False),
                ),
            )

    def get_stats(self) -> dict[str, int]:
        counts = {
            "total": 0,
            "new": 0,
            "sent": 0,
            "applied": 0,
            "waiting_reply": 0,
            "needs_manual": 0,
            "replied": 0,
            "interview": 0,
            "test_task": 0,
            "rejected_by_employer": 0,
            "skipped": 0,
            "rejected": 0,
        }
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) as cnt FROM vacancies GROUP BY status").fetchall()
            for r in rows:
                counts[r["status"]] = int(r["cnt"])
                counts["total"] += int(r["cnt"])
        counts["auto_applied_today"] = self.count_auto_applied_today()
        return counts
