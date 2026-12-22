#!/usr/bin/env python3
"""SQLite-backed users, sessions, invites, settings and tasks for AI Workbench."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = Path(os.environ.get("WORKBENCH_DB") or (DATA_DIR / "workbench.db"))

SESSION_DAYS = 7
COOKIE_NAME = "aw_session"
DEFAULT_QUOTA_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
DEFAULT_MAX_TASKS = 20

_AUTH_LOCK = threading.RLock()
SENSITIVE_SETTING_KEYS = {"llm_api_key", "community_shared_cookie"}
import secret_box

try:  # bcrypt is preferred when available; PBKDF2 keeps the service usable without it
    import bcrypt  # type: ignore
except Exception:  # pragma: no cover
    bcrypt = None


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with _AUTH_LOCK, _db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                status TEXT NOT NULL DEFAULT 'active',
                quota_bytes INTEGER NOT NULL DEFAULT 2147483648,
                max_tasks INTEGER NOT NULL DEFAULT 20,
                created_at TEXT NOT NULL,
                last_login_at TEXT
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at REAL NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS invites (
                code TEXT PRIMARY KEY,
                created_by INTEGER,
                created_at TEXT NOT NULL,
                max_uses INTEGER NOT NULL DEFAULT 1,
                used_count INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                user_id INTEGER,
                data TEXT NOT NULL,
                created_at TEXT,
                updated_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(user_id);
            CREATE TABLE IF NOT EXISTS note_revisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                user_id INTEGER,
                version INTEGER NOT NULL,
                engine TEXT,
                model TEXT,
                options_json TEXT,
                note_md TEXT NOT NULL,
                score_json TEXT,
                summary TEXT,
                created_at TEXT NOT NULL,
                UNIQUE(task_id, version)
            );
            CREATE INDEX IF NOT EXISTS idx_note_revisions_task ON note_revisions(task_id, version);
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                user_id INTEGER,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                meta_json TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_chat_messages_task ON chat_messages(task_id, id);
            CREATE TABLE IF NOT EXISTS task_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                ts TEXT NOT NULL,
                text TEXT NOT NULL,
                cls TEXT,
                created_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_task_logs_task ON task_logs(task_id, id);
            CREATE TABLE IF NOT EXISTS user_prefs (
                user_id INTEGER PRIMARY KEY,
                note_options_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        conn.commit()


# ---------------- password hashing ----------------

def hash_password(password: str) -> str:
    pw = password.encode("utf-8")
    if bcrypt is not None:
        return "bcrypt$" + bcrypt.hashpw(pw, bcrypt.gensalt(rounds=12)).decode("ascii")
    salt = secrets.token_bytes(16)
    rounds = 260000
    dk = hashlib.pbkdf2_hmac("sha256", pw, salt, rounds)
    return f"pbkdf2_sha256${rounds}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        if stored.startswith("bcrypt$"):
            if bcrypt is None:
                return False
            return bcrypt.checkpw(password.encode("utf-8"), stored[len("bcrypt$"):].encode("ascii"))
        if stored.startswith("pbkdf2_sha256$"):
            _, rounds_s, salt_hex, dk_hex = stored.split("$", 3)
            dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(rounds_s))
            return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False
    return False


_DUMMY_HASH = hash_password("dummy-password-for-timing")


# ---------------- users & sessions ----------------

def public_user(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    return {
        "id": d["id"],
        "username": d["username"],
        "role": d["role"],
        "status": d["status"],
        "quota_bytes": d.get("quota_bytes", DEFAULT_QUOTA_BYTES),
        "max_tasks": d.get("max_tasks", DEFAULT_MAX_TASKS),
        "created_at": d.get("created_at"),
        "last_login_at": d.get("last_login_at"),
    }


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if not row:
        return default
    value = row["value"]
    if key in SENSITIVE_SETTING_KEYS:
        try:
            return secret_box.decrypt_text(value)
        except Exception:
            logging.getLogger(__name__).warning("敏感配置 %s 解密失败，请重新在管理后台保存", key)
            return default
    return value


def get_setting(key: str, default: str = "") -> str:
    with _db() as conn:
        return _get_setting(conn, key, default)


def set_setting(key: str, value: str) -> None:
    stored = secret_box.encrypt_text(value) if (key in SENSITIVE_SETTING_KEYS and value) else value
    with _AUTH_LOCK, _db() as conn:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, stored),
        )
        conn.commit()


def registration_info() -> dict[str, Any]:
    with _db() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        open_reg = _get_setting(conn, "open_registration", "0") == "1"
    return {
        "initialized": count > 0,
        "open_registration": open_reg,
        "invite_required": count > 0 and not open_reg,
    }


def _insert_legacy_claim(conn: sqlite3.Connection, admin_id: int) -> None:
    """Attach legacy tasks left by the single-user version to the first admin."""
    conn.execute("UPDATE tasks SET user_id=? WHERE user_id IS NULL", (admin_id,))


def create_user(username: str, password: str, invite_code: str = "") -> tuple[dict[str, Any] | None, str | None]:
    username = (username or "").strip()
    invite_code = (invite_code or "").strip().upper()
    with _AUTH_LOCK, _db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        open_reg = _get_setting(conn, "open_registration", "0") == "1"
        role = "user"
        invite_row = None
        if count == 0:
            role = "admin"
        else:
            if not open_reg:
                if not invite_code:
                    conn.rollback()
                    return None, "注册需要邀请码，请向管理员获取"
                invite_row = conn.execute("SELECT * FROM invites WHERE code=?", (invite_code,)).fetchone()
                if not invite_row or not invite_row["active"] or invite_row["used_count"] >= invite_row["max_uses"]:
                    conn.rollback()
                    return None, "邀请码无效或已用完"
        exists = conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone()
        if exists:
            conn.rollback()
            return None, "用户名已被使用"
        pw_hash = hash_password(password)
        cur = conn.execute(
            "INSERT INTO users(username,password_hash,role,status,quota_bytes,max_tasks,created_at) VALUES(?,?,?,?,?,?,?)",
            (username, pw_hash, role, "active", DEFAULT_QUOTA_BYTES, DEFAULT_MAX_TASKS, now_text()),
        )
        uid = int(cur.lastrowid)
        if invite_row is not None:
            conn.execute("UPDATE invites SET used_count=used_count+1 WHERE code=?", (invite_code,))
            conn.execute("UPDATE invites SET active=0 WHERE code=? AND used_count>=max_uses", (invite_code,))
        if count == 0:
            _insert_legacy_claim(conn, uid)
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        return public_user(row), None


def authenticate(username: str, password: str) -> dict[str, Any] | None:
    username = (username or "").strip()
    with _db() as conn:
        row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if not row:
        verify_password(password, _DUMMY_HASH)
        return None
    ok = verify_password(password, row["password_hash"])
    if not ok:
        return None
    if row["status"] != "active":
        return None
    with _db() as conn:
        conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (now_text(), row["id"]))
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone()
    return public_user(row)


def get_user_by_id(user_id: int) -> dict[str, Any] | None:
    with _db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return public_user(row) if row else None


def check_user_active(user_id: int) -> dict[str, Any] | None:
    with _db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=? AND status='active'", (user_id,)).fetchone()
        return public_user(row) if row else None


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _db() as conn:
        conn.execute(
            "INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
            (_token_hash(token), user_id, now_text(), now + SESSION_DAYS * 86400),
        )
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (now_text(), user_id))
        conn.commit()
    return token


def get_user_by_session(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    th = _token_hash(token)
    with _db() as conn:
        row = conn.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires_at>? AND u.status='active'",
            (th, time.time()),
        ).fetchone()
        if not row:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (th,))
            conn.commit()
            return None
        return public_user(row)


def revoke_session(token: str | None) -> None:
    if not token:
        return
    with _db() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
        conn.commit()


def revoke_user_sessions(user_id: int, except_token: str | None = None) -> None:
    with _db() as conn:
        if except_token:
            conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user_id, _token_hash(except_token)))
        else:
            conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        conn.commit()


def change_password(user_id: int, old_password: str, new_password: str, current_token: str | None = None) -> tuple[bool, str]:
    with _db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            return False, "用户不存在"
        if not verify_password(old_password, row["password_hash"]):
            return False, "当前密码不正确"
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new_password), user_id))
        conn.commit()
    revoke_user_sessions(user_id, except_token=current_token)
    return True, ""


def admin_reset_password(user_id: int, new_password: str) -> bool:
    with _db() as conn:
        row = conn.execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            return False
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new_password), user_id))
        conn.commit()
    revoke_user_sessions(user_id)
    return True


def list_users() -> list[dict[str, Any]]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
    return [public_user(r) for r in rows]


def set_user_status(user_id: int, status: str) -> bool:
    with _db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            return False
        conn.execute("UPDATE users SET status=? WHERE id=?", (status, user_id))
        conn.commit()
    if status != "active":
        revoke_user_sessions(user_id)
    return True


def set_user_limits(user_id: int, quota_bytes: int | None = None, max_tasks: int | None = None) -> bool:
    with _db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            return False
        qb = quota_bytes if quota_bytes is not None else row["quota_bytes"]
        mt = max_tasks if max_tasks is not None else row["max_tasks"]
        conn.execute("UPDATE users SET quota_bytes=?, max_tasks=? WHERE id=?", (int(qb), int(mt), user_id))
        conn.commit()
    return True


# ---------------- invites ----------------

def create_invite(created_by: int, max_uses: int = 1) -> dict[str, Any]:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = "AW-" + "".join(secrets.choice(alphabet) for _ in range(4)) + "-" + "".join(secrets.choice(alphabet) for _ in range(4))
    with _AUTH_LOCK, _db() as conn:
        conn.execute(
            "INSERT INTO invites(code,created_by,created_at,max_uses,used_count,active) VALUES(?,?,?,?,0,1)",
            (code, created_by, now_text(), max(1, int(max_uses))),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM invites WHERE code=?", (code,)).fetchone()
    return dict(row)


def list_invites() -> list[dict[str, Any]]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM invites ORDER BY created_at DESC, code ASC").fetchall()
    return [dict(r) for r in rows]


def disable_invite(code: str) -> bool:
    with _db() as conn:
        cur = conn.execute("UPDATE invites SET active=0 WHERE code=?", (code.strip().upper(),))
        conn.commit()
        return cur.rowcount > 0


# ---------------- tasks persistence ----------------

def _task_stored(t: dict[str, Any]) -> dict[str, Any]:
    # Logs live in task_logs; keeping them out of the JSON blob prevents
    # full-task rewrites from growing with every log line.
    return {k: v for k, v in t.items() if k not in ("_cancel", "logs")}


def save_all_tasks(tasks: list[dict[str, Any]]) -> None:
    rows = []
    now = now_text()
    for t in tasks:
        tid = t.get("id")
        if not tid or tid == "T-20261220-001":
            continue
        stored = _task_stored(t)
        rows.append((tid, t.get("_userId"), json.dumps(stored, ensure_ascii=False), t.get("createdAt") or now, now))
    with _AUTH_LOCK, _db() as conn:
        # Upsert only; never DELETE the whole table (avoids resurrecting concurrently deleted tasks).
        conn.executemany(
            "INSERT INTO tasks(id,user_id,data,created_at,updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET user_id=excluded.user_id,data=excluded.data,updated_at=excluded.updated_at",
            rows,
        )
        conn.commit()



def save_task(t: dict[str, Any]) -> None:
    tid = t.get("id")
    if not tid or tid == "T-20261220-001":
        return
    stored = _task_stored(t)
    now = now_text()
    with _AUTH_LOCK, _db() as conn:
        conn.execute(
            "INSERT INTO tasks(id,user_id,data,created_at,updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET user_id=excluded.user_id,data=excluded.data,updated_at=excluded.updated_at",
            (tid, t.get("_userId"), json.dumps(stored, ensure_ascii=False), t.get("createdAt") or now, now),
        )


def delete_task_row(tid: str) -> None:
    with _AUTH_LOCK, _db() as conn:
        conn.execute("DELETE FROM tasks WHERE id=?", (tid,))
        try:
            conn.execute("DELETE FROM note_revisions WHERE task_id=?", (tid,))
            conn.execute("DELETE FROM chat_messages WHERE task_id=?", (tid,))
            conn.execute("DELETE FROM task_logs WHERE task_id=?", (tid,))
        except Exception:
            pass


def append_task_logs(tid: str, entries: list[dict[str, Any]]) -> None:
    if not tid or not entries:
        return
    now = now_text()
    rows = [
        (
            tid,
            str(e.get("t") or ""),
            str(e.get("text") or "")[:2000],
            str(e.get("cls") or ""),
            now,
        )
        for e in entries[-200:]
        if isinstance(e, dict)
    ]
    if not rows:
        return
    with _AUTH_LOCK, _db() as conn:
        conn.executemany(
            "INSERT INTO task_logs(task_id,ts,text,cls,created_at) VALUES(?,?,?,?,?)",
            rows,
        )
        # Keep only the latest 800 lines per task to bound DB growth.
        conn.execute(
            "DELETE FROM task_logs WHERE task_id=? AND id NOT IN "
            "(SELECT id FROM task_logs WHERE task_id=? ORDER BY id DESC LIMIT 800)",
            (tid, tid),
        )
        conn.commit()


def get_task_logs(tid: str, limit: int = 600) -> list[dict[str, Any]]:
    if not tid:
        return []
    with _db() as conn:
        rows = conn.execute(
            "SELECT ts,text,cls FROM task_logs WHERE task_id=? ORDER BY id DESC LIMIT ?",
            (tid, int(limit)),
        ).fetchall()
    return [
        {"t": r["ts"] or "", "text": r["text"] or "", "cls": r["cls"] or ""}
        for r in reversed(rows)
    ]


def load_all_tasks() -> list[dict[str, Any]]:
    with _db() as conn:
        rows = conn.execute("SELECT id,user_id,data FROM tasks ORDER BY created_at DESC, id DESC").fetchall()
        log_counts = {
            r["task_id"]: int(r["c"])
            for r in conn.execute("SELECT task_id, COUNT(*) AS c FROM task_logs GROUP BY task_id").fetchall()
        }
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            t = json.loads(r["data"])
        except Exception:
            continue
        t["_userId"] = r["user_id"]
        tid = t.get("id") or ""
        # One-time backfill of legacy inline logs into task_logs.
        legacy_logs = t.get("logs") if isinstance(t.get("logs"), list) else []
        if tid and legacy_logs and log_counts.get(tid, 0) == 0:
            try:
                append_task_logs(tid, legacy_logs)
            except Exception:
                pass
        if tid:
            try:
                stored_logs = get_task_logs(tid)
                if stored_logs:
                    t["logs"] = stored_logs
            except Exception:
                pass
        out.append(t)
    return out


def count_tasks() -> int:
    with _db() as conn:
        return int(conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"])


def import_legacy_json(path: Path) -> int:
    """Import legacy single-user tasks.json once; tasks are claimed by first admin."""
    if not path.exists() or count_tasks() > 0:
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    if not isinstance(data, list):
        return 0
    rows = []
    now = now_text()
    for t in data:
        if not isinstance(t, dict) or not t.get("id") or t.get("id") == "T-20261220-001":
            continue
        if t.get("status") == "running":
            t["status"] = "failed"
            t["error"] = "服务升级导致任务中断，请重新运行"
        stored = {k: v for k, v in t.items() if k != "_cancel"}
        rows.append((t["id"], t.get("_userId"), json.dumps(stored, ensure_ascii=False), t.get("createdAt") or now, now))
    if not rows:
        return 0
    with _AUTH_LOCK, _db() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO tasks(id,user_id,data,created_at,updated_at) VALUES(?,?,?,?,?)",
            rows,
        )
        conn.commit()
    return len(rows)


# ---------------- note revisions, chat history, user preferences ----------------

def _loads(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def save_note_revision(
    task_id: str, user_id: int | None, note_md: str, *,
    engine: str = "", model: str = "", options: dict[str, Any] | None = None,
    score: dict[str, Any] | None = None, summary: str = "",
) -> dict[str, Any]:
    with _AUTH_LOCK, _db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM note_revisions WHERE task_id=?", (task_id,)).fetchone()
        version = int(row["v"] or 0) + 1
        now = now_text()
        cur = conn.execute(
            "INSERT INTO note_revisions(task_id,user_id,version,engine,model,options_json,note_md,score_json,summary,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                task_id, user_id, version, engine or "", model or "",
                json.dumps(options or {}, ensure_ascii=False),
                str(note_md or ""),
                json.dumps(score or {}, ensure_ascii=False),
                str(summary or "")[:300], now,
            ),
        )
        conn.commit()
        return {
            "id": int(cur.lastrowid), "task_id": task_id, "version": version,
            "engine": engine or "", "model": model or "", "options": options or {},
            "note_md": str(note_md or ""), "score": score or {}, "summary": str(summary or ""),
            "created_at": now,
        }


def list_note_revisions(task_id: str, limit: int = 30) -> list[dict[str, Any]]:
    with _db() as conn:
        rows = conn.execute(
            "SELECT id,task_id,version,engine,model,options_json,score_json,summary,created_at,note_md "
            "FROM note_revisions WHERE task_id=? ORDER BY version DESC LIMIT ?",
            (task_id, max(1, min(100, int(limit)))),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append({
            "id": r["id"], "task_id": r["task_id"], "version": r["version"],
            "engine": r["engine"] or "", "model": r["model"] or "",
            "options": _loads(r["options_json"], {}), "score": _loads(r["score_json"], {}),
            "summary": r["summary"] or "", "created_at": r["created_at"],
            "note_md": r["note_md"] or "",
        })
    return out


def get_note_revision(task_id: str, version: int) -> dict[str, Any] | None:
    with _db() as conn:
        r = conn.execute(
            "SELECT id,task_id,version,engine,model,options_json,score_json,summary,created_at,note_md "
            "FROM note_revisions WHERE task_id=? AND version=?",
            (task_id, int(version)),
        ).fetchone()
    if not r:
        return None
    return {
        "id": r["id"], "task_id": r["task_id"], "version": r["version"],
        "engine": r["engine"] or "", "model": r["model"] or "",
        "options": _loads(r["options_json"], {}), "score": _loads(r["score_json"], {}),
        "summary": r["summary"] or "", "created_at": r["created_at"],
        "note_md": r["note_md"] or "",
    }


def count_note_revisions(task_id: str) -> int:
    with _db() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM note_revisions WHERE task_id=?", (task_id,)).fetchone()
    return int(row["c"] if row else 0)


def add_chat_message(task_id: str, user_id: int | None, role: str, content: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    now = now_text()
    with _AUTH_LOCK, _db() as conn:
        cur = conn.execute(
            "INSERT INTO chat_messages(task_id,user_id,role,content,meta_json,created_at) VALUES(?,?,?,?,?,?)",
            (task_id, user_id, role, str(content or ""), json.dumps(meta or {}, ensure_ascii=False), now),
        )
        conn.commit()
        mid = int(cur.lastrowid)
    return {"id": mid, "task_id": task_id, "role": role, "content": str(content or ""), "meta": meta or {}, "created_at": now}


def list_chat_messages(task_id: str, limit: int = 80) -> list[dict[str, Any]]:
    with _db() as conn:
        rows = conn.execute(
            "SELECT id,task_id,role,content,meta_json,created_at FROM chat_messages WHERE task_id=? ORDER BY id DESC LIMIT ?",
            (task_id, max(1, min(300, int(limit)))),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in reversed(rows):
        out.append({
            "id": r["id"], "task_id": r["task_id"], "role": r["role"],
            "content": r["content"] or "", "meta": _loads(r["meta_json"], {}),
            "created_at": r["created_at"],
        })
    return out


def count_chat_messages(task_id: str) -> int:
    with _db() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM chat_messages WHERE task_id=?", (task_id,)).fetchone()
    return int(row["c"] if row else 0)


def clear_chat_messages(task_id: str) -> int:
    with _AUTH_LOCK, _db() as conn:
        cur = conn.execute("DELETE FROM chat_messages WHERE task_id=?", (task_id,))
        conn.commit()
        return int(cur.rowcount or 0)


def get_user_note_preferences(user_id: int) -> dict[str, Any] | None:
    with _db() as conn:
        row = conn.execute("SELECT note_options_json FROM user_prefs WHERE user_id=?", (int(user_id),)).fetchone()
    if not row:
        return None
    val = _loads(row["note_options_json"], None)
    return val if isinstance(val, dict) else None


def set_user_note_preferences(user_id: int, options: dict[str, Any]) -> None:
    with _AUTH_LOCK, _db() as conn:
        conn.execute(
            "INSERT INTO user_prefs(user_id,note_options_json,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET note_options_json=excluded.note_options_json, updated_at=excluded.updated_at",
            (int(user_id), json.dumps(options or {}, ensure_ascii=False), now_text()),
        )
        conn.commit()