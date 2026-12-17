import json
import sqlite3
import statistics
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from labops.mobile_monitor import (
    BoundedHistory,
    ETAEstimator,
    HostMetricsCollector,
    MetricRegistry,
    MonitorError,
    MobileMonitor,
    MONITOR_PATH,
    RunFileMetricsAdapter,
    _parse_progress_hint,
    _rates,
    _queue_eta,
    compare_short_control,
    handle_http_request,
    monitor_http_contract,
    normalise_metrics,
    open_monitor_db,
)


UTC = timezone.utc


class FakeHost:
    def collect(self, *, managed_pids=None, now=None):
        return {
            "collectedAt": "2026-12-01T12:00:00Z",
            "source": "windows",
            "status": "ok",
            "missing": [],
            "cpu": {"utilizationPct": 42.0},
            "memory": {"usedMiB": 1000, "totalMiB": 8000, "utilizationPct": 12.5},
            "disk": {"usedMiB": 100, "totalMiB": 1000, "freeMiB": 900, "utilizationPct": 10.0},
            "network": {"receivedBytesPerSec": 12.0, "sentBytesPerSec": 8.0},
            "gpu": [{
                "uuid": "GPU-abcd1234", "utilizationPct": 70, "memoryUsedMiB": 500,
                "memoryTotalMiB": 12000, "temperatureC": 55, "powerW": 120,
                "occupancy": "managed",
            }],
        }


class TrainingAdapter:
    def collect(self, run, now):
        return {
            "step": 20,
            "totalSteps": 100,
            "phase": "train",
            "throughput": 2.0,
            "throughputUnit": "steps/s",
            "loss": 0.25,
            "quality": {"accuracy": 0.9, "secret": "do-not-return"},
            "gpu": [{"uuid": "GPU-abcd1234", "utilization": 70, "memoryUsedMiB": 500}],
        }


class FailingAdapter:
    def collect(self, run, now):
        raise RuntimeError("SECRET path and token")


class MobileMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-monitor-")
        self.root = Path(self.temp.name)
        self.db_path = self.root / "labops.db"
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE repos(repo_id TEXT PRIMARY KEY, confidential INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE bg_runs(
                run_key TEXT PRIMARY KEY, repo_id TEXT, status TEXT, source TEXT, title TEXT,
                run_dir TEXT, script_path TEXT, pid INTEGER, started_at TEXT, finished_at TEXT,
                progress_hint TEXT, progress_at TEXT, updated_at TEXT
            );
            CREATE TABLE gpu_queue(
                queue_id TEXT PRIMARY KEY, repo_id TEXT, status TEXT, title TEXT,
                created_at TEXT, updated_at TEXT, note TEXT, entrypoint TEXT
            );
            INSERT INTO repos VALUES('public', 0);
            INSERT INTO repos VALUES('private', 1);
            INSERT INTO bg_runs VALUES(
                'run-public-1234567890', 'public', 'running', 'background_run',
                'Bird training', 'C:\\SECRET\\run', 'python train.py', 4321,
                '2026-12-01T11:58:00Z', NULL, NULL, NULL, '2026-12-01T12:00:00Z'
            );
            INSERT INTO bg_runs VALUES(
                'run-private-1234567890', 'private', 'running', 'adopted',
                'PRIVATE title', 'C:\\PRIVATE\\run', 'secret.py', 9999,
                '2026-12-01T11:58:00Z', NULL, NULL, NULL, '2026-12-01T12:00:00Z'
            );
            INSERT INTO gpu_queue VALUES(
                'queue-public-1234567890', 'public', 'WAIT_AUTO', 'Queue item',
                '2026-12-01T11:50:00Z', '2026-12-01T12:00:00Z', 'SECRET note', 'C:\\SECRET\\entry.ps1'
            );
            INSERT INTO gpu_queue VALUES(
                'queue-private-1234567890', 'private', 'WAIT_AUTO', 'PRIVATE queue',
                '2026-12-01T11:50:00Z', '2026-12-01T12:00:00Z', 'PRIVATE note', 'secret.ps1'
            );
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.temp.cleanup()

    def test_snapshot_is_public_allowlisted_and_read_only(self):
        registry = MetricRegistry()
        registry.register("training", TrainingAdapter())
        registry.register("broken", FailingAdapter())
        monitor = MobileMonitor(
            self.db_path,
            registry=registry,
            host=FakeHost(),
            clock=lambda: datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        )

        payload = monitor.observe()
        encoded = json.dumps(payload, ensure_ascii=False)
        self.assertEqual(payload["schemaVersion"], "2.0")
        self.assertEqual(payload["source"]["readOnly"], True)
        self.assertEqual(payload["observation"]["canStart"], False)
        self.assertEqual(len(payload["runs"]), 1)
        self.assertEqual(payload["runs"][0]["title"], "Bird training")
        self.assertEqual(payload["runs"][0]["project"], "public")
        self.assertEqual(payload["runs"][0]["experimentName"], "Bird training")
        self.assertEqual(payload["runs"][0]["summary"], "Bird training")
        self.assertNotIn("privateFallback", payload["runs"][0])
        self.assertEqual(payload["runs"][0]["progress"]["step"], 20)
        self.assertEqual(payload["runs"][0]["metrics"]["quality"]["accuracy"], 0.9)
        self.assertEqual(payload["runs"][0]["metrics"]["gpu"][0]["uuid"], "GPU-abcd1234")
        self.assertEqual(payload["queue"]["count"], 1)
        self.assertNotIn("SECRET", encoded)
        self.assertNotIn("PRIVATE", encoded)
        self.assertNotIn("train.py", encoded)
        self.assertEqual(payload["runs"][0]["errors"], [{"adapter": "broken", "code": "adapter_failed"}])

        readonly = open_monitor_db(self.db_path)
        with self.assertRaises(sqlite3.OperationalError):
            readonly.execute("CREATE TABLE should_not_exist(value TEXT)")
        readonly.close()

    def test_history_rejects_future_data_and_eta_uses_past_only(self):
        history = BoundedHistory(max_samples=8, max_age_seconds=3600)
        at = datetime(2026, 12, 1, 12, 2, tzinfo=UTC)
        self.assertTrue(history.append("run-1", {"timestamp": "2026-12-01T12:00:00Z", "step": 0}, observed_at=at))
        self.assertTrue(history.append("run-1", {"timestamp": "2026-12-01T12:01:00Z", "step": 60}, observed_at=at))
        self.assertFalse(history.append("run-1", {"timestamp": "2026-12-01T12:03:00Z", "step": 999}, observed_at=at))
        replay = history.replay("run-1", until=at)
        self.assertEqual([row["step"] for row in replay], [0, 60])

        estimate = ETAEstimator(min_samples=2).estimate(
            {"status": "running", "phase": "train", "step": 120, "totalSteps": 180},
            replay + [{"timestamp": "2026-12-01T12:02:00Z", "step": 120, "phase": "train"}],
            now=at,
        )
        self.assertEqual(estimate["stage"]["status"], "estimated")
        self.assertEqual(estimate["stage"]["etaSeconds"], 60)
        self.assertIsNone(estimate["experiment"]["etaSeconds"])
        self.assertEqual(estimate["experiment"]["reason"],"experiment_plan_missing")
        self.assertIsNotNone(estimate["stage"]["rangeSeconds"])

    def test_history_report_contains_bounded_series_and_known_completion_has_no_future_replay(self):
        history = BoundedHistory(max_samples=8, max_age_seconds=3600)
        start = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        self.assertTrue(history.append("run-known", {"timestamp": start, "step": 0}, observed_at=start + timedelta(minutes=2)))
        self.assertTrue(history.append("run-known", {"timestamp": start + timedelta(minutes=1), "step": 60}, observed_at=start + timedelta(minutes=2)))
        forecast_at = start + timedelta(minutes=2)
        replay = history.replay("run-known", until=forecast_at)
        estimate = ETAEstimator(min_samples=2, warmup_samples=0).estimate(
            {"status": "running", "phase": "train", "step": 120, "totalSteps": 180},
            replay + [{"timestamp": forecast_at, "step": 120, "phase": "train"}],
            now=forecast_at,
        )
        actual_at = start + timedelta(minutes=3)
        actual_seconds = (actual_at - forecast_at).total_seconds()
        self.assertEqual(estimate["stage"]["etaSeconds"], int(actual_seconds))
        self.assertTrue(all((datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")) <= forecast_at)
                            for row in replay))
        history.record_evaluation("run-known", hit=True, relative_error=0.0)
        report = history.report("run-known", now=actual_at)
        self.assertEqual([row["step"] for row in report["samples"]], [0, 60])
        self.assertEqual(report["intervalHitRate"], 1.0)
        self.assertEqual(report["medianAbsoluteRelativeError"], 0.0)

    def test_online_eta_adapts_to_sustained_slowdown_without_future_samples(self):
        start = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        trajectories = {
            "stable": [10] * 40,
            "slowdown": [10] * 20 + [20] * 20,
            "jitter": [9, 12, 11, 8] * 10,
        }
        estimator = ETAEstimator(min_samples=3, warmup_samples=1)

        def replay(durations):
            samples = []
            at = start
            for step, delta in enumerate(durations):
                samples.append({
                    "timestamp": at.isoformat(), "step": step, "totalSteps": 40,
                    "phase": "train", "progressScope": "experiment",
                })
                at += timedelta(seconds=delta)
            rows = []
            for index in range(8, 37):
                now = datetime.fromisoformat(samples[index]["timestamp"])
                # This is the online prefix: no sample at index > the current
                # observation is made available to the estimator.
                prefix = samples[:index + 1]
                self.assertTrue(all(datetime.fromisoformat(item["timestamp"]) <= now for item in prefix))
                eta = estimator.estimate(samples[index], prefix, now=now)["experiment"]
                actual = sum(durations[index:])
                rows.append({
                    "index": index,
                    "error": abs(eta["etaSeconds"] - actual) / actual,
                    "hit": eta["rangeSeconds"]["low"] <= actual <= eta["rangeSeconds"]["high"],
                    "eta": eta,
                })
            return rows

        stable = replay(trajectories["stable"])
        slow = replay(trajectories["slowdown"])
        jitter = replay(trajectories["jitter"])

        self.assertEqual(statistics.median(row["error"] for row in stable), 0.0)
        self.assertEqual(sum(row["hit"] for row in stable) / len(stable), 1.0)
        self.assertAlmostEqual(statistics.median(row["error"] for row in jitter), 0.1)
        self.assertEqual(sum(row["hit"] for row in jitter) / len(jitter), 1.0)

        # The same estimator changes to the recent contiguous rate only after
        # two observed slow intervals.  The pre-change prefix cannot know
        # about a future slowdown; after the change, the interval is widened
        # and all online forecasts cover the known remaining duration.
        before = slow[:14]
        after = slow[14:]
        self.assertAlmostEqual(statistics.median(row["error"] for row in before), 0.43961352657004826)
        self.assertEqual(sum(row["hit"] for row in before), 0)
        self.assertEqual(statistics.median(row["error"] for row in after), 0.0)
        self.assertEqual(sum(row["hit"] for row in after) / len(after), 1.0)
        first_change = after[0]["eta"]
        mature_change = after[-1]["eta"]
        self.assertEqual(first_change["rateEvidence"]["recentPerSecond"], 0.05)
        self.assertEqual(first_change["rateEvidence"]["declinePct"], 50.0)
        self.assertLess(first_change["confidence"], mature_change["confidence"])
        self.assertGreater(first_change["rangeSeconds"]["high"], first_change["etaSeconds"] * 1.5)

    def test_history_rejects_same_timestamp_and_does_not_count_same_progress_resampling(self):
        history = BoundedHistory(max_samples=8, max_age_seconds=3600)
        at = datetime(2026, 12, 1, 12, 2, tzinfo=UTC)
        self.assertTrue(history.append("run-dedup", {"timestamp": "2026-12-01T12:00:00Z", "step": 0,
                                                        "throughput": 1}, observed_at=at))
        self.assertFalse(history.append("run-dedup", {"timestamp": "2026-12-01T12:00:00Z", "step": 0,
                                                         "throughput": 100}, observed_at=at))
        samples = [
            {"timestamp": "2026-12-01T12:00:00Z", "step": 0, "throughput": 1},
            {"timestamp": "2026-12-01T12:01:00Z", "step": 0, "throughput": 100},
            {"timestamp": "2026-12-01T12:02:00Z", "step": 1, "throughput": 1},
        ]
        rates = _rates(samples, phase="train")
        self.assertNotIn(100.0, rates)
        self.assertLessEqual(max(rates), 1.0)

    def test_run_file_adapter_reads_fixed_history_only_and_filters_future(self):
        repo = self.root / "managed-repo"
        run_dir = repo / "runs" / "run-1"
        run_dir.mkdir(parents=True)
        (run_dir / "metrics.jsonl").write_text(
            "\n".join([
                '{"timestamp":"2026-12-01T12:00:00Z","step":0,"totalSteps":3,"phase":"train"}',
                '{"timestamp":"2026-12-01T12:01:00Z","step":1,"totalSteps":3,"phase":"train","loss":0.4}',
                # Same timestamp is a duplicate tail read, not a new sample.
                '{"timestamp":"2026-12-01T12:01:00Z","step":99,"totalSteps":3,"phase":"train"}',
                '{"timestamp":"2026-12-01T12:10:00Z","step":3,"totalSteps":3,"phase":"train"}',
            ]) + "\n",
            encoding="utf-8",
        )
        now = datetime(2026, 12, 1, 12, 2, tzinfo=UTC)
        raw = RunFileMetricsAdapter().collect({"_repo_path": str(repo), "run_dir": str(run_dir)}, now)
        self.assertEqual(raw["step"], 1)
        self.assertEqual([sample["step"] for sample in raw["samples"]], [0, 1])
        self.assertNotIn("99", json.dumps(raw))
        with self.assertRaisesRegex(MonitorError, "metrics_root_blocked"):
            RunFileMetricsAdapter().collect({"_repo_path": str(repo), "run_dir": str(self.root)}, now)

    def test_default_registry_connects_public_run_file_history_without_exposing_path(self):
        repo = self.root / "production-repo"
        run_dir = repo / "runs" / "run-1"
        run_dir.mkdir(parents=True)
        (run_dir / "progress.json").write_text(json.dumps({
            "timestamp": "2026-12-01T12:01:00Z", "step": 1, "totalSteps": 2,
            "phase": "train", "loss": 0.5,
            "samples": [{"timestamp": "2026-12-01T12:00:00Z", "step": 0, "totalSteps": 2}],
        }), encoding="utf-8")
        db = self.root / "production.db"
        conn = sqlite3.connect(db)
        conn.executescript(
            """
            CREATE TABLE repos(repo_id TEXT PRIMARY KEY, path TEXT, confidential INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE bg_runs(
                run_key TEXT PRIMARY KEY, repo_id TEXT, status TEXT, source TEXT, title TEXT,
                run_dir TEXT, started_at TEXT, finished_at TEXT, progress_hint TEXT,
                progress_at TEXT, updated_at TEXT
            );
            CREATE TABLE gpu_queue(queue_id TEXT PRIMARY KEY, repo_id TEXT, status TEXT, title TEXT,
                                   created_at TEXT, updated_at TEXT);
            """
        )
        conn.execute("INSERT INTO repos VALUES(?,?,0)", ("public", str(repo)))
        conn.execute(
            "INSERT INTO bg_runs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("run-file-123456", "public", "running", "background_run", "file run", str(run_dir),
             "2026-12-01T12:00:00Z", None, None, None, "2026-12-01T12:01:00Z"),
        )
        conn.commit()
        conn.close()
        monitor = MobileMonitor(
            db, host=FakeHost(),
            clock=lambda: datetime(2026, 12, 1, 12, 2, tzinfo=UTC),
        )
        payload = monitor.observe()
        run = payload["runs"][0]
        self.assertEqual(run["progress"]["step"], 1)
        self.assertEqual([sample["step"] for sample in run["history"]["samples"]], [0, 1])
        self.assertNotIn(str(repo), json.dumps(payload))

    def test_growing_jsonl_partial_write_and_sparse_phase_metadata(self):
        folder = self.root / "runs" / "current"
        folder.mkdir(parents=True)
        start = datetime(2026, 12, 1, tzinfo=UTC)
        context = {"phase": "train", "totalSteps": 400, "progressScope": "experiment",
                   "timestamp": start.isoformat(), "loss": 9}
        (folder / "progress.json").write_text(json.dumps(context), encoding="utf-8")
        path = folder / "metrics.jsonl"
        def row(i):
            return json.dumps({"timestamp": (start + timedelta(milliseconds=100*i)).isoformat(),
                               "step": i}, separators=(",", ":")).encode()
        path.write_bytes(b"\n".join(row(i) for i in range(301)) + b"\n" + row(301)[:16])
        source = RunFileMetricsAdapter(max_file_bytes=1024, max_lines=12)
        identity = {"_repo_path": str(self.root), "run_dir": str(folder)}
        at = start + timedelta(seconds=31)
        first = source.collect(identity, at)
        self.assertEqual((first["step"], first["totalSteps"], first["progressScope"]), (300, 400, "experiment"))
        self.assertNotIn("loss", first)
        self.assertGreater(len(first["samples"]), 2)
        self.assertLessEqual(len(first["samples"]), 13)  # snapshot plus at most 12 log rows
        with path.open("ab") as sink:
            sink.write(row(301)[16:] + b"\n")
        next_read = source.collect(identity, at)
        self.assertEqual(next_read["step"], 301)
        self.assertEqual(ETAEstimator().estimate(next_read, next_read["samples"], now=at)
                         ["experiment"]["etaSeconds"], 10)
        with path.open("ab") as sink:
            sink.write(json.dumps({"timestamp": at.isoformat(), "phase": "validate", "step": 1}).encode() + b"\n")
        changed = source.collect(identity, at)
        self.assertNotIn("totalSteps", changed)
        self.assertNotIn("progressScope", changed)

    def test_partial_file_reports_error_and_preserves_the_other_source(self):
        folder = self.root / "runs" / "writing"
        folder.mkdir(parents=True)
        now = datetime(2026, 12, 1, tzinfo=UTC)
        snapshot, log = folder / "progress.json", folder / "metrics.jsonl"
        row = {"timestamp": now.isoformat(), "step": 44}
        registry = MetricRegistry()
        registry.register("run_files", RunFileMetricsAdapter())
        identity = {"_repo_path": str(self.root), "run_dir": str(folder)}
        snapshot.write_text('{"timestamp":', encoding="utf-8")
        log.write_text(json.dumps(row) + "\n", encoding="utf-8")
        result, errors = registry.collect(identity, now)
        self.assertEqual(result["step"], 44)
        self.assertEqual(errors, [{"adapter": "run_files", "file": "progress.json", "code": "metrics_invalid"}])
        snapshot.write_text(json.dumps({**row, "totalSteps": 100, "loss": 0.4}), encoding="utf-8")
        result, errors = registry.collect(identity, now)
        self.assertEqual((result["step"], result["totalSteps"], result["loss"], errors), (44, 100, 0.4, []))
        log.write_text("corrupt row\n", encoding="utf-8")
        result, errors = registry.collect(identity, now)
        self.assertEqual(result["step"], 44)
        self.assertEqual(errors, [{"adapter": "run_files", "file": "metrics.jsonl", "code": "metrics_invalid"}])

    def test_default_monitor_reads_a_live_run_after_its_log_exceeds_one_megabyte(self):
        folder = self.root / "runs" / "large"
        folder.mkdir(parents=True)
        start = datetime(2026, 12, 1, 9, tzinfo=UTC)
        now = start + timedelta(seconds=10000)
        (folder / "progress.json").write_text(json.dumps({
            "timestamp": start.isoformat(), "phase": "train",
            "totalSteps": 11000, "progressScope": "experiment",
        }), encoding="utf-8")
        path = folder / "metrics.jsonl"
        with path.open("w", encoding="utf-8") as log:
            for step in range(10001):
                log.write(json.dumps({"timestamp": (start + timedelta(seconds=step)).isoformat(),
                                      "step": step, "loss": 0.5, "quality": {"accuracy": 0.89},
                                      "samples_per_second": 64}) + "\n")
        self.assertGreater(path.stat().st_size, 1024 ** 2)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("ALTER TABLE repos ADD COLUMN path TEXT")
            conn.execute("UPDATE repos SET path=? WHERE repo_id='public'", (str(self.root),))
            conn.execute("UPDATE bg_runs SET run_dir=? WHERE repo_id='public'", (str(folder),))
            conn.commit()
        runs = MobileMonitor(self.db_path, host=FakeHost(), clock=lambda: now).observe()["runs"]
        run = next(item for item in runs if item.get("progress", {}).get("step") == 10000)
        self.assertEqual(run["progress"]["totalSteps"], 11000)
        self.assertEqual(run["eta"]["experiment"]["etaSeconds"], 1000)
        self.assertGreater(len(run["history"]["samples"]), 2)
        self.assertNotIn(str(folder), json.dumps(runs))

    def test_subsecond_history_keeps_order_and_refuses_future_within_same_second(self):
        history = BoundedHistory()
        start = datetime(2026, 12, 1, tzinfo=UTC)
        at = start + timedelta(milliseconds=500)
        for delta in (250, 0, 500):
            self.assertTrue(history.append("r", {"timestamp": start + timedelta(milliseconds=delta),
                                                 "step": delta}, observed_at=at))
        self.assertFalse(history.append("r", {"timestamp": at + timedelta(microseconds=1), "step": 1000},
                                        observed_at=at))
        self.assertEqual([row["step"] for row in history.replay("r", until=at)], [0, 250, 500])

    def test_queue_filter_before_limit_and_run_selection_preserves_wait(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE gpu_queue SET status='QUEUED'")
            for i in range(8):
                db.execute("INSERT INTO gpu_queue(queue_id,repo_id,status,created_at) VALUES(?,?,?,?)",
                           (f"old-{i}", "public", "LAUNCHED", "2020-01-01T00:00:00Z"))
        monitor = MobileMonitor(self.db_path, registry=MetricRegistry(), host=FakeHost(), max_queue=1,
                                clock=lambda: datetime(2026, 12, 1, 12, 1, tzinfo=UTC))
        full = monitor.observe()
        self.assertEqual(full["queue"]["count"], 1)
        self.assertEqual(full["queue"]["items"][0]["title"], "Queue item")
        filtered = monitor.observe(run_id="absent")
        self.assertEqual(filtered["runs"], [])
        self.assertEqual(filtered["eta"]["queueStart"], full["eta"]["queueStart"])
        self.assertEqual(next(iter(full["eta"]["queueStart"].values()))["reason"], "active_run_eta_unavailable")

    def test_queue_uses_parallel_remaining_times_and_requires_duration_for_predecessor(self):
        options = dict(active_eta=[200, 300], active_run_count=2)
        first = _queue_eta({"status": "QUEUED"}, position=0, completed_durations=[], **options)
        self.assertEqual(first["etaSeconds"], 300)
        second = _queue_eta({"status": "QUEUED"}, position=1, completed_durations=[20], **options)
        self.assertEqual(second["etaSeconds"], 320)
        unknown = _queue_eta({"status": "QUEUED"}, position=1, completed_durations=[], **options)
        self.assertIsNone(unknown["etaSeconds"])

    def test_ended_or_stale_training_has_no_future_finish_time(self):
        start = datetime(2026, 12, 1, tzinfo=UTC)
        metrics = {"step": 1, "totalSteps": 10, "throughput": 2, "throughputUnit": "steps/s",
                   "timestamp": start.isoformat(), "progressScope": "experiment", "phase": "train"}
        for status in ("failed", "stopped", "orphaned", "launch_incomplete", "exited"):
            result = ETAEstimator().estimate(dict(metrics, status=status), [], now=start)
            self.assertIsNone(result["experiment"]["etaSeconds"], status)
        result = ETAEstimator().estimate(metrics, [], now=start + timedelta(minutes=10))
        self.assertEqual(result["experiment"]["status"], "stale")

    def test_registered_log_hints_support_existing_labops_rules_and_tqdm(self):
        now = datetime(2026, 12, 1, tzinfo=UTC)
        value = _parse_progress_hint("epoch 2/6 · step 10/12", now=now)
        self.assertEqual([value[k] for k in ("epoch", "totalEpochs", "step", "totalSteps")], [2, 6, 10, 12])
        self.assertNotIn("progressScope", value)
        value = _parse_progress_hint("ES private-note · eval 100/100 · fps=0.167", now=now)
        self.assertEqual([value[k] for k in ("phase", "phaseCompleted", "phaseTotal", "throughputUnit")],
                         ["eval", 100, 100, "frames/s"])
        self.assertNotIn("private-note", json.dumps(value))
        value = _parse_progress_hint(" 40%|████      | 4/10 [00:08<00:12, 2.00s/it]", now=now)
        self.assertEqual([value[k] for k in ("step", "totalSteps", "throughput", "throughputUnit")],
                         [4, 10, 0.5, "steps/s"])
        self.assertNotIn("step", _parse_progress_hint("log/4/10/data mem=32/128", now=now))

    def test_steps_eta_and_sample_throughput_use_separate_rates(self):
        start = datetime(2026, 12, 1, tzinfo=UTC)
        samples = [
            {"timestamp": start + timedelta(seconds=2 * i), "step": i, "epoch": 0,
             "phase": "train", "totalSteps": 20, "throughput": 1000, "throughputUnit": "samples/s"}
            for i in range(8)
        ]
        estimate = ETAEstimator()
        at = samples[-1]["timestamp"]
        self.assertEqual(estimate.estimate(samples[-1], samples, now=at)["stage"]["etaSeconds"], 26)
        self.assertFalse(estimate.throughput_evidence("run", samples, now=at)["triggered"])
        self.assertIsNone(estimate.estimate(samples[-1], [], now=at)["stage"]["etaSeconds"])
        for i, sample in enumerate(samples[4:]):
            sample.update(throughput=2 if i < 2 else 120, throughputUnit="steps/s" if i < 2 else "steps/min")
        self.assertFalse(estimate.throughput_evidence("run", samples, now=at)["triggered"])

    def test_eta_uses_selected_counter_and_only_matching_reported_unit(self):
        start = datetime(2026, 12, 1, tzinfo=UTC)
        samples = [{"timestamp": start + timedelta(seconds=2 * i), "step": i * 20,
                    "epoch": i, "totalEpochs": 12, "phase": "train"} for i in range(6)]
        estimate = ETAEstimator()
        at = samples[-1]["timestamp"]
        self.assertEqual(estimate.estimate(samples[-1], samples, now=at)["stage"]["etaSeconds"], 14)
        current = dict(samples[-1], throughput=30, throughputUnit="epochs/min")
        self.assertEqual(estimate.estimate(current, [], now=at)["stage"]["etaSeconds"], 14)
        for unit in ("samples/s", "steps/hour", "", "epochs"):
            current["throughputUnit"] = unit
            self.assertIsNone(estimate.estimate(current, [], now=at)["stage"]["etaSeconds"])

    def test_reported_rate_aliases_and_signed_loss_survive_history(self):
        start = datetime(2026, 12, 1, tzinfo=UTC)
        row = normalise_metrics({"samples_per_second": 40, "loss": -0.5}, source="adapter", default_timestamp=start)
        self.assertEqual(row["throughputUnit"], "samples/s")
        history = BoundedHistory()
        history.append("run", row, observed_at=start)
        self.assertEqual(history.replay("run", until=start)[0]["loss"], -0.5)

    def test_repeated_heartbeat_does_not_restart_stall_clock(self):
        start = datetime(2026, 12, 1, tzinfo=UTC)
        samples = [{"timestamp": start + timedelta(minutes=i), "step": min(i, 1), "totalSteps": 8}
                   for i in range(8)]
        at = samples[-1]["timestamp"]
        estimate = ETAEstimator()
        self.assertEqual(estimate.estimate(samples[-1], samples, now=at)["stage"]["status"], "stalled")
        self.assertEqual(estimate.estimate(dict(samples[-1], step=8), samples, now=at)["stage"]["status"], "complete")

    def test_throughput_decline_requires_sustained_samples(self):
        start = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        samples = []
        for index, throughput in enumerate((10, 10, 9, 5, 4, 4)):
            samples.append({
                "timestamp": (start + timedelta(seconds=index * 60)).isoformat(),
                "phase": "train", "step": index + 1, "throughput": throughput,
            })
        evidence = ETAEstimator(min_samples=3).throughput_evidence("run-1", samples, now=start + timedelta(minutes=6))
        self.assertTrue(evidence["triggered"])
        self.assertIn("throughput_decline", evidence["reasons"])
        self.assertFalse(any(item.get("kind") == "low_memory" for item in evidence["evidence"]))

    def test_queue_eta_does_not_mark_unknown_predecessor_ready(self):
        item = {"status": "QUEUED"}
        unknown = _queue_eta(
            item, position=0, active_eta=[], active_run_count=1,
            completed_durations=[30.0],
        )
        self.assertEqual(unknown["status"], "unknown")
        self.assertIsNone(unknown["etaSeconds"])
        self.assertEqual(unknown["reason"], "active_run_eta_unavailable")

        manual = _queue_eta(
            {"status": "WAIT_MANUAL"}, position=0, active_eta=[],
            completed_durations=[30.0],
        )
        self.assertEqual(manual["status"], "waiting")
        self.assertIsNone(manual["etaSeconds"])
        self.assertEqual(manual["reason"], "manual_approval_required")

        draft = _queue_eta({"status": "DRAFT"}, position=0, active_eta=[], completed_durations=[30.0])
        self.assertEqual(draft["status"], "waiting")
        self.assertEqual(draft["reason"], "queue_registration_pending")

        external = _queue_eta(
            item, position=0, active_eta=[], external_gpu=True,
            completed_durations=[30.0],
        )
        self.assertEqual(external["status"], "waiting")
        self.assertEqual(external["reason"], "external_gpu_busy")

        later = _queue_eta(
            item, position=1, active_eta=[], completed_durations=[30.0],
            preceding_blocked=True,
        )
        self.assertEqual(later["status"], "unknown")
        self.assertEqual(later["reason"], "preceding_queue_eta_unavailable")

    def test_evidence_items_are_joinable_by_public_run_id(self):
        class EvidenceEstimator:
            def estimate(self, current, samples, *, now=None):
                return {"experiment": {"etaSeconds": 10, "status": "estimated"}}

            def throughput_evidence(self, run_id, samples, *, now=None, external_gpu=None):
                return {
                    "runId": "wrong-or-internal",
                    "triggered": True,
                    "evidence": [{"kind": "throughput_decline", "sampleCount": 4}],
                }

        monitor = MobileMonitor(
            self.db_path, host=FakeHost(), estimator=EvidenceEstimator(),
            clock=lambda: datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        )
        snapshot = monitor.observe()
        evidence = snapshot["evidence"]
        self.assertEqual(evidence[0]["runId"], snapshot["runs"][0]["runId"])
        self.assertTrue(evidence[0]["runId"].startswith("run-public-1."))
        self.assertEqual(evidence[0]["kind"], "throughput_decline")

    def test_run_selector_returns_the_selected_history_series(self):
        at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        monitor = MobileMonitor(
            self.db_path, registry=MetricRegistry(), host=FakeHost(),
            clock=lambda: at,
        )
        monitor.history.append("run-public-1234567890", {
            "timestamp": at, "step": 20, "totalSteps": 100, "phase": "train",
        }, observed_at=at)
        payload = monitor.observe(run_id="run-public")
        self.assertEqual([row["step"] for row in payload["history"]["samples"]], [20])

    def test_http_contract_is_get_only_and_does_not_control_queue(self):
        registry = MetricRegistry()
        monitor = MobileMonitor(self.db_path, registry=registry, host=FakeHost())
        contract = monitor_http_contract()
        self.assertEqual(contract["path"], MONITOR_PATH)
        self.assertTrue(contract["readOnly"])
        self.assertEqual(handle_http_request(monitor, method="POST", path=MONITOR_PATH).status, 405)
        result = handle_http_request(monitor, method="GET", path=MONITOR_PATH)
        self.assertEqual(result.status, 200)
        self.assertEqual(result.payload["observation"]["canQueue"], False)
        self.assertEqual(handle_http_request(monitor, method="GET", path="/wrong").status, 404)
        self.assertEqual(handle_http_request(monitor, method="GET", path=MONITOR_PATH + "?historySeconds=bad").payload,
                         {"error": "invalid_history_window"})

    def test_windows_gpu_parser_and_control_comparison_are_read_only(self):
        class Result:
            returncode = 0

            def __init__(self, stdout):
                self.stdout = stdout

        calls = []

        def runner(argv, **kwargs):
            if "-Command" in argv:
                self.assertIn("GetIPStatistics()",argv[-1])
                return Result("1234,5678")
            calls.append(list(argv))
            if any(arg.startswith("--query-compute-apps=") for arg in argv):
                return Result("4321, GPU-abcd1234\n")
            return Result("GPU-abcd1234, 70, 500, 12000, 55, 120\n")

        host = HostMetricsCollector(runner=runner, clock=lambda: datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
        snapshot = host.collect(managed_pids={4321})
        self.assertEqual(snapshot["gpu"][0]["uuid"], "GPU-abcd1234")
        self.assertEqual(snapshot["gpu"][0]["memoryUsedMiB"], 500)
        self.assertEqual(snapshot["gpu"][0]["occupancy"], "managed")
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("--query" in " ".join(call) for call in calls))

        comparison = compare_short_control(
            {"sampleCount": 3, "throughput": 10, "qualityMetric": 0.8, "memoryUsedMiB": 1000, "etaSeconds": 100},
            {"sampleCount": 3, "throughput": 8, "qualityMetric": 0.81, "memoryUsedMiB": 900, "etaSeconds": 110},
        )
        self.assertTrue(comparison["triggered"])
        self.assertFalse(comparison["canStart"])
        self.assertFalse(comparison["canStop"])

    def test_gpu_without_managed_pids_is_external_and_query_failure_is_unknown(self):
        class Result:
            def __init__(self, stdout="", returncode=0):
                self.stdout = stdout
                self.returncode = returncode

        def external_runner(argv, **kwargs):
            if any(arg.startswith("--query-compute-apps=") for arg in argv):
                return Result("77, GPU-abcd1234\n")
            return Result("GPU-abcd1234, 50, 100, 12000, 52, 100\n")

        host = HostMetricsCollector(runner=external_runner)
        snapshot = host.collect(managed_pids=None)
        self.assertEqual(snapshot["gpu"][0]["uuid"], "GPU-abcd1234")
        self.assertEqual(snapshot["gpu"][0]["occupancy"], "external")

        def wddm_runner(argv, **kwargs):
            if any(arg.startswith("--query-compute-apps=") for arg in argv):
                return Result("", returncode=1)
            return Result("GPU-abcd1234, N/A, N/A, N/A, N/A, N/A\n")

        unknown = HostMetricsCollector(runner=wddm_runner).collect(managed_pids=None)
        self.assertEqual(unknown["gpu"][0]["occupancy"], "unknown")
        self.assertIn("gpu_occupancy", unknown["missing"])


if __name__ == "__main__":
    unittest.main()

