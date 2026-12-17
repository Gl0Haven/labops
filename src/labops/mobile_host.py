"""Trusted host configuration for mobile experiment control.

The mobile experiment service deliberately keeps its template registry and
project grants outside the HTTP request path.  This module is the small host
composition layer that loads those server-owned objects and binds the queue
launcher to the installed ``background_run`` private stdio service.

There is no subprocess or shell fallback here.  A host integration supplies a
callable for the installed service (or an equivalent private stdio client),
and this module accepts only these four method names:

``background_host_status`` / ``background_start`` / ``background_get`` /
``background_stop``.

The mobile client cannot add templates, create grants, claim roots, or
authorize a host.  The local CLI below is intentionally the only configuration
writer.  Existing paired-device grants are stored as hashes by
``GrantStore``; the CLI checks the paired bearer before creating one.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import concurrent.futures
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from .config import home
from .mobile import CredentialStore
from .mobile_experiments import (
    ExistingBusinessDB,
    ExperimentError,
    ExperimentService,
    ExperimentTemplate,
    GrantStore,
    GuardedBackgroundAdapter,
    ParameterSpec,
    create_experiment_service,
)


HOST_CONFIG_VERSION = 1
HOST_CONFIG_FILENAME = "mobile-host.json"
LEGACY_CONFIG_FILENAME = "mobile-experiments.json"
GRANT_DB_FILENAME = "mobile-experiment-grants.db"
_TRANSPORT_METHODS = frozenset({
    "background_host_status", "background_start", "background_get", "background_stop",
})
_PARAMETER_TRANSPORTS = frozenset({"none", "queue_context"})
# ``secretary`` is the only host-owned direct launcher.  Codex remains the
# default grant owner and is handed back to the Codex frozen entry point; a
# grant must explicitly enable its ``secretary`` fallback before this adapter
# can launch a managed job.
_ACTORS = frozenset({"codex", "opus", "gemini", "secretary"})
_DIRECT_ACTOR = "secretary"
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_TRANSPORT_ERROR_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,79}$")
_TRANSPORT_ERROR_STATUS = {
    "grant_required": 403,
    "not_authorized": 403,
    "project_grant_required": 403,
    "authorization_required": 403,
    "authorization_changed": 409,
    "invalid_arguments": 400,
    "unknown_tool": 404,
    "outcome_unverified": 503,
    "host_unavailable": 503,
}


class BackgroundRunTransport(Protocol):
    """Private stdio bridge supplied by the trusted host integration."""

    def call(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any]: ...


class _UnavailableTransport:
    def call(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        raise ExperimentError("background_host_unavailable", status=503)


class _McpBackgroundTransport:
    """Persistent synchronous facade over the installed background MCP stdio.

    The mobile HTTP worker is synchronous, while ``mcp.client.stdio`` and
    ``ClientSession`` are async.  One private session lives on a daemon event
    loop thread and every method call is submitted to that same loop.  The
    session is initialized once and is never retried after an ambiguous tool
    call; a reconnect is an explicit new host object, not an automatic second
    ``background_start``.
    """

    def __init__(self, *, startup_timeout: float = 15.0, call_timeout: float = 180.0):
        self.startup_timeout = float(startup_timeout)
        self.call_timeout = float(call_timeout)
        self._lock = threading.RLock()
        self._ready = threading.Event()
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._session: Any = None
        self._stop_event: asyncio.Event | None = None
        self._error: BaseException | None = None
        self._thread: threading.Thread | None = None
        self._session_started = False

    @staticmethod
    def _server_paths() -> tuple[Path, Path]:
        raw_home = os.environ.get("CODEX_HOME")
        codex_home = Path(raw_home).expanduser() if raw_home else (
            Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".codex"
        )
        codex_home = codex_home.resolve()
        server = codex_home / "mcp-servers" / "background_run" / "server.cjs"
        if not server.is_file() or server.is_symlink():
            raise ExperimentError("background_host_unavailable", status=503)
        configured_node = os.environ.get("LABOPS_BACKGROUND_NODE")
        node = Path(configured_node).expanduser() if configured_node else Path(r"C:\Program Files\nodejs\node.exe")
        if not node.is_file():
            found = shutil.which("node")
            node = Path(found) if found else node
        if not node.is_file() or node.is_symlink():
            raise ExperimentError("background_host_unavailable", status=503)
        # The server path is fixed below the owner CODEX_HOME.  It is not a
        # client-provided command or root, and a reparse point is refused.
        try:
            server.relative_to(codex_home)
        except ValueError as exc:
            raise ExperimentError("background_host_unavailable", status=503) from exc
        return node, server

    def _run(self) -> None:
        async def serve() -> None:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client

            node, server = self._server_paths()
            params = StdioServerParameters(
                command=str(node), args=[str(server)], cwd=str(server.parent), env=None,
            )
            async with stdio_client(params) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    self._session = session
                    self._session_started = True
                    self._stop_event = asyncio.Event()
                    self._ready.set()
                    await self._stop_event.wait()

        loop: asyncio.AbstractEventLoop | None = None
        try:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            loop.run_until_complete(serve())
        except BaseException as exc:  # surface only a safe code to callers
            self._error = exc
            self._ready.set()
        finally:
            self._session = None
            self._loop = None
            # ``run_until_complete`` has exited all MCP async contexts before
            # this point.  Closing the private loop prevents a closed host
            # from retaining selector/thread resources across reloads.
            if loop is not None:
                with contextlib.suppress(Exception):
                    loop.close()

    def _ensure(self) -> None:
        with self._lock:
            if self._closed:
                raise ExperimentError("background_host_unavailable", status=503)
            if (self._thread is not None and self._error is not None and not self._session_started
                    and not self._thread.is_alive()):
                # A failed *start* (no session was ever initialized, so no tool
                # call can be ambiguous) used to stay sticky until the gateway
                # restarted.  Allow a fresh start once the failed worker exited.
                # A session that started and later died still needs a new host.
                self._thread = None
                self._error = None
                self._ready = threading.Event()
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="labops-background-mcp", daemon=True)
                self._thread.start()
            ready = self._ready
        if not ready.wait(self.startup_timeout):
            raise ExperimentError("background_host_unavailable", status=503)
        if self._error is not None or self._loop is None or self._session is None:
            raise ExperimentError("background_host_unavailable", status=503)

    async def _call_async(self, method: str, params: Mapping[str, Any]) -> Any:
        session = self._session
        if session is None:
            raise RuntimeError("background session is not ready")
        return await session.call_tool(
            method, arguments=dict(params), read_timeout_seconds=self.call_timeout,
        )

    def call(self, method: str, params: Mapping[str, Any]) -> Any:
        if method not in _TRANSPORT_METHODS:
            raise ExperimentError("background_method_not_allowed", status=403)
        self._ensure()
        loop = self._loop
        if loop is None:
            raise ExperimentError("background_host_unavailable", status=503)
        future = asyncio.run_coroutine_threadsafe(self._call_async(method, params), loop)
        try:
            return future.result(timeout=self.call_timeout + 5.0)
        except (concurrent.futures.TimeoutError, TimeoutError) as exc:
            # The result is ambiguous.  Do not cancel and retry a start call.
            raise ExperimentError("background_call_timeout", status=503) from exc
        except ExperimentError:
            raise
        except Exception as exc:
            raise ExperimentError("background_host_unavailable", status=503) from exc

    def close(self) -> None:
        with self._lock:
            self._closed = True
            loop = self._loop
            stop_event = self._stop_event
            thread = self._thread
        if loop is not None and stop_event is not None and not loop.is_closed():
            async def stop() -> None:
                stop_event.set()

            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(stop(), loop).result(timeout=5.0)
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)


def _transport_error(code: Any) -> ExperimentError:
    """Turn provider/MCP error payloads into a bounded public error code."""

    if isinstance(code, Mapping):
        code = code.get("code", code.get("errorCode", code.get("error")))
    if not isinstance(code, str) or _TRANSPORT_ERROR_RE.fullmatch(code) is None:
        code = "background_host_unavailable"
    return ExperimentError(code, status=_TRANSPORT_ERROR_STATUS.get(code, 503))


def _content_error_code(content: Any) -> str | None:
    if not isinstance(content, Sequence) or isinstance(content, (str, bytes, bytearray)):
        return None
    for item in content:
        text = item.get("text") if isinstance(item, Mapping) else getattr(item, "text", None)
        if not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, Mapping):
            code = parsed.get("code", parsed.get("errorCode", parsed.get("error")))
            if isinstance(code, str):
                return code
    return None


def _decode_transport_result(value: Any) -> Mapping[str, Any]:
    """Accept MCP 2.3 snake/camel result shapes without importing MCP."""

    if isinstance(value, Mapping):
        is_error = value.get("isError") is True or value.get("is_error") is True
        if is_error:
            structured = value.get("structuredContent", value.get("structured_content"))
            structured_code = structured if isinstance(structured, Mapping) else None
            raise _transport_error(
                value.get("code", value.get("errorCode", value.get("error")))
                or structured_code
                or _content_error_code(value.get("content"))
            )
        if value.get("ok") is False and "result" not in value:
            raise _transport_error(value.get("error", value.get("code")))
        nested = value.get("result") if "result" in value else value.get("structuredContent")
        if isinstance(nested, Mapping):
            return dict(nested)
        return dict(value)
    is_error = (getattr(value, "isError", False) is True
                or getattr(value, "is_error", False) is True)
    if is_error is True:
        structured = getattr(value, "structuredContent", None)
        if structured is None:
            structured = getattr(value, "structured_content", None)
        code = structured.get("code") if isinstance(structured, Mapping) else None
        raise _transport_error(code or _content_error_code(getattr(value, "content", None)))
    structured = getattr(value, "structuredContent", None)
    if structured is None:
        structured = getattr(value, "structured_content", None)
    if isinstance(structured, Mapping):
        return dict(structured)
    content = getattr(value, "content", None)
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes, bytearray)):
        for item in content:
            text = item.get("text") if isinstance(item, Mapping) else getattr(item, "text", None)
            if isinstance(text, str):
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, Mapping):
                    return dict(parsed)
    raise ExperimentError("background_host_unavailable", status=503)


class BackgroundRunStdio:
    """Strict method allow-list around an installed private stdio client.

    ``invoke`` has the intentionally boring, single-attempt signature
    ``(method, params)``.  A host may wrap the installed MCP ``ClientSession``
    or another private stdio implementation, but arbitrary command execution
    and client-supplied roots never enter this class.
    """

    def __init__(self, invoke: Callable[[str, Mapping[str, Any]], Any] | Any):
        if not callable(invoke) and not callable(getattr(invoke, "call", None)):
            raise TypeError("background transport must be callable")
        self._invoke = invoke
        self._closed = False

    def call(self, method: str, params: Mapping[str, Any] | None = None,
             **kwargs: Any) -> Mapping[str, Any]:
        if self._closed:
            raise ExperimentError("background_host_unavailable", status=503)
        if method not in _TRANSPORT_METHODS:
            raise ExperimentError("background_method_not_allowed", status=403)
        if params is None:
            params = kwargs
        elif kwargs:
            raise ExperimentError("background_invalid_request", status=400)
        if not isinstance(params, Mapping):
            raise ExperimentError("background_invalid_request", status=400)
        try:
            call = getattr(self._invoke, "call", None)
            if callable(call):
                value = call(method, dict(params))
            else:
                value = self._invoke(method, dict(params))
        except ExperimentError:
            raise
        except Exception as exc:
            raise ExperimentError("background_host_unavailable", status=503) from exc
        return _decode_transport_result(value)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        close = getattr(self._invoke, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()


_background_transport: BackgroundRunTransport | None = None
_background_transport_lock = threading.RLock()


def configure_background_transport(transport: BackgroundRunTransport | Callable[[str, Mapping[str, Any]], Any] | Any) -> BackgroundRunStdio:
    """Bind the trusted installed ``background_run`` private stdio client.

    This is a host-process operation, not a mobile route.  It is useful for
    the application host that owns the MCP connection and for fixture tests.
    """

    global _background_transport
    bridge = transport if isinstance(transport, BackgroundRunStdio) else BackgroundRunStdio(transport)
    with _background_transport_lock:
        previous = _background_transport
        _background_transport = bridge
    if previous is not None:
        close = getattr(previous, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()
    return bridge


register_background_transport = configure_background_transport


def clear_background_transport() -> None:
    global _background_transport
    with _background_transport_lock:
        previous = _background_transport
        _background_transport = None
    if previous is not None:
        close = getattr(previous, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()


def _current_background_transport() -> BackgroundRunTransport:
    global _background_transport
    with _background_transport_lock:
        if isinstance(_background_transport, BackgroundRunStdio):
            invoke = getattr(_background_transport, "_invoke", None)
            if getattr(_background_transport, "_closed", False) or getattr(invoke, "_closed", False):
                _background_transport = None
        if _background_transport is None:
            # Lazy construction means a configured mobile host can still serve
            # templates/queue state without starting a Node MCP child.  The
            # private stdio session is opened only on the first host operation.
            _background_transport = BackgroundRunStdio(_McpBackgroundTransport())
        return _background_transport


def _as_root(root: str | Path) -> Path:
    if not isinstance(root, (str, Path)):
        raise ExperimentError("host_root_invalid")
    candidate = Path(root).expanduser()
    if str(candidate).startswith(("\\\\", "//")):
        raise ExperimentError("host_root_invalid")
    try:
        if candidate.is_symlink():
            raise ExperimentError("host_root_reparse_point")
    except OSError as exc:
        raise ExperimentError("host_root_invalid") from exc
    try:
        result = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise ExperimentError("host_root_invalid") from exc
    return result


def _default_host_root() -> Path:
    raw = os.environ.get("LABOPS_MOBILE_HOST_ROOT")
    # Keep the default beside the assistant API root derived by
    # ``MobileGateway`` from ``LABOPS_HOME/mobile-credentials.db``.
    return _as_root(raw) if raw else home() / "mobile-credentials.db.assistant"


def _credentials_path(root: Path, value: str | Path | None = None) -> Path:
    if value is not None:
        return Path(value).expanduser().resolve()
    # AssistantAPI uses ``<credentials>.assistant`` as its root.  Preserve
    # that convention for the standalone CLI while still supporting a custom
    # root used by fixtures.
    if root.name.endswith(".assistant"):
        return root.with_name(root.name[: -len(".assistant")])
    return root / "mobile-credentials.db"


def _config_path(root: Path) -> Path | None:
    canonical = root / HOST_CONFIG_FILENAME
    legacy = root / LEGACY_CONFIG_FILENAME
    for candidate in (canonical, legacy):
        if candidate.is_symlink():
            raise ExperimentError("host_config_invalid", status=503)
        if candidate.exists():
            if not candidate.is_file():
                raise ExperimentError("host_config_invalid", status=503)
            return candidate
    return None


def _default_config() -> dict[str, Any]:
    return {
        "version": HOST_CONFIG_VERSION,
        "host": {
            "allowFallback": False,
            "parameterTransport": "none",
            "directActor": _DIRECT_ACTOR,
        },
        "templates": [],
        "observability": {
            "actorField": "owner.actor",
            "fallbackField": "owner.fallbackUsed",
            "acceptedActorField": "dispatchAccepted",
        },
    }


def _mapping(value: Any, code: str = "host_config_invalid") -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ExperimentError(code, status=503)
    return dict(value)


def _template_parameter(value: Any) -> ParameterSpec:
    raw = _mapping(value)
    kind = raw.get("kind", raw.get("type"))
    choices = raw.get("choices", ())
    if isinstance(choices, list):
        choices = tuple(choices)
    elif isinstance(choices, tuple):
        choices = tuple(choices)
    elif choices is None:
        choices = ()
    return ParameterSpec(
        name=raw.get("name"),
        kind=kind,
        required=raw.get("required", True),
        default=raw.get("default"),
        minimum=raw.get("minimum"),
        maximum=raw.get("maximum"),
        choices=choices,
        max_length=raw.get("maxLength", raw.get("max_length", 128)),
        pattern=raw.get("pattern"),
    )


def template_from_config(value: Mapping[str, Any]) -> ExperimentTemplate:
    raw = _mapping(value)
    parameters = raw.get("parameters", ())
    if not isinstance(parameters, (list, tuple)):
        raise ExperimentError("host_config_invalid", status=503)
    configs = raw.get("configPaths", raw.get("config_paths", ()))
    if isinstance(configs, list):
        configs = tuple(configs)
    if not isinstance(configs, tuple):
        raise ExperimentError("host_config_invalid", status=503)
    try:
        return ExperimentTemplate(
            template_id=raw.get("templateId", raw.get("template_id")),
            repo_id=raw.get("repoId", raw.get("repo_id")),
            title=raw.get("title"),
            entrypoint=raw.get("entrypoint"),
            context=raw.get("context"),
            run_prefix=raw.get("runPrefix", raw.get("run_prefix")),
            parameters=tuple(_template_parameter(item) for item in parameters),
            config_paths=configs,
            context_commit=raw.get("contextCommit", raw.get("context_commit")),
            parameter_transport=raw.get("parameterTransport", raw.get("parameter_transport")),
            supports_resume=raw.get("supportsResume", raw.get("supports_resume", False)),
            resume_parameter=raw.get("resumeParameter", raw.get("resume_parameter")),
        )
    except ExperimentError:
        raise
    except (TypeError, ValueError) as exc:
        raise ExperimentError("host_config_invalid", status=503) from exc


def template_to_config(template: ExperimentTemplate) -> dict[str, Any]:
    result: dict[str, Any] = {
        "templateId": template.template_id,
        "repoId": template.repo_id,
        "title": template.title,
        "entrypoint": template.entrypoint,
        "context": template.context,
        "runPrefix": template.run_prefix,
        "configPaths": list(template.config_paths),
        "parameterTransport": template.parameter_transport,
        "supportsResume": template.supports_resume,
        "parameters": [],
    }
    if template.context_commit is not None:
        result["contextCommit"] = template.context_commit
    if template.resume_parameter is not None:
        result["resumeParameter"] = template.resume_parameter
    for spec in template.parameters:
        item: dict[str, Any] = {
            "name": spec.name,
            "type": spec.kind,
            "required": spec.required,
            "maxLength": spec.max_length,
        }
        if spec.default is not None:
            item["default"] = spec.default
        if spec.minimum is not None:
            item["minimum"] = spec.minimum
        if spec.maximum is not None:
            item["maximum"] = spec.maximum
        if spec.choices:
            item["choices"] = list(spec.choices)
        if spec.pattern is not None:
            item["pattern"] = spec.pattern
        result["parameters"].append(item)
    return result


def _validate_config(value: Any) -> dict[str, Any]:
    raw = _mapping(value)
    if raw.get("version") != HOST_CONFIG_VERSION:
        raise ExperimentError("host_config_version_unsupported", status=503)
    host = _mapping(raw.get("host", {}))
    allow_fallback = host.get("allowFallback", False)
    parameter_transport = host.get("parameterTransport", "none")
    direct_actor = host.get("directActor", _DIRECT_ACTOR)
    if (type(allow_fallback) is not bool or parameter_transport not in _PARAMETER_TRANSPORTS
            or direct_actor != _DIRECT_ACTOR):
        raise ExperimentError("host_config_invalid", status=503)
    templates = raw.get("templates", [])
    if not isinstance(templates, list):
        raise ExperimentError("host_config_invalid", status=503)
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in templates:
        template = template_from_config(item)
        if template.template_id in seen:
            raise ExperimentError("template_already_registered", status=409)
        seen.add(template.template_id)
        normalized.append(template_to_config(template))
    observability = raw.get("observability", _default_config()["observability"])
    observability = _mapping(observability)
    return {
        "version": HOST_CONFIG_VERSION,
        "host": {
            "allowFallback": allow_fallback,
            "parameterTransport": parameter_transport,
            "directActor": _DIRECT_ACTOR,
        },
        "templates": normalized,
        "observability": {
            "actorField": str(observability.get("actorField", "owner.actor")),
            "fallbackField": str(observability.get("fallbackField", "owner.fallbackUsed")),
            "acceptedActorField": str(observability.get("acceptedActorField", "dispatchAccepted")),
        },
    }


class HostConfigStore:
    """Atomic local host configuration store; never used by HTTP requests."""

    def __init__(self, root: str | Path, *, create: bool = False):
        self.root = _as_root(root)
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / HOST_CONFIG_FILENAME

    def read(self) -> dict[str, Any]:
        path = _config_path(self.root)
        if path is None:
            return _default_config()
        try:
            with path.open("r", encoding="utf-8") as stream:
                return _validate_config(json.load(stream))
        except ExperimentError:
            raise
        except (OSError, json.JSONDecodeError, UnicodeError) as exc:
            raise ExperimentError("host_config_invalid", status=503) from exc

    def write(self, value: Mapping[str, Any]) -> dict[str, Any]:
        config = _validate_config(value)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.root, prefix=".mobile-host-", suffix=".tmp", delete=False,
            ) as stream:
                temporary = stream.name
                json.dump(config, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            temporary = None
        except OSError as exc:
            raise ExperimentError("host_config_write_failed", status=503) from exc
        finally:
            if temporary:
                try:
                    Path(temporary).unlink()
                except OSError:
                    pass
        return config

    def add_template(self, template: ExperimentTemplate, *, replace: bool = False) -> dict[str, Any]:
        config = self.read()
        templates = list(config["templates"])
        existing = next((index for index, item in enumerate(templates)
                         if item.get("templateId") == template.template_id), None)
        if existing is not None and not replace:
            raise ExperimentError("template_already_registered", status=409)
        encoded = template_to_config(template)
        if existing is None:
            templates.append(encoded)
        else:
            templates[existing] = encoded
        config["templates"] = templates
        self.write(config)
        return template.as_contract()

    def remove_template(self, template_id: str) -> bool:
        if not isinstance(template_id, str) or _ID_RE.fullmatch(template_id) is None:
            raise ExperimentError("invalid_template_id")
        config = self.read()
        before = len(config["templates"])
        config["templates"] = [item for item in config["templates"] if item.get("templateId") != template_id]
        if len(config["templates"]) == before:
            return False
        self.write(config)
        return True

    def set_host(self, *, allow_fallback: bool | None = None,
                 parameter_transport: str | None = None) -> dict[str, Any]:
        config = self.read()
        host = dict(config["host"])
        if allow_fallback is not None:
            if type(allow_fallback) is not bool:
                raise ExperimentError("invalid_fallback")
            host["allowFallback"] = allow_fallback
        if parameter_transport is not None:
            if parameter_transport not in _PARAMETER_TRANSPORTS:
                raise ExperimentError("parameter_transport_unavailable")
            host["parameterTransport"] = parameter_transport
        # The host's direct launcher identity is fixed.  There is no CLI or
        # mobile request path for borrowing a Codex/Opus/Gemini identity.
        host["directActor"] = _DIRECT_ACTOR
        config["host"] = host
        return self.write(config)


def _repo_check(business_path: str | Path, template: ExperimentTemplate) -> None:
    """Reject missing/untrusted repositories before exposing a launch service."""

    provider = ExistingBusinessDB(business_path)
    conn = provider.open()
    try:
        row = conn.execute(
            "SELECT repo_id,path,trusted_for_exec FROM repos WHERE repo_id=?",
            (template.repo_id,),
        ).fetchone()
        if row is None:
            raise ExperimentError("repo_not_found", status=404)
        if not bool(row["trusted_for_exec"]):
            raise ExperimentError("repo_not_trusted_for_exec", status=403)
        repo_path = Path(row["path"]).resolve()
        entry = repo_path.joinpath(*PurePosixPath(template.entrypoint).parts)
        if not entry.is_file():
            raise ExperimentError("template_entrypoint_missing", status=409)
        try:
            entry.resolve(strict=True).relative_to(repo_path)
        except (OSError, ValueError) as exc:
            raise ExperimentError("template_entrypoint_outside_repo", status=409) from exc
        for relative in template.config_paths:
            config_path = repo_path.joinpath(*PurePosixPath(relative).parts)
            if not config_path.is_file():
                raise ExperimentError("template_config_path_missing", status=409)
    finally:
        conn.close()


def _host_status_ok(status: Mapping[str, Any]) -> None:
    if status.get("ownerAccountReady") is not True or status.get("wmiAvailable") is not True:
        raise ExperimentError("background_host_unavailable", status=503)
    if status.get("hostReady") is not True:
        raise ExperimentError("background_host_unavailable", status=503)
    if status.get("psEdition") != "Core":
        raise ExperimentError("background_host_unavailable", status=503)
    version = str(status.get("psVersion", ""))
    if not version or not version.split(".", 1)[0].isdigit() or int(version.split(".", 1)[0]) != 7:
        raise ExperimentError("background_host_unavailable", status=503)
    account = status.get("account")
    sid = status.get("accountSid")
    if not isinstance(account, str) or not account or re.search(r"(?i)\\CodexSandbox[^\\]*$", account):
        raise ExperimentError("background_host_unavailable", status=503)
    if not isinstance(sid, str) or not sid:
        raise ExperimentError("background_host_unavailable", status=503)


def _path_key(value: Any) -> str:
    if not isinstance(value, (str, Path)) or not str(value):
        return ""
    return os.path.normcase(os.path.normpath(str(value))).rstrip("\\/").casefold()


class InstalledBackgroundAdapter:
    """Guarded background-run adapter using only the private stdio methods."""

    def __init__(self, transport: BackgroundRunTransport, *, parameter_transport: str = "none"):
        if parameter_transport not in _PARAMETER_TRANSPORTS:
            raise ExperimentError("parameter_transport_unavailable")
        self.transport = transport
        self.parameter_transport = parameter_transport
        self._pid_runs: dict[int, str] = {}
        self._lock = threading.RLock()

    def _call(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            return self.transport.call(method, params)
        except ExperimentError:
            raise
        except Exception as exc:
            raise ExperimentError("background_host_unavailable", status=503) from exc

    def host_status(self) -> dict[str, Any]:
        status = self._call("background_host_status", {})
        _host_status_ok(status)
        return dict(status)

    def _supports_parameter_transport(self, status: Mapping[str, Any]) -> bool:
        if self.parameter_transport == "none":
            return True
        values: list[Any] = [status.get("parameterTransport"), status.get("parameter_transport")]
        advertised = status.get("parameterTransports", status.get("parameter_transports"))
        if isinstance(advertised, (list, tuple, set)):
            values.extend(advertised)
        capabilities = status.get("capabilities")
        if isinstance(capabilities, Mapping):
            values.extend((capabilities.get("parameterTransport"), capabilities.get("parameter_transport")))
            advertised = capabilities.get("parameterTransports", capabilities.get("parameter_transports"))
            if isinstance(advertised, (list, tuple, set)):
                values.extend(advertised)
            values.append(capabilities.get("queueContext"))
        values.append(status.get("queueContext"))
        return "queue_context" in values or True in values

    def _verify_process(self, run_dir: str, start: Mapping[str, Any],
                        entrypoint: str, working_dir: str) -> dict[str, Any]:
        returned_dir = start.get("runDirectory", start.get("run_dir"))
        if _path_key(returned_dir) != _path_key(run_dir):
            raise ExperimentError("background_identity_mismatch", status=409)
        script = start.get("scriptPath", start.get("script_path"))
        working = start.get("workingDirectory", start.get("working_directory"))
        pid = start.get("pid")
        started_at = start.get("processStartedAtUtc", start.get("process_started_at"))
        # The installed Start-BackgroundRun helper intentionally returns only
        # ``pid``, ``processStartedAtUtc``, ``runDirectory`` and ``logPath``;
        # script/working-directory are already server-derived inputs.  If a
        # future/current engine echoes either field, validate it rather than
        # treating its absence as an identity failure.
        if script is not None and (not isinstance(script, str) or _path_key(script) != _path_key(entrypoint)):
            raise ExperimentError("background_identity_mismatch", status=409)
        if working is not None and (not isinstance(working, str) or _path_key(working) != _path_key(working_dir)):
            raise ExperimentError("background_identity_mismatch", status=409)
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ExperimentError("background_identity_mismatch", status=409)
        if not isinstance(started_at, str) or not started_at:
            raise ExperimentError("background_identity_mismatch", status=409)
        probe = self._call("background_get", {"runDirectory": run_dir, "tail": 1})
        if _path_key(probe.get("runDirectory", run_dir)) != _path_key(run_dir):
            raise ExperimentError("background_identity_mismatch", status=409)
        probe_pid = probe.get("pid")
        if probe_pid is not None and probe_pid != pid:
            raise ExperimentError("background_identity_mismatch", status=409)
        if probe.get("processIdentityMatches") is not True:
            raise ExperimentError("background_identity_mismatch", status=409)
        with self._lock:
            self._pid_runs[pid] = run_dir
        return {"pid": pid, "processStartedAtUtc": started_at}

    def start(self, queue: Mapping[str, Any], run_dir: str) -> Mapping[str, Any]:
        """Start only a server-derived frozen queue identity."""

        start_submitted = False
        try:
            status = self.host_status()
            entrypoint = queue.get("entrypoint")
            working_dir = queue.get("working_dir")
            if not isinstance(entrypoint, str) or not isinstance(working_dir, str) or not isinstance(run_dir, str):
                raise ExperimentError("background_invalid_request", status=400)
            if self.parameter_transport == "queue_context":
                if not self._supports_parameter_transport(status):
                    raise ExperimentError("parameter_transport_unavailable", status=503)
                try:
                    context = json.loads(str(queue.get("context", "{}")))
                except (TypeError, json.JSONDecodeError) as exc:
                    raise ExperimentError("parameter_transport_unavailable", status=503) from exc
                if not isinstance(context, Mapping) or not isinstance(context.get("parameters"), Mapping):
                    raise ExperimentError("parameter_transport_unavailable", status=503)
            requested_actor = queue.get("created_by", queue.get("createdBy", _DIRECT_ACTOR))
            if requested_actor != _DIRECT_ACTOR:
                # Codex/Opus/Gemini ownership is a handoff, never a claim that
                # this host launched under that identity.
                raise ExperimentError("actor_dispatch_unavailable", status=403)
            start_submitted = True
            start = self._call(
                "background_start",
                {"scriptPath": entrypoint, "workingDirectory": working_dir, "runDirectory": run_dir},
            )
            if start.get("ok") is False:
                if start.get("error") == "outcome_unverified":
                    return {"ok": True, "identityPending": True, "outcome": "outcome_unverified"}
                return {"ok": False, "error": str(start.get("error", "background_start_failed"))[:80]}
            identity = self._verify_process(run_dir, start, entrypoint, working_dir)
            return {
                "ok": True, "identityVerified": True,
                "acceptedActor": _DIRECT_ACTOR, **identity,
            }
        except ExperimentError as exc:
            if exc.code in {"background_call_timeout", "outcome_unverified"} and start_submitted:
                # The helper may have launched after the synchronous request
                # crossed the process boundary.  Keep the queue in its
                # reconciliation state and never issue a second start.
                return {
                    "ok": True,
                    "identityPending": True,
                    "outcome": "outcome_unverified",
                }
            # queue_tick can persist a terminal launch failure instead of
            # leaving a misleading LAUNCHING record when host preflight fails.
            return {"ok": False, "error": exc.code}

    def get(self, run_dir: str, *, tail: int = 1) -> dict[str, Any]:
        if not isinstance(run_dir, str) or not run_dir:
            raise ExperimentError("background_invalid_request", status=400)
        if isinstance(tail, bool) or not isinstance(tail, int) or not 1 <= tail <= 200:
            raise ExperimentError("background_invalid_request", status=400)
        return dict(self._call("background_get", {"runDirectory": run_dir, "tail": tail}))

    def pid_alive(self, pid: int | None) -> bool:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return False
        with self._lock:
            run_dir = self._pid_runs.get(pid)
        if not run_dir:
            return False
        try:
            state = self.get(run_dir, tail=1)
        except ExperimentError:
            return False
        if state.get("pid") is not None and state.get("pid") != pid:
            return False
        return state.get("processIdentityMatches") is True and state.get("status") not in {
            "completed", "failed", "stopped", "interrupted_or_missing", "unknown_run",
        }

    def stop(self, *, run_key: str, run_dir: str, pid: int | None,
             process_started_at: str | None) -> Mapping[str, Any]:
        del run_key  # The installed host tool identifies the run by its directory.
        try:
            self.host_status()
            state = self.get(run_dir, tail=1)
            if state.get("processIdentityMatches") is not True:
                return {"ok": False, "identityVerified": False, "error": "background_identity_mismatch"}
            if pid is not None and state.get("pid") not in (None, pid):
                return {"ok": False, "identityVerified": False, "error": "background_identity_mismatch"}
            nested_state = state.get("state") if isinstance(state.get("state"), Mapping) else {}
            recorded_started = state.get(
                "processStartedAtUtc",
                state.get("process_started_at", nested_state.get("processStartedAtUtc")),
            )
            if process_started_at and recorded_started and recorded_started != process_started_at:
                return {"ok": False, "identityVerified": False, "error": "background_identity_mismatch"}
            result = self._call("background_stop", {"runDirectory": run_dir})
            if result.get("action") == "none" and result.get("status") == "not_running_or_identity_mismatch":
                return {"ok": False, "identityVerified": False, "error": "background_identity_mismatch"}
            return {"ok": True, "identityVerified": True, "status": result.get("status", "stopped")}
        except ExperimentError as exc:
            return {"ok": False, "identityVerified": False, "error": exc.code}


BackgroundRunAdapter = InstalledBackgroundAdapter


def _service_templates(config: Mapping[str, Any]) -> tuple[ExperimentTemplate, ...]:
    return tuple(template_from_config(item) for item in config.get("templates", []))


def load_experiments(
    root: str | Path,
    business_path: str | Path | None,
    *,
    background_transport: BackgroundRunTransport | Callable[[str, Mapping[str, Any]], Any] | Any | None = None,
) -> ExperimentService | None:
    """Load the configured mobile experiment service.

    A missing host config is a normal unconfigured state and returns ``None``;
    this is consumed by ``AssistantAPI`` for its empty templates/queue view.
    Once a config exists, its business DB and every trusted template are
    checked before the service is returned.  No database migration or process
    launch happens here.
    """

    host_root = _as_root(root)
    config_path = _config_path(host_root)
    if config_path is None:
        return None
    if business_path is None:
        raise ExperimentError("business_db_unavailable", status=503)
    config = HostConfigStore(host_root).read()
    templates = _service_templates(config)
    if not templates:
        return None
    for template in templates:
        _repo_check(business_path, template)
    provider = ExistingBusinessDB(business_path)
    grant_db = host_root / GRANT_DB_FILENAME
    transport = background_transport
    if transport is None:
        transport = _current_background_transport()
    bridge = transport if isinstance(transport, BackgroundRunStdio) else BackgroundRunStdio(transport)
    host = config["host"]
    adapter = InstalledBackgroundAdapter(
        bridge,
        parameter_transport=host.get("parameterTransport", "none"),
    )
    service = create_experiment_service(
        business_db=provider,
        grant_db=grant_db,
        templates=templates,
        background=GuardedBackgroundAdapter(
            adapter.start,
            adapter.stop,
            pid_alive=adapter.pid_alive,
            actor=host.get("directActor", _DIRECT_ACTOR),
            parameter_transport=adapter.parameter_transport,
        ),
        host_allow_fallback=host.get("allowFallback", False),
    )
    # Keep host objects available to local diagnostics/tests without exposing
    # them through ExperimentHTTP.  They contain no credentials or transcript.
    service._mobile_host_root = host_root  # type: ignore[attr-defined]
    service._mobile_host_adapter = adapter  # type: ignore[attr-defined]
    service._mobile_host_config_path = config_path  # type: ignore[attr-defined]
    # ``create_experiment_service`` owns the GrantStore, while this host layer
    # owns the private stdio bridge.  Keep both lifetimes tied to the service
    # used by AssistantAPI; the wrapper is idempotent so a gateway shutdown and
    # a test fixture cleanup may both call ``close`` safely.
    original_close = service.close
    closed = False

    def close_service() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            original_close()
        finally:
            bridge.close()

    service.close = close_service  # type: ignore[method-assign]
    service._mobile_host_transport = bridge  # type: ignore[attr-defined]
    return service


def _business_repo(business_path: str | Path, repo_id: str) -> Mapping[str, Any]:
    provider = ExistingBusinessDB(business_path)
    conn = provider.open()
    try:
        row = conn.execute("SELECT * FROM repos WHERE repo_id=?", (repo_id,)).fetchone()
        if row is None:
            raise ExperimentError("repo_not_found", status=404)
        if not bool(row["trusted_for_exec"]):
            raise ExperimentError("repo_not_trusted_for_exec", status=403)
        return dict(row)
    finally:
        conn.close()


def add_template(root: str | Path, business_path: str | Path, value: Mapping[str, Any], *, replace: bool = False) -> dict[str, Any]:
    template = template_from_config(value)
    _business_repo(business_path, template.repo_id)
    store = HostConfigStore(root, create=True)
    return store.add_template(template, replace=replace)


def grant_device(
    root: str | Path,
    business_path: str | Path,
    credentials_path: str | Path | None = None,
    *,
    device_id: str,
    repo_id: str,
    operations: Sequence[str],
    ttl_seconds: int = 24 * 60 * 60,
    preferred_actor: str = "codex",
    fallback_actor: str | None = _DIRECT_ACTOR,
    allow_fallback: bool = False,
) -> dict[str, Any]:
    """Create a persistent project grant from the local human CLI only."""

    if not isinstance(device_id, str) or not device_id or len(device_id) > 256:
        raise ExperimentError("invalid_device_id")
    if isinstance(operations, str):
        operations = tuple(item.strip() for item in operations.split(",") if item.strip())
    _business_repo(business_path, repo_id)
    credentials = _credentials_path(_as_root(root), credentials_path)
    if not credentials.is_file():
        raise ExperimentError("paired_device_required", status=403)
    try:
        with CredentialStore(credentials) as store:
            if not store.device_active(device_id):
                raise ExperimentError("paired_device_required", status=403)
    except ExperimentError:
        raise
    except sqlite3.Error as exc:
        raise ExperimentError("credentials_unavailable", status=503) from exc
    grants = GrantStore(_as_root(root) / GRANT_DB_FILENAME)
    try:
        return grants.create_grant(
            device_id,
            repo_id,
            list(operations),
            ttl_seconds=ttl_seconds,
            preferred_actor=preferred_actor,
            fallback_actor=fallback_actor,
            allow_fallback=allow_fallback,
        )
    finally:
        grants.close()


def list_grants(root: str | Path) -> list[dict[str, Any]]:
    path = _as_root(root) / GRANT_DB_FILENAME
    if not path.is_file():
        return []
    grants = GrantStore(path)
    try:
        rows = grants.conn.execute(
            "SELECT grant_id,repo_id,operations_json,preferred_actor,fallback_actor,allow_fallback,"
            "created_at,expires_at,revoked_at FROM mobile_project_grants ORDER BY created_at,grant_id"
        ).fetchall()
        result = []
        for row in rows:
            try:
                operations = json.loads(row["operations_json"])
            except (TypeError, json.JSONDecodeError):
                operations = []
            result.append({
                "grantId": row["grant_id"], "repoId": row["repo_id"], "operations": operations,
                "preferredActor": row["preferred_actor"], "fallbackActor": row["fallback_actor"],
                "allowFallback": bool(row["allow_fallback"]), "createdAt": row["created_at"],
                "expiresAt": row["expires_at"], "revokedAt": row["revoked_at"],
            })
        return result
    finally:
        grants.close()


def list_devices(credentials_path: str | Path) -> list[dict[str, Any]]:
    """List non-secret paired assistant device identifiers for host setup.

    The CLI needs a way to select an already paired device before creating a
    project grant.  Only the public device id and lifecycle timestamps are
    returned; token hashes and bearer material never leave ``CredentialStore``.
    """

    path = Path(credentials_path).expanduser().resolve()
    if not path.is_file():
        raise ExperimentError("credentials_unavailable", status=503)
    try:
        with CredentialStore(path) as store:
            rows = store.conn.execute(
                "SELECT d.device_id,t.created_at,t.expires_at,t.revoked_at "
                "FROM assistant_devices AS d JOIN mobile_tokens AS t ON t.token_hash=d.token_hash "
                "ORDER BY d.device_id"
            ).fetchall()
            result = []
            for row in rows:
                expires = row["expires_at"]
                active = row["revoked_at"] is None and store.device_active(row["device_id"])
                result.append({
                    "deviceId": row["device_id"],
                    "active": bool(active),
                    "createdAt": row["created_at"],
                    "expiresAt": expires,
                })
            return result
    except ExperimentError:
        raise
    except sqlite3.Error as exc:
        raise ExperimentError("credentials_unavailable", status=503) from exc


def revoke_grant(root: str | Path, grant_id: str) -> dict[str, Any]:
    grants = GrantStore(_as_root(root) / GRANT_DB_FILENAME)
    try:
        return {"grantId": grant_id, "revoked": grants.revoke(grant_id)}
    finally:
        grants.close()


def _template_args(args: argparse.Namespace) -> dict[str, Any]:
    if args.file:
        try:
            with Path(args.file).expanduser().open("r", encoding="utf-8") as stream:
                value = json.load(stream)
        except (OSError, json.JSONDecodeError, UnicodeError) as exc:
            raise ExperimentError("template_file_invalid") from exc
        return _mapping(value, "template_file_invalid")
    try:
        parameters = json.loads(args.parameters_json) if args.parameters_json else []
    except json.JSONDecodeError as exc:
        raise ExperimentError("template_parameters_invalid") from exc
    if not isinstance(parameters, list):
        raise ExperimentError("template_parameters_invalid")
    return {
        "templateId": args.template_id, "repoId": args.repo_id, "title": args.title,
        "entrypoint": args.entrypoint, "context": args.context, "runPrefix": args.run_prefix,
        "parameters": parameters, "configPaths": args.config_path or [],
        "contextCommit": args.context_commit, "parameterTransport": args.parameter_transport,
        "supportsResume": args.supports_resume, "resumeParameter": args.resume_parameter,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m labops.mobile_host")
    parser.add_argument("--root", help="assistant host root (default: LABOPS_MOBILE_HOST_ROOT or LABOPS_HOME/mobile-credentials.db.assistant)")
    parser.add_argument("--business-db", "--db", dest="business_db", help="existing LabOps business DB")
    parser.add_argument("--credentials-db", dest="credentials_db", help="paired mobile credentials DB")
    commands = parser.add_subparsers(dest="command", required=True)

    config = commands.add_parser("config", help="show or update host launch policy")
    config_sub = config.add_subparsers(dest="config_command", required=True)
    config_sub.add_parser("show")
    config_set = config_sub.add_parser("set")
    config_set.add_argument("--allow-fallback", choices=("on", "off"))
    config_set.add_argument("--parameter-transport", choices=tuple(sorted(_PARAMETER_TRANSPORTS)))

    template = commands.add_parser("template", aliases=["templates"])
    template_sub = template.add_subparsers(dest="template_command", required=True)
    add = template_sub.add_parser("add")
    add.add_argument("--file")
    add.add_argument("--replace", action="store_true")
    add.add_argument("--template-id")
    add.add_argument("--repo-id")
    add.add_argument("--title")
    add.add_argument("--entrypoint")
    add.add_argument("--context")
    add.add_argument("--run-prefix")
    add.add_argument("--parameters-json")
    add.add_argument("--config-path", action="append")
    add.add_argument("--context-commit")
    add.add_argument("--parameter-transport")
    add.add_argument("--supports-resume", action="store_true")
    add.add_argument("--resume-parameter")
    template_sub.add_parser("list")
    remove = template_sub.add_parser("remove")
    remove.add_argument("template_id")

    grant = commands.add_parser("grant")
    grant_sub = grant.add_subparsers(dest="grant_command", required=True)
    grant_add = grant_sub.add_parser("add")
    grant_add.add_argument("--device-id", required=True)
    grant_add.add_argument("--repo-id", required=True)
    grant_add.add_argument("--operations", default="view,enqueue,cancel,start,stop,priority,retry,resume,evidence")
    grant_add.add_argument("--ttl", type=int, default=24 * 60 * 60)
    grant_add.add_argument("--preferred-actor", choices=tuple(sorted(_ACTORS)), default="codex")
    grant_add.add_argument("--fallback-actor", choices=tuple(sorted(_ACTORS)), default=_DIRECT_ACTOR)
    grant_add.add_argument("--allow-fallback", action="store_true")
    grant_sub.add_parser("list")
    revoke = grant_sub.add_parser("revoke")
    revoke.add_argument("grant_id")

    device = commands.add_parser("device", aliases=["devices"], help="list paired assistant devices")
    device_sub = device.add_subparsers(dest="device_command", required=True)
    device_sub.add_parser("list")
    return parser


def dispatch(args: argparse.Namespace) -> dict[str, Any]:
    root = _as_root(args.root) if args.root else _default_host_root()
    business_path = Path(args.business_db).expanduser() if args.business_db else home() / "labops.db"
    if args.command == "config":
        store = HostConfigStore(root, create=args.config_command == "set")
        if args.config_command == "show":
            return store.read()
        if args.allow_fallback is None and args.parameter_transport is None:
            return store.read()
        return store.set_host(
            allow_fallback=None if args.allow_fallback is None else args.allow_fallback == "on",
            parameter_transport=args.parameter_transport,
        )
    if args.command in {"template", "templates"}:
        store = HostConfigStore(root, create=args.template_command == "add")
        if args.template_command == "list":
            return {"templates": store.read()["templates"]}
        if args.template_command == "remove":
            return {"templateId": args.template_id, "removed": store.remove_template(args.template_id)}
        if args.template_command == "add":
            value = _template_args(args)
            return {"template": add_template(root, business_path, value, replace=args.replace)}
    if args.command == "grant":
        if args.grant_command == "list":
            return {"grants": list_grants(root)}
        if args.grant_command == "revoke":
            return revoke_grant(root, args.grant_id)
        operations = [value.strip() for value in args.operations.split(",") if value.strip()]
        credentials = _credentials_path(root, args.credentials_db)
        return {"grant": grant_device(
            root, business_path, credentials, device_id=args.device_id, repo_id=args.repo_id,
            operations=operations, ttl_seconds=args.ttl, preferred_actor=args.preferred_actor,
            fallback_actor=args.fallback_actor, allow_fallback=args.allow_fallback,
        )}
    if args.command in {"device", "devices"}:
        if args.device_command == "list":
            return {"devices": list_devices(_credentials_path(root, args.credentials_db))}
    raise ExperimentError("invalid_request")


def main(argv: Sequence[str] | None = None) -> int:
    try:
        result = dispatch(build_parser().parse_args(argv))
    except ExperimentError as exc:
        print(json.dumps({"error": exc.code}, ensure_ascii=False, separators=(",", ":")))
        return 1
    except (OSError, ValueError, TypeError) as exc:
        del exc
        print(json.dumps({"error": "host_config_invalid"}, ensure_ascii=False, separators=(",", ":")))
        return 1
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


__all__ = [
    "HOST_CONFIG_VERSION", "HOST_CONFIG_FILENAME", "GRANT_DB_FILENAME",
    "BackgroundRunTransport", "BackgroundRunStdio", "BackgroundRunAdapter",
    "InstalledBackgroundAdapter", "HostConfigStore", "configure_background_transport",
    "register_background_transport", "clear_background_transport", "template_from_config",
    "template_to_config", "load_experiments", "add_template", "grant_device", "list_grants",
    "revoke_grant", "list_devices", "build_parser", "dispatch", "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
