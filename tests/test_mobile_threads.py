import json
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from labops import mobile_threads
from labops.mobile_api import ApiError
from labops.mobile_chat import _safe_tool_result
from labops.mobile_native import NativeBindingStore, build_parser
from labops.mobile_relay import Relay
from labops.mobile_threads import list_threads, query_threads
from labops.mobile_thread_shares import (
    list_claude_session_shares, list_project_shares, set_claude_session_share, set_project_share,
)


class ThreadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.private = self.repo / "classified"
        self.private.mkdir()
        self.sid = str(uuid4())
        business = self.root / "business.db"
        with closing(sqlite3.connect(business)) as db, db:
            db.execute("CREATE TABLE repos(repo_id TEXT, path TEXT, confidential INTEGER)")
            db.executemany("INSERT INTO repos VALUES(?,?,?)", [
                ("project", str(self.repo), 0), ("classified", str(self.private), 1),
            ])
        credentials = SimpleNamespace(device_active=lambda device: device in ("phone", "other"))
        self.api = SimpleNamespace(root=self.root, relay=Relay(self.root),
                                   gateway=SimpleNamespace(business_path=business, credentials=credentials))
        env = patch.dict(os.environ, {"LABOPS_CODEX_HOME": str(self.root / "codex"),
                                      "LABOPS_CLAUDE_HOME": str(self.root / "claude")})
        env.start()
        self.addCleanup(env.stop)
        self.store = NativeBindingStore(self.root)

    def target(self, kind, *, read=True, thread=None, repo="project"):
        sid = thread or self.sid
        target_id = self.api.relay.register("phone", {"kind": kind, "threadId": sid, "alias": "会话"})["targetId"]
        self.api.relay.grant("phone", target_id)
        self.store.bind({"kind": kind, "threadId": sid, "repoId": repo, "targetId": target_id,
                         "deviceId": "phone", "allowThreadRead": read}, replace=True)
        return target_id

    def write(self, kind, rows):
        name = f"rollout-2026-01-01-{self.sid}.jsonl" if kind == "codex" else f"{self.sid}.jsonl"
        parent = "codex/sessions/2026/01/01" if kind == "codex" else "claude/projects/local-project"
        file = self.root / parent / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        return file

    def meta(self, *, sid=None, cwd=None):
        return {"type": "session_meta", "payload": {"id": sid or self.sid, "cwd": str(cwd or self.repo)}}

    def event(self, role, message):
        return {"type": "event_msg", "payload": {"type": role, "message": message}}

    def query(self, **kwargs):
        return query_threads(self.api, "phone", **kwargs)

    def test_codex_visible_text_query_and_pages(self):
        target = self.target("codex")
        self.write("codex", [
            self.meta(), self.event("user_message", "请找出第一个样本"),
            {"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text": "重复样本"}]}},
            self.event("agent_reasoning", "隐藏样本"),
            {"type": "response_item", "payload": {"type": "function_call_output", "output": "工具样本"}},
            self.event("agent_message", r"第二个样本在 D:\hidden\results 或 https://private.example/x ，得分发布"),
            self.event("agent_message", "头 " + "远" * 820 + "末尾命中"),
            self.event("user_message", "secret = no-export 样本"),
            self.event("agent_message", "Bearer mock.credential 样本"),
        ])
        first = self.query(query="样本", limit=1)
        self.assertEqual(first["nextOffset"], 1)
        self.assertEqual(first["items"][0]["role"], "assistant")
        self.assertIn("第二个样本", first["items"][0]["text"])
        self.assertIn("得分发布", first["items"][0]["text"])
        self.assertNotIn("hidden", str(first))
        self.assertNotIn("example", str(first))
        self.assertEqual(_safe_tool_result(first), first)
        second = self.query(query="样本", offset=1)
        self.assertEqual([item["text"] for item in second["items"]], ["请找出第一个样本"])
        self.assertIsNone(second["nextOffset"])
        by_target = self.query(target_id=target, query="末尾命中")
        self.assertIn("末尾命中", by_target["items"][0]["text"])
        self.assertLessEqual(len(by_target["items"][0]["text"]), 642)
        self.assertEqual(self.query(query="不存在"), {"items": [], "nextOffset": None, "partial": False})
        self.assertTrue(self.query(target_id=target)["items"])

    def test_claude_message_blocks_and_project_identity(self):
        self.target("claude")

        def msg(role, content, **fields):
            return {"type": role, "sessionId": self.sid, "cwd": str(self.repo),
                    "message": {"role": role, "content": content}, **fields}
        self.write("claude", [
            msg("user", "复核样本"),
            msg("assistant", [{"type": "text", "text": "样本已核实"}, {"type": "thinking", "text": "不公开样本"}]),
            msg("user", [{"type": "tool_result", "content": "工具样本"}]),
            msg("assistant", "旁支样本", isSidechain=True),
            msg("user", "技术摘要样本", isCompactSummary=True),
            msg("user", "私有样本", cwd=str(self.private)),
            msg("user", "相邻样本", cwd=str(self.root / "project-other")),
            msg("assistant", "错误会话样本", sessionId=str(uuid4())),
        ])
        page = self.query(query="样本")
        self.assertEqual([item["text"] for item in page["items"]], ["样本已核实", "复核样本"])

    def test_grant_revocation_old_bindings_and_devices(self):
        target = self.target("codex", read=False)
        config = json.loads(self.store.path.read_text(encoding="utf-8"))
        config["bindings"][0].pop("allowThreadRead", None)
        self.store.path.write_text(json.dumps(config), encoding="utf-8")
        self.assertFalse(self.store.read()["bindings"][0].get("allowThreadRead", False))
        with self.assertRaisesRegex(ApiError, "thread_access_denied"):
            self.query(target_id=target)
        self.target("codex")
        with self.assertRaisesRegex(ApiError, "thread_access_denied"):
            query_threads(self.api, "other", target_id=target)
        with self.assertRaisesRegex(ApiError, "device_revoked"):
            query_threads(self.api, "revoked", target_id=target)
        self.api.relay.grant("phone", target, revoke=True)
        with self.assertRaisesRegex(ApiError, "thread_access_denied"):
            self.query(target_id=target)
        args = build_parser().parse_args(["bind", "--device", "phone", "--target", target, "--repo", "project",
                                          "--thread", self.sid, "--allow-thread-read"])
        self.assertTrue(args.allow_thread_read)

    def test_cwd_changes_private_repo_and_missing_files(self):
        target = self.target("codex")
        with self.assertRaisesRegex(ApiError, "thread_source_unavailable"):
            self.query(target_id=target)
        self.write("codex", [self.meta(cwd=self.private), self.event("user_message", "protected")])
        with self.assertRaisesRegex(ApiError, "thread_access_denied"):
            self.query(target_id=target)
        self.write("codex", [self.meta(sid=str(uuid4())), self.event("user_message", "other thread")])
        with self.assertRaisesRegex(ApiError, "thread_source_unavailable"):
            self.query(target_id=target)
        self.write("codex", [self.meta(), self.event("user_message", "public"),
                             {"type": "turn_context", "payload": {"cwd": str(self.private)}},
                             self.event("agent_message", "protected")])
        self.assertEqual([item["text"] for item in self.query(target_id=target)["items"]], ["public"])
        self.target("codex", repo="classified")
        with self.assertRaisesRegex(ApiError, "thread_access_denied"):
            self.query(target_id=target)
        for args in [{}, {"query": False}, {"query": "q", "limit": True},
                     {"query": "q", "offset": -1}, {"query": "x" * 161}]:
            with self.subTest(args=args), self.assertRaisesRegex(ApiError, "invalid_thread_query"):
                self.query(**args)

    def test_path_traversal_and_linked_files(self):
        for sid in ("../foreign", "*"):
            target = self.target("claude", thread=sid)
            with self.assertRaisesRegex(ApiError, "thread_source_unavailable"):
                self.query(target_id=target)
        target = self.target("claude")
        candidate = self.write("claude", [])
        outside = self.root / "outside.jsonl"
        candidate.rename(outside)
        os.link(outside, candidate)
        with self.assertRaisesRegex(ApiError, "thread_source_unavailable"):
            self.query(target_id=target)

    def test_clipped_window_requires_codex_turn_context(self):
        target = self.target("codex")
        self.write("codex", [self.meta(), {"ignored": "x" * 1200}, self.event("agent_message", "unknown scope"),
                             {"type": "turn_context", "payload": {"cwd": str(self.repo)}},
                             self.event("agent_message", "known scope")])
        with patch.object(mobile_threads, "_WINDOW_BYTES", 480):
            result = self.query(target_id=target)
        self.assertTrue(result["partial"])
        self.assertEqual([item["text"] for item in result["items"]], ["known scope"])

    def test_rotated_history_marks_coverage_and_local_extended_cwd(self):
        target = self.target("codex")
        cwd = "\\\\?\\" + str(self.repo) if os.name == "nt" else str(self.repo)
        active = self.write("codex", [self.meta(cwd=cwd), self.event("user_message", "最新片段")])
        active.with_suffix(".jsonl.zst").write_bytes(b"archived")
        result = self.query(target_id=target)
        self.assertTrue(result["partial"])
        self.assertEqual(result["items"][0]["text"], "最新片段")

    def index(self, path, *, title="运行记录", cwd=None, when=100):
        index = self.root / "codex" / "state_5.sqlite"
        index.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(index)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS threads(id TEXT, cwd TEXT, rollout_path TEXT, "
                       "updated_at INTEGER, title TEXT)")
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?)",
                       (self.sid, str(cwd or self.repo), str(path), when, title))

    def test_share_works_without_delivery_or_exec_grants_and_revokes(self):
        self.assertEqual(list_project_shares(self.api, "phone"), [])
        for wrong in ("classified", "unknown"):
            with self.assertRaisesRegex(ApiError, "thread_access_denied"):
                set_project_share(self.api, "phone", wrong, enabled=True)
        set_project_share(self.api, "phone", "project")
        set_project_share(self.api, "phone", "project")
        self.assertEqual(list_project_shares(self.api, "phone"), ["project"])
        self.assertEqual(self.query(query="empty")["items"], [])
        path = self.write("codex", [self.meta(), self.event("agent_message", "训练进度已核实")])
        self.index(path, title="训练记录")
        self.sid = str(uuid4())
        unshared = self.write("codex", [self.meta(cwd=self.private), self.event("agent_message", "private")])
        self.index(unshared, title="classified", cwd=self.private)
        self.sid = str(uuid4())
        unshared = self.write("codex", [self.meta(cwd=self.root), self.event("agent_message", "foreign")])
        self.index(unshared, title="foreign", cwd=self.root)
        got = list_threads(self.api, "phone", kind="codex", query="训练")
        self.assertEqual(len(got["items"]), 1)
        target = got["items"][0]["targetId"]
        self.assertRegex(target, r"^history_[0-9a-f]{32}$")
        self.assertEqual(list_threads(self.api, "phone", query="classified")["items"], [])
        self.assertEqual(self.query(query="训练", target_id=target)["items"][0]["text"], "训练进度已核实")
        self.assertEqual(self.api.relay.targets("phone"), {"items": []})
        with self.assertRaisesRegex(ApiError, "target_not_granted"):
            self.api.relay.send("phone", {"targetId": target, "text": "send", "requestId": "fixture01"})
        with self.assertRaisesRegex(ApiError, "thread_access_denied"):
            query_threads(self.api, "other", target_id=target)
        set_project_share(self.api, "phone", "project", enabled=False)
        with self.assertRaisesRegex(ApiError, "thread_access_denied"):
            self.query(target_id=target)

    def test_project_claude_discovery_rejects_encoding_collisions(self):
        import re
        label = re.sub(r"[^a-zA-Z0-9]", "-", str(self.repo))
        folder = self.root / "claude" / "projects" / label
        folder.mkdir(parents=True)
        def write_claude(sid, cwd, text):
            (folder / f"{sid}.jsonl").write_text(json.dumps({
                "sessionId": sid, "cwd": str(cwd), "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
            }) + "\n", encoding="utf-8")
        write_claude(self.sid, self.repo, "Claude 证据")
        with (folder / f"{self.sid}.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "custom-title", "sessionId": self.sid, "customTitle": "研究记录"}) + "\n")
        write_claude(str(uuid4()), self.root, "相邻项目")
        set_project_share(self.api, "phone", "project")
        results = list_threads(self.api, "phone", kind="claude", query="研究记录")
        self.assertEqual(len(results["items"]), 1)
        self.assertEqual(self.query(target_id=results["items"][0]["targetId"])["items"][0]["text"], "Claude 证据")
        self.assertEqual(self.query(query="相邻项目")["items"], [])
        self.assertEqual(self.query(query="证据",kind="claude")["items"][0]["text"],"Claude 证据")
        self.assertEqual(self.query(query="证据",kind="codex")["items"],[])
        with self.assertRaisesRegex(ApiError,"invalid_thread_query"):
            self.query(query="证据",kind="other")

    def test_share_filter_and_exact_target_after_search_window(self):
        set_project_share(self.api, "phone", "project")
        for number in range(14):
            self.sid = str(uuid4())
            path = self.write("codex", [self.meta(), self.event("user_message", f"第{number}个")])
            self.index(path, when=number, title=f"任务{number}")
        self.assertTrue(self.query(query="第0个")["partial"])
        first = list_threads(self.api, "phone", limit=12)
        old = list_threads(self.api, "phone", limit=12, offset=first["nextOffset"])["items"][-1]
        self.assertEqual(old["alias"], "任务0")
        self.assertEqual(self.query(target_id=old["targetId"], query="第0个")["items"][0]["text"], "第0个")

    def test_checkout_must_be_registered_by_git_and_within_worktree_root(self):
        area = self.root / "worktrees"
        checkout = area / "actual"
        foreign = area / "foreign"
        for directory in (checkout, foreign):
            directory.mkdir(parents=True)
            (directory / ".git").write_text("fixture", encoding="utf-8")
        (self.repo / ".git").mkdir()
        with closing(sqlite3.connect(self.api.gateway.business_path)) as db, db:
            db.execute("ALTER TABLE repos ADD worktree_root TEXT")
            db.execute("UPDATE repos SET worktree_root=? WHERE repo_id='project'", (str(area),))
        for directory in (checkout, foreign):
            self.sid = str(uuid4())
            path = self.write("codex", [self.meta(cwd=directory), self.event("user_message", directory.name)])
            self.index(path, cwd=directory, title=directory.name)
        with patch("labops.mobile_thread_shares.gitio.worktrees", return_value=[{"path": str(checkout)}]):
            set_project_share(self.api, "phone", "project")
            got = list_threads(self.api, "phone")["items"]
            self.assertEqual([row["alias"] for row in got], ["actual"])
            self.assertEqual(self.query(query="actual")["items"][0]["text"], "actual")

    def test_compressed_index_source_and_index_path_escape(self):
        try:
            from compression import zstd
        except ImportError:
            self.skipTest("stdlib zstd unavailable")
        path = self.write("codex", [self.meta(), self.event("user_message", "归档正文")])
        compressed = path.with_suffix(".jsonl.zst")
        compressed.write_bytes(zstd.compress(path.read_bytes()))
        path.unlink()
        self.index(path, title="归档")
        self.sid = str(uuid4())
        outside = self.root / f"rollout-test-{self.sid}.jsonl"
        outside.write_text(json.dumps(self.meta()) + "\n", encoding="utf-8")
        self.index(outside, title="outside")
        set_project_share(self.api, "phone", "project")
        self.assertEqual([r["alias"] for r in list_threads(self.api, "phone")["items"]], ["归档"])
        self.assertEqual(self.query(query="归档正文")["items"][0]["text"], "归档正文")

    def test_ui_completed_items_visible_timestamped_and_sensitive_filtered(self):
        target = self.target("codex")
        def completed(kind, *parts, phase=None):
            return {"type": "event_msg", "timestamp": "2026-11-04T02:03:04.123Z",
                    "payload": {"type": "item_completed", "item": {"type": kind, "content": list(parts), "phase": phase}}}
        rows = [self.meta(), completed("UserMessage", {"type": "text", "text": "查询指标"},
                                       {"type": "local_image", "path": "private"}),
                completed("AgentMessage", {"type": "Text", "text": "指标为42"}, phase="final_answer"),
                completed("Reasoning", {"type": "Text", "text": "hidden"}),
                completed("CommandExecution", {"type": "Text", "text": "tool output"}),
                completed("AgentMessage", {"type": "Text", "text": "Client Secret：fixture-private-00000000"}),
                completed("AgentMessage", {"type": "Text", "text": "密钥：fixture-private-0000000"}),
                completed("AgentMessage", {"type": "Text", "text": "client secret\nfixture-000000000000000000"}),
                completed("AgentMessage", {"type": "Text", "text": "K8hQb8nymcBlmbD73d9k05Z9Q99eyfUS"})]
        self.write("codex", rows)
        visible = self.query(target_id=target)["items"]
        self.assertEqual([r["text"] for r in visible], ["指标为42","查询指标"])
        self.assertTrue(all(r["messageAt"].startswith("2026-11-04T02:03:04.123") for r in visible))

    def test_worktree_container_only_the_container_cwd(self):
        area = self.root / "area"
        container = area / "project"
        checkout = container / "round"
        checkout.mkdir(parents=True)
        (checkout / ".git").write_text("fixture", encoding="utf-8")
        (self.repo / ".git").mkdir()
        with closing(sqlite3.connect(self.api.gateway.business_path)) as db, db:
            db.execute("ALTER TABLE repos ADD worktree_root TEXT")
            db.execute("UPDATE repos SET worktree_root=? WHERE repo_id='project'", (str(area),))
        for label,cwd in [("container",container),("checkout",checkout),("unknown",container/"other"),("area",area)]:
            self.sid = str(uuid4())
            path = self.write("codex", [self.meta(cwd=cwd), self.event("user_message", label),
                                         {"type":"turn_context","payload":{"cwd":str(container/"foreign")}},
                                         self.event("user_message","private switched cwd")])
            self.index(path, title=label, cwd=cwd)
        with patch("labops.mobile_thread_shares.gitio.worktrees", return_value=[{"path":str(checkout)}]):
            set_project_share(self.api, "phone", "project")
            visible = list_threads(self.api, "phone")["items"]
            self.assertEqual({r["alias"] for r in visible},{"checkout","container"})
            for r in visible:
                page = self.query(target_id=r["targetId"])
                self.assertEqual([x["text"] for x in page["items"]], [r["alias"]])

    def test_claude_exact_host_share_tracks_rotations_and_rejects_neighbor(self):
        import re
        host = "local_" + str(uuid4())
        original = str(uuid4())
        new_sid = self.sid
        generic = self.root / "personal"
        generic.mkdir()
        folder = self.root / "claude/projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(generic))
        folder.mkdir(parents=True)
        def write(sid, value):
            row = {"type": "user", "sessionId": sid, "cwd": str(generic),
                   "timestamp":"2026-12-02T16:30:00Z","message":{"role":"user","content":value}}
            wrong = row | {"cwd": str(generic/"child"), "message":{"role":"user","content":"not shared"}}
            (folder/f"{sid}.jsonl").write_text(json.dumps(row)+"\n"+json.dumps(wrong)+"\n",encoding="utf-8")
        write(original, "old segment")
        write(new_sid, "current segment")
        write(str(uuid4()), "neighbor archive")
        detail = {"host_session_id":host,"session_id":original,"cwd":str(generic),
                  "transcript_path":str(folder/f"{original}.jsonl")}
        with closing(sqlite3.connect(self.api.gateway.business_path)) as db, db:
            db.execute("CREATE TABLE desktop_requests(repo_id TEXT,kind TEXT,detail_json TEXT)")
            db.execute("INSERT INTO desktop_requests VALUES(NULL,'claude',?)",(json.dumps(detail),))
        base = self.root / "desktop"
        info = base / "Claude-Data/claude_account/claude-code-sessions/team/user" / f"{host}.json"
        info.parent.mkdir(parents=True)
        metadata = {"sessionId":host,"cliSessionId":new_sid,"cwd":str(generic),
                    "priorCliSessionIds":[original],"title":"目标对话"}
        info.write_text(json.dumps(metadata),encoding="utf-8")
        with patch.dict(os.environ,{"LOCALAPPDATA":str(base)}):
            set_claude_session_share(self.api,"phone","project",host)
            self.assertEqual(list_project_shares(self.api,"phone"), [])
            self.assertEqual(list_claude_session_shares(self.api,"phone"), [{"repoId":"project","hostSessionId":host}])
            rows = list_threads(self.api,"phone")["items"]
            self.assertEqual(len(rows),1)
            target = rows[0]["targetId"]
            self.assertIn("updatedAt",rows[0])
            page = self.query(target_id=target)
            self.assertTrue(page["partial"])
            self.assertEqual([r["text"] for r in page["items"]],["current segment"])
            self.assertEqual(list_threads(self.api,"phone",kind="codex")["items"],[])
            self.assertEqual(self.query(query="neighbor")["items"],[])
            info.write_text(json.dumps(metadata | {"priorCliSessionIds":[]}),encoding="utf-8")
            with self.assertRaisesRegex(ApiError,"thread_access_denied"):
                self.query(target_id=target)
            info.unlink()
            page = self.query(target_id=target)
            self.assertEqual([r["text"] for r in page["items"]],["old segment"])
            self.assertTrue(page["partial"])
            set_claude_session_share(self.api,"phone","project",host,enabled=False)
            self.assertEqual(list_claude_session_shares(self.api,"phone"),[])
            with self.assertRaisesRegex(ApiError,"thread_access_denied"):
                self.query(target_id=target)


if __name__ == "__main__":
    unittest.main()
