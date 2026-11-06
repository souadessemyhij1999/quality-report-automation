"""Append-only, hash-chained audit log.

Every event (document received, fields extracted, a value corrected by a person, an exception raised, an approval,
a report published) is one row. Each row stores the SHA-256 of its own content together with the previous row's
hash, so changing or deleting any past row breaks the chain from that point on, and `verify()` says where.

That is the property GxP-style record keeping asks for (ALCOA+: attributable, contemporaneous, original, ...): who
did what, when, and the old value next to the new one. It doesn't replace a validated system (and it can't stop
someone with database access from rewriting the whole chain; for that, anchor the latest hash somewhere else,
e.g. in the weekly report), but it makes silent edits detectable.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

GENESIS = "0" * 64

SCHEMA = """
create table if not exists audit (
    seq integer primary key,
    at text not null,
    actor text not null,
    action text not null,
    doc_id text,
    payload text not null,
    prev_hash text not null,
    hash text not null
);
create index if not exists audit_doc on audit(doc_id);
create trigger if not exists audit_no_update before update on audit begin
    select raise(abort, 'audit log is append-only');
end;
create trigger if not exists audit_no_delete before delete on audit begin
    select raise(abort, 'audit log is append-only');
end;
"""


def _digest(seq, at, actor, action, doc_id, payload, prev_hash) -> str:
    body = json.dumps([seq, at, actor, action, doc_id, payload, prev_hash], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, con: sqlite3.Connection):
        self.con = con
        con.executescript(SCHEMA)

    def last(self):
        r = self.con.execute("select seq, hash from audit order by seq desc limit 1").fetchone()
        return (r[0], r[1]) if r else (0, GENESIS)

    def append(self, actor: str, action: str, doc_id: str | None = None, payload: dict | None = None,
               at: str | None = None) -> str:
        seq, prev = self.last()
        seq += 1
        at = at or datetime.now(timezone.utc).isoformat(timespec="seconds")
        p = json.dumps(payload or {}, ensure_ascii=False, sort_keys=True, default=str)
        h = _digest(seq, at, actor, action, doc_id, p, prev)
        self.con.execute("insert into audit values (?,?,?,?,?,?,?,?)", (seq, at, actor, action, doc_id, p, prev, h))
        return h

    def verify(self) -> tuple[bool, int | None]:
        """(True, None) if the chain is intact, else (False, first broken seq)."""
        prev = GENESIS
        for seq, at, actor, action, doc_id, p, prev_hash, h in self.con.execute("select * from audit order by seq"):
            if prev_hash != prev or _digest(seq, at, actor, action, doc_id, p, prev_hash) != h:
                return False, seq
            prev = h
        return True, None

    def events(self, doc_id: str | None = None) -> list[dict]:
        q, a = "select seq, at, actor, action, doc_id, payload, hash from audit", ()
        if doc_id:
            q, a = q + " where doc_id = ?", (doc_id,)
        return [{"seq": r[0], "at": r[1], "actor": r[2], "action": r[3], "doc_id": r[4], "payload": json.loads(r[5]),
                 "hash": r[6]} for r in self.con.execute(q + " order by seq", a)]
