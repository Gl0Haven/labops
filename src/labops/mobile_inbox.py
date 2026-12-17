"""Durable, per-device training reminders driven by observed run transitions."""
from __future__ import annotations

import hashlib
import math
import re
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import datetime, timezone

from .mobile_api import ApiError


# Synthetic, non-empty run id so the existing mobile read endpoint can mark a
# device-level notice as read without pretending it belongs to a training run.
DEVICE_NOTICE_RUN = "__device__"
DISK_LOW_KIND = "disk_low"
DEFAULT_DISK_LOW_FREE_MIB = 1024.0
DEFAULT_DISK_LOW_FREE_PERCENT = 10.0


def _instant(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.timestamp() if dt.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _canonical_instant(value):
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, OverflowError, OSError):
            return None
    else:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _device_id(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or "\r" in value or "\n" in value:
        raise ApiError(400, "invalid_device")
    return value


def _notification_id(run, kind, created):
    """Match the server-side push delivery key without exposing it on push."""
    return hashlib.sha256("|".join((run, kind, created)).encode()).hexdigest()


def _finite_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _disk_sample(snapshot):
    """Return a validated real host-disk observation, or ``None``.

    A generated mobile snapshot is not sufficient by itself: the host sample
    must carry its own collection timestamp and a usable disk metric.  This
    prevents a stale/placeholder payload from turning into a low-disk notice.
    """
    if not isinstance(snapshot, Mapping) or snapshot.get("cache", {}).get("stale"):
        return None
    host = snapshot.get("host")
    if not isinstance(host, Mapping) or host.get("status") not in {"ok", "partial"}:
        return None
    sampled_at = _canonical_instant(host.get("collectedAt"))
    disk = host.get("disk")
    if sampled_at is None or not isinstance(disk, Mapping):
        return None
    free = _finite_number(disk.get("freeMiB"))
    total = _finite_number(disk.get("totalMiB"))
    if free is None or total is None or total <= 0 or free < 0 or free > total:
        return None
    return {
        "sampledAt": sampled_at,
        "freeMiB": free,
        "totalMiB": total,
        "freePercent": free * 100.0 / total,
    }
class TrainingInbox:
    def __init__(self, root):
        root.mkdir(exist_ok=True, parents=True)
        self.path = root / "inbox.sqlite3"
        with closing(self.connect()) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS watch(
                  device TEXT, run TEXT, lead INTEGER NOT NULL, deadline TEXT,
                  last_sample TEXT, over_count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(device,run));
                CREATE TABLE IF NOT EXISTS notice(
                  device TEXT, run TEXT, kind TEXT, title TEXT, issued TEXT, read_at TEXT,
                  PRIMARY KEY(device,run,kind));
                CREATE TABLE IF NOT EXISTS tuning(
                  device TEXT,run TEXT,codex TEXT,claude TEXT,PRIMARY KEY(device,run));
                CREATE TABLE IF NOT EXISTS diagnosis_sent(
                  device TEXT,run TEXT,episode TEXT,request_id TEXT,error TEXT,PRIMARY KEY(device,run,episode));
                CREATE TABLE IF NOT EXISTS device_pause(
                  device TEXT PRIMARY KEY, paused_until TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS quiet_reply(
                  device TEXT NOT NULL, request_id TEXT NOT NULL, created_at TEXT NOT NULL,
                  PRIMARY KEY(device,request_id));
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def has_watches(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT 1 FROM watch LIMIT 1").fetchone() is not None

    def pause_until(self, device, until):
        """Pause system reminder delivery for one device until an absolute UTC time.

        ``until`` must carry a timezone.  Passing ``None`` clears the pause;
        an already expired timestamp also clears it.  This method only
        changes durable inbox state and never sends a notification.  Reminder
        evaluation continues to write the in-app inbox while this is active.
        """
        device = _device_id(device)
        if until is None:
            with closing(self.connect()) as db, db:
                db.execute("DELETE FROM device_pause WHERE device=?", (device,))
            return {"paused": False, "pausedUntil": None}
        canonical = _canonical_instant(until)
        if canonical is None:
            raise ApiError(400, "invalid_pause_until")
        until_epoch = _instant(canonical)
        if until_epoch is None:
            raise ApiError(400, "invalid_pause_until")
        if until_epoch <= datetime.now(timezone.utc).timestamp():
            with closing(self.connect()) as db, db:
                db.execute("DELETE FROM device_pause WHERE device=?", (device,))
            return {"paused": False, "pausedUntil": None}
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO device_pause(device,paused_until) VALUES(?,?)",
                       (device, canonical))
        return {"paused": True, "pausedUntil": canonical}

    def pause_status(self, device, *, at=None):
        """Return and, when needed, expire the durable pause for ``device``."""
        device = _device_id(device)
        if isinstance(at, str):
            now = _instant(at)
        elif isinstance(at, datetime) and at.tzinfo is not None:
            now = at.timestamp()
        else:
            now = None
        if now is None:
            now = datetime.now(timezone.utc).timestamp()
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT paused_until FROM device_pause WHERE device=?", (device,)).fetchone()
            if row is None:
                return {"paused": False, "pausedUntil": None}
            until = row["paused_until"]
            if _instant(until) is None or _instant(until) <= now:
                db.execute("DELETE FROM device_pause WHERE device=?", (device,))
                return {"paused": False, "pausedUntil": None}
            return {"paused": True, "pausedUntil": until}

    def subscribe(self, device, body):
        device = _device_id(device)
        if (set(body) - {"runId","minutesBefore","deadline","enabled","diagnoseSlowdown","codexTargetId","claudeTargetId"}
                or type(body.get("enabled", True)) is not bool or type(body.get("diagnoseSlowdown",False)) is not bool):
            raise ApiError(400,"invalid_watch")
        run = body.get("runId")
        if not isinstance(run,str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}",run):
            raise ApiError(400,"invalid_run_id")
        lead = body.get("minutesBefore",30)
        if type(lead) is not int or not 0 <= lead <= 10080:
            raise ApiError(400,"invalid_lead")
        deadline = body.get("deadline")
        if deadline is not None and _instant(deadline) is None:
            raise ApiError(400,"invalid_deadline")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if body.get("enabled") is False or body.get("diagnoseSlowdown") is False:
                db.execute("DELETE FROM tuning WHERE device=? AND run=?", (device,run))
            elif body.get("diagnoseSlowdown"):
                fields = [body.get(k) for k in ("codexTargetId","claudeTargetId")]
                if any(v is not None and (not isinstance(v,str) or not re.fullmatch(r"[a-f0-9]{32}",v)) for v in fields):
                    raise ApiError(400,"invalid_target")
                db.execute("INSERT OR REPLACE INTO tuning VALUES(?,?,?,?)",(device,run,*fields))
            if body.get("enabled") is False:
                db.execute("DELETE FROM watch WHERE device=? AND run=?", (device,run))
                if db.execute("SELECT 1 FROM watch WHERE device=? LIMIT 1", (device,)).fetchone() is None:
                    db.execute("DELETE FROM notice WHERE device=? AND run=? AND kind=?",
                               (device,DEVICE_NOTICE_RUN,DISK_LOW_KIND))
            else:
                db.execute("""INSERT INTO watch(device,run,lead,deadline) VALUES(?,?,?,?)
                              ON CONFLICT(device,run) DO UPDATE SET lead=excluded.lead,deadline=excluded.deadline,
                              last_sample=CASE WHEN excluded.deadline IS watch.deadline THEN watch.last_sample END,
                              over_count=CASE WHEN excluded.deadline IS watch.deadline THEN watch.over_count ELSE 0 END""",
                           (device,run,lead,deadline))
        return {"runId":run,"subscribed":body.get("enabled") is not False}

    def evaluate(self, snapshot, active):
        sample = snapshot.get("generatedAt")
        when = _instant(sample)
        if when is None or snapshot.get("cache",{}).get("stale"):
            return
        disk = _disk_sample(snapshot)
        from .mobile_monitor import matching_run_ids
        runs = {row["runId"]:row for row in snapshot.get("runs",[]) if row.get("runId")}
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for sub in db.execute("SELECT * FROM watch").fetchall():
                owner, run = sub["device"], sub["run"]
                if not active(owner):
                    db.execute("DELETE FROM watch WHERE device=? AND run=?", (owner,run))
                    db.execute("DELETE FROM tuning WHERE device=? AND run=?", (owner,run))
                    db.execute("DELETE FROM notice WHERE device=? AND run=? AND kind=?",
                               (owner,DEVICE_NOTICE_RUN,DISK_LOW_KIND))
                    continue
                matches = matching_run_ids(runs, run)
                if len(matches) != 1 or sub["last_sample"] == sample:
                    continue
                row = runs[matches[0]]
                eta = row.get("eta",{}).get("experiment",{})
                remaining = eta.get("etaSeconds")
                deadline = _instant(sub["deadline"])
                timed = isinstance(remaining,(float,int)) and math.isfinite(remaining) and remaining >= 0
                labels = {}
                status = row.get("status")
                over = 0
                if status in ("completed","failed","stopped","launch_incomplete"):
                    labels[status] = {"completed":"训练已结束","failed":"训练失败","stopped":"训练已停止",
                                      "launch_incomplete":"训练未成功启动"}[status]
                elif status == "running":
                    if timed and sub["lead"] and remaining <= sub["lead"] * 60:
                        labels["near_end"] = "训练预计临近结束"
                    if deadline and timed and when + remaining > deadline:
                        over = sub["over_count"] + 1
                        if over >= 2:
                            labels["over_deadline"] = "预计超过训练截止时间"
                    if eta.get("status") in ("stalled","stale"):
                        labels["stalled"] = "训练进度需要检查"
                    if any(e.get("runId") == row["runId"] and e.get("kind") == "throughput_decline" and e.get("triggered")
                           for e in snapshot.get("evidence", [])):
                        labels["slow"] = "训练吞吐持续下降，可交给 Codex 排查"
                for kind,title in labels.items():
                    db.execute("INSERT OR IGNORE INTO notice VALUES(?,?,?,?,?,NULL)",(owner,run,kind,title,sample))
                # Remove outdated forecasts; a later independent threshold crossing may notify again.
                for kind in ("near_end","over_deadline","stalled","slow"):
                    if kind not in labels and (kind != "over_deadline" or not over):
                        db.execute("DELETE FROM notice WHERE device=? AND run=? AND kind=?", (owner,run,kind))
                db.execute("UPDATE watch SET last_sample=?,over_count=? WHERE device=? AND run=?",
                           (sample,over,owner,run))

            # Disk is a device-level reminder.  It is evaluated once per
            # subscribed device, not once per watched run.  A valid real host
            # sample is required; stale/unavailable samples leave the current
            # episode untouched.
            if disk is not None:
                subscribed = [row["device"] for row in db.execute(
                    "SELECT DISTINCT device FROM watch").fetchall()]
                low = (disk["freeMiB"] <= DEFAULT_DISK_LOW_FREE_MIB or
                       disk["freePercent"] <= DEFAULT_DISK_LOW_FREE_PERCENT)
                for owner in subscribed:
                    if low:
                        db.execute("INSERT OR IGNORE INTO notice VALUES(?,?,?,?,?,NULL)",
                                   (owner,DEVICE_NOTICE_RUN,DISK_LOW_KIND,"磁盘空间不足",disk["sampledAt"]))
                    else:
                        db.execute("DELETE FROM notice WHERE device=? AND run=? AND kind=?",
                                   (owner,DEVICE_NOTICE_RUN,DISK_LOW_KIND))

    def dispatch_slowdowns(self, active, diagnose):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT t.*,n.issued FROM tuning t JOIN notice n USING(device,run)
                  JOIN watch w USING(device,run) LEFT JOIN diagnosis_sent s ON
                  s.device=t.device AND s.run=t.run AND s.episode=n.issued WHERE n.kind='slow'
                  AND s.request_id IS NULL ORDER BY n.issued LIMIT 16""").fetchall()
        for row in rows:
            device,run,issued = row["device"],row["run"],row["issued"]
            if not active(device):
                continue
            rid = "diag_" + hashlib.sha256(f"{device}/{run}/{issued}".encode()).hexdigest()[:40]
            body = {"runId":run,"requestId":rid,"planFirst":bool(row["claude"])}
            if row["codex"]:
                body["targetId"] = row["codex"]
            if row["claude"]:
                body["claudeTargetId"] = row["claude"]
            error = None
            try:
                diagnose(device,body,automatic=True)
            except ApiError as exc:
                if exc.status >= 500 or exc.code == "monitor_stale":
                    continue
                error = exc.code
            with closing(self.connect()) as db, db:
                db.execute("INSERT OR IGNORE INTO diagnosis_sent VALUES(?,?,?,?,?)",(device,run,issued,rid,error))

    def items(self,device):
        device = _device_id(device)
        pause = self.pause_status(device)
        with closing(self.connect()) as db:
            rows = db.execute("SELECT run AS runId,kind,title,issued AS createdAt,read_at AS readAt "
                              "FROM notice WHERE device=? ORDER BY issued DESC,rowid DESC LIMIT 200",(device,))
            return {"items":[dict(row) for row in rows], "paused":pause["paused"],
                    "pausedUntil":pause["pausedUntil"], "subscriptions":[dict(row) | {"diagnoseSlowdown":bool(row["diagnoseSlowdown"])} for row in db.execute(
                "SELECT w.run AS runId,lead AS minutesBefore,deadline,t.run IS NOT NULL AS diagnoseSlowdown,"
                "t.codex AS codexTargetId,t.claude AS claudeTargetId FROM watch w LEFT JOIN tuning t USING(device,run) "
                "WHERE w.device=? ORDER BY w.run",(device,))],
                "diagnoses":[dict(row) for row in db.execute(
                "SELECT run AS runId,request_id AS requestId,error FROM diagnosis_sent WHERE device=? ORDER BY episode DESC LIMIT 50",
                (device,))]}

    def suppress_system_notification(self, device, request_id):
        """Suppress the system reminder for one exact Codex-app request.

        The provider history or review state remains durable and the Relay
        status remains authoritative.  A separate device/request marker
        makes the suppression survive a gateway restart and prevents a later
        Relay refresh from recreating the reply reminder.  A review notice is
        still retained in the in-app inbox for approval; only system delivery
        is quieted.  Other handoffs and all training notices use their existing
        notification path.
        """
        device = _device_id(device)
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128 or "\x00" in request_id:
            raise ApiError(400, "invalid_request_id")
        issued = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO quiet_reply(device,request_id,created_at) VALUES(?,?,?)",
                (device, request_id, issued),
            )
        return {"suppressed": True, "device": device, "requestId": request_id}

    # Compatibility name for callers that only know the completed-reply path.
    suppress_reply = suppress_system_notification

    def quiet_replies(self, device, request_ids=None):
        """Return durable quiet markers, optionally limited to one inbox page."""
        device = _device_id(device)
        if request_ids is None:
            query = "SELECT request_id FROM quiet_reply WHERE device=?"
            args = (device,)
        else:
            if isinstance(request_ids, str):
                request_ids = (request_ids,)
            request_ids = {
                value for value in request_ids
                if isinstance(value, str) and 1 <= len(value) <= 128 and "\x00" not in value
            }
            if not request_ids:
                return set()
            marks = ",".join("?" for _ in request_ids)
            query = f"SELECT request_id FROM quiet_reply WHERE device=? AND request_id IN ({marks})"
            args = (device, *sorted(request_ids))
        with closing(self.connect()) as db:
            return {row["request_id"] for row in db.execute(query, args)}

    def resolve_notification(self, device, notification_id):
        """Return one current notice for an authenticated deep link.

        ``notification_id`` is an internal server key.  The mobile client only
        receives the corresponding run/kind after the device has authenticated
        the opaque push handle.  Missing rows deliberately resolve to ``None``
        so the caller can show the ordinary inbox; a read row remains a valid
        historical inbox event until it is revoked or expires.
        """
        device = _device_id(device)
        if not isinstance(notification_id, str) or not re.fullmatch(r"[a-f0-9]{64}", notification_id):
            return None
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT run,kind,title,issued,read_at FROM notice WHERE device=? ORDER BY issued DESC,rowid DESC",
                (device,),
            ).fetchall()
        for row in rows:
            if _notification_id(row["run"], row["kind"], row["issued"]) != notification_id:
                continue
            return {
                "runId": row["run"],
                "kind": row["kind"],
                "title": row["title"],
                "createdAt": row["issued"],
                "readAt": row["read_at"],
            }
        return None

    def sync_deliveries(self, device, deliveries, *, quiet_replies: Iterable[str] = ()):
        """Reconcile Relay rows without widening any notification scope.

        ``quiet_replies`` is host-owned route metadata.  It is intentionally
        supplied only for verified ``codex_app`` rows; a review row remains in
        the inbox for approval even when its system push is quieted.
        """
        device = _device_id(device)
        quiet = {
            value for value in quiet_replies
            if isinstance(value, str) and 1 <= len(value) <= 128 and "\x00" not in value
        }
        with closing(self.connect()) as db, db:
            issued = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            for request in quiet:
                db.execute(
                    "INSERT OR IGNORE INTO quiet_reply(device,request_id,created_at) VALUES(?,?,?)",
                    (device, request, issued),
                )
            for row in deliveries:
                request = row["requestId"]
                state = row.get("state") if isinstance(row, Mapping) else None
                state = state.casefold() if isinstance(state, str) else ""
                route_quiet = isinstance(row, Mapping) and (
                    row.get("transport") == "codex_app"
                    or row.get("connector") == "codex_app"
                    or row.get("systemNotification") is False
                    or row.get("systemNotify") is False
                )
                existing_quiet = db.execute(
                    "SELECT 1 FROM quiet_reply WHERE device=? AND request_id=?",
                    (device, request),
                ).fetchone() is not None
                route_quiet = route_quiet or request in quiet or existing_quiet
                if route_quiet:
                    db.execute(
                        "INSERT OR IGNORE INTO quiet_reply(device,request_id,created_at) VALUES(?,?,?)",
                        (device, request, issued),
                    )
                if state == "review":
                    kind,title = "handoff_review","代理转交等待审核"
                else:
                    db.execute("DELETE FROM notice WHERE device=? AND run=? AND kind='handoff_review'",
                               (device,request))
                    if state != "replied":
                        continue
                    kind,title = "agent_reply","代理已回复"
                    if route_quiet:
                        continue
                db.execute("INSERT OR IGNORE INTO notice VALUES(?,?,?,?,?,NULL)",
                           (device,request,kind,title,row["updatedAt"]))

    def mark_read(self,device,body):
        run,kind = body.get("runId"),body.get("kind")
        if not isinstance(run,str) or not isinstance(kind,str):
            raise ApiError(400,"invalid_notice")
        when = datetime.now(timezone.utc).isoformat()
        with closing(self.connect()) as db, db:
            row = db.execute("UPDATE notice SET read_at=COALESCE(read_at,?) WHERE device=? AND run=? AND kind=? RETURNING issued",
                             (when,device,run,kind)).fetchone()
            if row is None:
                raise ApiError(404,"notice_unknown")
        return {"read":True,"createdAt":row["issued"]}
