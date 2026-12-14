"""Dual PostgreSQL (DATABASE_URL) + local SQLite persistence layer."""

from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:  # Optional locally when using SQLite only
    psycopg2 = None  # type: ignore[assignment]
    RealDictCursor = None  # type: ignore[assignment]

load_dotenv()

DEFAULT_DB_PATH = Path(__file__).parent / "competitions.db"
_FALLBACK_FERNET_KEY: bytes | None = None


def _get_fernet() -> Fernet:
    """Return a Fernet instance seeded from ENCRYPTION_KEY with a safe fallback."""
    global _FALLBACK_FERNET_KEY
    raw = (os.getenv("ENCRYPTION_KEY") or "").strip()
    if raw:
        try:
            return Fernet(raw.encode("utf-8"))
        except (ValueError, TypeError):
            derived = base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest())
            return Fernet(derived)

    fallback_seed = (
        os.getenv("JWT_SECRET_KEY") or os.getenv("JWT_SECRET") or ""
    ).strip()
    if fallback_seed:
        derived = base64.urlsafe_b64encode(
            hashlib.sha256(fallback_seed.encode("utf-8")).digest()
        )
        return Fernet(derived)

    if _FALLBACK_FERNET_KEY is None:
        _FALLBACK_FERNET_KEY = Fernet.generate_key()
    return Fernet(_FALLBACK_FERNET_KEY)


def encrypt_token(token: str) -> str:
    """Encrypt a sensitive OAuth token at rest using Fernet."""
    cleaned = token.strip()
    encrypted = _get_fernet().encrypt(cleaned.encode("utf-8")).decode("utf-8")
    return f"enc:{encrypted}"


def decrypt_token(token: str | None) -> str | None:
    """Decrypt a Fernet-encrypted OAuth token, returning None if invalid."""
    if not token:
        return None
    if token.startswith("enc:"):
        try:
            decrypted = _get_fernet().decrypt(token[4:].encode("utf-8"))
            return decrypted.decode("utf-8")
        except InvalidToken:
            return None
    return token

DEFAULT_PREP_STAGES = [
    "Gathered info about competition",
    "Registration completed",
    "Set up prep & environment",
    "Built prototype / project",
    "Recorded demo & final submission",
]


def _get_database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    return url


def _is_postgres(db_path: Path | str | None = None) -> bool:
    # Explicit custom SQLite path (e.g. unit tests) stays on SQLite
    if db_path is not None and Path(db_path) != DEFAULT_DB_PATH:
        return False
    return bool(_get_database_url())


def _connect(db_path: Path | str = DEFAULT_DB_PATH) -> Any:
    if _is_postgres(db_path):
        if psycopg2 is None:
            raise RuntimeError(
                "DATABASE_URL is set but psycopg2-binary is not installed."
            )
        return psycopg2.connect(_get_database_url(), cursor_factory=RealDictCursor)

    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _ph(sql: str, pg: bool) -> str:
    """Convert SQLite '?' placeholders to PostgreSQL '%s' when using PostgreSQL."""
    return sql.replace("?", "%s") if pg else sql


def _insert_returning_id(
    conn: Any, sql: str, params: tuple[Any, ...], pg: bool
) -> int:
    if pg:
        with conn.cursor() as cur:
            cur.execute(_ph(sql, True) + " RETURNING id", params)
            row = cur.fetchone()
            return int(row["id"])
    cursor = conn.execute(sql, params)
    return int(cursor.lastrowid)


