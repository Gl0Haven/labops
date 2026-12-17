"""Host-scoped Relay handoffs to the official Codex desktop message tool."""

from contextlib import closing
import hashlib
import re
import sqlite3
from pathlib import Path

from . import codex_delivery
from .errors import ValidationError
from .mobile import CredentialStore, _timestamp
from .mobile_native import AppBindingStore, NativeDeliveryError


def phone_reply_text(reply):
    from .mobile_threads import _display
    if not _display(reply):
        return "回复含受保护内容，请在电脑原对话查看。" if reply else ""
    lines = [_display(line) for line in reply.splitlines()]
    # Keep Markdown tables and paragraphs; redacted link destinations are unusable on the phone.
    return re.sub(r"\[([^\]\n]+)\]\(\s*/*\[位置已省略\]\)", r"\1", "\n".join(lines))


def _open(path, *, writable=False):
    mode = "rw" if writable else "ro"
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def _active(root, device):
    with _open(root.parent / "mobile-credentials.db") as credentials:
        return CredentialStore.is_active_at(credentials, device, _timestamp())


def _grant_stamp(root, binding, request_id, *, allow_view_only=False):
    """Check live mobile consent and the exact Relay reservation before release."""
    from .mobile_relay import _view_only_enabled

    if not _active(root, binding["deviceId"]):
        raise ValidationError("device_revoked")
    with _open(root / "relay.sqlite3") as relay:
        if (_view_only_enabled(relay, binding["deviceId"], binding["targetId"])
                and not allow_view_only):
            raise ValidationError("target_view_only")
        row = relay.execute(
            "SELECT t.secret_hash FROM targets t JOIN native_deliveries n ON n.target=t.id AND n.owner=t.owner "
            "WHERE t.owner=? AND t.id=? AND t.kind='codex' AND t.thread=? AND t.secret_hash IS NOT NULL "
            "AND n.request_id=? AND n.state IN ('SENDING','SENT','UNKNOWN','REPLIED')",
            (binding["deviceId"], binding["targetId"], binding["threadId"], request_id),
        ).fetchone()
    if not row:
        raise ValidationError("mobile_app_grant_required")
    return hashlib.sha256(row[0].encode("ascii")).hexdigest()


def validate_host_binding(business, root, binding, device_active=None):
    if not business or root != business.resolve().parent / "mobile-credentials.db.assistant":
        raise NativeDeliveryError("mobile_app_local_store_required")
    try:
        active = device_active(binding["deviceId"]) if device_active else _active(root, binding["deviceId"])
        if not active:
            raise NativeDeliveryError("device_revoked", status=403)
        with _open(business) as conn:
            codex_delivery._validate_target(conn, binding["threadId"], binding["repoId"])
    except ValidationError as exc:
        raise NativeDeliveryError(str(exc)) from None
    except sqlite3.Error:
        raise NativeDeliveryError("mobile_app_store_unavailable", status=503) from None


def _service_root(conn):
    main = next(entry[2] for entry in conn.execute("PRAGMA database_list") if entry[1] == "main")
    if not main:
        raise ValidationError("mobile_app_local_store_required")
    return Path(main), Path(main).parent / "mobile-credentials.db.assistant"


def authorize_claim(conn, row, source):
    _, root = _service_root(conn)
    try:
        for binding in AppBindingStore(root).read()["bindings"]:
            if (binding["connector"] == "codex_app" and binding["deviceId"] == source["deviceId"]
                    and binding["targetId"] == source["targetId"] and binding["threadId"] == row["target"]
                    and binding["repoId"] == row["repo_id"]):
                if _grant_stamp(root, binding, row["request_id"], allow_view_only=row["state"] != "PENDING") == source["grantStamp"]:
                    return
    except (sqlite3.Error, NativeDeliveryError) as exc:
        raise ValidationError("mobile_app_grant_unavailable") from exc
    raise ValidationError("mobile_app_grant_required")


def stage_requested_message(conn, request_id, thread):
    """Allow a Codex-side pickup even before the gateway's next polling cycle."""
    from .mobile_native import NativeDelivery
    from .desktop_codex import normalize_thread_target
    try:
        business, root = _service_root(conn)
    except ValidationError:
        return  # An in-memory business database has no paired mobile gateway.
    candidates = [b for b in AppBindingStore(root).read()["bindings"]
                  if b["connector"] == "codex_app" and b["threadId"] == normalize_thread_target(thread)]
    if not candidates:
        return
    with closing(NativeDelivery(root, business_path=business)) as worker:
        matches = [b for b in candidates if any(
            item["targetId"] == b["targetId"] and item["state"] == "pending"
            for item in worker.relay.deliveries(b["deviceId"], request_id)["items"])]
        if len(matches) == 1:
            worker._pump_binding(matches[0], request_id=request_id)


