"""Authenticated v2 mobile routes. Device identity comes only from local pairing."""
from __future__ import annotations

import hashlib
import logging
import math
import re
import sqlite3
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlsplit


class ApiError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


_LOG = logging.getLogger("labops.mobile")
_THREAD_JOIN_SECONDS = 10.0


def _notification_id(run,kind,created):
    return hashlib.sha256("|".join((run,kind,created)).encode()).hexdigest()


def _created_before(created, since):
    """Compare two ISO instants; naive or malformed values never suppress a notice."""
    try:
        left = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
        right = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if (left.tzinfo is None) != (right.tzinfo is None):
        return False
    return left < right


_DELIVERY_STATUS = {
    # Relay states are retained in ``state`` for compatibility.  ``status``
    # gives the model one stable vocabulary across peer and native delivery.
    "review": "awaiting_approval",
    "pending": "awaiting_claim",
    "AWAITING_CODEX_APP": "awaiting_codex_app",
    "claimed": "claimed",
    "replied": "replied",
    "cancelled": "cancelled",
    "native_claimed": "claimed",
    "native_sending": "sending",
    "native_busy": "busy",
    "native_sent": "sent",
    "native_unknown": "unknown",
    "native_failed": "failed",
    "native_replied": "replied",
    "native_cancelled": "cancelled",
    "CLAIMED": "claimed",
    "SENDING": "sending",
    "BUSY": "busy",
    "SENT": "sent",
    "UNKNOWN": "unknown",
    "FAILED": "failed",
    "REPLIED": "replied",
    "CANCELLED": "cancelled",
    "LAUNCHING": "launching",
    "RUNNING": "running",
    "LAUNCH_FAILED": "failed",
}


# The model gets a deliberately smaller private view than the v1 details
# response.  In particular, private run identities and free-form summaries
# never cross the agent-tool boundary.
_PRIVATE_RUN_LIMIT = 8
_PRIVATE_RUN_WINDOW_LIMIT = 100
_PRIVATE_RUN_STATES = frozenset({
    "running", "completed", "failed", "stopped", "launch_incomplete",
    "orphaned", "unknown", "exited",
})
_PRIVATE_ETA_STATES = frozenset({"complete", "reported", "estimated", "unavailable"})
_PRIVATE_ETA_SCOPES = frozenset({"stage", "experiment", "trial"})
_PRIVATE_FRESHNESS_STATES = frozenset({"fresh", "stale", "terminal", "unknown"})
_PRIVATE_PROGRESS_FIELDS = (
    "step", "totalSteps", "epoch", "totalEpochs", "phaseCompleted", "phaseTotal",
)
_MONITOR_QUERY_MAX_CHARS = 80
_MONITOR_QUERY_SEPARATORS_RE = re.compile(r"[\W_]+", re.UNICODE)


def _normalise_monitor_query(value: Any) -> tuple[str, str]:
    """Return the bounded display query and its case/separator-free key."""

    if value is None:
        return "", ""
    if not isinstance(value, str) or len(value) > _MONITOR_QUERY_MAX_CHARS or "\x00" in value:
        raise ApiError(400, "invalid_tool_call")
    display = " ".join(value.split())
    key = _MONITOR_QUERY_SEPARATORS_RE.sub("", display.casefold())
    return display, key


def _monitor_query_matches(
    row: Mapping[str, Any], query_key: str,
    fields: tuple[str, ...] = ("project", "experimentName", "title", "summary"),
) -> bool:
    if not query_key:
        return True
    for field in fields:
        value = row.get(field)
        if isinstance(value, str):
            candidate = _MONITOR_QUERY_SEPARATORS_RE.sub("", value.casefold())
            if query_key in candidate:
                return True
    return False


def _safe_private_number(value: Any, *, allow_negative_one: bool = False) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return None
    number = float(value)
    if number < (-1 if allow_negative_one else 0):
        return None
    return int(number) if number.is_integer() else number


