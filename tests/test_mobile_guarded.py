import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from labops import mobile
from labops.mobile_run_progress import observed_progress


class GuardedPrivateRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-mobile-guarded-")
        self.root = Path(self.temp.name)
        self.business = self.root / "labops.db"
        self.state = self.root / "background-state"
        self.state.mkdir()
        self.repo = self.root / "private-repo"
        self.repo.mkdir()
        self.run_dir = self.repo / "runs" / "demo_grid_trial_01"
        self.run_dir.mkdir(parents=True)
        conn = sqlite3.connect(self.business)
        conn.executescript(
            """
            CREATE TABLE repos(repo_id TEXT PRIMARY KEY, path TEXT, confidential INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE tasks(task_id TEXT PRIMARY KEY, repo_id TEXT, state TEXT, goal TEXT);
            CREATE TABLE bg_runs(
                run_key TEXT PRIMARY KEY, repo_id TEXT, run_dir TEXT, status TEXT, source TEXT,
                title TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT,
                progress_hint TEXT, progress_at TEXT
            );
            CREATE TABLE gpu_queue(queue_id TEXT PRIMARY KEY, repo_id TEXT, status TEXT, title TEXT, note TEXT);
            CREATE TABLE notifications(event_key TEXT PRIMARY KEY, task_id TEXT, kind TEXT, status TEXT,
                                        text TEXT, last_error TEXT);
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
            """
        )
        conn.execute("INSERT INTO repos VALUES('private', ?, 1)", (str(self.repo),))
        conn.execute("INSERT INTO repos VALUES('public', ?, 0)", (str(self.root / "public-repo"),))
        conn.execute(
            "INSERT INTO bg_runs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "db-run", "private", str(self.run_dir), "running", "adopted", "Stored private run",
                "2026-12-02T08:00:00Z", None, "2026-12-02T08:00:00Z", None, None,
            ),
        )
        conn.commit()
        conn.close()
        with mobile._GUARDED_STATE_CACHE_LOCK:
            mobile._GUARDED_STATE_CACHE.clear()

    def tearDown(self):
        with mobile._GUARDED_STATE_CACHE_LOCK:
            mobile._GUARDED_STATE_CACHE.clear()
        self.temp.cleanup()

    def _write_state(self, *, status="running", status_pid=9999, finished_at=None,
                     working_directory=None, run_dir=None, script_name="train.ps1"):
        key = "a" * 64
        directory = self.state / key
        directory.mkdir()
        process_started = "2026-12-02T08:00:00Z"
        working_directory = working_directory or self.repo
        run_dir = run_dir or self.run_dir
        (directory / "launch.json").write_text(json.dumps({
            "schemaVersion": 4,
            "runDirectory": str(run_dir),
            "scriptPath": str(self.repo / script_name),
            "workingDirectory": str(working_directory),
        }), encoding="utf-8")
        (directory / "process.json").write_text(json.dumps({
            "pid": 4321,
            "processStartedAtUtc": process_started,
            "runDirectory": str(run_dir),
            "logPath": str(run_dir / "output.log"),
        }), encoding="utf-8")
        (directory / "status.json").write_text(json.dumps({
            "status": status,
            "pid": status_pid,
            "startedAtUtc": process_started,
            "finishedAtUtc": finished_at,
            "exitCode": 0 if status == "completed" else None,
        }), encoding="utf-8")
        return key

    def _overview(self, identities, *, private_runs=True):
        with patch.dict(os.environ, {"LABOPS_BG_STATE_ROOT": str(self.state)}), \
                patch("labops.mobile._guarded_process_identities", return_value=identities):
            conn = mobile.open_business_db(self.business)
            try:
                return mobile.build_overview(
                    conn,
                    now=datetime(2026, 12, 2, 8, 1, tzinfo=timezone.utc),
                    details=True,
                    private_runs=private_runs,
                )
            finally:
                conn.close()

    def test_guarded_process_identity_wins_over_status_pid_and_deduplicates_db_row(self):
        key = self._write_state()
        view = self._overview({4321: {"id": 4321, "start_utc": "2026-12-02T08:00:01Z"}})
        private = [item for item in view["runs"] if item.get("project") == "private"]
        self.assertEqual(len(private), 1)
        self.assertEqual(private[0]["reference"], key)
        self.assertEqual(private[0]["state"], "running")
        self.assertEqual(private[0]["source"], "v1_private_guarded")
        self.assertTrue(private[0]["privateFallback"])
        self.assertIn("Stored private run", private[0]["title"])

    def test_unstructured_output_log_is_not_read(self):
        origin = datetime(2026, 12, 2, 8, tzinfo=timezone.utc)
        log = self.run_dir / "output.log"
        log.write_bytes(b"unstructured progress record\n")
        os.utime(log, (origin.timestamp(), origin.timestamp()))
        for name in ("train.ps1", "run_grid.ps1"):
            with self.subTest(name=name):
                self.assertIsNone(observed_progress(
                    str(self.repo), str(self.run_dir), str(self.repo / name), origin, origin))

    def test_private_structured_progress_is_bound_to_a_live_run(self):
        self._write_state()
        progress = self.run_dir / "progress.json"
        progress.write_text(json.dumps({"phase": "validation", "step": 3, "totalSteps": 10,
                                        "timestamp": "2026-12-02T08:00:40Z", "other": "private-extra"}))
        observed = datetime(2026, 12, 2, 8, 0, 45, tzinfo=timezone.utc).timestamp()
        os.utime(progress, (observed, observed))
        view = self._overview({4321: {"id": 4321, "start_utc": "2026-12-02T08:00:00Z"}})
        item = next(row for row in view["runs"] if row.get("privateFallback"))
        self.assertEqual((item["phase"], item["progress"]["step"], item["progress"]["totalSteps"]),
                         ("validation", 3, 10))
        self.assertNotIn("private-extra", json.dumps(view))

    def test_generic_private_eta_uses_contiguous_file_or_cached_samples_from_the_verified_process(self):
        key = self._write_state()
        origin = datetime(2026, 12, 2, 8, tzinfo=timezone.utc)
        identity = {4321: {"id": 4321, "start_utc": origin.isoformat()}}
        progress = self.run_dir / "progress.json"
        metrics = self.run_dir / "metrics.jsonl"

        def snapshot(seconds, **fields):
            at = origin + timedelta(seconds=seconds)
            return {"timestamp": at.isoformat(), **fields}

        def write(path, data, seconds):
            path.write_text(data, encoding="utf-8")
            stamp = origin.timestamp() + seconds
            os.utime(path, (stamp, stamp))

        with patch.object(mobile, "_GUARDED_STATE_TTL_SECONDS", 0):
            for i in range(1, 4):
                write(progress, json.dumps(snapshot(i * 10, phase="train", epoch=i, total=12)), i * 10)
                item = self._overview(identity)["runs"][0]
                self.assertEqual(item["eta"]["remainingSeconds"], 60 if i == 3 else -1)
            self.assertEqual(item["eta"]["scope"], "stage")
            self.assertEqual(item["eta"]["basis"], "progress_history")
            self.assertEqual(item["etaScopes"]["experiment"]["reason"], "experiment_plan_missing")
            write(progress, json.dumps(snapshot(35, phase="train", epoch=1, total=12)), 35)
            self.assertEqual(self._overview(identity)["runs"][0]["eta"]["remainingSeconds"], -1)
            write(progress, json.dumps(snapshot(40, phase="eval", step=3, total=15)), 40)
            self.assertEqual(self._overview(identity)["runs"][0]["eta"]["remainingSeconds"], -1)
            lines = [snapshot(at, phase="eval", step=i, total=15, progressScope="experiment")
                     for i, at in [(4, 45), (5, 50), (6, 55)]]
            write(metrics, "".join(json.dumps(row) + "\n" for row in lines), 55)
            item = self._overview(identity)["runs"][0]
            self.assertEqual((item["eta"]["scope"], item["eta"]["remainingSeconds"]), ("experiment", 40))
            # A relaunched worker reusing the directory may see the old JSONL.
            process = self.state / key / "process.json"
            changed = json.loads(process.read_text())
            changed["processStartedAtUtc"] = (origin + timedelta(seconds=54)).isoformat()
            process.write_text(json.dumps(changed))
            identity[4321]["start_utc"] = changed["processStartedAtUtc"]
            self.assertEqual(self._overview(identity)["runs"][0]["eta"]["remainingSeconds"], -1)
            write(progress, json.dumps(snapshot(58, phase="fit", epoch=1, total=8,
                                                progressScope="trial", etaSeconds=62)), 58)
            trial = self._overview(identity)["runs"][0]
            self.assertEqual(trial["etaScopes"]["trial"]["remainingSeconds"], 60)
            self.assertEqual(trial["eta"]["remainingSeconds"], -1)

    def test_running_state_with_missing_process_is_unknown_not_running(self):
        self._write_state()
        view = self._overview({})
        private = next(item for item in view["runs"] if item.get("project") == "private")
        self.assertEqual(private["state"], "unknown")
        self.assertEqual(private["eta"]["reason"], "run_identity_unknown")
        self.assertEqual(private["freshness"]["state"], "unknown")

    def test_terminal_guarded_state_is_reported_without_process_probe(self):
        self._write_state(status="completed", status_pid=9999, finished_at="2026-12-02T08:02:00Z")
        with patch.dict(os.environ, {"LABOPS_BG_STATE_ROOT": str(self.state)}), \
                patch("labops.mobile._guarded_process_identities") as probe:
            conn = mobile.open_business_db(self.business)
            try:
                view = mobile.build_overview(
                    conn, now=datetime(2026, 12, 2, 8, 1, tzinfo=timezone.utc),
                    details=True, private_runs=True,
                )
            finally:
                conn.close()
        probe.assert_called_once_with([])
        private = next(item for item in view["runs"] if item.get("project") == "private")
        self.assertEqual(private["state"], "completed")
        self.assertEqual(private["updatedAt"], "2026-12-02T08:02:00Z")

    def test_old_terminal_state_does_not_turn_historical_db_row_into_guarded_running(self):
        self._write_state(status="completed", finished_at="2026-12-01T08:02:00Z")
        conn = sqlite3.connect(self.business)
        conn.execute(
            "UPDATE bg_runs SET status='completed', finished_at=?, updated_at=? WHERE run_key='db-run'",
            ("2026-12-01T08:02:00Z", "2026-12-01T08:02:00Z"),
        )
        conn.commit()
        conn.close()
        view = self._overview({4321: {"id": 4321, "start_utc": "2026-12-02T08:00:00Z"}})
        private = next(item for item in view["runs"] if item.get("project") == "private")
        self.assertEqual(private["state"], "completed")
        self.assertEqual(private["source"], "v1_private_fallback")

    def test_guarded_private_records_are_not_read_for_another_phone(self):
        self._write_state()
        with patch("labops.mobile._guarded_process_identities") as probe:
            view = self._overview({4321: {"id": 4321, "start_utc": "2026-12-02T08:00:00Z"}}, private_runs=False)
        probe.assert_not_called()
        private = next(item for item in view["runs"] if item["title"] == "机密内容")
        self.assertEqual(set(private), {"title", "state"})

    def test_longest_registered_public_root_wins_over_private_parent(self):
        nested = self.repo / "nested-public"
        nested.mkdir()
        conn = sqlite3.connect(self.business)
        conn.execute("INSERT INTO repos VALUES('nested-public', ?, 0)", (str(nested),))
        conn.commit()
        conn.close()
        self._write_state(working_directory=nested, run_dir=nested / "runs" / "nested-run")
        view = self._overview({4321: {"id": 4321, "start_utc": "2026-12-02T08:00:00Z"}})
        private = [item for item in view["runs"] if item.get("project") == "private"]
        self.assertEqual(len(private), 1)
        self.assertTrue(all(item.get("source") != "v1_private_guarded" for item in private))


if __name__ == "__main__":
    unittest.main()