def _execute(
    conn: Any, sql: str, params: tuple[Any, ...] = (), pg: bool = False
) -> Any:
    if pg:
        cur = conn.cursor()
        cur.execute(_ph(sql, True), params)
        return cur
    return conn.execute(sql, params)


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Initialize PostgreSQL or SQLite schema and safely migrate missing columns."""
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        if pg:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        id SERIAL PRIMARY KEY,
                        username TEXT NOT NULL UNIQUE,
                        password_hash TEXT NOT NULL,
                        gmail_refresh_token TEXT DEFAULT NULL,
                        gmail_email TEXT DEFAULT NULL,
                        daily_sync_count INTEGER NOT NULL DEFAULT 0,
                        last_sync_date TEXT DEFAULT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                for user_col_sql in (
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS gmail_refresh_token TEXT DEFAULT NULL",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS gmail_email TEXT DEFAULT NULL",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS daily_sync_count INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_sync_date TEXT DEFAULT NULL",
                ):
                    cur.execute(user_col_sql)
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS processed_emails (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        gmail_message_id TEXT NOT NULL,
                        processed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(user_id, gmail_message_id)
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS competitions (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                        name TEXT NOT NULL,
                        platform TEXT NOT NULL DEFAULT '',
                        poster_url TEXT NOT NULL DEFAULT '',
                        rules_summary TEXT NOT NULL DEFAULT '',
                        eligibility TEXT NOT NULL DEFAULT '',
                        registration_deadline TEXT NOT NULL DEFAULT 'Open / Not Specified',
                        event_start_date TEXT DEFAULT NULL,
                        submission_deadline TEXT NOT NULL DEFAULT 'Open / Not Specified',
                        reg_completed INTEGER NOT NULL DEFAULT 0,
                        sub_completed INTEGER NOT NULL DEFAULT 0,
                        alarms_active INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                for col_sql in (
                    "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE CASCADE",
                    "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS platform TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS poster_url TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS rules_summary TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS eligibility TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS registration_deadline TEXT NOT NULL DEFAULT 'Open / Not Specified'",
                    "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS event_start_date TEXT DEFAULT NULL",
                    "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS submission_deadline TEXT NOT NULL DEFAULT 'Open / Not Specified'",
                    "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS reg_completed INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS sub_completed INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE competitions ADD COLUMN IF NOT EXISTS alarms_active INTEGER NOT NULL DEFAULT 1",
                ):
                    cur.execute(col_sql)

                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tasks (
                        id SERIAL PRIMARY KEY,
                        competition_id INTEGER NOT NULL REFERENCES competitions(id) ON DELETE CASCADE,
                        title TEXT NOT NULL,
                        is_completed INTEGER NOT NULL DEFAULT 0,
                        sort_order INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
            conn.commit()
            return

        # SQLite initialization & legacy migration
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                gmail_refresh_token TEXT DEFAULT NULL,
                gmail_email TEXT DEFAULT NULL,
                daily_sync_count INTEGER NOT NULL DEFAULT 0,
                last_sync_date TEXT DEFAULT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        for user_col_sql in (
            "ALTER TABLE users ADD COLUMN gmail_refresh_token TEXT DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN gmail_email TEXT DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN daily_sync_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE users ADD COLUMN last_sync_date TEXT DEFAULT NULL",
        ):
            try:
                conn.execute(user_col_sql)
            except sqlite3.OperationalError:
                pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_emails (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                gmail_message_id TEXT NOT NULL,
                processed_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                UNIQUE(user_id, gmail_message_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS competitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER DEFAULT NULL,
                name TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT '',
                poster_url TEXT NOT NULL DEFAULT '',
                rules_summary TEXT NOT NULL DEFAULT '',
                eligibility TEXT NOT NULL DEFAULT '',
                registration_deadline TEXT NOT NULL DEFAULT 'Open / Not Specified',
                event_start_date TEXT DEFAULT NULL,
                submission_deadline TEXT NOT NULL DEFAULT 'Open / Not Specified',
                reg_completed INTEGER NOT NULL DEFAULT 0,
                sub_completed INTEGER NOT NULL DEFAULT 0,
                alarms_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )

        for col_sql in (
            "ALTER TABLE competitions ADD COLUMN user_id INTEGER DEFAULT NULL",
            "ALTER TABLE competitions ADD COLUMN platform TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE competitions ADD COLUMN poster_url TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE competitions ADD COLUMN rules_summary TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE competitions ADD COLUMN eligibility TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE competitions ADD COLUMN registration_deadline TEXT NOT NULL DEFAULT 'Open / Not Specified'",
            "ALTER TABLE competitions ADD COLUMN event_start_date TEXT DEFAULT NULL",
            "ALTER TABLE competitions ADD COLUMN submission_deadline TEXT NOT NULL DEFAULT 'Open / Not Specified'",
            "ALTER TABLE competitions ADD COLUMN reg_completed INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE competitions ADD COLUMN sub_completed INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE competitions ADD COLUMN alarms_active INTEGER NOT NULL DEFAULT 1",
        ):
            try:
                conn.execute(col_sql)
            except sqlite3.OperationalError:
                pass

        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(competitions)").fetchall()
        }
        if "image_url" in cols:
            conn.execute(
                "UPDATE competitions SET poster_url = image_url WHERE poster_url = '' AND image_url != ''"
            )
        if "summary" in cols:
            conn.execute(
                "UPDATE competitions SET rules_summary = summary WHERE rules_summary = '' AND summary != ''"
            )
        if "reg_deadline" in cols:
            conn.execute(
                "UPDATE competitions SET registration_deadline = reg_deadline "
                "WHERE registration_deadline = 'Open / Not Specified' AND reg_deadline != ''"
            )
        if "sub_deadline" in cols:
            conn.execute(
                "UPDATE competitions SET submission_deadline = sub_deadline "
                "WHERE submission_deadline = 'Open / Not Specified' AND sub_deadline != ''"
            )
        if "alarms_enabled" in cols:
            conn.execute("UPDATE competitions SET alarms_active = alarms_enabled")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                competition_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                is_completed INTEGER NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (competition_id) REFERENCES competitions(id) ON DELETE CASCADE
            )
            """
        )

        has_prep = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='preparations'"
        ).fetchone()
        if has_prep:
            task_count = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            if task_count == 0:
                conn.execute(
                    """
                    INSERT INTO tasks (competition_id, title, is_completed, sort_order)
                    SELECT competition_id, title, completed, sort_order FROM preparations
                    """
                )

        conn.commit()
    finally:
        conn.close()


