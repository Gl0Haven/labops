"""Read-only heartbeat poll for an exact paired ``codex_app`` target.

The poller never claims a Relay row, creates a ``codex_delivery``, calls a
connector, reads a prompt/reply body, or returns a token.  It only reports the
next actionable item for the existing official Codex claim/receipt paths.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import home
from .mobile import CredentialStore, _timestamp
from .mobile_chat_http import _device_key
from .mobile_native import AppBindingStore, NativeDeliveryError, _id, _safe_root, _text, _TARGET_RE


__all__ = [
    "derive_relay_request_id",
    "find_send_handoff_provenance",
    "poll_queue",
    "wait_for_queue",
    "build_parser",
    "dispatch",
    "main",
]


_CHAT_ID_RE = re.compile(r"^[^\x00\x01-\x1f\x7f]{1,256}$")
_TOOL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ACTIVE_NATIVE = frozenset({"CLAIMED", "SENDING", "BUSY"})
_TERMINAL_NATIVE = frozenset({"FAILED", "CANCELLED"})
_MAX_WAIT_SECONDS = 300.0
_WAIT_INTERVAL_SECONDS = 0.25
_TERMINAL_CODEX = frozenset({"FAILED", "CANCELLED"})


def derive_relay_request_id(chat_request_id: str, tool_call_id: str) -> str:
    """Return the request id created by ``send_handoff`` in ``agent_tool``."""

    if not isinstance(chat_request_id, str) or _CHAT_ID_RE.fullmatch(chat_request_id) is None:
        raise ValueError("invalid_chat_request_id")
    if not isinstance(tool_call_id, str) or _TOOL_ID_RE.fullmatch(tool_call_id) is None:
        raise ValueError("invalid_tool_call_id")
    return "ds_" + hashlib.sha256(
        f"{chat_request_id}/{tool_call_id}".encode("utf-8")
    ).hexdigest()[:48]


def find_send_handoff_provenance(
    root: str | Path,
    device_id: str,
    delivery_request_id: str,
) -> dict[str, str] | None:
    """Find one legacy completed ``send_handoff`` event by derived id.

    This is a read-only compatibility helper for the chat materializer.  It
    returns only the parent/tool identifiers required to backfill a missing
    ``chat_handoff_provenance`` row; it never reads or returns prompt text.
    The device-specific chat database path is part of the authorization scope.
    """

    device = _text(device_id, code="invalid_device_id", maximum=128)
    if not isinstance(delivery_request_id, str) or not delivery_request_id:
        raise ValueError("invalid_delivery_request_id")
    root_path = _safe_root(root)
    chat_path = _chat_db(root_path, device)
    if not chat_path.is_file():
        return None
    try:
        conn = _open_ro(chat_path, "chat_store_unavailable")
    except NativeDeliveryError:
        return None
    try:
        try:
            rows = conn.execute(
                "SELECT request_id,data_json,created_at,seq FROM chat_events "
                "WHERE event_type='tool_call' ORDER BY created_at DESC,seq DESC"
            ).fetchall()
        except sqlite3.Error:
            return None
        for row in rows:
            try:
                data = json.loads(row["data_json"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(data, Mapping) or data.get("name") != "send_handoff" \
                    or data.get("state") != "completed":
                continue
            tool_call_id = data.get("toolCallId")
            try:
                derived = derive_relay_request_id(row["request_id"], tool_call_id)
            except (TypeError, ValueError):
                continue
            if derived != delivery_request_id:
                continue
            return {
                "chatRequestId": row["request_id"],
                "parentRequestId": row["request_id"],
                "toolCallId": tool_call_id,
                "eventAt": row["created_at"],
            }
        return None
    finally:
        conn.close()


def _path(value: str | Path, code: str) -> Path:
    if not isinstance(value, (str, Path)):
        raise NativeDeliveryError(code, status=400)
    candidate = Path(value).expanduser()
    if str(candidate).startswith(("\\\\", "//")):
        raise NativeDeliveryError(code, status=400)
    try:
        if candidate.is_symlink():
            raise NativeDeliveryError(code, status=400)
        return candidate.resolve()
    except NativeDeliveryError:
        raise
    except (OSError, RuntimeError) as exc:
        raise NativeDeliveryError(code, status=400) from exc


def _open_ro(path: Path, code: str) -> sqlite3.Connection:
    if not path.is_file():
        raise NativeDeliveryError(code, status=503)
    try:
        conn = sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=1.0,
        )
        conn.row_factory = sqlite3.Row
        return conn
    except (OSError, sqlite3.Error) as exc:
        raise NativeDeliveryError(code, status=503) from exc


def _chat_db(chat_root: Path, device_id: str) -> Path:
    if chat_root.is_file():
        return chat_root
    direct = chat_root / "mobile-chat.db"
    if direct.is_file():
        return direct
    return chat_root / "devices" / _device_key(device_id) / "mobile-chat.db"


def _load_provenance(
    chat_root: Path,
    device_id: str,
    target_id: str,
    request_ids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Read one device's handoff records and completed tool events once."""

    if not request_ids:
        return {}
    path = _chat_db(chat_root, device_id)
    if not path.is_file():
        return {}
    ids = tuple(dict.fromkeys(request_ids))
    placeholders = ",".join("?" for _ in ids)
    try:
        conn = _open_ro(path, "chat_store_unavailable")
    except NativeDeliveryError:
        return {}
    try:
        provenance: dict[str, sqlite3.Row] = {}
        try:
            rows = conn.execute(
                "SELECT parent_request_id,tool_call_id,delivery_request_id,target_id,"
                "reply_message_id FROM chat_handoff_provenance "
                f"WHERE device_id=? AND target_id=? AND delivery_request_id IN ({placeholders})",
                (device_id, target_id, *ids),
            ).fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            try:
                if derive_relay_request_id(row["parent_request_id"], row["tool_call_id"]) == row["delivery_request_id"]:
                    provenance[row["delivery_request_id"]] = row
            except (TypeError, ValueError):
                continue

        # The event is the required source proof.  A current gateway's mapped
        # parents can use the request index; only a legacy/unmapped queue item
        # requires one full event-stream scan for this poll.
        mapped_parent_ids = tuple(dict.fromkeys(
            row["parent_request_id"] for row in provenance.values()
            if isinstance(row["parent_request_id"], str)
        ))
        if mapped_parent_ids and len(provenance) == len(ids):
            event_placeholders = ",".join("?" for _ in mapped_parent_ids)
            events = conn.execute(
                "SELECT request_id,data_json,created_at,seq FROM chat_events "
                f"WHERE event_type='tool_call' AND request_id IN ({event_placeholders}) "
                "ORDER BY created_at DESC,seq DESC",
                mapped_parent_ids,
            ).fetchall()
        else:
            events = conn.execute(
                "SELECT request_id,data_json,created_at,seq FROM chat_events "
                "WHERE event_type='tool_call' ORDER BY created_at DESC,seq DESC"
            ).fetchall()

        event_by_delivery: dict[str, dict[str, Any]] = {}
        for event in events:
            try:
                data = json.loads(event["data_json"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(data, Mapping):
                continue
            if data.get("name") != "send_handoff" or data.get("state") != "completed":
                continue
            try:
                delivery_id = derive_relay_request_id(event["request_id"], data.get("toolCallId"))
            except (TypeError, ValueError):
                continue
            if delivery_id not in ids or delivery_id in event_by_delivery:
                continue
            event_by_delivery[delivery_id] = {
                "parentRequestId": event["request_id"],
                "toolCallId": data["toolCallId"],
                "eventAt": event["created_at"],
                "replyMessageId": None,
            }

        result: dict[str, dict[str, Any]] = {}
        for delivery_id, event in event_by_delivery.items():
            row = provenance.get(delivery_id)
            if row is not None:
                if row["target_id"] != target_id or row["parent_request_id"] != event["parentRequestId"]:
                    continue
                event["replyMessageId"] = row["reply_message_id"]
            result[delivery_id] = event
        return result
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def _load_codex_states(
    business_db: Path | None,
    request_ids: Sequence[str],
    device_id: str,
    target_id: str,
) -> dict[str, str]:
    """Read mobile-owned Codex delivery states in one connection, no rollout scan."""

    if business_db is None or not business_db.is_file() or not request_ids:
        return {}
    ids = tuple(dict.fromkeys(request_ids))
    placeholders = ",".join("?" for _ in ids)
    try:
        conn = _open_ro(business_db, "business_db_unavailable")
    except NativeDeliveryError:
        return {}
    try:
        try:
            rows = conn.execute(
                "SELECT request_id,state FROM codex_deliveries "
                f"WHERE request_id IN ({placeholders})",
                ids,
            ).fetchall()
            source_rows = conn.execute(
                "SELECT entity_id,actor,to_state,detail_json FROM events "
                "WHERE entity_type='codex_delivery_source' "
                f"AND entity_id IN ({placeholders})",
                ids,
            ).fetchall()
        except sqlite3.Error:
            return {}
        source_ok: set[str] = set()
        for row in source_rows:
            try:
                detail = json.loads(row["detail_json"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if (
                row["actor"] == "mobile"
                and row["to_state"] == "MOBILE"
                and isinstance(detail, Mapping)
                and detail.get("source") == "mobile"
                and detail.get("deviceId") == device_id
                and detail.get("targetId") == target_id
            ):
                source_ok.add(row["entity_id"])
        return {row["request_id"]: row["state"] for row in rows if row["request_id"] in source_ok}
    finally:
        conn.close()


def _valid_since(value: str | None) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise NativeDeliveryError("invalid_since", status=400)
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise NativeDeliveryError("invalid_since", status=400) from exc
    if parsed.tzinfo is None:
        raise NativeDeliveryError("invalid_since", status=400)
    return parsed.astimezone(timezone.utc)


def _at_or_after(value: Any, since: datetime | None) -> bool:
    if since is None:
        return True
    if not isinstance(value, str):
        return False
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        return False
    return stamp.astimezone(timezone.utc) >= since


def _idle() -> dict[str, str]:
    return {"state": "idle", "nextAction": "idle"}


def _action(state: str, request_id: str, thread_id: str, next_action: str) -> dict[str, str]:
    return {
        "state": state,
        "requestId": request_id,
        "threadId": thread_id,
        "nextAction": next_action,
    }


def _valid_wait_seconds(value: Any) -> float:
    if isinstance(value, bool):
        raise NativeDeliveryError("invalid_wait_seconds", status=400)
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise NativeDeliveryError("invalid_wait_seconds", status=400) from exc
    if not math.isfinite(seconds) or seconds < 0 or seconds > _MAX_WAIT_SECONDS:
        raise NativeDeliveryError("invalid_wait_seconds", status=400)
    return seconds


def _watch_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (
        int(getattr(stat, "st_dev", 0)),
        int(getattr(stat, "st_ino", 0)),
        int(getattr(stat, "st_size", 0)),
    )


def _watch_paths(
    root: str | Path,
    business_db: str | Path | None,
    chat_root: str | Path | None,
    credentials_db: str | Path | None,
    device_id: str,
) -> list[Path]:
    """Resolve only small durable stores whose commits can change a result."""

    root_path = _safe_root(root)
    paths = [root_path / "relay.sqlite3", root_path / AppBindingStore.filename]
    if business_db is not None:
        paths.append(_path(business_db, "business_db_unavailable"))
    chat_path = _path(chat_root, "chat_store_unavailable") if chat_root is not None else root_path
    paths.append(_chat_db(chat_path, device_id))
    if credentials_db is not None:
        paths.append(_path(credentials_db, "mobile_app_store_unavailable"))
    else:
        paths.append(root_path.parent / "mobile-credentials.db")
    result: list[Path] = []
    seen: set[Path] = set()
    for path in paths:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            result.append(resolved)
    return result


def _close_watch(watch: dict[str, Any]) -> None:
    connection = watch.get("connection")
    watch["connection"] = None
    if connection is not None:
        try:
            connection.close()
        except sqlite3.Error:
            pass


def _open_watch(watch: dict[str, Any]) -> bool:
    path = watch["path"]
    signature = _watch_signature(path)
    previous = watch.get("signature")
    initialized = bool(watch.get("initialized"))
    if signature is None:
        _close_watch(watch)
        watch["signature"] = None
        watch["version"] = None
        watch["initialized"] = True
        return initialized and previous is not None
    if watch.get("connection") is not None and signature == previous:
        return False
    _close_watch(watch)
    watch["signature"] = signature
    watch["version"] = None
    if not watch.get("sqlite", True):
        watch["initialized"] = True
        return initialized and signature != previous
    try:
        connection = _open_ro(path, "queue_watch_unavailable")
        watch["connection"] = connection
        row = connection.execute("PRAGMA data_version").fetchone()
        watch["version"] = int(row[0]) if row else None
    except (NativeDeliveryError, OSError, sqlite3.Error, TypeError, ValueError):
        _close_watch(watch)
    watch["initialized"] = True
    return initialized and signature != previous


def _watch_changed(watch: dict[str, Any]) -> bool:
    changed = _open_watch(watch)
    connection = watch.get("connection")
    if connection is None:
        return changed
    try:
        row = connection.execute("PRAGMA data_version").fetchone()
        current = int(row[0]) if row else None
    except (OSError, sqlite3.Error, TypeError, ValueError):
        _close_watch(watch)
        return changed
    previous = watch.get("version")
    watch["version"] = current
    return changed or (previous is not None and current != previous)


def poll_queue(
    root: str | Path,
    business_db: str | Path | None = None,
    *,
    device_id: str,
    target_id: str,
    chat_root: str | Path | None = None,
    credentials_db: str | Path | None = None,
    since: str | None = None,
) -> dict[str, str]:
    """Return the next actionable exact-target phone handoff.

    ``since`` filters by the durable Relay creation time or the completed
    phone chat-event time.  It deliberately never uses a receipt/update time,
    so a late receipt cannot resurrect an old request for a fresh heartbeat.
    """

    device = _text(device_id, code="invalid_device_id", maximum=128)
    target = _id(target_id, code="invalid_target", pattern=_TARGET_RE)
    root_path = _safe_root(root)
    business_path = _path(business_db, "business_db_unavailable") if business_db is not None else None
    chat_path = _path(chat_root, "chat_store_unavailable") if chat_root is not None else root_path
    credentials_path = (
        _path(credentials_db, "mobile_app_store_unavailable")
        if credentials_db is not None else root_path.parent / "mobile-credentials.db"
    )
    cutoff = _valid_since(since)

    credentials = _open_ro(credentials_path, "mobile_app_store_unavailable")
    try:
        if not CredentialStore.is_active_at(credentials, device, _timestamp()):
            return _idle()
    finally:
        credentials.close()

    try:
        binding = next(
            (
                row for row in AppBindingStore(root_path).read().get("bindings", [])
                if row.get("deviceId") == device
                and row.get("targetId") == target
                and row.get("connector") == "codex_app"
            ),
            None,
        )
    except Exception as exc:
        raise NativeDeliveryError("mobile_app_local_store_required") from exc
    if binding is None:
        return _idle()

    relay_path = root_path / "relay.sqlite3"
    if not relay_path.is_file():
        return _idle()
    relay = _open_ro(relay_path, "relay_unavailable")
    try:
        target_row = relay.execute(
            "SELECT kind,thread,secret_hash FROM targets WHERE owner=? AND id=?",
            (device, target),
        ).fetchone()
        if (
            target_row is None
            or target_row["kind"] != "codex"
            or target_row["thread"] != binding.get("threadId")
            or not target_row["secret_hash"]
        ):
            return _idle()
        rows = relay.execute(
            "SELECT d.request_id,d.state,d.created,d.rowid,"
            "n.state AS native_state,n.target AS native_target "
            "FROM deliveries d LEFT JOIN native_deliveries n "
            "ON n.owner=d.owner AND n.request_id=d.request_id "
            "WHERE d.owner=? AND d.target=? "
            "ORDER BY d.created DESC,d.rowid DESC LIMIT 128",
            (device, target),
        ).fetchall()
    finally:
        relay.close()

    request_ids = [row["request_id"] for row in rows if isinstance(row["request_id"], str)]
    provenance = _load_provenance(chat_path, device, target, request_ids)
    states = _load_codex_states(business_path, request_ids, device, target)
    thread_id = binding["threadId"]

    ready_candidate: tuple[tuple[str, int], dict[str, str]] | None = None
    reconcile_candidate: tuple[tuple[int, str, int], dict[str, str]] | None = None
    for row in rows:
        request_id = row["request_id"]
        source = provenance.get(request_id)
        if source is None:
            continue
        if not (_at_or_after(row["created"], cutoff) or _at_or_after(source.get("eventAt"), cutoff)):
            continue
        relay_state = str(row["state"] or "").lower()
        native_state = str(row["native_state"] or "").upper()
        native_target = row["native_target"]
        codex_state = str(states.get(request_id, "")).upper()

        # A terminal business delivery can never be claimed again, even if a
        # stale Relay row still says pending.  Receipt reconciliation below is
        # still allowed to repair a contradictory already-replied Relay row.
        terminal_codex = codex_state in _TERMINAL_CODEX

        rank = (str(row["created"] or ""), int(row["rowid"] or 0))

        # A receipt already materialized in ChatStore is terminal.  If Relay
        # reached REPLIED but the publisher crashed before ChatStore got its
        # reply_message_id, expose one read-only reconciliation opportunity.
        if native_state == "REPLIED" or relay_state == "replied":
            if source.get("replyMessageId") is None:
                candidate = _action("reconcile", request_id, thread_id, "record_phone_receipt")
                choice = (0, rank[0], rank[1])
                if reconcile_candidate is None or choice < reconcile_candidate[0]:
                    reconcile_candidate = (choice, candidate)
            continue
        if relay_state == "cancelled" or native_state in _TERMINAL_NATIVE:
            continue
        if native_state in {"SENT", "UNKNOWN"} or codex_state in {"ACCEPTED", "REPLIED", "UNKNOWN"}:
            priority = 2 if native_state == "UNKNOWN" or codex_state == "UNKNOWN" else 1
            candidate = _action("reconcile", request_id, thread_id, "reconcile_codex_app_receipt")
            choice = (priority, rank[0], rank[1])
            if reconcile_candidate is None or choice < reconcile_candidate[0]:
                reconcile_candidate = (choice, candidate)
            continue

        # The native worker stages an app handoff before the Codex-side claim:
        # Relay can therefore be native_claimed/native_sending while the
        # source-verified business row is still PENDING.  This exact pairing
        # is claimable; other active/native or terminal combinations are not.
        staged_pending = (
            codex_state == "PENDING"
            and native_target == target
            and native_state in {"CLAIMED", "SENDING"}
            and relay_state in {"native_claimed", "native_sending"}
        )
        ordinary_pending = (
            relay_state == "pending"
            and native_state not in _ACTIVE_NATIVE
            and not terminal_codex
            and codex_state not in {"CLAIMED", "UNKNOWN", "ACCEPTED", "REPLIED"}
        )
        if staged_pending or ordinary_pending:
            candidate = _action("ready", request_id, thread_id, "codex_delivery_claim")
            if ready_candidate is None or rank < ready_candidate[0]:
                ready_candidate = (rank, candidate)
        # Review, CLAIMED, SENDING and BUSY rows are waiting states.  A
        # source-verified Codex PENDING row remains claimable and is included
        # above so a staged request cannot disappear from the heartbeat.
    if ready_candidate is not None:
        return ready_candidate[1]
    if reconcile_candidate is not None:
        return reconcile_candidate[1]
    return _idle()


def wait_for_queue(
    root: str | Path,
    business_db: str | Path | None = None,
    *,
    device_id: str,
    target_id: str,
    chat_root: str | Path | None = None,
    credentials_db: str | Path | None = None,
    since: str | None = None,
    wait_seconds: float = 0,
    stop_event: Any | None = None,
) -> dict[str, str]:
    """Wait for one exact-target queue change without claiming or sending.

    The first ``poll_queue`` is immediate.  While idle, this waits on a
    cancellable timer and checks only SQLite ``data_version`` (plus cheap file
    identity checks).  A full poll runs only after a watched store commits.
    ``wait_seconds`` is the additional bounded wait, in ``[0, 300]``.
    """

    seconds = _valid_wait_seconds(wait_seconds)
    if stop_event is not None and (
        not callable(getattr(stop_event, "is_set", None))
        or not callable(getattr(stop_event, "wait", None))
    ):
        raise NativeDeliveryError("invalid_stop_event", status=400)

    event = stop_event if stop_event is not None else threading.Event()
    watches: list[dict[str, Any]] = []
    if seconds > 0:
        watches = [
            {"path": path, "connection": None, "signature": None, "version": None,
             "initialized": False, "sqlite": path.suffix.lower() != ".json"}
            for path in _watch_paths(root, business_db, chat_root, credentials_db, device_id)
        ]
    try:
        # Establish versions before the immediate poll, so a concurrent
        # publisher cannot commit in the setup/poll gap.
        for watch in watches:
            _open_watch(watch)
        result = poll_queue(
            root,
            business_db,
            device_id=device_id,
            target_id=target_id,
            chat_root=chat_root,
            credentials_db=credentials_db,
            since=since,
        )
        if result.get("state") != "idle" or seconds == 0:
            return result
        if stop_event is not None and stop_event.is_set():
            return result
        # Catch a commit completed during the immediate poll itself.
        if any(_watch_changed(watch) for watch in watches):
            result = poll_queue(
                root,
                business_db,
                device_id=device_id,
                target_id=target_id,
                chat_root=chat_root,
                credentials_db=credentials_db,
                since=since,
            )
            if result.get("state") != "idle":
                return result

        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _idle()
            if event.wait(min(_WAIT_INTERVAL_SECONDS, remaining)):
                return _idle()
            if any(_watch_changed(watch) for watch in watches):
                result = poll_queue(
                    root,
                    business_db,
                    device_id=device_id,
                    target_id=target_id,
                    chat_root=chat_root,
                    credentials_db=credentials_db,
                    since=since,
                )
                if result.get("state") != "idle":
                    return result
    finally:
        for watch in watches:
            _close_watch(watch)


def _default_root(value: str | None) -> Path:
    return _safe_root(value or (home() / "mobile-credentials.db.assistant"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m labops.mobile_app_queue")
    parser.add_argument("--root")
    parser.add_argument("--business-db", "--db", dest="business_db")
    parser.add_argument("--chat-root")
    parser.add_argument("--credentials-db")
    commands = parser.add_subparsers(dest="command", required=True)
    poll = commands.add_parser("poll", help="read one exact authorized codex_app queue item")
    poll.add_argument("--device-id", "--device", dest="device_id", required=True)
    poll.add_argument("--target-id", "--target", dest="target_id", required=True)
    poll.add_argument("--since")
    return parser


def dispatch(args: argparse.Namespace) -> dict[str, str]:
    if args.command != "poll":
        raise NativeDeliveryError("invalid_request", status=400)
    business_db = args.business_db
    if business_db is None:
        candidate = home() / "labops.db"
        business_db = str(candidate) if candidate.is_file() else None
    return poll_queue(
        _default_root(args.root),
        business_db,
        device_id=args.device_id,
        target_id=args.target_id,
        chat_root=args.chat_root,
        credentials_db=args.credentials_db,
        since=args.since,
    )


def main(argv: Sequence[str] | None = None) -> int:
    try:
        print(json.dumps(dispatch(build_parser().parse_args(argv)), ensure_ascii=False, separators=(",", ":")))
        return 0
    except NativeDeliveryError as exc:
        print(json.dumps({"error": exc.code}, ensure_ascii=False, separators=(",", ":")))
        return 1
    except (OSError, sqlite3.Error, ValueError, TypeError):
        print(json.dumps({"error": "mobile_app_store_unavailable"}, ensure_ascii=False, separators=(",", ":")))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
