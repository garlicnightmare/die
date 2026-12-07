"""Testarossa hub: durable state that the redesigned interface reads.

Everything recorded here is something the backend actually did or observed.
Nothing is seeded, simulated or back-filled: an empty database yields empty
lists, and the interface renders its empty states.

Stdlib only. Screenshots, approval secrets, authorization tokens and Windows
observer tokens are never stored here.
"""
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

DATA_DIR = Path(
    os.environ.get("TESTAROSSA_DATA_DIR")
    or Path(__file__).resolve().parent.parent / "data"
)

MAX_MESSAGE = 20000
MAX_DETAIL = 500
MAX_TASKS = 40
CONTROL_GRANT_SECONDS = 300

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations(
    id TEXT PRIMARY KEY, title TEXT NOT NULL,
    created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL, content TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'text', created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS messages_conv ON messages(conversation_id, id);
CREATE TABLE IF NOT EXISTS activity(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
    kind TEXT NOT NULL, title TEXT NOT NULL,
    status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
"""

ACTIVITY_STATUSES = {"ok", "error", "info", "pending"}
CHANNELS = {"text", "voice"}


def _clip(value, limit):
    value = "" if value is None else str(value)
    return value if len(value) <= limit else value[: limit - 1] + "\u2026"


class Hub:
    def __init__(self, data_dir=None):
        self.lock = threading.RLock()
        self.data_dir = Path(data_dir) if data_dir else DATA_DIR
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(
            str(self.data_dir / "testarossa.sqlite3"), check_same_thread=False
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(_SCHEMA)
        self.db.commit()
        self.tasks = {}
        self.cards = {}
        self.grants = {}

    # ---- conversations -------------------------------------------------
    def new_conversation(self, title=None):
        cid = str(uuid.uuid4())
        now = time.time()
        with self.lock:
            self.db.execute(
                "INSERT INTO conversations(id,title,created,updated) VALUES(?,?,?,?)",
                (cid, _clip(title or "New conversation", 80), now, now),
            )
            self.db.commit()
        return cid

    def has_conversation(self, cid):
        if not isinstance(cid, str) or len(cid) != 36:
            return False
        with self.lock:
            return self.db.execute(
                "SELECT 1 FROM conversations WHERE id=?", (cid,)
            ).fetchone() is not None

    def add_message(self, cid, role, content, channel="text"):
        if role not in ("user", "assistant"):
            raise ValueError("Invalid role")
        if channel not in CHANNELS:
            channel = "text"
        if not self.has_conversation(cid):
            raise ValueError("Unknown conversation")
        now = time.time()
        with self.lock:
            self.db.execute(
                "INSERT INTO messages(conversation_id,role,content,channel,created)"
                " VALUES(?,?,?,?,?)",
                (cid, role, _clip(content, MAX_MESSAGE), channel, now),
            )
            row = self.db.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE conversation_id=? AND role='user'",
                (cid,),
            ).fetchone()
            if role == "user" and row["n"] == 1:
                self.db.execute(
                    "UPDATE conversations SET title=? WHERE id=?",
                    (_clip(" ".join(str(content).split()), 60) or "Conversation", cid),
                )
            self.db.execute("UPDATE conversations SET updated=? WHERE id=?", (now, cid))
            self.db.commit()

    def conversations(self, limit=100, query=None):
        limit = max(1, min(int(limit), 500))
        sql = (
            "SELECT c.id,c.title,c.created,c.updated,"
            "(SELECT COUNT(*) FROM messages m WHERE m.conversation_id=c.id) AS messages,"
            "(SELECT m.channel FROM messages m WHERE m.conversation_id=c.id"
            " ORDER BY m.id DESC LIMIT 1) AS channel FROM conversations c"
        )
        args = []
        if query:
            sql += (
                " WHERE c.title LIKE ? ESCAPE '\\' OR EXISTS(SELECT 1 FROM messages m"
                " WHERE m.conversation_id=c.id AND m.content LIKE ? ESCAPE '\\')"
            )
            like = "%" + str(query).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            args += [like, like]
        sql += " ORDER BY c.updated DESC LIMIT ?"
        args.append(limit)
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def conversation(self, cid):
        if not self.has_conversation(cid):
            return None
        with self.lock:
            head = dict(self.db.execute(
                "SELECT id,title,created,updated FROM conversations WHERE id=?", (cid,)
            ).fetchone())
            head["messages"] = [
                dict(r) for r in self.db.execute(
                    "SELECT role,content,channel,created FROM messages"
                    " WHERE conversation_id=? ORDER BY id", (cid,)
                ).fetchall()
            ]
        return head

    def delete_conversation(self, cid):
        if not self.has_conversation(cid):
            return False
        with self.lock:
            self.db.execute("DELETE FROM conversations WHERE id=?", (cid,))
            self.db.commit()
        return True

    # ---- activity ------------------------------------------------------
    def log(self, kind, title, status="info", detail=""):
        if status not in ACTIVITY_STATUSES:
            status = "info"
        # Activity logging is auxiliary: a storage failure must never break
        # (or change the outcome of) the real operation being recorded.
        try:
            with self.lock:
                cur = self.db.execute(
                    "INSERT INTO activity(ts,kind,title,status,detail) VALUES(?,?,?,?,?)",
                    (time.time(), _clip(kind, 40), _clip(title, 120), status, _clip(detail, MAX_DETAIL)),
                )
                self.db.commit()
                return cur.lastrowid
        except sqlite3.Error as exc:
            print("Activity log write failed: " + type(exc).__name__, flush=True)
            return 0

    def activity(self, after=0, limit=50):
        limit = max(1, min(int(limit), 200))
        with self.lock:
            if after:
                rows = self.db.execute(
                    "SELECT * FROM activity WHERE seq>? ORDER BY seq ASC LIMIT ?",
                    (int(after), limit),
                ).fetchall()
            else:
                rows = list(reversed(self.db.execute(
                    "SELECT * FROM activity ORDER BY seq DESC LIMIT ?", (limit,)
                ).fetchall()))
        return [dict(r) for r in rows]

    def last_seq(self):
        with self.lock:
            row = self.db.execute("SELECT COALESCE(MAX(seq),0) AS s FROM activity").fetchone()
        return row["s"]

    # ---- background tasks (in memory; outcomes are also logged) --------
    def start_task(self, kind, title):
        tid = uuid.uuid4().hex[:12]
        with self.lock:
            self.tasks[tid] = {
                "id": tid, "kind": kind, "title": _clip(title, 120),
                "state": "running", "progress": None, "note": "",
                "started": time.time(), "finished": None, "result": None, "error": None,
            }
            while len(self.tasks) > MAX_TASKS:
                oldest = min(self.tasks.values(), key=lambda t: t["started"])
                self.tasks.pop(oldest["id"], None)
        return tid

    def update_task(self, tid, progress=None, note=None):
        with self.lock:
            task = self.tasks.get(tid)
            if task and task["state"] == "running":
                if progress is not None:
                    task["progress"] = max(0.0, min(1.0, float(progress)))
                if note is not None:
                    task["note"] = _clip(note, 200)

    def finish_task(self, tid, ok, result=None, error=None):
        with self.lock:
            task = self.tasks.get(tid)
            if not task:
                return
            task["state"] = "done" if ok else "failed"
            task["finished"] = time.time()
            if ok:
                task["progress"] = 1.0
            task["result"] = _clip(result, 300) if result else None
            task["error"] = _clip(error, 300) if error else None
            kind, title = task["kind"], task["title"]
        self.log(
            kind, title + (" completed" if ok else " failed"),
            "ok" if ok else "error", (result if ok else error) or "",
        )

    def task_list(self):
        with self.lock:
            return sorted((dict(t) for t in self.tasks.values()),
                          key=lambda t: t["started"], reverse=True)

    # ---- pending approval cards ---------------------------------------
    def register_card(self, card):
        pid = card.get("proposal_id")
        if not isinstance(pid, str):
            return
        ttl = card.get("expires_in")
        ttl = ttl if isinstance(ttl, (int, float)) and 0 < ttl <= 3600 else 300
        with self.lock:
            self.cards[pid] = {"card": dict(card), "expires_at": time.time() + ttl,
                               "created": time.time()}

    def pop_card(self, pid):
        with self.lock:
            return self.cards.pop(pid, None)

    def pending_cards(self):
        now = time.time()
        out = []
        with self.lock:
            for pid in [p for p, c in self.cards.items() if c["expires_at"] < now]:
                self.cards.pop(pid, None)
            for item in self.cards.values():
                card = dict(item["card"])
                if isinstance(card.get("content"), str) and len(card["content"]) > 8000:
                    card["content"] = card["content"][:8000]
                    card["content_truncated"] = True
                card["created"] = item["created"]
                card["seconds_left"] = max(0, int(item["expires_at"] - now))
                out.append(card)
        return sorted(out, key=lambda c: c["created"], reverse=True)

    # ---- desktop-control grants (per browser session) -------------------
    def grant(self, browser, seconds=CONTROL_GRANT_SECONDS):
        with self.lock:
            self.grants[browser] = time.time() + seconds

    def grant_remaining(self, browser):
        with self.lock:
            until = self.grants.get(browser, 0)
            if until <= time.time():
                self.grants.pop(browser, None)
                return 0
            return int(until - time.time())

    def revoke(self, browser):
        with self.lock:
            return self.grants.pop(browser, None) is not None


HUB = None


def get_hub():
    global HUB
    if HUB is None:
        HUB = Hub()
    return HUB


def reset_for_tests(data_dir):
    """Test helper: replace the process-wide hub with one in a temp directory."""
    global HUB
    HUB = Hub(data_dir)
    return HUB
