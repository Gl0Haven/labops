import contextlib
from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from labops import mobile
from labops.db import migrate


class MobileTests(unittest.TestCase):
    def test_private_run_phase_eta_uses_observed_speed_and_safe_name(self):
        observed = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
        row = {"run_dir": r"C:\private\run_vision_smoke_20261201_r2", "repo_id": "vision",
               "progress_at": "2026-12-01T08:00:00Z", "updated_at": "2026-12-01T08:01:00Z",
               "progress_hint": "phase=train step=25 total_steps=125 steps_per_second=2"}
        result = mobile._private_run_observation(row, now=observed, state="running")
        self.assertEqual((result["experimentName"], result["summary"]), ("vision_smoke_r2", "冒烟验证"))
        self.assertEqual((result["eta"]["scope"], result["eta"]["remainingSeconds"]), ("stage", 50))
        self.assertEqual(result["eta"]["estimatedFinishAt"], "2026-12-01T08:00:50Z")
        later = mobile._private_run_observation(row, now=observed + timedelta(seconds=20), state="running")
        self.assertEqual(later["eta"]["remainingSeconds"], 30)
        self.assertEqual(later["eta"]["estimatedFinishAt"], result["eta"]["estimatedFinishAt"])
        late = mobile._private_run_observation(row, now=observed + timedelta(seconds=60), state="running")
        self.assertEqual(late["eta"]["reason"], "checkpoint_update_due")
        for at in (observed - timedelta(minutes=10), observed + timedelta(days=1)):
            stale = mobile._private_run_observation(row, now=at, state="running")
            self.assertEqual(stale["freshness"]["state"], "stale")
            self.assertEqual(stale["eta"]["estimatedFinishAt"], "")
        row["progress_hint"] = '{"progressScope":"experiment","etaSeconds":40}'
        self.assertEqual(mobile._private_run_observation(row, now=observed, state="running")["eta"]["scope"], "experiment")
        row["progress_at"] = None
        self.assertEqual(mobile._private_run_observation(row, now=observed, state="running")["eta"]["estimatedFinishAt"], "")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-mobile-")
        self.root = Path(self.temp.name)
        self.business = self.root / "labops.db"
        conn = sqlite3.connect(self.business)
        conn.executescript(
            """
            CREATE TABLE repos(repo_id TEXT PRIMARY KEY, confidential INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE tasks(task_id TEXT PRIMARY KEY, repo_id TEXT, state TEXT, goal TEXT);
            CREATE TABLE bg_runs(run_key TEXT PRIMARY KEY, repo_id TEXT, status TEXT, source TEXT, title TEXT);
            CREATE TABLE gpu_queue(queue_id TEXT PRIMARY KEY, repo_id TEXT, status TEXT, title TEXT, note TEXT);
            CREATE TABLE notifications(event_key TEXT PRIMARY KEY, task_id TEXT, kind TEXT, status TEXT,
                                        text TEXT, last_error TEXT);
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO repos VALUES('public', 0);
            INSERT INTO repos VALUES('private', 1);
            INSERT INTO tasks VALUES('task-public', 'public', 'ACTIVE', 'SECRET task goal must not leave the DB');
            INSERT INTO tasks VALUES('task-title', 'public', 'VERIFYING', 'Bird evaluation');
            INSERT INTO tasks VALUES('task-private', 'private', 'BLOCKED', 'PRIVATE task goal must not leave the DB');
            INSERT INTO bg_runs VALUES('run-public', 'public', 'running', 'background_run', 'SECRET run title');
            INSERT INTO bg_runs VALUES('run-title', 'public', 'completed', 'background_run', 'Bird run');
            INSERT INTO bg_runs VALUES('run-private', 'private', 'failed', 'adopted', 'PRIVATE run title');
            INSERT INTO gpu_queue VALUES('queue-public', 'public', 'QUEUED', 'SECRET GPU title', 'SECRET queue note');
            INSERT INTO gpu_queue VALUES('queue-title', 'public', 'WAIT_MANUAL', 'Bird queue', 'queue note');
            INSERT INTO gpu_queue VALUES('queue-private', 'private', 'WAIT_AUTO', 'PRIVATE GPU title', 'PRIVATE queue note');
            INSERT INTO notifications VALUES('n-public', 'task-public', 'agent_report', 'INBOX',
                                              'SECRET agent report', 'SECRET error');
            INSERT INTO notifications VALUES('n-private', 'task-private', 'verify_failed', 'PENDING',
                                              'PRIVATE alert text', 'PRIVATE error');
            """
        )
        conn.commit()
        conn.close()
        self.credentials = self.root / "mobile-credentials.db"

    def tearDown(self):
        self.temp.cleanup()

    def test_business_db_is_read_only_and_overview_is_allowlisted(self):
        conn = mobile.open_business_db(self.business)
        self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE should_not_exist(value TEXT)")
        view = mobile.build_overview(conn)
        conn.close()

        self.assertEqual(set(view), {"updatedAt", "tasks", "runs", "queue", "alerts"})
        self.assertIsInstance(view["updatedAt"], str)
        for group in ("tasks", "runs", "queue", "alerts"):
            for item in view[group]:
                self.assertEqual(set(item), {"title", "state"})
                self.assertTrue(all(isinstance(value, str) for value in item.values()))
        encoded = json.dumps(view, ensure_ascii=False)
        for secret in ("SECRET", "PRIVATE", "goal", "SECRET agent report", "error"):
            self.assertNotIn(secret, encoded)
        self.assertIn({"title": "Agent 回报", "state": "INBOX"}, view["alerts"])
        self.assertIn({"title": "机密内容", "state": "已隐藏"}, view["tasks"])
        self.assertIn({"title": "机密内容", "state": "已隐藏"}, view["queue"])
        self.assertIn({"title": "Bird evaluation", "state": "VERIFYING"}, view["tasks"])
        self.assertIn({"title": "Bird run", "state": "completed"}, view["runs"])
        self.assertIn({"title": "Bird queue", "state": "WAIT_MANUAL"}, view["queue"])

    def test_empty_real_labops_schema_is_supported(self):
        real_db = self.root / "real-schema.db"
        writable = sqlite3.connect(real_db, isolation_level=None)
        migrate(writable)
        writable.close()
        readonly = mobile.open_business_db(real_db)
        try:
            view = mobile.build_overview(readonly)
        finally:
            readonly.close()
        self.assertEqual(set(view), {"updatedAt", "tasks", "runs", "queue", "alerts"})

    def test_overview_without_repos_table_does_not_use_join_aliases(self):
        no_repos = self.root / "no-repos.db"
        conn = sqlite3.connect(no_repos)
        conn.executescript(
            """
            CREATE TABLE tasks(task_id TEXT, repo_id TEXT, state TEXT, goal TEXT);
            INSERT INTO tasks VALUES('task-orphan','missing','ACTIVE','must stay hidden');
            """
        )
        conn.commit()
        try:
            view = mobile.build_overview(conn, details=True)
        finally:
            conn.close()
        self.assertEqual(view["tasks"], [{"title": "来源未知", "state": "状态未知"}])

    def test_pair_code_is_long_hash_only_and_one_time(self):
        with mobile.CredentialStore(self.credentials) as store:
            pair = store.issue_pairing_code()
            self.assertGreaterEqual(len(pair.code), 22)
            self.assertNotEqual(pair.code, pair.code.encode().hex())
            raw = self.credentials.read_bytes()
            self.assertNotIn(pair.code.encode(), raw)
            token = store.consume_pairing_code(pair.code)
            self.assertIsInstance(token, str)
            self.assertIsNone(store.consume_pairing_code(pair.code))
            self.assertTrue(store.validate_token(token))
            rows = store.conn.execute("SELECT code_hash,token_hash FROM pairing_codes CROSS JOIN mobile_tokens").fetchall()
            self.assertTrue(rows)
            self.assertNotIn(token.encode(), raw + self.credentials.read_bytes())

    def test_expired_pairing_and_token_and_revoke(self):
        current = [datetime(2026, 12, 1, tzinfo=timezone.utc)]
        with mobile.CredentialStore(
            self.credentials, clock=lambda: current[0], pairing_ttl_seconds=5, token_ttl_seconds=5
        ) as store:
            expired = store.issue_pairing_code()
            current[0] += timedelta(seconds=6)
            self.assertIsNone(store.consume_pairing_code(expired.code))

            current[0] = datetime(2026, 12, 1, tzinfo=timezone.utc)
            pair = store.issue_pairing_code()
            token = store.consume_pairing_code(pair.code)
            self.assertTrue(store.validate_token(token))
            current[0] += timedelta(seconds=6)
            self.assertFalse(store.validate_token(token))

            current[0] = datetime(2026, 12, 1, tzinfo=timezone.utc)
            pair = store.issue_pairing_code()
            token = store.consume_pairing_code(pair.code)
            self.assertTrue(store.revoke_token(token))
            self.assertFalse(store.validate_token(token))
            self.assertFalse(store.revoke_token(token))

    def test_private_run_grant_is_local_persistent_and_scoped_to_one_pairing(self):
        now = datetime.now(timezone.utc)
        current = [now]

        def devices(*args):
            return mobile.dispatch(mobile.build_parser().parse_args(
                ["private-runs", "--credentials-db", str(self.credentials), *args]
            ))["devices"]

        with mobile.CredentialStore(self.credentials, clock=lambda: current[0]) as store:
            first = store.consume_pairing_code(store.issue_pairing_code().code)
            device = devices()[0]["device"]
            second = store.consume_pairing_code(store.issue_pairing_code(assistant=True).code)
            self.assertFalse(store.allows_private_runs(first))
            devices("--allow", device)
            self.assertTrue(store.allows_private_runs(first))
            self.assertFalse(store.allows_private_runs(second))
            self.assertIsNone(store.assistant_device(first))
            with self.assertRaisesRegex(mobile.MobileError, "device_not_identified"):
                devices("--allow", "0000000000000000")
        with mobile.CredentialStore(self.credentials, clock=lambda: current[0]) as store:
            self.assertTrue(store.allows_private_runs(first))
            devices("--deny", device)
            self.assertFalse(store.allows_private_runs(first))
            devices("--allow", device)
            current[0] += timedelta(days=31)
            self.assertFalse(store.allows_private_runs(first))
            current[0] = now
            self.assertTrue(store.revoke_token(first))
            self.assertFalse(store.allows_private_runs(first))

    def test_assistant_run_project_requires_both_grants_and_is_scoped_to_one_phone(self):
        def command(device, *args):
            parsed = mobile.build_parser().parse_args(
                ["assistant-runs", "--device", device, "--credentials-db", str(self.credentials), *args])
            return mobile.dispatch(parsed)["projects"]

        with mobile.CredentialStore(self.credentials) as store:
            phone = store.consume_pairing_code(store.issue_pairing_code(assistant=True).code)
            device = store.assistant_device(phone)
            fingerprint = store.private_run_devices()[0]["device"]
            other = store.consume_pairing_code(store.issue_pairing_code(assistant=True).code)
            self.assertEqual(command(device), [])
            with self.assertRaisesRegex(mobile.MobileError, "private_run_grant_required"):
                command(device, "--allow", "research")
            store.set_private_run_access(fingerprint, enabled=True)
            self.assertEqual(command(device, "--allow", "research"), ["research"])
            self.assertEqual(command(device, "--allow", "research"), ["research"])
            self.assertEqual(store.assistant_run_projects(store.assistant_device(other)), ())
            self.assertEqual(command(device, "--deny", "research"), [])
            command(device, "--allow", "research")
            store.set_private_run_access(fingerprint, enabled=False)
            store.set_private_run_access(fingerprint, enabled=True)
            self.assertEqual(command(device), [])
            command(device, "--allow", "research")
            store.revoke_token(phone)
            self.assertEqual(store.assistant_run_projects(device), ())

    def test_local_assistant_upgrade_is_visible_to_running_gateway_for_only_selected_pairing(self):
        with mobile.CredentialStore(self.credentials) as store:
            phone = store.consume_pairing_code(store.issue_pairing_code().code)
            device = store.private_run_devices()[0]["device"]
            store.set_private_run_access(device, enabled=True)
            other = store.consume_pairing_code(store.issue_pairing_code().code)
        server = mobile.create_server(self.business, self.credentials, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        args = mobile.build_parser().parse_args(["enable-assistant", device, "--credentials-db", str(self.credentials)])
        try:
            def capability(token):
                status, payload, _ = self._request(server, "GET", "/mobile/v2/capabilities", token=token)
                self.assertEqual(status, 200)
                return payload["assistant"]

            self.assertFalse(capability(phone))
            self.assertTrue(mobile.dispatch(args)["assistant"])
            self.assertTrue(capability(phone))
            self.assertFalse(capability(other))
            credentials = server.gateway.credentials
            self.assertTrue(credentials.allows_private_runs(phone))
            identity = credentials.assistant_device(phone)
            mobile.dispatch(args)
            self.assertEqual(credentials.assistant_device(phone), identity)
            credentials.revoke_token(phone)
            with self.assertRaisesRegex(mobile.MobileError, "device_not_identified"):
                mobile.dispatch(args)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
            server.gateway.close()

    def test_pairing_code_concurrent_replay_has_one_winner(self):
        with mobile.CredentialStore(self.credentials) as store:
            pair = store.issue_pairing_code()

        def redeem(_):
            with mobile.CredentialStore(self.credentials) as store:
                return store.consume_pairing_code(pair.code)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(redeem, range(8)))
        self.assertEqual(sum(result is not None for result in results), 1)

    def _request(self, server, method, path, body=None, token=None, overview_header=None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        headers = {}
        if body is not None:
            body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if overview_header is not None:
            headers[mobile.OVERVIEW_DETAILS_HEADER] = overview_header
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        payload = json.loads(raw.decode("utf-8"))
        headers_out = dict(response.getheaders())
        status = response.status
        conn.close()
        return status, payload, headers_out

    def test_http_auth_pair_overview_and_no_remote_revoke_route(self):
        with mobile.CredentialStore(self.credentials) as store:
            pair = store.issue_pairing_code()
        server = mobile.create_server(self.business, self.credentials, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status, payload, headers = self._request(server, "GET", mobile.OVERVIEW_PATH)
            self.assertEqual(status, 401)
            self.assertEqual(payload, {"error": "unauthorized"})
            self.assertEqual(headers["Cache-Control"], "no-store, no-cache, must-revalidate, private")

            status, payload, _ = self._request(server, "POST", mobile.PAIR_PATH, {"code": pair.code})
            self.assertEqual(status, 200)
            token = payload["token"]
            self.assertTrue(token)

            status, payload, _ = self._request(server, "POST", mobile.PAIR_PATH, {"code": pair.code})
            self.assertEqual(status, 401)
            self.assertEqual(payload, {"error": "pairing_invalid"})

            status, payload, _ = self._request(server, "GET", mobile.OVERVIEW_PATH, token=token)
            self.assertEqual(status, 200)
            self.assertEqual(set(payload), {"updatedAt", "tasks", "runs", "queue", "alerts"})

            status, payload, _ = self._request(server, "POST", "/mobile/v1/revoke", {"token": token})
            self.assertEqual(status, 404)
            self.assertEqual(payload, {"error": "not_found"})
        finally:
            server.shutdown()
            server.server_close()
            server.gateway.close()
            thread.join(timeout=5)

    def test_details_header_is_opt_in_and_keeps_private_unknown_rows_empty(self):
        self.assertEqual(
            mobile._safe_canonical_timestamp("2026-12-01T03:00:00.1234567Z"),
            "2026-12-01T03:00:00Z",
        )
        self.assertEqual(
            mobile._safe_canonical_timestamp("2026-12-01T03:00:00+00:00"),
            "2026-12-01T03:00:00Z",
        )
        self.assertIsNone(mobile._safe_canonical_timestamp("2026-12-01T03:00:00"))
        safe_long_goal = "Public goal " + ("additional detail " * 30)
        safe_long_summary = mobile._safe_text_title(safe_long_goal, limit=240)
        self.assertIsNotNone(safe_long_summary)
        self.assertEqual(len(safe_long_summary), 240)
        self.assertTrue(safe_long_summary.endswith("…"))
        self.assertIsNone(
            mobile._safe_text_title(
                safe_long_goal + r" C:\Users\secret\goal",
                limit=240,
            )
        )
        conn = sqlite3.connect(self.business)
        conn.executescript(
            """
            ALTER TABLE tasks ADD COLUMN created_at TEXT;
            ALTER TABLE tasks ADD COLUMN updated_at TEXT;
            ALTER TABLE tasks ADD COLUMN brief TEXT;
            ALTER TABLE bg_runs ADD COLUMN started_at TEXT;
            ALTER TABLE bg_runs ADD COLUMN finished_at TEXT;
            ALTER TABLE bg_runs ADD COLUMN updated_at TEXT;
            ALTER TABLE gpu_queue ADD COLUMN created_at TEXT;
            ALTER TABLE gpu_queue ADD COLUMN updated_at TEXT;
            ALTER TABLE notifications ADD COLUMN created_at TEXT;
            CREATE TABLE rounds(task_id TEXT, n INTEGER);
            UPDATE tasks SET created_at='2026-12-01T00:00:00Z', updated_at='2026-12-01T01:00:00Z'
                WHERE task_id='task-title';
            UPDATE tasks SET created_at='not-a-canonical-time', updated_at='2026-12-01T02:00:00+00:00'
                WHERE task_id='task-public';
            UPDATE tasks SET brief='Public task brief with additional concrete context for the phone view and operator handoff'
                WHERE task_id='task-public';
            UPDATE bg_runs SET started_at='2026-12-01T03:00:00.1234567Z', finished_at='2026-12-01T04:00:00+00:00',
                updated_at='2026-12-01T04:00:00Z' WHERE run_key='run-title';
            UPDATE gpu_queue SET created_at='2026-12-01T05:00:00Z', updated_at='2026-12-01T06:00:00Z'
                WHERE queue_id='queue-title';
            UPDATE notifications SET created_at='2026-12-01T09:00:00Z' WHERE event_key='n-public';
            UPDATE notifications SET created_at='not-a-canonical-alert-time' WHERE event_key='n-private';
            INSERT INTO rounds(task_id,n) VALUES('task-title',3),('task-public',0);
            INSERT INTO tasks(task_id,repo_id,state,goal) VALUES
                ('task-unknown','missing','ACTIVE','C:\\Users\\secret\\unknown');
            INSERT INTO tasks(task_id,repo_id,state,goal) VALUES
                ('task-long','public','ACTIVE',
                 'Public mobile overview goal with additional context for the phone view and operator handoff');
            INSERT INTO tasks(task_id,repo_id,state,goal) VALUES
                ('task-leaky','public','ACTIVE',
                 'Public task safe context safe context safe context safe context safe context safe context safe context C:\\Users\\secret\\goal');
            UPDATE tasks SET brief='Public brief safe context safe context safe context C:\\Users\\secret\\brief'
                WHERE task_id='task-leaky';
            """
        )
        conn.commit()
        conn.close()

        with mobile.CredentialStore(self.credentials) as store:
            pair = store.issue_pairing_code()
        server = mobile.create_server(self.business, self.credentials, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status, payload, _ = self._request(server, "POST", mobile.PAIR_PATH, {"code": pair.code})
            self.assertEqual(status, 200)
            token = payload["token"]

            status, legacy, _ = self._request(server, "GET", mobile.OVERVIEW_PATH, token=token)
            self.assertEqual(status, 200)
            self.assertEqual(set(legacy), {"updatedAt", "tasks", "runs", "queue", "alerts"})
            self.assertTrue(all(set(item) == {"title", "state"} for group in ("tasks", "runs", "queue", "alerts")
                                for item in legacy[group]))

            status, ignored_header, _ = self._request(
                server, "GET", mobile.OVERVIEW_PATH, token=token, overview_header="details-v0"
            )
            self.assertEqual(status, 200)
            self.assertEqual(
                {key: value for key, value in ignored_header.items() if key != "updatedAt"},
                {key: value for key, value in legacy.items() if key != "updatedAt"},
            )

            status, detailed, headers = self._request(
                server, "GET", mobile.OVERVIEW_PATH, token=token,
                overview_header=mobile.OVERVIEW_DETAILS_VALUE,
            )
            self.assertEqual(status, 200)
            self.assertIn("X-LabOps-Overview", headers["Vary"])
            task = next(item for item in detailed["tasks"] if item.get("reference") == "task-title")
            self.assertEqual(task["project"], "public")
            self.assertNotIn("summary", task)
            self.assertEqual(task["createdAt"], "2026-12-01T00:00:00Z")
            self.assertEqual(task["updatedAt"], "2026-12-01T01:00:00Z")
            self.assertEqual(task["round"], 3)
            brief_task = next(item for item in detailed["tasks"] if item.get("reference") == "task-public")
            self.assertEqual(brief_task["title"], "Public task brief with additional concrete context for the phon…")
            self.assertEqual(
                brief_task["summary"],
                "Public task brief with additional concrete context for the phone view and operator handoff",
            )
            long_task = next(item for item in detailed["tasks"] if item.get("reference") == "task-long")
            self.assertEqual(
                long_task["summary"],
                "Public mobile overview goal with additional context for the phone view and operator handoff",
            )
            self.assertEqual(long_task["title"], "Public mobile overview goal with additional context for the pho…")
            leaky_task = next(item for item in detailed["tasks"] if item.get("reference") == "task-leaky")
            self.assertEqual(leaky_task["title"], "task-leaky")
            self.assertNotIn("summary", leaky_task)
            run = next(item for item in detailed["runs"] if item.get("reference") == "run-title")
            self.assertEqual(run["createdAt"], "2026-12-01T03:00:00Z")
            self.assertEqual(run["updatedAt"], "2026-12-01T04:00:00Z")
            queue = next(item for item in detailed["queue"] if item.get("reference") == "queue-title")
            self.assertEqual(queue["createdAt"], "2026-12-01T05:00:00Z")
            self.assertEqual(queue["updatedAt"], "2026-12-01T06:00:00Z")
            alert = next(item for item in detailed["alerts"] if item.get("reference") == "task-public")
            self.assertEqual(alert["project"], "public")
            self.assertEqual(alert["createdAt"], "2026-12-01T09:00:00Z")

            private_task = next(item for item in detailed["tasks"] if item["title"] == "机密内容")
            unknown_task = next(item for item in detailed["tasks"] if item["title"] == "来源未知")
            for item in (private_task, unknown_task):
                self.assertEqual(set(item), {"title", "state"})
            self.assertNotIn("C:\\Users\\secret\\unknown", json.dumps(detailed, ensure_ascii=False))
            self.assertNotIn("not-a-canonical-time", json.dumps(detailed, ensure_ascii=False))
            self.assertNotIn("not-a-canonical-alert-time", json.dumps(detailed, ensure_ascii=False))

            status, _, _ = self._request(
                server, "GET", mobile.OVERVIEW_PATH, overview_header=mobile.OVERVIEW_DETAILS_VALUE
            )
            self.assertEqual(status, 401)
        finally:
            server.shutdown()
            server.server_close()
            server.gateway.close()
            thread.join(timeout=5)

    def test_private_run_visibility_is_token_scoped_and_path_safe(self):
        self.assertIsNone(mobile._safe_run_basename("Ab3xQ9mN7vK2pR8sT4yU6wZ1cD5eF0gH"))
        self.assertIsNone(mobile._safe_run_basename(r"C:\Users\secret\sk-abcdefghijklmnop"))
        conn = sqlite3.connect(self.business)
        conn.executescript(
            """
            ALTER TABLE bg_runs ADD COLUMN run_dir TEXT;
            ALTER TABLE bg_runs ADD COLUMN started_at TEXT;
            ALTER TABLE bg_runs ADD COLUMN finished_at TEXT;
            ALTER TABLE bg_runs ADD COLUMN updated_at TEXT;
            ALTER TABLE bg_runs ADD COLUMN progress_hint TEXT;
            ALTER TABLE bg_runs ADD COLUMN progress_at TEXT;
            UPDATE bg_runs SET title=NULL, run_dir='C:\\Users\\secret\\readable-run',
                started_at='2026-12-01T07:00:00Z', finished_at='2026-12-01T08:00:00Z',
                updated_at='2026-12-01T08:00:00Z',
                progress_hint='{"phase":"train","step":10,"totalSteps":20,"etaSeconds":120}',
                progress_at='2026-12-01T07:59:00Z' WHERE run_key='run-private';
            """
        )
        conn.commit()
        conn.close()

        with mobile.CredentialStore(self.credentials) as store:
            first = store.consume_pairing_code(store.issue_pairing_code().code)
            second = store.consume_pairing_code(store.issue_pairing_code().code)
            first_device = store.private_run_devices()[0]["device"]
            store.set_private_run_access(first_device, enabled=True)

        server = mobile.create_server(self.business, self.credentials, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status, allowed, _ = self._request(
                server, "GET", mobile.OVERVIEW_PATH, token=first,
                overview_header=mobile.OVERVIEW_DETAILS_VALUE,
            )
            self.assertEqual(status, 200)
            private_run = next(item for item in allowed["runs"] if item["reference"] == "run-private")
            self.assertIn("readable-run", private_run["title"])
            self.assertEqual(private_run["project"], "private")
            self.assertEqual(private_run["createdAt"], "2026-12-01T07:00:00Z")
            self.assertEqual(private_run["updatedAt"], "2026-12-01T08:00:00Z")
            self.assertEqual(private_run["experimentName"], "readable-run")
            self.assertEqual(private_run["source"], "v1_private_fallback")
            self.assertTrue(private_run["privateFallback"])
            self.assertEqual(private_run["phase"], "train")
            self.assertEqual(private_run["progress"]["step"], 10)
            self.assertEqual(private_run["progress"]["totalSteps"], 20)
            self.assertEqual(private_run["eta"]["status"], "unavailable")
            self.assertEqual(private_run["eta"]["reason"], "run_ended_early")
            self.assertNotIn("C:\\Users\\secret", json.dumps(allowed, ensure_ascii=False))

            status, denied, _ = self._request(
                server, "GET", mobile.OVERVIEW_PATH, token=second,
                overview_header=mobile.OVERVIEW_DETAILS_VALUE,
            )
            self.assertEqual(status, 200)
            private_run = next(item for item in denied["runs"] if item["title"] == "机密内容")
            self.assertEqual(set(private_run), {"title", "state"})
            self.assertNotIn("readable-run", json.dumps(denied, ensure_ascii=False))
        finally:
            server.shutdown()
            server.server_close()
            server.gateway.close()
            thread.join(timeout=5)

    def test_cli_pair_and_revoke_are_local_commands(self):
        output = io.StringIO()
        with patch("labops.mobile._default_credentials_db", return_value=self.credentials), contextlib.redirect_stdout(output):
            self.assertEqual(mobile.main(["pair"]), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertGreaterEqual(len(payload["code"]), 22)

        with mobile.CredentialStore(self.credentials) as store:
            token = store.consume_pairing_code(payload["code"])
            self.assertTrue(store.validate_token(token))
            unused = store.issue_pairing_code()
        output = io.StringIO()
        with patch("labops.mobile._default_credentials_db", return_value=self.credentials), contextlib.redirect_stdout(output):
            self.assertEqual(mobile.main(["revoke", "--all"]), 0)
        self.assertEqual(json.loads(output.getvalue()), {"ok": True, "revoked": 2})
        with mobile.CredentialStore(self.credentials) as store:
            self.assertFalse(store.validate_token(token))
            self.assertIsNone(store.consume_pairing_code(unused.code))

    def test_serve_pair_flag_is_opt_in_and_preserves_default_output(self):
        class FakeCredentials:
            def __init__(self, events):
                self.events = events

            def issue_pairing_code(self):
                self.events.append("issue_pairing_code")
                return mobile.PairingCode("fixture-code", "2026-12-01T00:10:00Z")

        class FakeGateway:
            def __init__(self, events):
                self.events = events
                self.credentials = FakeCredentials(events)

            def close(self):
                self.events.append("gateway_close")

        class FakeServer:
            server_address = (mobile.HOST, mobile.PORT)

            def __init__(self, events):
                self.events = events
                self.gateway = FakeGateway(events)

            def serve_forever(self):
                self.events.append("serve_forever")
                raise KeyboardInterrupt

            def server_close(self):
                self.events.append("server_close")

        def run_serve(pair):
            events = []

            def create_server(*args, **kwargs):
                events.append("bound")
                return FakeServer(events)

            output = io.StringIO()
            with patch("labops.mobile.create_server", side_effect=create_server), \
                    contextlib.redirect_stdout(output), self.assertRaises(KeyboardInterrupt):
                mobile.serve(pair=pair)
            return events, output.getvalue().splitlines()

        events, lines = run_serve(pair=False)
        self.assertEqual(lines, ['{"ok":true,"host":"127.0.0.1","port":18741}'])
        self.assertNotIn("issue_pairing_code", events)

        events, lines = run_serve(pair=True)
        self.assertEqual(len(lines), 1)
        self.assertEqual(
            json.loads(lines[0]),
            {
                "ok": True,
                "host": "127.0.0.1",
                "port": 18741,
                "pair": {"code": "fixture-code", "expiresAt": "2026-12-01T00:10:00Z"},
            },
        )
        self.assertLess(events.index("bound"), events.index("issue_pairing_code"))
        self.assertLess(events.index("issue_pairing_code"), events.index("serve_forever"))

    def test_serve_pair_parser_and_dispatch_plumbing(self):
        default_args = mobile.build_parser().parse_args(["serve"])
        pair_args = mobile.build_parser().parse_args(["serve", "--pair"])
        self.assertFalse(default_args.pair)
        self.assertTrue(pair_args.pair)

        with patch("labops.mobile.serve") as serve:
            self.assertEqual(mobile.dispatch(pair_args), {})
        serve.assert_called_once_with(business_db=None, credentials_db=None, pair=True)

    def test_business_and_credentials_paths_must_be_distinct(self):
        with self.assertRaisesRegex(mobile.MobileError, "credentials_must_be_separate"):
            mobile.create_server(self.business, self.business, port=0)

    def test_muted_notifications_are_not_shown(self):
        conn = sqlite3.connect(self.business)
        conn.execute("INSERT INTO meta(key,value) VALUES('notify_kinds_disabled','agent_report')")
        conn.commit()
        conn.close()
        readonly = mobile.open_business_db(self.business)
        try:
            encoded = json.dumps(mobile.build_overview(readonly), ensure_ascii=False)
        finally:
            readonly.close()
        self.assertNotIn("Agent 回报", encoded)


if __name__ == "__main__":
    unittest.main()

