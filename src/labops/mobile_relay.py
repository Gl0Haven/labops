"""Per-device target grants and durable, idempotent agent handoffs."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from .config import now
from .mobile_api import ApiError


def _field(value, maximum, code):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\0" in value:
        raise ApiError(400, code)
    return value.strip()


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hmac_compare(left, right):
    return isinstance(left, str) and isinstance(right, str) and hmac.compare_digest(left, right)


def _awaiting_codex_app(state, receipt):
    if state != "SENDING" or not receipt:
        return False
    try:
        data = json.loads(receipt)
    except (TypeError, ValueError):
        return False
    return isinstance(data, dict) and data.get("transport") == "codex_app"


NATIVE_CLAIM_STALE_SECONDS = 120
_NATIVE_STATES = frozenset({"CLAIMED", "SENDING", "BUSY", "SENT", "UNKNOWN", "FAILED", "REPLIED", "CANCELLED"})


def _native_claim_stale(updated):
    try:
        return datetime.fromisoformat(now()) - datetime.fromisoformat(updated) >= timedelta(
            seconds=NATIVE_CLAIM_STALE_SECONDS
        )
    except (TypeError, ValueError):
        # A malformed timestamp must never make an uncertain native send
        # eligible for a second attempt.
        return True


def _view_only_enabled(db, owner, target):
    """Read the optional durable per-device target policy.

    Relay creates this table for new and opened databases.  The fallback is
    intentional for a read-only consumer opening an older relay database
    before the Relay constructor has had a chance to add the table.
    """

    try:
        row = db.execute(
            "SELECT enabled FROM view_only_targets WHERE owner=? AND target=?",
            (owner, target),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise
    return row is not None and bool(row["enabled"])


class Relay:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "relay.sqlite3"
        with closing(self._connect()) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS targets(
                  id TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL, thread TEXT NOT NULL,
                  alias TEXT NOT NULL, secret_hash TEXT UNIQUE, last_seen TEXT,
                  UNIQUE(owner,kind,thread)
                );
                CREATE TABLE IF NOT EXISTS view_only_targets(
                  owner TEXT NOT NULL,
                  target TEXT NOT NULL REFERENCES targets(id),
                  enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                  updated TEXT NOT NULL,
                  PRIMARY KEY(owner,target)
                );
                CREATE INDEX IF NOT EXISTS relay_view_only_target
                  ON view_only_targets(owner,target);
                CREATE TABLE IF NOT EXISTS deliveries(
                  owner TEXT NOT NULL, request_id TEXT NOT NULL, target TEXT NOT NULL REFERENCES targets(id),
                  body TEXT NOT NULL, state TEXT NOT NULL, reply TEXT, created TEXT NOT NULL,
                  updated TEXT NOT NULL, PRIMARY KEY(owner,request_id)
                );
                CREATE INDEX IF NOT EXISTS relay_target_queue ON deliveries(target,state,created);
                CREATE TABLE IF NOT EXISTS auto_targets(
                  target TEXT PRIMARY KEY REFERENCES targets(id)
                );
                CREATE TABLE IF NOT EXISTS forwards(
                  owner TEXT NOT NULL, request_id TEXT NOT NULL, parent_id TEXT NOT NULL,
                  source TEXT NOT NULL REFERENCES targets(id), depth INTEGER NOT NULL,
                  UNIQUE(owner,request_id), UNIQUE(owner,parent_id,source)
                );
                CREATE TABLE IF NOT EXISTS diagnoses(
                  owner TEXT NOT NULL,request_id TEXT NOT NULL,run TEXT NOT NULL,
                  first_target TEXT NOT NULL,implementer TEXT NOT NULL,PRIMARY KEY(owner,request_id)
                );
                CREATE TABLE IF NOT EXISTS native_deliveries(
                  owner TEXT NOT NULL, request_id TEXT NOT NULL,
                  target TEXT NOT NULL REFERENCES targets(id),
                  claim_token TEXT NOT NULL,
                  state TEXT NOT NULL CHECK(state IN
                    ('CLAIMED','SENDING','BUSY','SENT','UNKNOWN','FAILED','REPLIED','CANCELLED')),
                  receipt TEXT, error TEXT, created TEXT NOT NULL, updated TEXT NOT NULL,
                  PRIMARY KEY(owner,request_id)
                );
                CREATE INDEX IF NOT EXISTS native_delivery_target_state
                  ON native_deliveries(owner,target,state,created);
            """)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def _write(self):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def register(self, owner, body):
        kind = body.get("kind")
        if kind not in ("codex", "claude", "gemini", "muse"):
            raise ApiError(400, "invalid_agent")
        thread = _field(body.get("threadId"), 160, "invalid_thread")
        alias = _field(body.get("alias"), 80, "invalid_alias")
        with self._write() as db:
            row = db.execute("SELECT id FROM targets WHERE owner=? AND kind=? AND thread=?",
                             (owner, kind, thread)).fetchone()
            if row:
                db.execute("UPDATE targets SET alias=? WHERE id=?", (alias, row["id"]))
                return {"targetId": row["id"]}
            target = secrets.token_hex(16)
            db.execute("INSERT INTO targets(id,owner,kind,thread,alias) VALUES(?,?,?,?,?)",
                       (target, owner, kind, thread, alias))
            return {"targetId": target}

    def grant(self, owner, target, revoke=False, allow_auto=False):
        if type(allow_auto) is not bool:
            raise ApiError(400, "invalid_auto_grant")
        token = None if revoke else "labops_peer_" + secrets.token_urlsafe(36)
        with self._write() as db:
            changed = db.execute("UPDATE targets SET secret_hash=?,last_seen=NULL WHERE owner=? AND id=?",
                                 (_hash(token) if token else None, owner, target)).rowcount
            if not changed:
                raise ApiError(404, "target_unknown")
            db.execute("DELETE FROM auto_targets WHERE target=?", (target,))
            if allow_auto and not revoke:
                db.execute("INSERT INTO auto_targets VALUES(?)", (target,))
            if revoke:
                db.execute("UPDATE deliveries SET state='cancelled',updated=? "
                           "WHERE target=? AND state IN ('pending','review')", (now(), target))
                db.execute("UPDATE deliveries SET state='cancelled',updated=? WHERE owner=? AND "
                           "request_id IN (SELECT request_id FROM forwards WHERE owner=? AND source=?) "
                           "AND state IN ('pending','review')", (now(), owner, owner, target))
        return {"targetId": target, "peerToken": token} if token else {"targetId": target, "revoked": True}

    def set_view_only(self, owner, target, enabled):
        """Set the durable view-only policy for one granted Codex target."""

        target = _field(target, 80, "invalid_target")
        if type(enabled) is not bool:
            raise ApiError(400, "invalid_view_only")
        with self._write() as db:
            row = db.execute(
                "SELECT kind,secret_hash FROM targets WHERE owner=? AND id=?",
                (owner, target),
            ).fetchone()
            if row is None:
                raise ApiError(404, "target_unknown")
            if row["kind"] != "codex" or not row["secret_hash"]:
                raise ApiError(403, "target_not_granted")
            if enabled:
                db.execute(
                    "INSERT INTO view_only_targets(owner,target,enabled,updated) VALUES(?,?,1,?) "
                    "ON CONFLICT(owner,target) DO UPDATE SET enabled=1,updated=excluded.updated",
                    (owner, target, now()),
                )
            else:
                db.execute(
                    "DELETE FROM view_only_targets WHERE owner=? AND target=?",
                    (owner, target),
                )
        return {"targetId": target, "viewOnly": enabled}

    def is_view_only(self, owner, target):
        target = _field(target, 80, "invalid_target")
        with closing(self._connect()) as db:
            return _view_only_enabled(db, owner, target)

    def targets(self, owner):
        with closing(self._connect()) as db:
            rows = db.execute("SELECT id AS targetId,kind,thread AS threadId,alias,last_seen AS lastSeen,"
                              "secret_hash IS NOT NULL AS granted,"
                              "id IN (SELECT target FROM auto_targets) AS allowAuto,"
                              "COALESCE(v.enabled,0) AS viewOnly "
                              "FROM targets t LEFT JOIN view_only_targets v "
                              "ON v.owner=t.owner AND v.target=t.id "
                              "WHERE t.owner=? ORDER BY alias,id",
                              (owner,))
            return {"items": [dict(r) | {"granted":bool(r["granted"]),
                                           "allowAuto":bool(r["allowAuto"]),
                                           "viewOnly":bool(r["viewOnly"])} for r in rows]}

    def send(self, owner, body, *, automatic=False):
        rid = body.get("requestId")
        if not isinstance(rid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{8,96}", rid):
            raise ApiError(400, "invalid_request_id")
        text = _field(body.get("text"), 16000, "invalid_message")
        target = _field(body.get("targetId"), 80, "invalid_target")
        with self._write() as db:
            return self._enqueue(db, owner, rid, target, text, automatic)

    def _enqueue(self, db, owner, rid, target, text, automatic):
        row = db.execute("SELECT * FROM deliveries WHERE owner=? AND request_id=?", (owner, rid)).fetchone()
        if row:
            if row["target"] != target or row["body"] != text:
                raise ApiError(409, "idempotency_conflict")
            return {"requestId": rid, "state": row["state"]}
        grant = db.execute("SELECT secret_hash FROM targets WHERE owner=? AND id=?", (owner,target)).fetchone()
        if not grant or not grant["secret_hash"]:
            raise ApiError(403, "target_not_granted")
        if _view_only_enabled(db, owner, target):
            raise ApiError(409, "target_view_only")
        allowed = db.execute("SELECT 1 FROM auto_targets WHERE target=?", (target,)).fetchone()
        state = "review" if automatic and not allowed else "pending"
        ts = now()
        db.execute("INSERT INTO deliveries VALUES(?,?,?,?,?,NULL,?,?)",
                   (owner, rid, target, text, state, ts, ts))
        return {"requestId": rid, "state": state}

    def outcome(self, owner, rid):
        with closing(self._connect()) as db:
            row = db.execute("SELECT request_id AS requestId,state FROM deliveries WHERE owner=? AND request_id=?",
                             (owner,rid)).fetchone()
            return dict(row) if row else None

    def job_matches(self, owner, rid, run, target, codex):
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM diagnoses WHERE owner=? AND request_id=? AND run=? AND first_target=? "
                              "AND implementer=?", (owner,rid,run,target,codex)).fetchone() is not None

    def send_diagnosis(self, owner, rid, run, target, codex, text, *, automatic):
        with self._write() as db:
            row = db.execute("SELECT * FROM diagnoses WHERE owner=? AND request_id=?", (owner,rid)).fetchone()
            if row:
                if (row["run"],row["first_target"],row["implementer"]) != (run,target,codex):
                    raise ApiError(409,"idempotency_conflict")
                return {"requestId":rid,"state":db.execute("SELECT state FROM deliveries WHERE owner=? AND request_id=?",
                                                           (owner,rid)).fetchone()[0]}
            result = self._enqueue(db,owner,rid,target,text,automatic)
            db.execute("INSERT INTO diagnoses VALUES(?,?,?,?,?)",(owner,rid,run,target,codex))
            return result

    def decide(self, owner, rid, *, cancel=False):
        rid = _field(rid, 96, "invalid_request_id")
        state = "cancelled" if cancel else "pending"
        with self._write() as db:
            row = db.execute("SELECT state,target FROM deliveries WHERE owner=? AND request_id=?", (owner,rid)).fetchone()
            if not row:
                raise ApiError(404, "request_unknown")
            if row["state"] != state:
                if row["state"] not in (("pending", "review") if cancel else ("review",)):
                    raise ApiError(409, "invalid_transition")
                if not cancel and _view_only_enabled(db, owner, row["target"]):
                    raise ApiError(409, "target_view_only")
                db.execute("UPDATE deliveries SET state=?,updated=? WHERE owner=? AND request_id=?",
                           (state,now(),owner,rid))
        return {"requestId": rid, "state": state}

    def deliveries(self, owner, request_id=None):
        where = "d.owner=?"
        args = (owner,)
        if request_id is not None:
            where += " AND d.request_id=?"
            args += (_field(request_id, 96, "invalid_request_id"),)
        with closing(self._connect()) as db:
            rows = db.execute("SELECT d.request_id AS requestId,d.target AS targetId,d.body AS text,n.receipt AS nativeReceipt,"
                              "CASE WHEN n.state IS NULL THEN d.state ELSE n.state END AS state,"
                              "CASE WHEN n.state IS NULL OR n.state='REPLIED' THEN d.reply ELSE NULL END AS reply,"
                              "CASE WHEN n.state IS NULL THEN NULL ELSE 'mobile' END AS source,"
                              "CASE WHEN n.state IS NULL THEN NULL ELSE 'secretary' END AS actor,"
                              "d.updated AS updatedAt,f.source AS sourceTargetId,f.parent_id AS parentRequestId "
                              "FROM deliveries d LEFT JOIN forwards f USING(owner,request_id) "
                              "LEFT JOIN native_deliveries n USING(owner,request_id) "
                              f"WHERE {where} ORDER BY d.created DESC,d.rowid DESC LIMIT 100", args)
            items = []
            for row in rows:
                item = dict(row)
                if _awaiting_codex_app(item["state"], item.pop("nativeReceipt")):
                    item["state"] = "AWAITING_CODEX_APP"
                if item.get("source") is None:
                    item.pop("source", None)
                if item.get("actor") is None:
                    item.pop("actor", None)
                items.append(item)
            return {"items": items}

    def has_outstanding_native_receipts(self):
        with closing(self._connect()) as db:
            return db.execute(
                "SELECT 1 FROM native_deliveries WHERE state IN ('SENDING','SENT','UNKNOWN','BUSY') LIMIT 1"
            ).fetchone() is not None

    def chat_handoff_statuses(self, owner, origins):
        """Project delivery metadata for a server-selected page of chat handoffs."""
        if not origins:
            return []
        by_id = {item.delivery_request_id: item for item in origins if item.device_id == owner}
        if not by_id:
            return []
        marks = ",".join("?" for _ in by_id)
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT d.request_id,d.target,d.state,n.state AS native_state,n.receipt,t.kind,t.alias "
                "FROM deliveries d JOIN targets t ON t.owner=d.owner AND t.id=d.target "
                "LEFT JOIN native_deliveries n ON n.owner=d.owner AND n.request_id=d.request_id AND n.target=d.target "
                f"WHERE d.owner=? AND t.secret_hash IS NOT NULL AND d.request_id IN ({marks})",
                (owner, *by_id),
            ).fetchall()
        states = {
            "pending": "queued", "review": "review", "claimed": "sent", "CLAIMED": "queued",
            "SENDING": "queued", "BUSY": "queued", "SENT": "sent", "FAILED": "failed",
            "UNKNOWN": "unknown", "cancelled": "cancelled", "CANCELLED": "cancelled",
            "replied": "replied", "REPLIED": "replied",
        }
        result = []
        for row in rows:
            origin = by_id[row["request_id"]]
            if origin.target_id != row["target"]:
                continue
            raw = row["native_state"] or row["state"]
            state = states.get(raw, "unknown")
            if _awaiting_codex_app(raw, row["receipt"]):
                state = "awaiting_desktop"
            elif raw == "SENT" and row["receipt"]:
                try:
                    receipt = json.loads(row["receipt"])
                except (ValueError, TypeError):
                    receipt = None
                if isinstance(receipt, dict) and receipt.get("phase") == "running":
                    state = "running"
            status = {"requestId": origin.delivery_request_id, "parentRequestId": origin.parent_request_id,
                      "state": state, "targetLabel": row["alias"], "targetKind": row["kind"]}
            if origin.reply_message_id:
                status["replyMessageId"] = origin.reply_message_id
            result.append(status)
        return result

    def native_claim(self, owner, target, *, claim_token=None, messages_only=False, request_id=None):
        """Atomically reserve one relay item for the host-owned native worker.

        Native rows use ``native_*`` delivery states, so the existing peer
        claim query (which intentionally selects only ``pending``/``claimed``)
        cannot take the same item.  A caller may resume only a claim token it
        already holds; a fresh worker never re-sends an existing claim.
        """

        target = _field(target, 80, "invalid_target")
        with self._write() as db:
            target_row = db.execute(
                "SELECT id,thread,kind FROM targets WHERE owner=? AND id=? AND secret_hash IS NOT NULL",
                (owner, target),
            ).fetchone()
            if target_row is None:
                raise ApiError(403, "target_not_granted")
            if _view_only_enabled(db, owner, target):
                # Existing SENT/REPLIED rows remain visible through
                # native_items/native_status; this path must never create a
                # new claim for historical pending work.
                return {"item": None}
            existing = db.execute(
                "SELECT n.*,d.body,d.target AS target_id,t.kind,t.thread "
                "FROM native_deliveries n JOIN deliveries d USING(owner,request_id) "
                "JOIN targets t ON t.id=n.target "
                "WHERE n.owner=? AND n.target=? AND n.state IN "
                "('CLAIMED','SENDING','BUSY') "
                "ORDER BY n.created,n.request_id LIMIT 1",
                (owner, target),
            ).fetchone()
            if existing is not None:
                if request_id is not None and existing["request_id"] != request_id:
                    return {"item": None}
                same_claim = isinstance(claim_token, str) and bool(claim_token) \
                    and hmac_compare(claim_token, existing["claim_token"])
                handed_off = _awaiting_codex_app(existing["state"], existing["receipt"])
                if (not same_claim and not handed_off and existing["state"] in {"CLAIMED", "SENDING"}
                        and _native_claim_stale(existing["updated"])):
                    # A claim token is intentionally not persisted in the host
                    # worker.  After a process restart there is no safe way to
                    # tell whether the connector wrote to the desktop surface.
                    # Make that ambiguity durable instead of leaving a ghost
                    # claim or allowing a duplicate send.
                    ts = now()
                    db.execute(
                        "UPDATE native_deliveries SET state='UNKNOWN',error=COALESCE(error,?),updated=? "
                        "WHERE owner=? AND request_id=?",
                        ("native_worker_restarted", ts, owner, existing["request_id"]),
                    )
                    db.execute(
                        "UPDATE deliveries SET state='native_unknown',updated=? "
                        "WHERE owner=? AND request_id=?",
                        (ts, owner, existing["request_id"]),
                    )
                    existing = db.execute(
                        "SELECT n.*,d.body,d.target AS target_id,t.kind,t.thread "
                        "FROM native_deliveries n JOIN deliveries d USING(owner,request_id) "
                        "JOIN targets t ON t.id=n.target "
                        "WHERE n.owner=? AND n.request_id=?",
                        (owner, existing["request_id"]),
                    ).fetchone()
                item = {
                    "requestId": existing["request_id"], "targetId": existing["target_id"],
                    "threadId": existing["thread"], "kind": existing["kind"],
                    "text": existing["body"], "state": existing["state"],
                    "replayed": True,
                }
                result = {"item": item, "replayed": True}
                if same_claim:
                    result["claimToken"] = existing["claim_token"]
                return result
            message_filter = (
                "AND substr(request_id,1,6) <> 'train_' AND NOT EXISTS("
                "SELECT 1 FROM diagnoses j WHERE j.owner=deliveries.owner AND j.request_id=deliveries.request_id) "
                if messages_only else ""
            )
            request_filter = "AND request_id=? " if request_id is not None else ""
            params = (owner, target, request_id) if request_id is not None else (owner, target)
            row = db.execute(
                "SELECT request_id,target,body FROM deliveries "
                "WHERE owner=? AND target=? AND state='pending' "
                + message_filter + request_filter +
                "AND NOT EXISTS(SELECT 1 FROM native_deliveries n "
                "                 WHERE n.owner=deliveries.owner AND n.request_id=deliveries.request_id) "
                "ORDER BY created,rowid LIMIT 1",
                params,
            ).fetchone()
            if row is None:
                return {"item": None}
            token = "native_" + secrets.token_urlsafe(32)
            ts = now()
            db.execute(
                "UPDATE deliveries SET state='native_claimed',updated=? "
                "WHERE owner=? AND request_id=? AND state='pending'",
                (ts, owner, row["request_id"]),
            )
            if db.execute("SELECT changes()").fetchone()[0] != 1:
                raise ApiError(409, "delivery_claim_conflict")
            db.execute(
                "INSERT INTO native_deliveries(owner,request_id,target,claim_token,state,created,updated) "
                "VALUES(?,?,?,?,?,?,?)",
                (owner, row["request_id"], target, token, "CLAIMED", ts, ts),
            )
            return {
                "item": {"requestId": row["request_id"], "targetId": target,
                         "threadId": target_row["thread"], "kind": target_row["kind"],
                         "text": row["body"], "state": "CLAIMED", "replayed": False},
                "claimToken": token, "replayed": False,
            }

    def native_transition(self, owner, request_id, claim_token, outcome, *, receipt=None, error=None):
        """Persist one native send transition; terminal transitions replay safely."""

        request_id = _field(request_id, 96, "invalid_request_id")
        if not isinstance(claim_token, str) or not claim_token or len(claim_token) > 256:
            raise ApiError(403, "native_claim_invalid")
        if outcome not in {"sending", "busy", "sent", "unknown", "failed", "replied", "cancelled"}:
            raise ApiError(400, "invalid_native_outcome")
        if receipt is not None:
            try:
                receipt_text = json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "invalid_native_receipt") from exc
            if len(receipt_text) > 8192:
                raise ApiError(400, "invalid_native_receipt")
        else:
            receipt_text = None
        state = outcome.upper()
        delivery_state = "native_" + outcome
        with self._write() as db:
            row = db.execute(
                "SELECT n.*,d.state AS delivery_state FROM native_deliveries n "
                "JOIN deliveries d USING(owner,request_id) WHERE n.owner=? AND n.request_id=?",
                (owner, request_id),
            ).fetchone()
            if row is None:
                raise ApiError(404, "request_unknown")
            if not hmac_compare(claim_token, row["claim_token"]):
                raise ApiError(403, "native_claim_invalid")
            if row["state"] in {"SENT", "UNKNOWN", "FAILED", "REPLIED", "CANCELLED"}:
                return self._native_status_row(row)
            ts = now()
            db.execute(
                "UPDATE native_deliveries SET state=?,receipt=COALESCE(?,receipt),error=?,updated=? "
                "WHERE owner=? AND request_id=?",
                (state, receipt_text, error[:256] if isinstance(error, str) else None, ts, owner, request_id),
            )
            db.execute(
                "UPDATE deliveries SET state=?,reply=COALESCE(?,reply),updated=? "
                "WHERE owner=? AND request_id=?",
                (delivery_state, receipt_text, ts, owner, request_id),
            )
            updated = db.execute(
                "SELECT n.*,d.state AS delivery_state FROM native_deliveries n "
                "JOIN deliveries d USING(owner,request_id) WHERE n.owner=? AND n.request_id=?",
                (owner, request_id),
            ).fetchone()
            return self._native_status_row(updated)

    def native_items(self, owner, target=None, *, states=("SENT",), limit=32, request_id=None):
        """Return host-owned native rows for read-only reconciliation.

        This exposes only the already queued body and target binding to the
        local native worker.  It is not a mobile route and never returns a
        claim token.
        """

        if target is not None:
            target = _field(target, 80, "invalid_target")
        if isinstance(states, str) or not isinstance(states, (tuple, list, set, frozenset)):
            raise ApiError(400, "invalid_native_state")
        selected = tuple(states)
        if not selected or any(state not in _NATIVE_STATES for state in selected):
            raise ApiError(400, "invalid_native_state")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 128:
            raise ApiError(400, "invalid_limit")
        placeholders = ",".join("?" for _ in selected)
        query = (
            "SELECT n.*,d.body,d.target AS target_id,t.kind,t.thread "
            "FROM native_deliveries n JOIN deliveries d USING(owner,request_id) "
            "JOIN targets t ON t.id=n.target "
            f"WHERE n.owner=? AND n.state IN ({placeholders})"
        )
        args = [owner, *selected]
        if request_id is not None:
            query += " AND n.request_id=?"
            args.append(_field(request_id, 96, "invalid_request_id"))
        if target is not None:
            query += " AND n.target=?"
            args.append(target)
        query += " ORDER BY n.updated,n.request_id LIMIT ?"
        args.append(limit)
        with closing(self._connect()) as db:
            rows = db.execute(query, args).fetchall()
        result = []
        for row in rows:
            item = {
                "requestId": row["request_id"], "targetId": row["target_id"],
                "threadId": row["thread"], "kind": row["kind"],
                "text": row["body"], "state": row["state"],
                "updatedAt": row["updated"], "error": row["error"],
                "replayed": True,
            }
            if row["receipt"]:
                try:
                    item["receipt"] = json.loads(row["receipt"])
                except (TypeError, json.JSONDecodeError):
                    item["receipt"] = {"state": "unreadable"}
            result.append(item)
        return result

    def native_observe(self, owner, request_id, *, outcome="sent", receipt=None, reply=None, error=None):
        """Persist a read-only connector observation without re-sending.

        ``native_transition`` is claim-token guarded for the send itself.  A
        later status scan must still work after a worker restart, so this
        separate host-only operation cannot claim or create a delivery.
        """

        request_id = _field(request_id, 96, "invalid_request_id")
        if outcome not in {"sent", "replied", "unknown", "failed"}:
            raise ApiError(400, "invalid_native_outcome")
        if reply is not None:
            if not isinstance(reply, str) or len(reply) > 24000 or "\0" in reply:
                raise ApiError(400, "invalid_reply")
            reply_text = reply
        else:
            reply_text = None
        if receipt is not None:
            try:
                receipt_text = json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "invalid_native_receipt") from exc
            if len(receipt_text) > 8192:
                raise ApiError(400, "invalid_native_receipt")
        else:
            receipt_text = None
        error_text = error[:256] if isinstance(error, str) else None
        state = outcome.upper()
        delivery_state = "native_" + outcome
        with self._write() as db:
            row = db.execute(
                "SELECT n.*,d.state AS delivery_state,d.reply AS delivery_reply "
                "FROM native_deliveries n JOIN deliveries d USING(owner,request_id) "
                "WHERE n.owner=? AND n.request_id=?",
                (owner, request_id),
            ).fetchone()
            if row is None:
                raise ApiError(404, "request_unknown")
            # UNKNOWN is deliberately reconcilable: a read-only status check
            # for this same owner+request_id may later prove SENT/REPLIED or
            # FAILED.  FAILED/REPLIED/CANCELLED remain terminal and can never
            # be upgraded by a reconnect.
            if row["state"] in {"FAILED", "REPLIED", "CANCELLED"}:
                return self._native_status_row(row)
            ts = now()
            db.execute(
                "UPDATE native_deliveries SET state=?,receipt=COALESCE(?,receipt),error=?,updated=? "
                "WHERE owner=? AND request_id=?",
                (state, receipt_text, error_text, ts, owner, request_id),
            )
            db.execute(
                "UPDATE deliveries SET state=?,reply=COALESCE(?,reply),updated=? "
                "WHERE owner=? AND request_id=?",
                (delivery_state, reply_text, ts, owner, request_id),
            )
            updated = db.execute(
                "SELECT n.*,d.state AS delivery_state,d.reply AS delivery_reply "
                "FROM native_deliveries n JOIN deliveries d USING(owner,request_id) "
                "WHERE n.owner=? AND n.request_id=?",
                (owner, request_id),
            ).fetchone()
            return self._native_status_row(updated)

    def native_status(self, owner, request_id):
        request_id = _field(request_id, 96, "invalid_request_id")
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT n.*,d.state AS delivery_state,d.reply AS delivery_reply FROM native_deliveries n "
                "JOIN deliveries d USING(owner,request_id) WHERE n.owner=? AND n.request_id=?",
                (owner, request_id),
            ).fetchone()
            return self._native_status_row(row) if row is not None else None

    @staticmethod
    def _native_status_row(row):
        if row is None:
            return None
        receipt = None
        if row["receipt"]:
            try:
                receipt = json.loads(row["receipt"])
            except (TypeError, json.JSONDecodeError):
                receipt = {"state": "unreadable"}
        return {
            "requestId": row["request_id"], "targetId": row["target"],
            "state": row["state"], "deliveryState": row["delivery_state"],
            "receipt": receipt,
            "reply": row["delivery_reply"] if "delivery_reply" in row.keys() and row["state"] == "REPLIED" else None,
            "error": row["error"], "updatedAt": row["updated"],
        }

    def _forward(self, db, grant, body):
        """Queue a bounded transfer of the recorded reply through the device's approval policy."""
        owner, source = grant["owner"], grant["id"]
        parent = _field(body.get("requestId"), 96, "invalid_request_id")
        target = _field(body.get("targetId"), 80, "invalid_target")
        if set(body) != {"threadId","requestId","targetId"} or source == target:
            raise ApiError(400, "invalid_forward")
        row = db.execute("SELECT reply,state FROM deliveries WHERE owner=? AND target=? AND request_id=?",
                         (owner,source,parent)).fetchone()
        if not row or row["state"] != "replied":
            raise ApiError(409, "reply_required")
        existing = db.execute("SELECT d.request_id,d.target,d.state FROM forwards f JOIN deliveries d "
                              "USING(owner,request_id) WHERE f.owner=? AND f.parent_id=? AND f.source=?",
                              (owner,parent,source)).fetchone()
        if existing:
            if existing["target"] != target:
                raise ApiError(409, "forward_already_routed")
            return {"requestId": existing["request_id"], "state": existing["state"]}
        if not db.execute("SELECT 1 FROM targets WHERE owner=? AND id=? AND secret_hash IS NOT NULL",
                          (owner,target)).fetchone():
            raise ApiError(403, "target_not_granted")
        if _view_only_enabled(db, owner, target):
            raise ApiError(409, "target_view_only")
        previous = db.execute("SELECT depth FROM forwards WHERE owner=? AND request_id=?", (owner,parent)).fetchone()
        depth = previous["depth"] + 1 if previous else 1
        if depth > 4:
            raise ApiError(409, "forward_limit")
        auto = db.execute("SELECT count(*) FROM auto_targets WHERE target IN (?,?)",(source,target)).fetchone()[0] == 2
        child = "fwd_" + secrets.token_hex(20)
        state = "pending" if auto else "review"
        ts = now()
        db.execute("INSERT INTO deliveries VALUES(?,?,?,?,?,NULL,?,?)", (owner,child,target,row["reply"],state,ts,ts))
        db.execute("INSERT INTO forwards VALUES(?,?,?,?,?)",(owner,child,parent,source,depth))
        return {"requestId": child, "state": state}

    def peer(self, token, action, body, owner_is_active):
        if not isinstance(token, str) or not token.startswith("labops_peer_") or len(token) > 256:
            raise ApiError(401, "invalid_peer")
        with self._write() as db:
            grant = db.execute("SELECT * FROM targets WHERE secret_hash=?", (_hash(token),)).fetchone()
            if not grant or not owner_is_active(grant["owner"]):
                raise ApiError(401, "invalid_peer")
            if body.get("threadId") != grant["thread"]:
                raise ApiError(403, "wrong_thread")
            target = grant["id"]
            ts = now()
            db.execute("UPDATE targets SET last_seen=? WHERE id=?", (ts, target))
            if action == "forward":
                return self._forward(db, grant, body)
            if action == "partners":
                rows = db.execute("SELECT id AS targetId,alias,kind FROM targets WHERE owner=? AND id<>? "
                                  "AND secret_hash IS NOT NULL ORDER BY alias,id", (grant["owner"],target))
                return {"items": [dict(row) for row in rows]}
            if action == "claim":
                # Return outstanding work with the same ID after a dropped network reply.
                if _view_only_enabled(db, grant["owner"], target):
                    return {"item": None}
                row = db.execute("SELECT request_id,body,state FROM deliveries WHERE target=? "
                                 "AND state IN ('claimed','pending') ORDER BY (state='claimed') DESC,created,rowid LIMIT 1",
                                 (target,)).fetchone()
                if not row:
                    return {"item": None}
                db.execute("UPDATE deliveries SET state='claimed',updated=? WHERE target=? AND request_id=?",
                           (ts,target,row["request_id"]))
                return {"item": {"requestId": row["request_id"], "text": row["body"],
                                 "threadId": grant["thread"], "replayed": row["state"] == "claimed",
                                 "nextAction":"resume_existing" if row["state"] == "claimed" else "handle_here"}}
            if action != "reply":
                raise ApiError(404, "not_found")
            rid = _field(body.get("requestId"), 96, "invalid_request_id")
            reply = _field(body.get("text"), 24000, "invalid_reply")
            row = db.execute("SELECT state,reply FROM deliveries WHERE target=? AND request_id=?",
                             (target,rid)).fetchone()
            if not row:
                raise ApiError(404, "request_unknown")
            if row["state"] == "claimed":
                db.execute("UPDATE deliveries SET state='replied',reply=?,updated=? WHERE target=? AND request_id=?",
                           (reply,ts,target,rid))
            elif row["state"] != "replied" or row["reply"] != reply:
                raise ApiError(409, "invalid_transition")
            result = {"requestId": rid, "state": "replied"}
            plan = db.execute("SELECT implementer FROM diagnoses WHERE owner=? AND request_id=? AND implementer<>?",
                              (grant["owner"],rid,target)).fetchone()
            if plan:
                try:
                    result["forward"] = self._forward(db,grant,{"threadId":grant["thread"],"requestId":rid,
                                                                 "targetId":plan["implementer"]})
                except ApiError as exc:
                    result["forwardError"] = exc.code
            return result