def create_user(
    username: str,
    password_hash: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """Create a new user account and return its public record."""
    clean_username = username.strip().lower()
    if not clean_username:
        raise ValueError("Username cannot be empty.")
    now_iso = datetime.now().isoformat(timespec="seconds")
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        try:
            user_id = _insert_returning_id(
                conn,
                "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                (clean_username, password_hash, now_iso),
                pg=pg,
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            if "unique" in str(exc).lower() or "integrity" in str(type(exc)).lower():
                raise ValueError("Username already exists.") from exc
            raise
        return {
            "id": user_id,
            "username": clean_username,
            "created_at": now_iso,
        }
    finally:
        conn.close()


def get_user_by_username(
    username: str, db_path: Path | str = DEFAULT_DB_PATH
) -> dict[str, Any] | None:
    """Fetch a user record by username (case-insensitive)."""
    clean_username = username.strip().lower()
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        row = _execute(
            conn,
            "SELECT * FROM users WHERE username = ?",
            (clean_username,),
            pg=pg,
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_user_by_id(
    user_id: int, db_path: Path | str = DEFAULT_DB_PATH
) -> dict[str, Any] | None:
    """Fetch a user record by ID."""
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        row = _execute(
            conn,
            """
            SELECT id, username, gmail_refresh_token, gmail_email,
                   daily_sync_count, last_sync_date, created_at
            FROM users WHERE id = ?
            """,
            (user_id,),
            pg=pg,
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["gmail_refresh_token"] = decrypt_token(result.get("gmail_refresh_token"))
        return result
    finally:
        conn.close()


def save_user_gmail_tokens(
    user_id: int,
    gmail_email: str,
    refresh_token: str | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Save or update a user's connected Gmail address and encrypted refresh token."""
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        if refresh_token:
            encrypted_token = encrypt_token(refresh_token)
            _execute(
                conn,
                "UPDATE users SET gmail_email = ?, gmail_refresh_token = ? WHERE id = ?",
                (gmail_email.strip(), encrypted_token, user_id),
                pg=pg,
            )
        else:
            _execute(
                conn,
                "UPDATE users SET gmail_email = ? WHERE id = ?",
                (gmail_email.strip(), user_id),
                pg=pg,
            )
        conn.commit()
    finally:
        conn.close()


def check_and_increment_daily_sync(
    user_id: int,
    today_str: str,
    max_per_day: int = 5,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> tuple[bool, int]:
    """Check daily sync quota for user_id and increment if allowed.

    Returns (allowed, new_count).
    """
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        row = _execute(
            conn,
            "SELECT daily_sync_count, last_sync_date FROM users WHERE id = ?",
            (user_id,),
            pg=pg,
        ).fetchone()
        if row is None:
            return False, 0

        current_count = int(row["daily_sync_count"] or 0)
        last_date = row["last_sync_date"] or ""
        if last_date != today_str:
            current_count = 0

        if current_count >= max_per_day:
            return False, current_count

        new_count = current_count + 1
        _execute(
            conn,
            "UPDATE users SET daily_sync_count = ?, last_sync_date = ? WHERE id = ?",
            (new_count, today_str, user_id),
            pg=pg,
        )
        conn.commit()
        return True, new_count
    finally:
        conn.close()


def get_processed_email_ids(
    user_id: int,
    message_ids: list[str],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> set[str]:
    """Return the subset of gmail_message_ids already processed for user_id."""
    if not message_ids:
        return set()
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        placeholders = ", ".join(["?"] * len(message_ids))
        rows = _execute(
            conn,
            f"SELECT gmail_message_id FROM processed_emails WHERE user_id = ? AND gmail_message_id IN ({placeholders})",
            (user_id, *message_ids),
            pg=pg,
        ).fetchall()
        return {str(r["gmail_message_id"]) for r in rows}
    finally:
        conn.close()


def mark_emails_processed(
    user_id: int,
    message_ids: list[str],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Record gmail_message_ids as processed for user_id (idempotent)."""
    if not message_ids:
        return
    now_iso = datetime.now().isoformat(timespec="seconds")
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        sql = (
            "INSERT INTO processed_emails (user_id, gmail_message_id, processed_at) "
            "VALUES (?, ?, ?) ON CONFLICT (user_id, gmail_message_id) DO NOTHING"
            if pg
            else "INSERT OR IGNORE INTO processed_emails (user_id, gmail_message_id, processed_at) VALUES (?, ?, ?)"
        )
        for msg_id in message_ids:
            _execute(conn, sql, (user_id, msg_id, now_iso), pg=pg)
        conn.commit()
    finally:
        conn.close()


def get_user_competition_titles(
    user_id: int, db_path: Path | str = DEFAULT_DB_PATH
) -> set[str]:
    """Return lowercase competition names already saved for user_id."""
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        rows = _execute(
            conn,
            "SELECT name FROM competitions WHERE user_id = ?",
            (user_id,),
            pg=pg,
        ).fetchall()
        return {str(r["name"]).strip().lower() for r in rows if r["name"]}
    finally:
        conn.close()


def add_competition(
    name: str,
    platform: str = "",
    reg_deadline: str = "Open / Not Specified",
    sub_deadline: str = "Open / Not Specified",
    eligibility: str = "",
    summary: str = "",
    image_url: str = "",
    alarms_active: bool = True,
    event_start_date: str | None = None,
    user_id: int | None = None,
    milestones: list[str] | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    """Insert a new tracked competition and auto-create its tasks."""
    now_iso = datetime.now().isoformat(timespec="seconds")
    reg_val = (reg_deadline or "").strip() or "Open / Not Specified"
    sub_val = (sub_deadline or "").strip() or "Open / Not Specified"
    start_val = (event_start_date or "").strip() or None
    if start_val == "Open / Not Specified":
        start_val = None

    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        comp_id = _insert_returning_id(
            conn,
            """
            INSERT INTO competitions (
                user_id, name, platform, poster_url, rules_summary, eligibility,
                registration_deadline, event_start_date, submission_deadline,
                reg_completed, sub_completed, alarms_active, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
            """,
            (
                user_id,
                name.strip(),
                platform.strip(),
                image_url.strip(),
                summary.strip(),
                eligibility.strip(),
                reg_val,
                start_val,
                sub_val,
                1 if alarms_active else 0,
                now_iso,
            ),
            pg=pg,
        )
        stages = [
            m.strip() for m in (milestones or []) if isinstance(m, str) and m.strip()
        ] or DEFAULT_PREP_STAGES
        for idx, stage in enumerate(stages):
            _execute(
                conn,
                "INSERT INTO tasks (competition_id, title, is_completed, sort_order) VALUES (?, ?, 0, ?)",
                (comp_id, stage, idx),
                pg=pg,
            )
        conn.commit()
        return comp_id
    finally:
        conn.close()


def get_all_competitions(
    user_id: int | None = None, db_path: Path | str = DEFAULT_DB_PATH
) -> list[dict[str, Any]]:
    """Return tracked competitions (optionally filtered by user_id), newest first."""
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        if user_id is not None:
            rows = _execute(
                conn,
                "SELECT * FROM competitions WHERE user_id = ? ORDER BY id DESC",
                (user_id,),
                pg=pg,
            ).fetchall()
        else:
            rows = _execute(
                conn,
                "SELECT * FROM competitions ORDER BY id DESC",
                pg=pg,
            ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["reg_deadline"] = (
                item.get("registration_deadline")
                or item.get("reg_deadline")
                or "Open / Not Specified"
            )
            item["sub_deadline"] = (
                item.get("submission_deadline")
                or item.get("sub_deadline")
                or "Open / Not Specified"
            )
            item["summary"] = item.get("rules_summary") or item.get("summary") or ""
            item["image_url"] = item.get("poster_url") or item.get("image_url") or ""
            item["alarms_enabled"] = item.get(
                "alarms_active", item.get("alarms_enabled", 1)
            )
            results.append(item)
        return results
    finally:
        conn.close()


def update_completion(
    comp_id: int,
    field: str,
    completed: bool,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Update registration or submission completion status."""
    if field not in {"reg_completed", "sub_completed"}:
        raise ValueError(f"Unsupported completion field: {field}")

    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        _execute(
            conn,
            f"UPDATE competitions SET {field} = ? WHERE id = ?",
            (1 if completed else 0, comp_id),
            pg=pg,
        )
        conn.commit()
    finally:
        conn.close()


def update_alarms_enabled(
    comp_id: int,
    enabled: bool,
    user_id: int | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> bool:
    """Enable or mute dual-deadline alarms for a competition."""
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        if user_id is not None:
            cur = _execute(
                conn,
                "UPDATE competitions SET alarms_active = ? WHERE id = ? AND user_id = ?",
                (1 if enabled else 0, comp_id, user_id),
                pg=pg,
            )
        else:
            cur = _execute(
                conn,
                "UPDATE competitions SET alarms_active = ? WHERE id = ?",
                (1 if enabled else 0, comp_id),
                pg=pg,
            )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_competition(
    comp_id: int,
    user_id: int | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> bool:
    """Delete a tracked competition and its preparation tasks by ID."""
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        if user_id is not None:
            owner = _execute(
                conn,
                "SELECT id FROM competitions WHERE id = ? AND user_id = ?",
                (comp_id, user_id),
                pg=pg,
            ).fetchone()
            if owner is None:
                return False
        _execute(conn, "DELETE FROM tasks WHERE competition_id = ?", (comp_id,), pg=pg)
        cur = _execute(
            conn, "DELETE FROM competitions WHERE id = ?", (comp_id,), pg=pg
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def ensure_default_tasks(
    comp_id: int, db_path: Path | str = DEFAULT_DB_PATH
) -> None:
    """Initialize default preparation stages if a competition has no tasks yet."""
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        row = _execute(
            conn,
            "SELECT COUNT(*) AS cnt FROM tasks WHERE competition_id = ?",
            (comp_id,),
            pg=pg,
        ).fetchone()
        count = row["cnt"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]
        if count == 0:
            for idx, stage in enumerate(DEFAULT_PREP_STAGES):
                _execute(
                    conn,
                    "INSERT INTO tasks (competition_id, title, is_completed, sort_order) VALUES (?, ?, 0, ?)",
                    (comp_id, stage, idx),
                    pg=pg,
                )
            conn.commit()
    finally:
        conn.close()


def get_tasks(
    comp_id: int, db_path: Path | str = DEFAULT_DB_PATH
) -> list[dict[str, Any]]:
    """Return all preparation tasks for a competition ordered by sort_order, id."""
    ensure_default_tasks(comp_id, db_path=db_path)
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        rows = _execute(
            conn,
            "SELECT * FROM tasks WHERE competition_id = ? ORDER BY sort_order ASC, id ASC",
            (comp_id,),
            pg=pg,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def add_task(
    comp_id: int,
    title: str,
    user_id: int | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    """Add a custom preparation task for a competition."""
    cleaned = title.strip()
    if not cleaned:
        raise ValueError("Task title cannot be empty.")
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        if user_id is not None:
            owner = _execute(
                conn,
                "SELECT id FROM competitions WHERE id = ? AND user_id = ?",
                (comp_id, user_id),
                pg=pg,
            ).fetchone()
            if owner is None:
                raise PermissionError("Competition not found for this user.")
        row = _execute(
            conn,
            "SELECT COALESCE(MAX(sort_order), -1) AS max_order FROM tasks WHERE competition_id = ?",
            (comp_id,),
            pg=pg,
        ).fetchone()
        max_order = row["max_order"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]
        task_id = _insert_returning_id(
            conn,
            "INSERT INTO tasks (competition_id, title, is_completed, sort_order) VALUES (?, ?, 0, ?)",
            (comp_id, cleaned, int(max_order) + 1),
            pg=pg,
        )
        conn.commit()
        return task_id
    finally:
        conn.close()


def toggle_task(
    task_id: int,
    is_completed: bool | None = None,
    user_id: int | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> bool:
    """Toggle or explicitly set is_completed on a task and return the new state."""
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        if user_id is not None:
            row = _execute(
                conn,
                """
                SELECT t.is_completed
                FROM tasks t
                JOIN competitions c ON c.id = t.competition_id
                WHERE t.id = ? AND c.user_id = ?
                """,
                (task_id, user_id),
                pg=pg,
            ).fetchone()
        else:
            row = _execute(
                conn,
                "SELECT is_completed FROM tasks WHERE id = ?",
                (task_id,),
                pg=pg,
            ).fetchone()
        if row is None:
            raise ValueError(f"Task {task_id} not found")
        new_val = (
            (0 if row["is_completed"] else 1)
            if is_completed is None
            else (1 if is_completed else 0)
        )
        _execute(
            conn,
            "UPDATE tasks SET is_completed = ? WHERE id = ?",
            (new_val, task_id),
            pg=pg,
        )
        conn.commit()
        return bool(new_val)
    finally:
        conn.close()


def delete_task(
    task_id: int,
    user_id: int | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> bool:
    """Delete a single preparation task by ID."""
    pg = _is_postgres(db_path)
    conn = _connect(db_path)
    try:
        if user_id is not None:
            owner = _execute(
                conn,
                """
                SELECT t.id
                FROM tasks t
                JOIN competitions c ON c.id = t.competition_id
                WHERE t.id = ? AND c.user_id = ?
                """,
                (task_id, user_id),
                pg=pg,
            ).fetchone()
            if owner is None:
                return False
        cur = _execute(conn, "DELETE FROM tasks WHERE id = ?", (task_id,), pg=pg)
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# Backwards-compatible aliases
get_preparations = get_tasks
add_preparation_task = add_task
update_preparation_status = toggle_task
delete_preparation_task = delete_task
