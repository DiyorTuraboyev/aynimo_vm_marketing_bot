"""SQLite storage: Telegram photo cache, sent posts and "Bajarildi" confirmations."""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from .config import now

SCHEMA = """
CREATE TABLE IF NOT EXISTS photo_cache (
    photo_path TEXT PRIMARY KEY,
    file_id    TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    week        TEXT,
    source_file TEXT,
    started_by  TEXT,
    sent        INTEGER DEFAULT 0,
    failed      INTEGER DEFAULT 0,
    cancelled   INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS posts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER NOT NULL,
    department  TEXT NOT NULL,
    week        TEXT,
    excel_row   INTEGER,
    model       TEXT,
    name        TEXT,
    note        TEXT,
    chat_id     TEXT,
    message_id  INTEGER,
    has_photo   INTEGER DEFAULT 1,
    caption     TEXT,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS run_messages (
    run_id     INTEGER NOT NULL,
    chat_id    TEXT NOT NULL,
    message_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS confirmations (
    post_id      INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    user_name    TEXT,
    confirmed_at TEXT NOT NULL,
    PRIMARY KEY (post_id, user_id)
);
CREATE TABLE IF NOT EXISTS proofs (
    post_id      INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    user_name    TEXT,
    comment      TEXT DEFAULT '',
    links        TEXT DEFAULT '',
    photos       TEXT DEFAULT '',
    messages     TEXT DEFAULT '',
    updated_at   TEXT,
    submitted_at TEXT,
    PRIMARY KEY (post_id, user_id)
);
"""


FMT = "%Y-%m-%d %H:%M:%S"


def _now() -> str:
    return now().strftime(FMT)


