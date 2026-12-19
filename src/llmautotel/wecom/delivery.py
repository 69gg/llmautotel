"""Durable intake and at-most-one submission per reply part for WeCom delivery."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

MAX_AGE = 600
SLOW_SECONDS = 60
MERGE_LIMIT = 8.0
MAX_PARALLEL = 5
MAX_ACTIVE_CHATS = 10


def scope_for(url: str, account: str) -> str:
    return sha256((url.rstrip("/") + "\0" + account).encode()).hexdigest()


@dataclass(frozen=True)
class Job:
    rid: str
    scope: str
    peer: str
    first: int
    last: int
    created: float
    state: str
    items: list[dict[str, Any]]
    reply: str
    reason: str


class Journal:
    """Only the service event loop accesses this local database.

    The checkpoint is committed with intake, never with the WS replay head.
    Pending rows may be regenerated. After begin(), only a receipt can settle them.
    """

    def __init__(self, path: Path | None, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        if path is not None:
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            path.chmod(0o600)
        self.db = sqlite3.connect(path if path is not None else ":memory:", timeout=3)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            PRAGMA synchronous=FULL;
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS streams(
                scope TEXT PRIMARY KEY, checkpoint INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs(
                rid TEXT PRIMARY KEY, scope TEXT NOT NULL, peer TEXT NOT NULL,
                first INTEGER NOT NULL, last INTEGER NOT NULL,
                created REAL NOT NULL, updated REAL NOT NULL, due REAL NOT NULL,
                state TEXT NOT NULL, items TEXT, reply TEXT, reason TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0, count INTEGER NOT NULL DEFAULT 1,
                UNIQUE(scope,first));
            CREATE INDEX IF NOT EXISTS work ON jobs(scope,state,first);
            CREATE UNIQUE INDEX IF NOT EXISTS one_pending ON jobs(scope,peer) WHERE state='pending';
            CREATE TABLE IF NOT EXISTS reply_parts(
                rid TEXT PRIMARY KEY, original TEXT NOT NULL, remaining TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS clear_reply_parts AFTER UPDATE OF items ON jobs
                WHEN NEW.items IS NULL
                BEGIN DELETE FROM reply_parts WHERE rid=OLD.rid; END;
            CREATE TABLE IF NOT EXISTS stopped(
                scope TEXT, peer TEXT, PRIMARY KEY(scope,peer));
            CREATE TABLE IF NOT EXISTS account_switch(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision TEXT NOT NULL,
                active INTEGER NOT NULL, previous TEXT NOT NULL, gateway TEXT NOT NULL);
            INSERT OR IGNORE INTO account_switch VALUES (1,lower(hex(randomblob(16))),0,'','');
            CREATE TABLE IF NOT EXISTS cutovers(
                scope TEXT PRIMARY KEY, activated REAL NOT NULL);
        """
        )

    def switch_state(self) -> sqlite3.Row:
        return self.db.execute("SELECT * FROM account_switch WHERE singleton=1").fetchone()

    def any_outstanding(self) -> bool:
        return bool(
            self.db.execute(
                "SELECT 1 FROM jobs WHERE state IN ('pending','inflight','review') LIMIT 1"
            ).fetchone()
        )

    def begin_switch(self, revision: str, previous: str, gateway: str) -> None:
        with self.db:
            if (
                not self.db.execute(
                    """UPDATE account_switch SET revision=?,active=1,previous=?,gateway=?
                   WHERE singleton=1 AND revision=? AND active=0""",
                    (uuid4().hex, previous, gateway, revision),
                ).rowcount
                or self.any_outstanding()
            ):
                raise ValueError("busy")

    def change_revision(self, revision: str) -> str:
        new = uuid4().hex
        with self.db:
            if not self.db.execute(
                "UPDATE account_switch SET revision=? "
                "WHERE singleton=1 AND revision=? AND active=1",
                (new, revision),
            ).rowcount:
                raise ValueError("stale")
        return new

    def finish_switch(self, revision: str, scope: str, head: int, activated: float) -> None:
        with self.db:
            if not self.db.execute(
                """UPDATE account_switch SET revision=?,active=0,previous='',gateway=''
                   WHERE singleton=1 AND revision=? AND active=1""",
                (uuid4().hex, revision),
            ).rowcount:
                raise ValueError("stale")
            if self.any_outstanding() or (self.cursor(scope) or 0) > head:
                raise ValueError("busy")
            # Only events after the explicit handover may enter the new queue.
            self.db.execute("INSERT OR REPLACE INTO streams VALUES (?,?)", (scope, head))
            self.db.execute("INSERT OR REPLACE INTO cutovers VALUES (?,?)", (scope, activated))

    def activated(self, scope: str) -> float | None:
        row = self.db.execute("SELECT activated FROM cutovers WHERE scope=?", (scope,)).fetchone()
        return row[0] if row else None

    def cursor(self, scope: str) -> int | None:
        r = self.db.execute("SELECT checkpoint FROM streams WHERE scope=?", (scope,)).fetchone()
        return r[0] if r else None

    def initialize(self, scope: str, head: int) -> int:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO streams VALUES (?,?)", (scope, head))
        return int(self.cursor(scope) or 0)

    def stopped(self, scope: str, peer: str) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM stopped WHERE scope=? AND peer=?", (scope, peer)
            ).fetchone()
            is not None
        )

    def record(
        self,
        scope: str,
        eid: int,
        peer: str = "",
        item: dict | None = None,
        delay: float = 0,
        *,
        attention: str = "",
    ) -> str:
        """Ingest ordered gateway message IDs, including excluded messages as checkpoints."""
        now = self.clock()
        with self.db:
            checkpoint = self.cursor(scope)
            if checkpoint is not None and eid <= checkpoint:
                return "duplicate"
            self.db.execute("INSERT OR REPLACE INTO streams VALUES (?,?)", (scope, eid))
            if item is None:
                return "ignored"
            if self.stopped(scope, peer):
                return "do_not_call"
            pending = self.db.execute(
                "SELECT rid,items,created,reply FROM jobs "
                "WHERE scope=? AND peer=? AND state='pending'",
                (scope, peer),
            ).fetchone()
            # A pending row with drafted text is the unsent continuation of
            # an already acknowledged turn. Never merge new input into it.
            if pending and pending["reply"] is not None:
                self.db.execute(
                    """UPDATE jobs SET state='submitted',updated=?,items=NULL,reply=NULL,
                       reason='interrupted' WHERE rid=? AND state='pending'""",
                    (now, pending["rid"]),
                )
                pending = None
            if pending and not attention and now - pending["created"] >= MAX_AGE:
                self.expire_peer(scope, peer, now)
                pending = None
            if pending and not attention:
                items = json.loads(pending["items"])
                items.append(item)
                due = min(now + delay, pending["created"] + max(MERGE_LIMIT, delay))
                self.db.execute(
                    """UPDATE jobs SET last=?,items=?,updated=?,due=?,count=count+1
                       WHERE rid=?""",
                    (eid, json.dumps(items, ensure_ascii=False), now, due, pending["rid"]),
                )
                return pending["rid"]
            rid = str(uuid4())
            self.db.execute(
                """INSERT INTO jobs(rid,scope,peer,first,last,created,
                   updated,due,state,items,reason)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rid,
                    scope,
                    peer,
                    eid,
                    eid,
                    now,
                    now,
                    now + delay,
                    "attention" if attention else "pending",
                    None if attention else json.dumps([item], ensure_ascii=False),
                    attention,
                ),
            )
            if eid % 32 == 0:
                self.db.execute(
                    "DELETE FROM jobs "
                    "WHERE updated<? AND state NOT IN ('pending','inflight','review')",
                    (now - 30 * 86400,),
                )
            return rid

    @staticmethod
    def _job(r: sqlite3.Row) -> Job:
        return Job(
            r["rid"],
            r["scope"],
            r["peer"],
            r["first"],
            r["last"],
            r["created"],
            r["state"],
            json.loads(r["items"] or "[]"),
            r["reply"] or "",
            r["reason"],
        )

    def get(self, rid: str) -> Job | None:
        row = self.db.execute("SELECT * FROM jobs WHERE rid=?", (rid,)).fetchone()
        return self._job(row) if row else None

    def candidates(
        self, scope: str, busy: set[str], limit: int, *, receipts: bool | None = None
    ) -> list[Job]:
        if limit <= 0:
            return []
        now = self.clock()
        rows = self.db.execute(
            """SELECT * FROM jobs AS j WHERE scope=? AND due<=? AND
               (? IS NULL OR (state IN ('inflight','review'))=?) AND
               (state IN ('inflight','review') OR
                 (state='pending' AND NOT EXISTS (
                    SELECT 1 FROM jobs AS prior WHERE prior.scope=j.scope AND prior.peer=j.peer
                    AND prior.state IN ('inflight','review'))))
               ORDER BY (state='pending'),first LIMIT ?""",
            (scope, now, receipts, receipts, limit + len(busy)),
        )
        return [self._job(r) for r in rows if r["peer"] not in busy][:limit]

    def current(self, job: Job) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM jobs WHERE rid=? AND state='pending' AND last=?",
                (job.rid, job.last),
            ).fetchone()
            is not None
        )

    def begin(
        self, job: Job, reply: str, *, stop: bool = False, remaining: tuple[str, ...] = ()
    ) -> bool:
        now = self.clock()
        with self.db:
            changed = self.db.execute(
                """UPDATE jobs SET state='inflight',updated=?,due=?,reply=?,reason=''
                   WHERE rid=? AND state='pending' AND last=?""",
                (now, now, reply, job.rid, job.last),
            ).rowcount
            if changed and stop:
                self.db.execute("INSERT OR IGNORE INTO stopped VALUES (?,?)", (job.scope, job.peer))
            if changed and remaining and not stop:
                self.db.execute(
                    "INSERT INTO reply_parts VALUES (?,?,?)",
                    (job.rid, job.rid, json.dumps(remaining, ensure_ascii=False)),
                )
        return bool(changed)

    def acknowledge(self, job: Job) -> tuple[bool, str | None] | None:
        """Commit a receipt once and make the next part immediately eligible.

        Keep the original event range and queue position. Each outbound POST
        has its own durable request ID, including across restart or timeout.
        """
        now = self.clock()
        with self.db:
            row = self.db.execute(
                """SELECT p.original,p.remaining FROM jobs j
                   LEFT JOIN reply_parts p ON j.rid=p.rid
                   WHERE j.rid=? AND j.last=? AND j.state IN ('inflight','review')""",
                (job.rid, job.last),
            ).fetchone()
            if row is None:
                return None
            first = row["original"] in (None, job.rid)
            remaining = json.loads(row["remaining"] or "[]")
            if remaining and now - job.created < MAX_AGE and not self.stopped(job.scope, job.peer):
                rid = str(uuid4())
                changed = self.db.execute(
                    """UPDATE jobs SET rid=?,state='pending',updated=?,due=?,
                       reply=?,attempts=0,reason=''
                       WHERE rid=? AND state IN ('inflight','review') AND NOT EXISTS (
                       SELECT 1 FROM jobs WHERE scope=? AND peer=? AND last>?)""",
                    (rid, now, now, remaining[0], job.rid, job.scope, job.peer, job.last),
                ).rowcount
                if changed:
                    self.db.execute(
                        "UPDATE reply_parts SET rid=?,remaining=? WHERE rid=?",
                        (rid, json.dumps(remaining[1:], ensure_ascii=False), job.rid),
                    )
                    return first, rid
            changed = self.db.execute(
                """UPDATE jobs SET state='submitted',updated=?,items=NULL,reply=NULL,reason=?
                   WHERE rid=? AND state IN ('inflight','review')""",
                (now, "interrupted" if remaining else "", job.rid),
            ).rowcount
            return (first, None) if changed else None

    def delay(self, job: Job, reason: str, wait: float, *, review: bool = False) -> None:
        now = self.clock()
        with self.db:
            required = ("inflight", "review") if review else ("pending", "pending")
            self.db.execute(
                """UPDATE jobs SET state=?,reason=?,updated=?,due=?,attempts=attempts+1
                   WHERE rid=? AND last=? AND state IN (?,?)""",
                (
                    "review" if review else "pending",
                    reason,
                    now,
                    now + wait,
                    job.rid,
                    job.last,
                    *required,
                ),
            )

    def check_now(self, scope: str, rid: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE jobs SET due=? WHERE scope=? AND rid=? AND state='review'",
                (self.clock(), scope, rid),
            )

    def has_work(self, scope: str) -> bool:
        return bool(
            self.db.execute(
                "SELECT 1 FROM jobs "
                "WHERE scope=? AND state IN ('pending','inflight','review') LIMIT 1",
                (scope,),
            ).fetchone()
        )

    def attempts(self, rid: str) -> int:
        return self.db.execute("SELECT attempts FROM jobs WHERE rid=?", (rid,)).fetchone()[0]

    def expire_peer(self, scope: str, peer: str, now: float) -> None:
        self.db.execute(
            """UPDATE jobs SET state='attention',reason='expired',items=NULL,reply=NULL,updated=?
               WHERE scope=? AND peer=? AND state='pending' AND created<=?""",
            (now, scope, peer, now - MAX_AGE),
        )

    def expire(self, scope: str) -> int:
        with self.db:
            return self.db.execute(
                """UPDATE jobs SET state='attention',reason='expired',
                   items=NULL,reply=NULL,updated=?
                   WHERE state='pending' AND scope=? AND created<=?""",
                (self.clock(), scope, self.clock() - MAX_AGE),
            ).rowcount

    def finish(self, job: Job, state: str, reason: str = "") -> bool:
        if state not in {"submitted", "cancelled", "attention", "skipped"}:
            raise ValueError("Invalid terminal state")
        with self.db:
            return bool(
                self.db.execute(
                    """UPDATE jobs SET state=?,updated=?,items=NULL,reply=NULL,reason=?
                   WHERE rid=? AND last=? AND state IN ('pending','inflight','review')""",
                    (state, self.clock(), reason, job.rid, job.last),
                ).rowcount
            )

    def reset_peer(self, scope: str, peer: str, through: int | None = None) -> None:
        with self.db:
            self.db.execute(
                """UPDATE jobs SET state='skipped',
                   updated=?,items=NULL,reply=NULL,reason='operator_reset'
                   WHERE scope=? AND peer=? AND state='pending' AND (? IS NULL OR last<=?)""",
                (self.clock(), scope, peer, through, through),
            )

    def pressure(self, scope: str) -> tuple[bool, float]:
        row = self.db.execute(
            """SELECT max(state='review'), min(created) FROM jobs
               WHERE scope=? AND state IN ('pending','inflight','review')""",
            (scope,),
        ).fetchone()
        return bool(row[0]), self.clock() - row[1] if row[1] is not None else 0

    def summary(self, scope: str) -> dict[str, Any]:
        now = self.clock()
        states: Counter[str] = Counter()
        reasons: Counter[str] = Counter()
        age = merged = 0
        latencies = []
        for row in self.db.execute(
            """SELECT state,reason,created,updated,count FROM jobs WHERE scope=?
               AND (state IN ('pending','inflight','review') OR updated>=?)""",
            (scope, now - 86400),
        ):
            state = row["state"]
            states[state] += 1
            merged += row["count"] - 1
            if state in ("pending", "inflight", "review"):
                age = max(age, int(now - row["created"]))
            if state == "submitted":
                latencies.append(row["updated"] - row["created"])
            if row["reason"] and state != "skipped":
                reasons[row["reason"]] += 1
        latencies.sort()
        return {
            "pending": states["pending"],
            "inflight": states["inflight"],
            "review": states["review"],
            "oldest_seconds": age,
            "merged": merged,
            "submitted_24h": states["submitted"],
            "cancelled_24h": states["cancelled"],
            "attention_24h": states["attention"],
            "reasons": dict(reasons),
            "p95_seconds": round(latencies[(95 * len(latencies) - 1) // 100], 1)
            if latencies
            else None,
        }
