"""Host-managed, device/project history shares. These IDs never enter the delivery relay."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3

from . import desktop, desktop_claude, gitio
from .errors import ValidationError
from .mobile import MobileError, MobileGateway, open_business_db
from .mobile_api import ApiError


_MAX_INDEX = 64


@dataclass(frozen=True)
class ThreadShareHost:
    """Local CLI context for sharing without starting desktop or notification workers."""
    root: Path
    gateway: MobileGateway


def local_path(value):
    if not isinstance(value, str):
        return None
    if re.match(r"^\\\\\?\\[a-z]:\\", value, re.I):
        value = value[4:]
    if value.startswith(("//", "\\\\")) or not os.path.isabs(value):
        return None
    path = Path(value)
    try:
        return path if path.resolve() == path else None
    except (ValueError, OSError, RuntimeError):
        return None


def _share_file(api):
    path = Path(api.root) / "thread-shares.sqlite3"
    if not local_path(str(path)) or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise ApiError(503, "thread_source_unavailable")
    return path


def _settings(api, device):
    path = _share_file(api)
    if not path.exists():
        return {}
    try:
        with closing(open_business_db(path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='shares'").fetchone():
                return {}
            return dict(db.execute("SELECT repo,root FROM shares WHERE device=? ORDER BY repo", (device,)))
    except (MobileError, sqlite3.Error) as exc:
        raise ApiError(503, "thread_source_unavailable") from exc


def list_project_shares(api, device):
    """List project IDs configured by the local host for this device."""
    return list(_settings(api, device))


def set_project_share(api, device, repo_id, *, enabled=True):
    if type(enabled) is not bool or not isinstance(repo_id, str) or not repo_id:
        raise ApiError(400, "invalid_thread_query")
    root = None
    if enabled:
        if not api.gateway.credentials.device_active(device):
            raise ApiError(403, "device_revoked")
        registered, private, _ = project_paths(api, {repo_id})
        roots = registered.get(repo_id)
        if not roots or any(roots[0].is_relative_to(path) for path in private):
            raise ApiError(403, "thread_access_denied")
        root = str(roots[0])
    path = _share_file(api)
    if enabled or path.exists():
        if enabled:
            path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS shares(device TEXT, repo TEXT, root TEXT NOT NULL, "
                       "PRIMARY KEY(device, repo))")
            if enabled:
                db.execute("INSERT INTO shares VALUES(?,?,?) ON CONFLICT(device,repo) DO UPDATE SET root=excluded.root",
                           (device, repo_id, root))
            else:
                db.execute("DELETE FROM shares WHERE device=? AND repo=?", (device, repo_id))
    return {"repoId": repo_id, "enabled": enabled}


def project_paths(api, wanted):
    """Resolve public project roots and Git-registered checkouts under each declared worktree root."""
    if api.gateway.business_path is None:
        raise ApiError(503, "thread_source_unavailable")
    try:
        with closing(open_business_db(api.gateway.business_path)) as db:
            fields = {row[1] for row in db.execute("PRAGMA table_info(repos)")}
            worktree = "worktree_root" if "worktree_root" in fields else "NULL AS worktree_root"
            rows = db.execute("SELECT repo_id,path,confidential," + worktree + " FROM repos").fetchall()
    except (MobileError, sqlite3.Error) as exc:
        raise ApiError(503, "thread_source_unavailable") from exc
    projects = {}
    containers = {}
    private = []
    other_public = []
    for row in rows:
        if row["repo_id"] not in wanted and not row["confidential"]:
            path = local_path(row["path"])
            if path:
                other_public.append(path)
            continue
        main = local_path(row["path"])
        if main is None:
            if row["confidential"]:
                raise ApiError(503, "thread_source_unavailable")
            continue
        roots = [main]
        area = local_path(row["worktree_root"])
        if area and area.is_dir() and (main / ".git").exists():
            try:
                tree_rows = gitio.worktrees(main)
            except ValidationError as exc:
                raise ApiError(503, "thread_source_unavailable") from exc
            for tree in tree_rows:
                checkout = local_path(tree["path"])
                if (checkout and checkout != main and checkout.is_relative_to(area) and checkout.is_dir()
                        and not tree.get("prunable") and (checkout / ".git").is_file()):
                    roots.append(checkout)
        if area and row["repo_id"].casefold() == main.name.casefold():
            container = area if area.name.casefold() == main.name.casefold() else area / main.name
            if local_path(str(container)) and any(c != container and c.is_relative_to(container) for c in roots[1:]):
                containers[row["repo_id"]] = container
        if row["confidential"]:
            private.extend(roots)
            if row["repo_id"] in containers:
                private.append(containers[row["repo_id"]])
        else:
            projects[row["repo_id"]] = roots
    # A nested registered repo is a separate sharing boundary, even if public.
    private.extend(p for p in other_public if any(p != root and p.is_relative_to(root)
                                                  for roots in projects.values() for root in roots))
    return projects, private, containers


@dataclass(frozen=True)
class Candidate:
    target_id: str
    repo_id: str
    kind: str
    thread: str
    alias: str
    roots: tuple
    path: Path | None = None
    updated: int = 0
    exact_cwd: Path | None = None
    partial: bool = False

    def public(self):
        row = {"targetId": self.target_id, "kind": self.kind, "repoId": self.repo_id, "alias": self.alias}
        if self.updated:
            row["updatedAt"] = datetime.fromtimestamp(self.updated, timezone.utc).isoformat().replace("+00:00", "Z")
        return row


def _history_id(repo, kind, sid):
    digest = hashlib.sha256("\0".join((repo, kind, sid)).encode()).hexdigest()
    return "history_" + digest[:32]


def _candidate(repo, kind, sid, roots, path, updated, title=None, *, exact_cwd=None):
    target_id = _history_id(repo, kind, sid)
    alias = f"{repo} · {kind.capitalize()} · {target_id[8:14]}"
    return Candidate(target_id, repo, kind, sid, title or alias, tuple(roots), path, updated, exact_cwd)


def in_scope(cwd, roots, private, exact_cwd=None):
    path = local_path(cwd)
    return path is not None and (path == exact_cwd or any(path.is_relative_to(root) for root in roots)) and not any(
        path.is_relative_to(root) for root in private)


def _archive_file(path, roots):
    return (path is not None and any(path.is_relative_to(root) for root in roots)
            and path.is_file() and path.stat().st_nlink == 1)


def _codex_candidates(repo, roots, private, target_id, exact_cwd=None):
    home = desktop._codex_home().resolve()
    files = [(int(m[1]), db) for db in home.glob("state_*.sqlite")
             if (m := re.fullmatch(r"state_(\d+)\.sqlite", db.name)) and local_path(str(db))
             and _archive_file(db, [home])]
    if not files:
        return [], (home / "sessions").is_dir()
    clauses = []
    args = []
    for root in roots:
        # SQL filters before returning rows. Canonical path checks below enforce containment.
        values = [str(root)]
        if os.name == "nt":
            values.append("\\\\?\\" + str(root))
        for value in values:
            clauses.append("(cwd = ? COLLATE NOCASE OR cwd LIKE ? ESCAPE '!')")
            escaped = value.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            args.extend((value, escaped.rstrip(os.sep) + os.sep + "%"))
    if exact_cwd:
        clauses.append("cwd = ? COLLATE NOCASE")
        args.append(str(exact_cwd))
        if os.name == "nt":
            clauses.append("cwd = ? COLLATE NOCASE")
            args.append("\\\\?\\" + str(exact_cwd))
    archives = [home / "sessions", home / "archived_sessions"]
    try:
        with closing(open_business_db(max(files)[1])) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            clause = " AND (agent_role IS NULL AND agent_path IS NULL)" if {"agent_role","agent_path"} <= columns else ""
            title = "title" if "title" in columns else "NULL"
            if "name" in columns:
                title = f"coalesce(nullif(name,''),{title})"
            sql = (f"SELECT id,cwd,rollout_path,updated_at,substr({title},1,512) AS label FROM threads WHERE (" + " OR ".join(clauses)
                   + ")" + clause + " ORDER BY updated_at DESC,id LIMIT ?")
            rows = db.execute(sql, [*args, _MAX_INDEX + 1]).fetchall()
    except (sqlite3.Error, MobileError) as exc:
        raise ApiError(503, "thread_source_unavailable") from exc
    candidates = []
    for row in rows[:_MAX_INDEX]:
        sid = row["id"]
        path = local_path(row["rollout_path"])
        if path and any(path.is_relative_to(r) for r in archives) and path.suffix == ".jsonl" and not path.exists():
            path = local_path(str(path) + ".zst")
        if (not isinstance(sid, str) or not desktop.UUID_RE.fullmatch(sid)
                or not in_scope(row["cwd"], roots, private, exact_cwd) or not _archive_file(path, archives)
                or not re.fullmatch(rf"rollout-.+-{re.escape(sid)}(?:_[0-9a-f-]{{36}})?\.jsonl(?:\.zst)?", path.name, re.I)):
            continue
        candidate = _candidate(repo, "codex", sid, roots, path, int(row["updated_at"]), row["label"], exact_cwd=exact_cwd)
        if target_id is None or candidate.target_id == target_id:
            candidates.append(candidate)
    return candidates, len(rows) > _MAX_INDEX


def _claude_candidates(repo, roots, private, target_id, exact_cwd=None):
    home = desktop._claude_home().resolve() / "projects"
    if not local_path(str(home)) or not home.is_dir():
        return [], False
    # Claude encodes cwd components in the project directory. Confirm the actual cwd
    # in the transcript too, since punctuation can give two paths the same encoding.
    labels = {re.sub(r"[^a-zA-Z0-9]", "-", str(root)).casefold() for root in roots}
    exact_label = re.sub(r"[^a-zA-Z0-9]", "-", str(exact_cwd)).casefold() if exact_cwd else None
    paths = []
    for directory in home.iterdir():
        label = directory.name.casefold()
        if label != exact_label and not any(label == p or label.startswith(p + "-") for p in labels):
            continue
        if not local_path(str(directory)) or not directory.is_dir():
            continue
        for path in directory.glob("*.jsonl"):
            if (desktop.UUID_RE.fullmatch(path.stem) and local_path(str(path))
                    and _archive_file(path, [home])):
                paths.append((int(path.stat().st_mtime), path))
    results = []
    for updated, path in sorted(paths, reverse=True)[:_MAX_INDEX]:
        sid = path.stem
        candidate = _candidate(repo, "claude", sid, roots, path, updated)
        if target_id is not None and target_id != candidate.target_id:
            continue
        with path.open("rb") as stream:
            prefix = stream.read(256 * 1024)
            lines = prefix.split(b"\n")[:-1]
            size = stream.seek(0, os.SEEK_END)
            if size > len(prefix):
                stream.seek(max(len(prefix) - 1, size - 64 * 1024))
                lines.extend(stream.read(64 * 1024).split(b"\n")[1:-1])
        scoped = False
        title = None
        first_user = None
        for line in lines:
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue
            if (not isinstance(row, dict) or row.get("sessionId") != sid
                    or row.get("isMeta") or row.get("isSidechain") or row.get("isCompactSummary")):
                continue
            if row.get("type") in ("custom-title", "ai-title"):
                value = row.get("customTitle") or row.get("aiTitle")
                if isinstance(value, str):
                    title = value[:512]
                continue
            if scoped and (first_user or row.get("type") != "user"):
                continue
            if not in_scope(row.get("cwd"), roots, private, exact_cwd):
                continue
            scoped = True
            message = row.get("message")
            if not first_user and row.get("type") == "user" and isinstance(message, dict) and message.get("role") == "user":
                first_user = desktop_claude._text(message.get("content"))[:512]
        if scoped:
            results.append(_candidate(repo, "claude", sid, roots, path, updated, title or first_user, exact_cwd=exact_cwd))
    return results, len(paths) > _MAX_INDEX



def _single_shares(api, device):
    path = _share_file(api)
    if not path.exists():
        return []
    with closing(open_business_db(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='claude_shares'").fetchone():
            return []
        return list(db.execute("SELECT repo,host,root,cwd FROM claude_shares WHERE device=? ORDER BY repo,host",
                               (device,)))


def list_claude_session_shares(api, device):
    return [{"repoId": row["repo"], "hostSessionId": row["host"]} for row in _single_shares(api, device)]


def _claude_host_record(api, repo, host, private, expected_cwd=None):
    if not isinstance(host, str) or not host.startswith("local_") or not desktop.UUID_RE.fullmatch(host[6:]):
        raise ApiError(400, "invalid_thread_query")
    try:
        with closing(open_business_db(api.gateway.business_path)) as db:
            records = db.execute(
                "SELECT DISTINCT repo_id,json_extract(detail_json,'$.session_id') AS sid,"
                "json_extract(detail_json,'$.cwd') AS cwd,json_extract(detail_json,'$.transcript_path') AS path "
                "FROM desktop_requests WHERE kind='claude' AND json_valid(detail_json) "
                "AND json_extract(detail_json,'$.host_session_id')=?", (host,)).fetchall()
    except (MobileError, sqlite3.Error) as exc:
        raise ApiError(503, "thread_source_unavailable") from exc
    if not records or any(r["repo_id"] not in (repo, None) for r in records):
        raise ApiError(403, "thread_access_denied")
    cwds = {local_path(r["cwd"]) for r in records}
    if len(cwds) != 1 or None in cwds:
        raise ApiError(403, "thread_access_denied")
    cwd = cwds.pop()
    if (expected_cwd is not None and cwd != Path(expected_cwd)) or any(cwd.is_relative_to(p) for p in private):
        raise ApiError(403, "thread_access_denied")
    folder = desktop._claude_home().resolve() / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))
    prior = set()
    for r in records:
        sid = r["sid"]
        if (isinstance(sid, str) and desktop.UUID_RE.fullmatch(sid)
                and local_path(r["path"]) == folder / f"{sid}.jsonl"):
            prior.add(sid)
    if not prior:
        raise ApiError(403, "thread_access_denied")
    title = None
    partial = True
    local = os.environ.get("LOCALAPPDATA")
    metadata = []
    if local:
        base = Path(local) / "Claude-Data"
        metadata = list(base.glob(f"claude_*/claude-code-sessions/*/*/{host}.json"))
    if metadata:
        if len(metadata) != 1:
            raise ApiError(503, "thread_source_unavailable")
        info = local_path(str(metadata[0]))
        if not _archive_file(info, [base]) or info.stat().st_size > 8 * 1024 * 1024:
            raise ApiError(503, "thread_source_unavailable")
        try:
            data = json.loads(info.read_bytes())
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise ApiError(503, "thread_source_unavailable") from exc
        if not isinstance(data, dict) or data.get("sessionId") != host or local_path(data.get("cwd")) != cwd:
            raise ApiError(403, "thread_access_denied")
        sid = data.get("cliSessionId")
        old = data.get("priorCliSessionIds", [])
        if (not isinstance(sid, str) or not desktop.UUID_RE.fullmatch(sid) or not isinstance(old, list)
                or not prior.intersection([sid, *(v for v in old if isinstance(v, str))])):
            raise ApiError(403, "thread_access_denied")
        title = data.get("title")
        partial = bool(old)
    elif len(prior) == 1:
        sid = next(iter(prior))
    else:
        raise ApiError(503, "thread_source_unavailable")
    path = local_path(str(folder / f"{sid}.jsonl"))
    if not _archive_file(path, [folder]):
        raise ApiError(503, "thread_source_unavailable")
    # The project label is the host's explicit assignment; the transcript itself
    # remains pinned to one physical session and one exact historical cwd.
    identity = _candidate(repo, "claude", host, (), path, int(path.stat().st_mtime), title)
    return Candidate(identity.target_id, repo, "claude", sid, identity.alias, (), path, identity.updated, cwd, partial)


def set_claude_session_share(api, device, repo_id, host_session_id, *, enabled=True):
    if type(enabled) is not bool or not isinstance(repo_id, str) or not repo_id:
        raise ApiError(400, "invalid_thread_query")
    if (not isinstance(host_session_id, str) or not host_session_id.startswith("local_")
            or not desktop.UUID_RE.fullmatch(host_session_id[6:])):
        raise ApiError(400, "invalid_thread_query")
    if enabled:
        if not api.gateway.credentials.device_active(device):
            raise ApiError(403, "device_revoked")
        projects, private, _ = project_paths(api, {repo_id})
        roots = projects.get(repo_id)
        if not roots or any(roots[0].is_relative_to(p) for p in private):
            raise ApiError(403, "thread_access_denied")
        candidate = _claude_host_record(api, repo_id, host_session_id, private)
    path = _share_file(api)
    if enabled or path.exists():
        if enabled:
            path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS claude_shares(device TEXT,repo TEXT,host TEXT,"
                       "root TEXT NOT NULL,cwd TEXT NOT NULL,PRIMARY KEY(device,repo,host))")
            if enabled:
                db.execute("INSERT INTO claude_shares VALUES(?,?,?,?,?) ON CONFLICT(device,repo,host) DO UPDATE "
                           "SET root=excluded.root,cwd=excluded.cwd",
                           (device, repo_id, host_session_id, str(roots[0]), str(candidate.exact_cwd)))
            else:
                db.execute("DELETE FROM claude_shares WHERE device=? AND repo=? AND host=?",
                           (device, repo_id, host_session_id))
    return {"repoId": repo_id, "hostSessionId": host_session_id, "enabled": enabled}


def discover(api, device, bindings, *, kind=None, target_id=None):
    """Compose current host shares and legacy explicitly readable bindings."""
    settings = _settings(api, device)
    singles = _single_shares(api, device)
    if not settings and not bindings and not singles:
        raise ApiError(403, "thread_access_denied")
    projects, private, containers = project_paths(api, set(settings) | {b["repoId"] for b,t in bindings} | {r["repo"] for r in singles})
    candidates = []
    authorized = False
    partial = False
    unavailable = False
    for repo, expected in settings.items():
        roots = projects.get(repo)
        if not roots or roots[0] != Path(expected) or any(roots[0].is_relative_to(p) for p in private):
            continue
        authorized = True
        if target_id and not target_id.startswith("history_"):
            continue
        for source_kind, source in (("codex", _codex_candidates), ("claude", _claude_candidates)):
            if kind is not None and source_kind != kind:
                continue
            try:
                found, clipped = source(repo, roots, private, target_id, containers.get(repo))
            except (ApiError, OSError) as exc:
                if isinstance(exc, ApiError) and exc.code != "thread_source_unavailable":
                    raise
                unavailable = partial = True
                continue
            candidates.extend(found)
            partial |= clipped
    for row in singles:
        repo, host = row["repo"], row["host"]
        roots = projects.get(repo)
        if not roots or roots[0] != Path(row["root"]) or any(roots[0].is_relative_to(p) for p in private):
            continue
        authorized = True
        if kind not in (None, "claude") or target_id not in (None, _history_id(repo, "claude", host)):
            continue
        try:
            candidate = _claude_host_record(api, repo, host, private, expected_cwd=row["cwd"])
        except ApiError as exc:
            if exc.code == "thread_access_denied":
                continue
            if exc.code != "thread_source_unavailable":
                raise
            unavailable = partial = True
            continue
        candidates.append(candidate)
    candidates.sort(key=lambda t: (-t.updated, t.target_id))
    for binding, target in bindings:
        roots = projects.get(binding["repoId"])
        if not roots or any(roots[0].is_relative_to(path) for path in private):
            continue
        authorized = True
        if kind in (None, target["kind"]) and target_id in (None, target["targetId"]):
            candidates.append(Candidate(target["targetId"], binding["repoId"], target["kind"], target["threadId"],
                                        target["alias"], tuple(roots)))
    if not authorized:
        raise ApiError(403, "thread_access_denied")
    if unavailable and not candidates:
        raise ApiError(503, "thread_source_unavailable")
    return candidates, private, partial