class Storage:
    def __init__(self, path: Path):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(runs)")}
            for column in ("report_sent_at", "cleaned_at", "recap_sent_at"):  # migrations
                if column not in columns:
                    self._conn.execute(f"ALTER TABLE runs ADD COLUMN {column} TEXT")
            post_columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(posts)")}
            if "region" not in post_columns:
                self._conn.execute("ALTER TABLE posts ADD COLUMN region TEXT")
            self._conn.commit()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # ---- small key/value store (forum topic ids) ---------------------------
    def kv_with_prefix(self, prefix: str) -> dict[str, str]:
        rows = self._all("SELECT key, value FROM kv WHERE key LIKE ?", (prefix + "%",))
        return {r["key"][len(prefix):]: r["value"] for r in rows}

    def get_kv(self, key: str) -> str | None:
        rows = self._all("SELECT value FROM kv WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def set_kv(self, key: str, value: str) -> None:
        self._exec(
            "INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def del_kv(self, key: str) -> None:
        self._exec("DELETE FROM kv WHERE key = ?", (key,))

    # ---- photo cache -------------------------------------------------------
    def cached_file_id(self, photo_path: str) -> str | None:
        rows = self._all("SELECT file_id FROM photo_cache WHERE photo_path = ?", (photo_path,))
        return rows[0]["file_id"] if rows else None

    def cache_file_id(self, photo_path: str, file_id: str) -> None:
        self._exec(
            "INSERT INTO photo_cache(photo_path, file_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(photo_path) DO UPDATE SET file_id = excluded.file_id, updated_at = excluded.updated_at",
            (photo_path, file_id, _now()),
        )

    def forget_file_id(self, photo_path: str) -> None:
        self._exec("DELETE FROM photo_cache WHERE photo_path = ?", (photo_path,))

    # ---- runs & posts ------------------------------------------------------
    def start_run(self, week: str, source_file: str, started_by: str) -> int:
        cur = self._exec(
            "INSERT INTO runs(started_at, week, source_file, started_by) VALUES (?, ?, ?, ?)",
            (_now(), week, source_file, started_by),
        )
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, sent: int, failed: int, cancelled: bool) -> None:
        self._exec(
            "UPDATE runs SET finished_at = ?, sent = ?, failed = ?, cancelled = ? WHERE id = ?",
            (_now(), sent, failed, int(cancelled), run_id),
        )

    def create_post(self, run_id: int, department: str, week: str, excel_row: int,
                    model: str, name: str, note: str, chat_id, caption: str, region: str = "") -> int:
        cur = self._exec(
            "INSERT INTO posts(run_id, department, week, excel_row, model, name, note, chat_id, caption, "
            "created_at, region) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, department, week, excel_row, model, name, note, str(chat_id), caption, _now(), region),
        )
        return int(cur.lastrowid)

    def set_post_message(self, post_id: int, message_id: int, has_photo: bool, caption: str) -> None:
        self._exec(
            "UPDATE posts SET message_id = ?, has_photo = ?, caption = ? WHERE id = ?",
            (message_id, int(has_photo), caption, post_id),
        )

    def delete_post(self, post_id: int) -> None:
        self._exec("DELETE FROM posts WHERE id = ?", (post_id,))

    def get_post(self, post_id: int) -> sqlite3.Row | None:
        rows = self._all("SELECT * FROM posts WHERE id = ?", (post_id,))
        return rows[0] if rows else None

    # ---- confirmations -----------------------------------------------------
    def toggle_confirmation(self, post_id: int, user_id: int, user_name: str) -> bool:
        """Returns True if the user is now marked as done, False if unmarked."""
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM confirmations WHERE post_id = ? AND user_id = ?", (post_id, user_id)
            ).fetchone()
            if exists:
                self._conn.execute(
                    "DELETE FROM confirmations WHERE post_id = ? AND user_id = ?", (post_id, user_id)
                )
            else:
                self._conn.execute(
                    "INSERT INTO confirmations(post_id, user_id, user_name, confirmed_at) VALUES (?, ?, ?, ?)",
                    (post_id, user_id, user_name, _now()),
                )
            self._conn.commit()
            return not exists

    def add_confirmation(self, post_id: int, user_id: int, user_name: str) -> bool:
        """Mark as done. Returns False if this person had already marked it."""
        cur = self._exec(
            "INSERT OR IGNORE INTO confirmations(post_id, user_id, user_name, confirmed_at) VALUES (?, ?, ?, ?)",
            (post_id, user_id, user_name, _now()),
        )
        return cur.rowcount > 0

    def clear_post_confirmations(self, post_id: int) -> int:
        """'❌ Bajarilmadi': the post is not done any more. Returns removed marks."""
        return self._exec("DELETE FROM confirmations WHERE post_id = ?", (post_id,)).rowcount

    def confirmations(self, post_id: int) -> list[sqlite3.Row]:
        return self._all(
            "SELECT user_name, confirmed_at FROM confirmations WHERE post_id = ? ORDER BY confirmed_at",
            (post_id,),
        )

    # ---- proofs: what the person actually did (comment, ad links, photos) ---
    # A proof is a draft until it is submitted; submitting is what marks the post done.
    def proof_start(self, post_id: int, user_id: int, user_name: str) -> None:
        """Opens a draft (keeps an unfinished one). A submitted proof is started over."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM proofs WHERE post_id = ? AND user_id = ? AND submitted_at IS NOT NULL",
                (post_id, user_id),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO proofs(post_id, user_id, user_name, updated_at) VALUES (?, ?, ?, ?)",
                (post_id, user_id, user_name, _now()),
            )
            self._conn.commit()
        self.set_kv(f"proof_active:{user_id}", str(post_id))

    def active_proof(self, user_id: int) -> sqlite3.Row | None:
        """The draft this person is filling in right now (None = no draft)."""
        raw = self.get_kv(f"proof_active:{user_id}")
        if not raw or not raw.isdigit():
            return None
        proof = self.proof(int(raw), user_id)
        return proof if proof is not None and proof["submitted_at"] is None else None

    def proof(self, post_id: int, user_id: int) -> sqlite3.Row | None:
        rows = self._all("SELECT * FROM proofs WHERE post_id = ? AND user_id = ?", (post_id, user_id))
        return rows[0] if rows else None

    def proof_add(self, post_id: int, user_id: int, comment: str = "", links: list[str] = (),
                  photos: list[str] = ()) -> None:
        """Appends to the draft: comment text, ad links, photo file_ids. Read and write happen
        under one lock — the photos of an album arrive at the same moment."""
        with self._lock:
            proof = self._conn.execute(
                "SELECT * FROM proofs WHERE post_id = ? AND user_id = ?", (post_id, user_id)
            ).fetchone()
            if proof is None:
                return
            new_comment = "\n".join(x for x in (proof["comment"], comment.strip()) if x)
            old_links = [x for x in (proof["links"] or "").split("\n") if x]
            new_links = old_links + [x for x in links if x not in old_links]
            new_photos = [x for x in (proof["photos"] or "").split("\n") if x] + list(photos)
            self._conn.execute(
                "UPDATE proofs SET comment = ?, links = ?, photos = ?, updated_at = ? "
                "WHERE post_id = ? AND user_id = ?",
                (new_comment, "\n".join(new_links), "\n".join(new_photos[:10]), _now(), post_id, user_id),
            )
            self._conn.commit()

    def proof_submit(self, post_id: int, user_id: int, message_ids: list[int]) -> None:
        self._exec(
            "UPDATE proofs SET submitted_at = ?, messages = ? WHERE post_id = ? AND user_id = ?",
            (_now(), ",".join(str(m) for m in message_ids), post_id, user_id),
        )
        self.del_kv(f"proof_active:{user_id}")

    def proof_cancel(self, post_id: int, user_id: int) -> None:
        self._exec("DELETE FROM proofs WHERE post_id = ? AND user_id = ? AND submitted_at IS NULL",
                   (post_id, user_id))
        self.del_kv(f"proof_active:{user_id}")

    def delete_proofs(self, post_id: int) -> list[int]:
        """'❌ Bajarilmadi': forget the post's proofs. Returns their group message ids."""
        rows = self._all("SELECT messages FROM proofs WHERE post_id = ?", (post_id,))
        self._exec("DELETE FROM proofs WHERE post_id = ?", (post_id,))
        ids = [int(m) for r in rows for m in (r["messages"] or "").split(",") if m.isdigit()]
        if ids:
            marks = ",".join("?" for _ in ids)
            self._exec(f"DELETE FROM run_messages WHERE message_id IN ({marks})", tuple(ids))
        return ids

    def proof_rows(self, run_ids: list[int]) -> list[sqlite3.Row]:
        if not run_ids:
            return []
        marks = ",".join("?" for _ in run_ids)
        return self._all(
            f"""
            SELECT p.department, p.model, p.name, r.user_id, r.user_name, r.comment, r.links, r.photos,
                   r.submitted_at
            FROM proofs r JOIN posts p ON p.id = r.post_id
            WHERE p.run_id IN ({marks}) AND r.submitted_at IS NOT NULL
            ORDER BY r.submitted_at
            """,
            tuple(run_ids),
        )

    # ---- reporting ---------------------------------------------------------
    def last_runs(self, limit: int = 5) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))

    def runs_between(self, start: datetime, end: datetime) -> list[sqlite3.Row]:
        """Runs that actually posted something in [start, end)."""
        return self._all(
            "SELECT * FROM runs WHERE started_at >= ? AND started_at < ? AND sent > 0 ORDER BY id",
            (start.strftime(FMT), end.strftime(FMT)),
        )

    def runs_to_clean(self, before: datetime) -> list[sqlite3.Row]:
        """Sends from before `before` whose group posts were not deleted yet."""
        return self._all(
            "SELECT * FROM runs WHERE started_at < ? AND sent > 0 AND cleaned_at IS NULL ORDER BY id",
            (before.strftime(FMT),),
        )

    def mark_cleaned(self, run_ids: list[int]) -> None:
        self._mark("cleaned_at", run_ids)

    def mark_recap_sent(self, run_ids: list[int]) -> None:
        self._mark("recap_sent_at", run_ids)

    def _mark(self, column: str, run_ids: list[int]) -> None:
        if not run_ids:
            return
        marks = ",".join("?" for _ in run_ids)
        self._exec(f"UPDATE runs SET {column} = ? WHERE id IN ({marks})", (_now(), *run_ids))

    def mark_report_sent(self, run_ids: list[int]) -> None:
        if not run_ids:
            return
        marks = ",".join("?" for _ in run_ids)
        self._exec(f"UPDATE runs SET report_sent_at = ? WHERE id IN ({marks})", (_now(), *run_ids))

    # ---- cleaning (admin /clear) ------------------------------------------
    def posts_of_runs(self, run_ids: list[int], only_confirmed: bool = False) -> list[sqlite3.Row]:
        if not run_ids:
            return []
        marks = ",".join("?" for _ in run_ids)
        extra = " AND id IN (SELECT post_id FROM confirmations)" if only_confirmed else ""
        return self._all(
            f"SELECT * FROM posts WHERE run_id IN ({marks}) AND message_id IS NOT NULL{extra}",
            tuple(run_ids),
        )

    def add_run_message(self, run_id: int, chat_id, message_id: int) -> None:
        """Extra messages of a send (department headers) — so /clear can delete them too."""
        self._exec(
            "INSERT INTO run_messages(run_id, chat_id, message_id) VALUES (?, ?, ?)",
            (run_id, str(chat_id), message_id),
        )

    def run_messages(self, run_ids: list[int]) -> list[sqlite3.Row]:
        if not run_ids:
            return []
        marks = ",".join("?" for _ in run_ids)
        return self._all(f"SELECT * FROM run_messages WHERE run_id IN ({marks})", tuple(run_ids))

    def confirmation_count(self, run_ids: list[int]) -> int:
        if not run_ids:
            return 0
        marks = ",".join("?" for _ in run_ids)
        rows = self._all(
            f"SELECT COUNT(*) AS n FROM confirmations WHERE post_id IN "
            f"(SELECT id FROM posts WHERE run_id IN ({marks}))",
            tuple(run_ids),
        )
        return int(rows[0]["n"])

    def clear_confirmations(self, run_ids: list[int]) -> int:
        """Removes every 'Bajarildi' mark of these runs. Returns how many were removed."""
        if not run_ids:
            return 0
        marks = ",".join("?" for _ in run_ids)
        with self._lock:
            cur = self._conn.execute(
                f"DELETE FROM confirmations WHERE post_id IN (SELECT id FROM posts WHERE run_id IN ({marks}))",
                tuple(run_ids),
            )
            self._conn.execute(f"UPDATE runs SET report_sent_at = NULL WHERE id IN ({marks})", tuple(run_ids))
            self._conn.commit()
            return cur.rowcount

    def merge_duplicate_posts(self, run_ids: list[int], key) -> tuple[list[dict], set[int], list[dict]]:
        """Keep only the latest send of each department (= the current Excel file).
        Posts from older sends are forgotten; their marks move onto the same product in the
        latest send (if it is there). Sends left with no posts are forgotten too.
        Returns (removed_posts, kept_post_ids_with_new_marks, removed_headers)."""
        posts = [dict(p) for p in self.posts_of_runs(run_ids)]
        latest: dict[str, int] = {}
        for post in posts:
            latest[post["department"]] = max(latest.get(post["department"], 0), post["run_id"])
        kept_by_key: dict[tuple, dict] = {}
        for post in sorted(posts, key=lambda p: p["id"]):
            if post["run_id"] == latest[post["department"]]:
                kept_by_key.setdefault(key(post), post)
        removed = [p for p in posts if p["run_id"] != latest[p["department"]]]
        changed: set[int] = set()
        headers: list[dict] = []
        with self._lock:
            for old in removed:
                kept = kept_by_key.get(key(old))
                if kept is not None:
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO confirmations(post_id, user_id, user_name, confirmed_at) "
                        "SELECT ?, user_id, user_name, confirmed_at FROM confirmations WHERE post_id = ?",
                        (kept["id"], old["id"]),
                    )
                    if cur.rowcount:
                        changed.add(kept["id"])
                    self._conn.execute(
                        "UPDATE OR IGNORE proofs SET post_id = ? WHERE post_id = ?", (kept["id"], old["id"])
                    )
                self._conn.execute("DELETE FROM confirmations WHERE post_id = ?", (old["id"],))
                self._conn.execute("DELETE FROM proofs WHERE post_id = ?", (old["id"],))
                self._conn.execute("DELETE FROM posts WHERE id = ?", (old["id"],))
            for run_id in run_ids:
                left = self._conn.execute("SELECT COUNT(*) FROM posts WHERE run_id = ?", (run_id,)).fetchone()[0]
                if left == 0:
                    headers += [dict(r) for r in self._conn.execute(
                        "SELECT * FROM run_messages WHERE run_id = ?", (run_id,))]
                    self._conn.execute("DELETE FROM run_messages WHERE run_id = ?", (run_id,))
                    self._conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))
            self._conn.commit()
        return removed, changed, headers

    def delete_runs(self, run_ids: list[int]) -> None:
        """Forget these sends completely (posts, marks, run records)."""
        if not run_ids:
            return
        marks = ",".join("?" for _ in run_ids)
        with self._lock:
            self._conn.execute(
                f"DELETE FROM confirmations WHERE post_id IN (SELECT id FROM posts WHERE run_id IN ({marks}))",
                tuple(run_ids),
            )
            self._conn.execute(
                f"DELETE FROM proofs WHERE post_id IN (SELECT id FROM posts WHERE run_id IN ({marks}))",
                tuple(run_ids),
            )
            self._conn.execute(f"DELETE FROM posts WHERE run_id IN ({marks})", tuple(run_ids))
            self._conn.execute(f"DELETE FROM run_messages WHERE run_id IN ({marks})", tuple(run_ids))
            self._conn.execute(f"DELETE FROM runs WHERE id IN ({marks})", tuple(run_ids))
            self._conn.commit()

    def run_chats(self, run_ids: list[int]) -> list[str]:
        if not run_ids:
            return []
        marks = ",".join("?" for _ in run_ids)
        rows = self._all(f"SELECT DISTINCT chat_id FROM posts WHERE run_id IN ({marks})", tuple(run_ids))
        return [r["chat_id"] for r in rows if r["chat_id"]]

    def confirmation_rows(self, run_ids: list[int]) -> list[sqlite3.Row]:
        if not run_ids:
            return []
        marks = ",".join("?" for _ in run_ids)
        return self._all(
            f"""
            SELECT p.department, p.model, p.name, p.region, c.user_id, c.user_name, c.confirmed_at
            FROM confirmations c JOIN posts p ON p.id = c.post_id
            WHERE p.run_id IN ({marks})
            """,
            tuple(run_ids),
        )

    def report_rows(self, run_ids: list[int]) -> list[sqlite3.Row]:
        if not run_ids:
            return []
        marks = ",".join("?" for _ in run_ids)
        return self._all(
            f"""
            SELECT p.run_id, p.week, p.department, p.excel_row, p.model, p.name, p.region, p.note,
                   p.chat_id, p.message_id, p.created_at,
                   COUNT(c.user_id) AS done_count,
                   GROUP_CONCAT(c.user_name || ' (' || c.confirmed_at || ')', '; ') AS done_by
            FROM posts p
            LEFT JOIN confirmations c ON c.post_id = p.id
            WHERE p.run_id IN ({marks}) AND p.message_id IS NOT NULL
            GROUP BY p.id
            ORDER BY p.run_id, p.id
            """,
            tuple(run_ids),
        )