def _private_snapshot_row(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Project one already-cleaned private v1 row to the DS observation view."""

    # The v1 builder marks only rows that passed its private-run path with this
    # bit.  Do not infer privacy from a title, project name, or row position.
    if row.get("privateFallback") is not True:
        return None
    from .mobile import _safe_canonical_timestamp, _safe_reference, _safe_text_title

    project = _safe_reference(row.get("project"))
    if project is None:
        return None
    name = _safe_text_title(row.get("experimentName"), limit=64) or "实验"
    state = row.get("state")
    if not isinstance(state, str) or state not in _PRIVATE_RUN_STATES:
        state = "unknown"
    result: dict[str, Any] = {
        "project": project,
        "experimentName": name,
        "status": state,
    }

    phase = _safe_text_title(row.get("phase"), limit=48)
    if phase is not None:
        result["phase"] = phase
    progress = row.get("progress")
    if isinstance(progress, Mapping):
        clean_progress: dict[str, int | float] = {}
        for field in _PRIVATE_PROGRESS_FIELDS:
            number = _safe_private_number(progress.get(field))
            if number is not None:
                clean_progress[field] = number
        if clean_progress:
            result["progress"] = clean_progress

    eta = row.get("eta")
    if isinstance(eta, Mapping):
        clean_eta: dict[str, Any] = {}
        eta_status = eta.get("status")
        if isinstance(eta_status, str) and eta_status in _PRIVATE_ETA_STATES:
            clean_eta["status"] = eta_status
        scope = eta.get("scope")
        if isinstance(scope, str) and scope in _PRIVATE_ETA_SCOPES:
            clean_eta["scope"] = scope
        remaining = _safe_private_number(eta.get("remainingSeconds"), allow_negative_one=True)
        if remaining is not None:
            clean_eta["remainingSeconds"] = remaining
        finish = _safe_canonical_timestamp(eta.get("estimatedFinishAt"))
        if finish is not None:
            clean_eta["estimatedFinishAt"] = finish
        for field in ("rangeLowSeconds", "rangeHighSeconds"):
            number = _safe_private_number(eta.get(field))
            if number is not None:
                clean_eta[field] = number
        if clean_eta:
            result["eta"] = clean_eta

    freshness = row.get("freshness")
    if isinstance(freshness, Mapping):
        clean_freshness: dict[str, str] = {}
        freshness_state = freshness.get("state")
        if isinstance(freshness_state, str) and freshness_state in _PRIVATE_FRESHNESS_STATES:
            clean_freshness["state"] = freshness_state
        observed_at = _safe_canonical_timestamp(freshness.get("observedAt"))
        if observed_at is not None:
            clean_freshness["observedAt"] = observed_at
        if clean_freshness:
            result["freshness"] = clean_freshness
    return result


def _with_delivery_status(result):
    """Add a stable status without changing the relay's source state."""

    if not isinstance(result, dict) or "state" not in result:
        return result
    state = result.get("state")
    return result | {"status": _DELIVERY_STATUS.get(state, "unknown")}


def _push_http_response(status, operation=None):
    """Translate the push service's counters to the mobile HTTP contract.

    ``PushNotifications.status`` deliberately keeps integer counters for local
    callers.  The released phone client expects boolean delivery flags, so the
    HTTP edge exposes both forms without changing that internal contract.
    Operation-specific fields such as ``stored`` and ``unbound`` are retained.
    """

    if not isinstance(status, dict):
        raise ApiError(500, "invalid_push_status")
    cloud_count = status.get("cloudAccepted", 0)
    delivered_count = status.get("deviceDelivered", 0)
    if type(cloud_count) is not int or cloud_count < 0:
        raise ApiError(500, "invalid_push_status")
    if type(delivered_count) is not int or delivered_count < 0:
        raise ApiError(500, "invalid_push_status")
    payload = dict(status)
    if operation is not None:
        if not isinstance(operation, dict):
            raise ApiError(500, "invalid_push_status")
        payload.update(operation)
    for key in ("enabled", "configured", "registered"):
        if type(payload.get(key)) is not bool:
            raise ApiError(500, "invalid_push_status")
    payload["cloudAccepted"] = cloud_count > 0
    payload["deviceDelivered"] = delivered_count > 0
    payload["cloudAcceptedCount"] = cloud_count
    payload["deviceDeliveredCount"] = delivered_count
    payload.setdefault("source", "server")
    return payload


class AssistantAPI:
    def __init__(self, gateway, *, native_factory=None, native_connectors=None):
        self.gateway = gateway
        self._temporary = None
        path = gateway.credentials.path
        if str(path) == ":memory:":
            self._temporary = tempfile.TemporaryDirectory(prefix="labops-mobile-")
            self.root = Path(self._temporary.name)
        else:
            self.root = path.parent / (path.name + ".assistant")
        self._lock = threading.RLock()
        self._chat = None
        self._monitor = None
        self._relay = None
        self._inbox = None
        self._stopping = threading.Event()
        self._native_wake = threading.Event()
        self._watcher = None
        self._reminder_error = None
        self._experiments = None
        self._training = None
        self._push = None
        self._native = None
        self._native_factory = native_factory or getattr(gateway, "native_factory", None)
        self._native_connectors = (
            native_connectors if native_connectors is not None
            else getattr(gateway, "native_connectors", None)
        )
        self._native_watcher = None
        self._native_error = None
        # Mount the host worker with the gateway so a server restart can
        # reconcile durable SENT rows even before the next phone request.
        self.start_native()

    @property
    def push(self):
        from .mobile_push import PushNotifications
        with self._lock:
            if self._push is None:
                self._push = PushNotifications(self.root)
            return self._push

    def _refresh_inbox(self, device):
        quiet_replies = ()
        if (self.root/"relay.sqlite3").is_file():
            deliveries = self.relay.deliveries(device)["items"]
            # Relay deliberately exposes only the mobile-safe projection and
            # does not copy connector internals into the phone response.  The
            # host still knows which exact target is the paired Codex app, so
            # use that narrow target boundary while reconciling replies.  A
            # missing/invalid binding yields no suppression rather than
            # accidentally muting another phone notification.
            try:
                from .mobile_native import AppBindingStore, NativeDeliveryError
                app_targets = {
                    binding["targetId"]
                    for binding in AppBindingStore(self.root).read()["bindings"]
                    if binding["deviceId"] == device and binding["connector"] == "codex_app"
                }
            except (NativeDeliveryError, OSError, TypeError, ValueError, KeyError):
                app_targets = set()
            quiet_replies = {
                item["requestId"] for item in deliveries
                if item.get("targetId") in app_targets
                and isinstance(item.get("state"), str)
                and item["state"].casefold() in {"review", "replied"}
            }
            self.inbox.sync_deliveries(device, deliveries, quiet_replies=quiet_replies)
        return self.inbox.items(device)

    def _push_updates(self):
        if not self.push.configured:
            return
        for device in self.gateway.credentials.active_assistant_devices():
            if self._stopping.is_set():
                return
            binding = self.push.status(device)
            if not binding["registered"]:
                continue
            inbox = self._refresh_inbox(device)
            page_request_ids = {
                item["runId"] for item in inbox["items"]
                if item["kind"] in {"agent_reply", "handoff_review"}
            }
            quiet_replies = self.inbox.quiet_replies(device, request_ids=page_request_ids)
            # Device pause suppresses system delivery only.  _refresh_inbox
            # above still reconciles relay state; the exact Codex-app request
            # route is separately quieted for system delivery, while training
            # and other handoff notices remain available through the inbox.
            if inbox.get("paused") is True:
                continue
            notices = []
            for item in inbox["items"]:
                if item["kind"] in {"agent_reply", "handoff_review"} and item["runId"] in quiet_replies:
                    continue
                since = binding.get("registeredAt")
                if item["readAt"] or (since and _created_before(item["createdAt"], since)):
                    continue
                notices.append({"noticeId":_notification_id(item["runId"],item["kind"],item["createdAt"]),"title":"Labops",
                                "body":"你有一条新的提醒，打开收件箱查看。"})
            if notices and self.gateway.credentials.device_active(device):
                self.push.dispatch(notices[:64],active=[device])

    @property
    def training(self):
        from .mobile_training import TrainingCoordinator
        relay = self.relay
        with self._lock:
            if self._training is None:
                self._training = TrainingCoordinator(self.root,relay,self.experiment_request,self.monitor_snapshot)
            return self._training

    def experiment_request(self, device, method, path, params, body):
        from .mobile_experiments import ExperimentError, ExperimentHTTP
        from .mobile_host import load_experiments
        with self._lock:
            if self._experiments is None:
                try:
                    self._experiments = load_experiments(self.root,self.gateway.business_path)
                except ExperimentError as exc:
                    raise ApiError(exc.status,exc.code) from None
        if self._experiments is None:
            if method == "GET" and not params and path in ("/templates","/queue"):
                return {"configured":False,**({"templates":[]} if path == "/templates" else {"items":[],"count":0})}
            raise ApiError(503,"training_host_not_configured")
        result = ExperimentHTTP(self._experiments).handle(device,method,"/mobile/v2/experiments"+path,params,body)
        if result.status != 200:
            raise ApiError(result.status,result.payload["error"])
        return result.payload

    @property
    def inbox(self):
        from .mobile_inbox import TrainingInbox
        with self._lock:
            if self._inbox is None:
                self._inbox = TrainingInbox(self.root)
            return self._inbox

    def start_reminders(self):
        with self._lock:
            if self._watcher is None and not self._stopping.is_set():
                self._watcher = threading.Thread(target=self._poll_reminders, name="labops-reminders", daemon=True)
                self._watcher.start()

    def _poll_reminders(self):
        from .mobile import MobileError
        while not self._stopping.is_set():
            try:
                if self.inbox.has_watches():
                    snapshot = self.monitor_snapshot({})
                    self.inbox.evaluate(snapshot, self.gateway.credentials.device_active)
                    if not snapshot.get("cache",{}).get("stale"):
                        self.inbox.dispatch_slowdowns(self.gateway.credentials.device_active,self.training.diagnose)
                self._push_updates()
                self._reminder_error = None
            except (ApiError, MobileError, sqlite3.Error, OSError):
                self._reminder_error = "reminder_refresh_failed"
            except Exception:
                # Keep the reminder thread alive: an unexpected defect in one
                # pass must not silently stop all later reminders.
                _LOG.exception("reminder pass failed")
                self._reminder_error = "reminder_refresh_failed"
            self._stopping.wait(10)

    def monitor_snapshot(self, params):
        from .mobile_monitor_http import MonitorHTTP
        from .mobile_monitor import MonitorError
        if self.gateway.business_path is None:
            raise ApiError(503, "monitor_unavailable")
        with self._lock:
            if self._monitor is None:
                self._monitor = MonitorHTTP(self.gateway.business_path)
        try:
            return self._monitor.snapshot(params)
        except MonitorError as exc:
            if exc.code in {"invalid_query", "invalid_history_window", "invalid_run_id"}:
                raise ApiError(400, exc.code) from None
            raise ApiError(503, "monitor_unavailable") from None

    def _private_monitor_runs(
        self, device: str, query_key: str,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Read the paired device's private run summaries under the DB lock.

        The v2 monitor worker intentionally remains public-only.  DeepSeek's
        observe tool gets this separate, credential-derived projection so the
        existing v1 private-run cleaning can be reused without widening the
        HTTP monitor route or exposing a raw run identity.
        """

        from .mobile import build_overview

        allowed_projects = set(self.gateway.credentials.assistant_run_projects(device))
        if allowed_projects:
            # ``build_overview`` is the existing private-run cleaning boundary;
            # the shared business connection must only be read while the
            # gateway lock is held, like the v1 overview path.
            with self.gateway._business_lock:
                rows = build_overview(
                    self.gateway.business, details=True, private_runs=True,
                )["runs"]
        else:
            rows = ()
        projected = [
            item for row in rows
            if row.get("privateFallback") is True
            and row.get("project") in allowed_projects
            if (item := _private_snapshot_row(row)) is not None
        ]
        matched = [
            item for item in projected
            if _monitor_query_matches(item, query_key, ("project", "experimentName"))
        ]
        # Keep the latest active observations prominent without changing the
        # source status of completed/failed historical rows.
        matched.sort(key=lambda item: item.get("status") != "running")
        visible = matched[:_PRIVATE_RUN_LIMIT]
        search = {
            "scope": "authorized_private_recent_window",
            "windowLimit": _PRIVATE_RUN_WINDOW_LIMIT,
            "matched": len(matched),
            "returned": len(visible),
            "limit": _PRIVATE_RUN_LIMIT,
        }
        return visible, search

    def _agent_monitor_snapshot(self, device: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        display_query, query_key = _normalise_monitor_query(arguments.get("query"))
        snapshot = self.monitor_snapshot({})
        public_candidates = [row for row in snapshot.get("runs", [])
                             if _monitor_query_matches(row, query_key)]
        public_runs = [
            {k: row[k] for k in ("runId", "project", "experimentName", "summary", "status", "progress", "eta")
             if k in row}
            for row in public_candidates[:_PRIVATE_RUN_LIMIT]
        ]
        private_runs, search = self._private_monitor_runs(device, query_key)
        host = snapshot.get("host", {})
        result = {
            "generatedAt": snapshot.get("generatedAt"),
            "stale": snapshot.get("cache", {}).get("stale"),
            "runs": public_runs,
            "privateRuns": private_runs,
            "queueCount": snapshot.get("queue", {}).get("count"),
            "cpu": host.get("cpu"),
            "memory": host.get("memory"),
            "gpu": [
                {k: value for k, value in gpu.items()
                 if k in ("utilizationPct", "memoryUsedMiB", "memoryTotalMiB", "occupancy")}
                for gpu in host.get("gpu", [])
            ][:8],
            "evidence": snapshot.get("evidence", [])[:6],
        }
        if display_query:
            result["search"] = search
        return result

    @property
    def relay(self):
        from .mobile_relay import Relay
        with self._lock:
            if self._relay is None:
                self._relay = Relay(self.root)
            return self._relay

    @property
    def native(self):
        """Host-owned native worker; mobile routes never construct bindings."""

        from .mobile_native import NativeDelivery
        with self._lock:
            if self._native is None:
                factory = self._native_factory or NativeDelivery
                self._native = factory(
                    self.root,
                    relay=self.relay,
                    business_path=self.gateway.business_path,
                    connectors=self._native_connectors,
                )
            return self._native

    def start_native(self):
        """Start exactly one host worker for the gateway lifetime."""

        with self._lock:
            if self._native_watcher is None and not self._stopping.is_set():
                self.native
                self._native_watcher = threading.Thread(
                    target=self._poll_native, name="labops-native-delivery", daemon=True,
                )
                self._native_watcher.start()

    def _poll_native(self):
        from .mobile_native import NativeDeliveryError
        from .mobile_chat import ChatError
        from .errors import ValidationError
        while not self._stopping.is_set():
            self._native_wake.clear()
            delay = 15.0
            try:
                items = self.native.pump(limit=8)
                if any(item.get("requestId") for item in items) or self.relay.has_outstanding_native_receipts():
                    delay = 1.0
                for item in items:
                    if item.get("state") == "REPLIED" and self.gateway.business_path is not None:
                        from .mobile_app_delivery import record_phone_receipt
                        with self.gateway._business_lock:
                            record_phone_receipt(self.gateway.business, item["requestId"])
                self._native_error = None
            except (NativeDeliveryError, ApiError, ChatError, ValidationError, sqlite3.Error, OSError):
                self._native_error = "native_refresh_failed"
            except Exception:
                _LOG.exception("native delivery pass failed")
                self._native_error = "native_refresh_failed"
            if not self._stopping.is_set():
                self._native_wake.wait(delay)

    def close(self):
        self._stopping.set()
        self._native_wake.set()
        # Both pollers wait on the stop event; bound the join so a pass stuck
        # in I/O cannot hang gateway shutdown (the threads are daemons).
        if self._watcher is not None:
            self._watcher.join(timeout=_THREAD_JOIN_SECONDS)
        if self._native_watcher is not None:
            self._native_watcher.join(timeout=_THREAD_JOIN_SECONDS)
        if self._native is not None:
            self._native.close()
        if self._chat is not None:
            self._chat.close()
        if self._monitor is not None:
            self._monitor.close()
        if self._experiments is not None:
            self._experiments.close()
            self._experiments.grants.close()
        if self._push is not None:
            self._push.close()
        if self._temporary is not None:
            self._temporary.cleanup()

    def handle(self, device, method, uri, body):
        parts = urlsplit(uri)
        if parts.fragment or not parts.path.startswith("/mobile/v2/"):
            raise ApiError(400, "invalid_request")
        path = parts.path.removeprefix("/mobile/v2")
        try:
            pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
        except ValueError:
            raise ApiError(400, "invalid_query") from None
        params = dict(pairs)
        if len(params) != len(pairs) or (method == "POST" and params):
            raise ApiError(400, "invalid_query")
        if method == "GET" and not params:
            if path == "/inbox":
                return {**self._refresh_inbox(device), "refreshError": self._reminder_error}
            if path == "/push/status":
                return _push_http_response(self.push.status(device))
            if path == "/targets":
                return self.relay.targets(device)
        if method == "GET" and path == "/deliveries":
            if set(params) - {"requestId"}:
                raise ApiError(400, "invalid_query")
            return self.relay.deliveries(device, params.get("requestId"))
        if method == "GET" and path == "/inbox/deep-link":
            # The Want data carries only a random, device-bound handle.  Do
            # not echo it or distinguish expired, revoked, and cross-device
            # failures: all of them safely open the ordinary inbox.
            handle_keys = [key for key in ("link", "token", "opaque") if key in params]
            if (set(params) - {"link", "token", "opaque"} or len(handle_keys) != 1
                    or not isinstance(params[handle_keys[0]], str)):
                return {"state": "fallback", "fallback": "inbox", "reason": "unavailable"}
            notification_id = self.push.resolve_deep_link(device, params[handle_keys[0]])
            item = self.inbox.resolve_notification(device, notification_id) if notification_id else None
            if item is None:
                return {"state": "fallback", "fallback": "inbox", "reason": "unavailable"}
            return {"state": "resolved", "target": "inbox", "item": item}
        if method == "POST":
            if path == "/push/register":
                if set(body) != {"token"} or not isinstance(body["token"],str) or not body["token"]:
                    raise ApiError(400,"invalid_push_token")
                if not self.push.enabled:
                    raise ApiError(503, "push_not_configured")
                result = self.push.register(device,{"pushToken":body["token"]})
                self.start_reminders()
                return _push_http_response(self.push.status(device), result)
            if path == "/push/unregister":
                result = self.push.unregister(device)
                return _push_http_response(self.push.status(device), result)
            if path == "/jobs/request":
                return self.training.request(device,body)
            if path == "/jobs/diagnose":
                if str(body.get("requestId","")).startswith(("ds_","train_","fwd_")):
                    raise ApiError(400,"reserved_request_id")
                return self.training.diagnose(device,body)
            if path == "/inbox/watch":
                result = self.inbox.subscribe(device, body)
                self.start_reminders()
                return result
            if path == "/inbox/pause":
                if set(body) != {"until"} or (body["until"] is not None and not isinstance(body["until"], str)):
                    raise ApiError(400, "invalid_pause_until")
                return self.inbox.pause_until(device, body["until"])
            if path == "/inbox/read":
                result = self.inbox.mark_read(device, body)
                if self.push.configured:
                    self.push.mark_read(device,_notification_id(body["runId"],body["kind"],result["createdAt"]))
                return result
            if path == "/targets/register":
                return self.relay.register(device, body)
            if path in ("/targets/grant", "/targets/revoke"):
                target = body.get("targetId")
                if not isinstance(target, str):
                    raise ApiError(400, "invalid_target")
                return self.relay.grant(device, target, revoke=path.endswith("/revoke"),
                                        allow_auto=body.get("allowAuto", False))
            if path == "/deliveries/send":
                if str(body.get("requestId","")).startswith(("ds_","train_","fwd_")):
                    raise ApiError(400,"reserved_request_id")
                return self._send_handoff(device, body)
            if path in ("/deliveries/approve", "/deliveries/cancel"):
                decision = self.relay.decide(device, body.get("requestId"), cancel=path.endswith("/cancel"))
                self._native_wake.set()
                return decision
        if path.startswith("/chat/") or (path == "/models" and method == "GET"):
            from .mobile_chat_http import ChatHTTP, ChatHTTPError
            with self._lock:
                if self._chat is None:
                    self._chat = ChatHTTP(self.root, tool_handler=self.agent_tool,
                                          handoff_statuses=self._chat_handoff_statuses)
            try:
                return self._chat.handle(device, method, path, params, body)
            except ChatHTTPError as exc:
                raise ApiError(exc.status, exc.code) from None
        if path == "/monitor" and method == "GET":
            return self.monitor_snapshot(params)
        if path.startswith("/experiments/"):
            op = path.removeprefix("/experiments")
            if op == "/start" and method == "POST":
                if set(body) - {"queueId","requestId","fallback"}:
                    raise ApiError(400,"invalid_job_request")
                return self.training.request(device,{"queueId":body.get("queueId"),"requestId":body.get("requestId"),
                                                     "allowFallback":body.get("fallback",False)})
            return self.experiment_request(device,method,op,params,body)
        raise ApiError(404, "not_found")

    def _send_handoff(self, device, body, *, automatic=False):
        result = self.relay.send(device, body, automatic=automatic)
        if result["state"] == "pending":
            self._native_wake.set()
        return result

    def _chat_handoff_statuses(self, device, origins):
        statuses = self.relay.chat_handoff_statuses(device, origins)
        # A gateway can stop between recording the desktop receipt and publishing
        # the chat message. Recover that exact completed turn on the next read.
        from .mobile_app_delivery import record_phone_receipt
        from .errors import ValidationError
        unpublished = {item.delivery_request_id: item for item in origins if not item.reply_message_id}
        for status in statuses:
            item = unpublished.get(status["requestId"])
            if (item is None or status["state"] != "replied" or status["targetKind"] != "codex"
                    or self.gateway.business_path is None):
                continue
            try:
                with self.gateway._business_lock:
                    saved = record_phone_receipt(self.gateway.business, item.delivery_request_id,
                                                 device_id=device, target_id=item.target_id)
            except ValidationError:
                continue  # A revoked grant cannot publish its reply.
            if saved.get("replyMessageId"):
                status["replyMessageId"] = saved["replyMessageId"]
        return statuses

    def agent_tool(self, device, name, arguments, request_id):
        if not self.gateway.credentials.device_active(device):
            raise ApiError(403, "device_revoked")
        op_id = "ds_" + hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:48]
        if name == "training_queue" and not arguments:
            templates = self.experiment_request(device,"GET","/templates",{},{}).get("templates",[])
            jobs = self.experiment_request(device,"GET","/queue",{},{}).get("items",[])
            return {"templates":templates[:12],"jobs":[{k: j[k] for k in ("queueId","repoId","templateId","status")}
                                                       for j in jobs[:16]]}
        if name == "stage_training":
            return self.experiment_request(device,"POST","/enqueue",{},{**arguments,"requestId":op_id})
        if name == "request_training":
            return _with_delivery_status(
                self.training.request(device,{**arguments,"requestId":op_id},automatic=True)
            )
        if name == "diagnose_training":
            return _with_delivery_status(
                self.training.diagnose(device,{**arguments,"requestId":op_id},automatic=True)
            )
        if name == "list_targets" and not arguments:
            return {"items": [{"targetId": t["targetId"], "kind": t["kind"], "alias": t["alias"],
                               "allowAuto": t["allowAuto"] and not t["viewOnly"], "viewOnly": t["viewOnly"]}
                              for t in self.relay.targets(device)["items"] if t["granted"]][:50]}
        if name == "list_threads" and not set(arguments) - {"query", "kind", "limit", "offset"}:
            from .mobile_threads import list_threads
            return list_threads(
                self, device, query=arguments.get("query", ""), kind=arguments.get("kind"),
                limit=arguments.get("limit", 12), offset=arguments.get("offset", 0),
            )
        if name == "query_threads" and not set(arguments) - {"query", "kind", "targetId", "limit", "offset"}:
            from .mobile_threads import query_threads
            return query_threads(
                self, device, query=arguments.get("query", ""), target_id=arguments.get("targetId"),
                kind=arguments.get("kind"),
                limit=arguments.get("limit", 6), offset=arguments.get("offset", 0),
            )
        if name == "handoff_inbox":
            request_filter = arguments.get("requestId") if arguments else None
            deliveries = self.relay.deliveries(device, request_filter)
            items = []
            for row in deliveries.get("items", [])[:1 if request_filter else 12]:
                item = {k: row[k] for k in ("requestId", "targetId", "state", "sourceTargetId", "parentRequestId")
                        if k in row}
                state = row.get("state")
                item["status"] = _DELIVERY_STATUS.get(state, "unknown")
                if isinstance(row.get("updatedAt"), str):
                    item["updatedAt"] = row["updatedAt"]
                item["reply"] = row.get("reply", "")
                if not isinstance(item["reply"], str):
                    item["reply"] = ""
                item["reply"] = item["reply"][:800]
                items.append(item)
            return {"items": items}
        if name == "watch_run":
            run_id = arguments.get("runId")
            enabled = arguments.get("enabled", True)
            if enabled:
                # ``monitor_snapshot`` is backed by the public-run allowlist;
                # requiring one match prevents a private or ambiguous run ID
                # from becoming a reminder subscription visible to DS.
                snapshot = self.monitor_snapshot({"runId": run_id})
                runs = snapshot.get("runs", []) if isinstance(snapshot, dict) else []
                if not isinstance(runs, list) or not runs:
                    raise ApiError(404, "run_not_found")
                if len(runs) != 1:
                    raise ApiError(409, "ambiguous_run_id")
                if runs[0].get("runId") != run_id:
                    raise ApiError(404, "run_not_found")
            watch = {"runId": run_id, "enabled": enabled}
            for key in ("minutesBefore", "deadline"):
                if key in arguments:
                    watch[key] = arguments[key]
            result = self.inbox.subscribe(device, watch)
            self.start_reminders()
            return result
        if name == "monitor_snapshot":
            return self._agent_monitor_snapshot(device, arguments)
        if name == "send_handoff" and set(arguments) == {"targetId", "text"}:
            try:
                result = self._send_handoff(device, {**arguments, "requestId": op_id}, automatic=True)
            except ApiError as exc:
                if exc.code != "target_view_only":
                    raise
                return {"state": "view_only", "status": "view_only", "targetId": arguments["targetId"],
                        "hint": "当前只显示投递状态和已有回复。"}
            return _with_delivery_status(result) | {"targetId": arguments["targetId"]}
        raise ApiError(400, "invalid_tool_call")
