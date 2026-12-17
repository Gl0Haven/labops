import sqlite3
from contextlib import closing
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from labops.mobile_monitor import MetricRegistry, MobileMonitor
from labops.mobile_monitor_http import MonitorHTTP, frontend_field_contract


class _Host:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()

    def collect(self, *, managed_pids=None, now=None):
        with self.lock:
            self.calls.append(threading.current_thread().name)
        return {
            "collectedAt": "2026-12-01T12:00:00Z", "source": "windows", "status": "ok", "missing": [],
            "cpu": {"utilizationPct": 1}, "memory": {"usedMiB": 1, "totalMiB": 2},
            "disk": {"usedMiB": 1, "totalMiB": 2, "freeMiB": 1}, "network": {}, "gpu": [],
        }


class MonitorHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-monitor-http-")
        self.db = Path(self.temp.name) / "labops.db"
        conn = sqlite3.connect(self.db)
        conn.executescript(
            """
            CREATE TABLE repos(repo_id TEXT PRIMARY KEY, confidential INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE bg_runs(run_key TEXT PRIMARY KEY, repo_id TEXT, status TEXT, source TEXT, title TEXT,
                                 started_at TEXT, finished_at TEXT, progress_hint TEXT, progress_at TEXT, updated_at TEXT);
            CREATE TABLE gpu_queue(queue_id TEXT PRIMARY KEY, repo_id TEXT, status TEXT, title TEXT,
                                   created_at TEXT, updated_at TEXT);
            INSERT INTO repos VALUES('public',0);
            INSERT INTO bg_runs VALUES('run-http-123456','public','running','background_run','HTTP run',
                                       '2026-12-01T12:00:00Z',NULL,NULL,NULL,'2026-12-01T12:00:00Z');
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.temp.cleanup()

    def test_snapshot_is_cache_only_and_host_runs_on_worker(self):
        host = _Host()
        monitor = MobileMonitor(
            self.db, host=host,
            clock=lambda: datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
        )
        service = MonitorHTTP(self.db, monitor=monitor, host=host,
                              snapshot_interval_seconds=1, host_interval_seconds=5)
        try:
            payload = service.snapshot({})
            self.assertEqual(payload["schemaVersion"], "2.0")
            self.assertFalse(payload["observation"]["canStart"])
            self.assertTrue(all(name == "labops-mobile-monitor" for name in host.calls))
            filtered = service.snapshot({"runId": "run-http"})
            self.assertEqual(len(filtered["runs"]), 1)
            self.assertEqual(service.snapshot({"runId": "missing"})["runs"], [])
        finally:
            service.close()
        self.assertFalse(service.running)

    def test_frontend_contract_and_invalid_query(self):
        contract = frontend_field_contract()
        self.assertEqual(contract["schemaVersion"], "string")
        self.assertIn("gpu", contract["host"])
        self.assertIn("freshness", contract["runs[]"])
        service = MonitorHTTP(self.db, autostart=False)
        try:
            with self.assertRaisesRegex(Exception, "invalid_query"):
                service.snapshot({"secret": "value"})
        finally:
            service.close()

    def test_same_prefix_runs_have_distinct_eta_and_history(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO bg_runs SELECT 'run-http-123999',repo_id,status,source,'Other',"
                         "started_at,finished_at,progress_hint,progress_at,updated_at FROM bg_runs LIMIT 1")
        service = MonitorHTTP(self.db, monitor=MobileMonitor(self.db, host=_Host()), host=_Host())
        with closing(service):
            snapshot = service.snapshot({"runId": "run-http-123"})
            ids = [row["runId"] for row in snapshot["runs"]]
            self.assertEqual(len(set(ids)), 2)
            self.assertEqual(set(snapshot["eta"]["runs"]), set(ids))
            for selector in (ids[0], "run-http-123456"):
                filtered = service.snapshot({"runId": selector})
                self.assertEqual(len(filtered["runs"]), 1)
                row = filtered["runs"][0]
                self.assertEqual(set(filtered["eta"]["runs"]), {row["runId"]})
                self.assertEqual(filtered["history"], row["history"])

    def test_history_window_removes_earlier_observations_from_cached_series(self):
        samples = [
            {"timestamp": "2026-12-01T11:55:00Z", "step": 1},
            {"timestamp": "2026-12-01T11:59:50Z", "step": 2},
            {"timestamp": "2026-12-01T12:01:00Z", "step": 3},
        ]
        payload = {"generatedAt": "2026-12-01T12:00:00Z", "history": {"samples": samples, "windowSeconds": 900},
                   "runs": [{"runId": "my-run", "history": {"samples": samples, "windowSeconds": 900}}]}
        view = MonitorHTTP._filter_payload(payload, {"historySeconds": "60"})
        for history in (view["history"], view["runs"][0]["history"]):
            self.assertEqual(history["samples"], samples[1:2])
            self.assertEqual((history["sampleCount"], history["coverage"], history["windowSeconds"]), (1, 1.0, 60))

    def test_old_cache_is_stale_even_without_a_worker_error(self):
        service = MonitorHTTP(self.db, autostart=False)
        with closing(service):
            self.assertTrue(service.snapshot()["cache"]["stale"])
            service._last_snapshot = {"runs": []}
            service._last_success_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
            cache = service.snapshot()["cache"]
            self.assertEqual((cache["stale"], cache["lastError"]), (True, "sampling_delayed"))


if __name__ == "__main__":
    unittest.main()