def record_phone_receipt(conn, request_id, *, device_id=None, target_id=None):
    """Reconcile one claimed handoff and append its reply to the originating phone chat."""
    from .mobile_native import NativeDelivery
    from .mobile_chat_http import materialize_handoff_reply
    from .mobile_inbox import TrainingInbox
    source = codex_delivery.mobile_source(conn, request_id)
    if source is None:
        return {"state": "unavailable"}
    if ((device_id is not None and source["deviceId"] != device_id)
            or (target_id is not None and source["targetId"] != target_id)):
        raise ValidationError("mobile_app_grant_required")
    business, root = _service_root(conn)
    with closing(NativeDelivery(root, business_path=business)) as worker:
        binding = next((b for b in worker.app_store.read()["bindings"]
                        if b["deviceId"] == source["deviceId"] and b["targetId"] == source["targetId"]), None)
        if binding is None:
            return {"state": "unbound"}
        result = worker.status(source["deviceId"], request_id)
        if result["state"] != "REPLIED":
            return {"state": result["state"]}
        row = codex_delivery._require_row(conn, request_id)
        authorize_claim(conn, row, codex_delivery._mobile_source_record(conn, request_id, strict=True))
        observed = codex_delivery.mobile_status(conn, request_id=request_id, target=binding["threadId"],
                                                repo_id=binding["repoId"], device_id=binding["deviceId"],
                                                target_id=binding["targetId"])
        if (observed.get("evidence") != "exact_marker" or observed.get("phase") != "completed"
                or not isinstance(observed.get("reply"), str) or not observed["reply"].strip()):
            return {"state": "REPLIED", "chatPublished": False, "reason": "awaiting_verified_reply"}
        reply = phone_reply_text(observed["reply"])
        # The Codex-app route already publishes the verified reply into the
        # originating provider conversation.  Keep a durable, exact
        # device/request marker so the generic inbox refresh cannot turn the
        # same reply into a second inbox reminder and system push.  Training
        # notices and other mobile targets remain on their normal path.
        TrainingInbox(root).suppress_system_notification(binding["deviceId"], request_id)
        saved = materialize_handoff_reply(root, device_id=binding["deviceId"], delivery_request_id=request_id,
                                          target_id=binding["targetId"], reply=reply, relay_scope=result)
        published = {"state": "REPLIED", "chatPublished": saved["materialized"]}
        if saved["materialized"]:
            published["replyMessageId"] = saved["messageId"]
        return published


class AppConnector:
    def __init__(self, business_path, root):
        self.business_path = business_path
        self.root = root

    @staticmethod
    def _route(binding, item):
        return dict(request_id=item["requestId"], target=binding["threadId"], repo_id=binding["repoId"],
                    target_id=binding["targetId"], device_id=binding["deviceId"])

    def send(self, binding, item):
        if self.business_path is None:
            return {"state": "FAILED", "error": "business_db_unavailable"}
        try:
            stamp = _grant_stamp(self.root, binding, item["requestId"])
            with _open(self.business_path, writable=True) as conn:
                codex_delivery.enqueue_mobile(conn, **self._route(binding, item), prompt=item["text"], grant_stamp=stamp)
        except ValidationError as exc:
            return {"state": "FAILED", "error": str(exc)}
        return {"state": "SENDING", "transport": "codex_app", "receipt": {"state": "PENDING"}}

    def status(self, binding, item):
        with _open(self.business_path) as conn:
            try:
                result = codex_delivery.mobile_status(conn, **self._route(binding, item))
            except ValidationError as exc:
                return {"state": "FAILED", "error": str(exc)}
        state = result["state"]
        if state in ("FAILED", "CANCELLED"):
            return {"state": state, "error": "codex_app_" + state.lower()}
        view = {"state": {"ACCEPTED": "SENT", "UNKNOWN": "UNKNOWN"}.get(state, "SENDING"),
                "transport": "codex_app", "phase": result.get("phase")}
        if view["phase"] == "completed":
            if not isinstance(result.get("reply"), str):
                view.pop("phase")
            else:
                view["reply"] = phone_reply_text(result["reply"])
        return view
