import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from labops import gpuq
from labops.db import initialize
from labops.mobile_experiments import (
    ExistingBusinessDB,
    ExperimentError,
    ExperimentHTTP,
    ExperimentService,
    ExperimentTemplate,
    GrantStore,
    ParameterSpec,
    TemplateRegistry,
    experiment_http_contract,
)


class FakeBackground:
    parameter_transport = "queue_context"

    def __init__(self, *, start_ok=True):
        self.start_ok = start_ok
        self.starts = []
        self.stops = []

    def start(self, queue, run_dir):
        self.starts.append((queue["queue_id"], run_dir))
        if self.start_ok:
            return {"ok": True}
        return {"ok": False, "error": "synthetic_launcher_failure"}

    def stop(self, *, run_key, run_dir, pid, process_started_at):
        self.stops.append((run_key, run_dir, pid, process_started_at))
        return {"ok": True, "identityVerified": True}

    @staticmethod
    def pid_alive(_pid):
        return True


class ActorCheckingBackground(FakeBackground):
    def __init__(self, accepted_actor, **kwargs):
        super().__init__(**kwargs)
        self.accepted_actor = accepted_actor

    def accepts(self, *, actor, fallback):
        return actor == self.accepted_actor


class MobileExperimentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-mobile-exp-")
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.entrypoint = self.repo / "scripts" / "train.ps1"
        self.entrypoint.parent.mkdir()
        self.entrypoint.write_text("Write-Output 'synthetic'\n", encoding="utf-8")
        self.launcher = self.root / "launcher.ps1"
        self.launcher.write_text("Write-Output 'launcher is only a test fixture'\n", encoding="utf-8")
        self.conn = initialize(self.root / "business.db")
        self.conn.execute(
            "INSERT INTO repos(repo_id,path,confidential,created_at) VALUES(?,?,?,?)",
            ("toy", str(self.repo), 0, "2026-12-01T00:00:00Z"),
        )
        self.grants = GrantStore(self.root / "mobile-grants.db")
        self.grants.create_grant(
            "phone-a", "toy",
            ["view", "enqueue", "cancel", "start", "stop", "priority", "retry", "resume", "evidence"],
            preferred_actor="codex", fallback_actor="opus", allow_fallback=True,
        )
        self.template = ExperimentTemplate(
            template_id="toy.train",
            repo_id="toy",
            title="Toy training",
            entrypoint="scripts/train.ps1",
            context="frozen synthetic template",
            run_prefix="toy-train",
            parameter_transport="queue_context",
            parameters=(
                ParameterSpec("epochs", "int", minimum=1, maximum=100),
                ParameterSpec("mode", "enum", choices=("safe", "fast")),
                ParameterSpec("checkpoint", "string", required=False, max_length=64),
            ),
            supports_resume=True,
            resume_parameter="checkpoint",
        )
        self.registry = TemplateRegistry([self.template])
        self.background = FakeBackground()
        self.service = ExperimentService(self.conn, self.registry, self.grants, self.background)
        self._roots = patch.object(gpuq, "_ALLOWED_ENTRY_ROOTS", (self.root,))
        self._roots.start()

    def tearDown(self):
        self._roots.stop()
        self.service.close()
        self.grants.close()
        self.conn.close()
        self.temp.cleanup()

    @staticmethod
    def _body(request_id, **kwargs):
        return {"requestId": request_id, **kwargs}

    def _set_launcher_mode(self):
        self.conn.execute(
            "INSERT INTO meta(key,value) VALUES('queue_launch_mode','launcher') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        self.conn.execute(
            "INSERT INTO meta(key,value) VALUES('queue_launcher_script',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(self.launcher),),
        )

    def test_templates_are_server_owned_and_parameters_are_typed(self):
        payload = self.service.templates("phone-a")
        self.assertEqual(payload["templates"][0]["templateId"], "toy.train")
        self.assertNotIn("entrypoint", json.dumps(payload))
        with self.assertRaises(ExperimentError) as ctx:
            self.service.enqueue("phone-a", self._body("enqueue-typed", templateId="toy.train",
                                            parameters={"epochs": "3", "mode": "safe"}))
        self.assertEqual(ctx.exception.code, "invalid_parameter_value")

    def test_parameterized_template_defaults_to_codex_dispatch_not_fixed_entrypoint(self):
        default_template = ExperimentTemplate(
            template_id="toy.default",
            repo_id="toy",
            title="Default dispatch",
            entrypoint="scripts/train.ps1",
            context="default dispatch template",
            run_prefix="toy-default",
            parameters=(ParameterSpec("epochs", "int", minimum=1, maximum=10),),
        )
        self.assertEqual(default_template.parameter_transport, "codex")
        self.registry.register(default_template)
        queued = self.service.enqueue(
            "phone-a", self._body("enqueue-codex-default", templateId="toy.default",
                                  parameters={"epochs": 2}),
        )
        self._set_launcher_mode()
        with self.assertRaises(ExperimentError) as ctx:
            self.service.start("phone-a", self._body("start-codex-default", queueId=queued["queueId"]))
        self.assertEqual(ctx.exception.code, "codex_dispatch_required")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM gpu_queue WHERE queue_id=?", (queued["queueId"],)
        ).fetchone()[0], "QUEUED")
        with self.assertRaises(ExperimentError) as ctx:
            self.service.enqueue("phone-a", self._body("enqueue-shell", templateId="toy.train",
                                            parameters={"epochs": 3, "mode": "safe"},
                                            command="pwsh secret.ps1"))
        self.assertEqual(ctx.exception.code, "control_field_forbidden")
        with self.assertRaises(ExperimentError) as ctx:
            self.service.enqueue("phone-a", self._body("enqueue-secret", templateId="toy.train",
                                            parameters={"epochs": 3, "mode": "safe", "checkpoint": "C:\\secret"}))
        self.assertEqual(ctx.exception.code, "invalid_parameter_value")

    def test_enqueue_is_idempotent_and_priority_is_visible_without_paths(self):
        body = self._body("enqueue-001", templateId="toy.train",
                          parameters={"epochs": 3, "mode": "safe"}, priority=10)
        first = self.service.enqueue("phone-a", body)
        replay = self.service.enqueue("phone-a", body)
        self.assertEqual(first, replay)
        self.assertEqual(first["owner"]["actor"], "codex")
        second = self.service.enqueue(
            "phone-a", self._body("enqueue-002", templateId="toy.train",
                       parameters={"epochs": 2, "mode": "fast"}, priority=2,
                       fallback=True),
        )
        self.assertEqual(second["owner"], {"actor": "opus", "fallbackUsed": True})
        listing = self.service.queue("phone-a")
        self.assertEqual([item["priority"] for item in listing["items"]], [10, 2])
        encoded = json.dumps(listing)
        self.assertNotIn("train.ps1", encoded)
        self.assertNotIn("launcher.ps1", encoded)
        with self.assertRaises(ExperimentError) as ctx:
            self.service.enqueue("phone-a", self._body("enqueue-001", templateId="toy.train",
                                            parameters={"epochs": 4, "mode": "safe"}, priority=10))
        self.assertEqual(ctx.exception.code, "idempotency_conflict")

    def test_start_requires_real_launcher_and_uses_background_adapter(self):
        queued = self.service.enqueue(
            "phone-a", self._body("enqueue-start", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}),
        )
        with self.assertRaises(ExperimentError) as ctx:
            self.service.start("phone-a", self._body("start-no-launcher", queueId=queued["queueId"]))
        self.assertEqual(ctx.exception.code, "launcher_unavailable")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM gpu_queue WHERE queue_id=?", (queued["queueId"],)
        ).fetchone()[0], "QUEUED")

        self._set_launcher_mode()
        start_body = self._body("start-with-launcher", queueId=queued["queueId"])
        started = self.service.start("phone-a", start_body)
        self.assertEqual(started["state"], "LAUNCHING")
        self.assertEqual(len(self.background.starts), 1)
        self.assertNotIn("entrypoint", json.dumps(started))
        self.assertEqual(self.service.start("phone-a", start_body), started)

    def test_start_is_scoped_to_one_queue_and_start_context_is_read_only(self):
        first = self.service.enqueue(
            "phone-a", self._body("enqueue-scope-1", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}, priority=1),
        )
        second = self.service.enqueue(
            "phone-a", self._body("enqueue-scope-2", templateId="toy.train",
                                  parameters={"epochs": 4, "mode": "fast"}, priority=9),
        )
        context = self.service.start_context("phone-a", queue_id=second["queueId"])
        self.assertEqual(
            {key: context[key] for key in ("queueId", "repoId", "templateId", "status")},
            {"queueId": second["queueId"], "repoId": "toy", "templateId": "toy.train", "status": "QUEUED"},
        )
        self.assertFalse(context["canFallback"])
        self._set_launcher_mode()
        allowed_service = ExperimentService(
            self.conn, self.registry, self.grants, self.background, host_allow_fallback=True,
        )
        self.assertTrue(allowed_service.start_context("phone-a", queue_id=second["queueId"])["canFallback"])
        allowed_service.close()
        started = self.service.start("phone-a", self._body("start-scoped", queueId=second["queueId"]))
        self.assertEqual(started["state"], "LAUNCHING")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM gpu_queue WHERE queue_id=?", (first["queueId"],)
        ).fetchone()[0], "QUEUED")

    def test_host_fallback_permission_does_not_bypass_adapter_actor_match(self):
        queued = self.service.enqueue(
            "phone-a", self._body("enqueue-actor-check", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}, fallback=True),
        )
        self._set_launcher_mode()
        rejecting = ActorCheckingBackground("codex")
        service = ExperimentService(
            self.conn, self.registry, self.grants, rejecting, host_allow_fallback=True,
        )
        try:
            self.assertFalse(service.start_context("phone-a", queue_id=queued["queueId"])["canFallback"])
            with self.assertRaises(ExperimentError) as ctx:
                service.start("phone-a", self._body("start-actor-check", queueId=queued["queueId"], fallback=True))
            self.assertEqual(ctx.exception.code, "actor_dispatch_unavailable")
        finally:
            service.close()

    def test_cancel_waiting_and_frozen_entrypoint_protection(self):
        queued = self.service.enqueue(
            "phone-a", self._body("enqueue-cancel", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}),
        )
        cancel_body = self._body("cancel-wait", queueId=queued["queueId"])
        cancelled = self.service.cancel("phone-a", cancel_body)
        self.assertEqual(cancelled["state"], "CANCELLED")
        self.assertEqual(self.service.cancel("phone-a", cancel_body), cancelled)

        second = self.service.enqueue(
            "phone-a", self._body("enqueue-frozen", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}),
        )
        self._set_launcher_mode()
        self.entrypoint.write_text("Write-Output 'changed'\n", encoding="utf-8")
        with self.assertRaises(ExperimentError) as ctx:
            self.service.start("phone-a", self._body("start-frozen", queueId=second["queueId"]))
        self.assertEqual(ctx.exception.code, "entrypoint_changed")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM gpu_queue WHERE queue_id=?", (second["queueId"],)
        ).fetchone()[0], "QUEUED")

    def test_failed_launch_can_retry_or_resume_only_with_grant(self):
        self._set_launcher_mode()
        self.background.start_ok = False
        queued = self.service.enqueue(
            "phone-a", self._body("enqueue-fail", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}),
        )
        failed = self.service.start("phone-a", self._body("start-fail", queueId=queued["queueId"]))
        self.assertEqual(failed["state"], "LAUNCH_FAILED")
        self.background.start_ok = True
        retry = self.service.retry("phone-a", self._body("retry-fail", queueId=queued["queueId"], priority=8))
        self.assertEqual(retry["state"], "QUEUED")
        resumed = self.service.resume(
            "phone-a", self._body("resume-fail", queueId=queued["queueId"], checkpoint="ckpt-42"),
        )
        self.assertEqual(resumed["state"], "QUEUED")
        self.assertEqual(resumed["parameters"]["checkpoint"], "ckpt-42")

    def test_priority_updates_business_row_in_order_and_replays(self):
        first = self.service.enqueue(
            "phone-a", self._body("enqueue-priority-1", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}, priority=1),
        )
        second = self.service.enqueue(
            "phone-a", self._body("enqueue-priority-2", templateId="toy.train",
                                  parameters={"epochs": 2, "mode": "fast"}, priority=5),
        )
        body = self._body("priority-action-1", queueId=first["queueId"], priority=30)
        changed = self.service.priority("phone-a", body)
        self.assertEqual(changed["operation"], "priority")
        self.assertEqual(changed["state"], "QUEUED")
        self.assertEqual(changed["priority"], 30)
        self.assertEqual(
            self.conn.execute(
                "SELECT priority FROM gpu_queue WHERE queue_id=?", (first["queueId"],)
            ).fetchone()[0],
            30,
        )
        # The sidecar retains the original ownership metadata.  A priority
        # action has one business-DB commit, so a stale sidecar value cannot
        # disagree with the scheduler or the returned receipt.
        self.assertEqual(
            self.grants.conn.execute(
                "SELECT priority FROM mobile_experiment_queue WHERE queue_id=?",
                (first["queueId"],),
            ).fetchone()[0],
            1,
        )
        self.assertEqual(self.service.priority("phone-a", body), changed)
        listing = self.service.queue("phone-a")
        self.assertEqual(
            [item["queueId"] for item in listing["items"]],
            [first["queueId"], second["queueId"]],
        )
        self.assertEqual(listing["items"][0]["priority"], 30)
        self.assertEqual(listing["items"][0]["requestId"], body["requestId"])
        durable = self.service.operation_status("phone-a", request_id=body["requestId"])
        self.assertEqual(durable["status"], "DONE")
        self.assertEqual(durable["state"], "QUEUED")
        self.assertEqual(durable["queueId"], first["queueId"])
        with self.assertRaises(ExperimentError) as ctx:
            self.service.priority("phone-a", self._body(
                body["requestId"], queueId=first["queueId"], priority=31,
            ))
        self.assertEqual(ctx.exception.code, "idempotency_conflict")
        third = self.service.enqueue(
            "phone-a", self._body("enqueue-priority-http", templateId="toy.train",
                                  parameters={"epochs": 2, "mode": "safe"}, priority=0),
        )
        http = ExperimentHTTP(self.service)
        via_http = http.handle(
            "phone-a", "POST", "/mobile/v2/experiments/priority",
            body=self._body("priority-http-1", queueId=third["queueId"], priority=11),
        )
        self.assertEqual(via_http.status, 200)
        self.assertEqual((via_http.payload["queueId"], via_http.payload["priority"]),
                         (third["queueId"], 11))
        invalid = http.handle(
            "phone-a", "POST", "/mobile/v2/experiments/priority",
            body=self._body("priority-http-invalid", queueId=third["queueId"], priority=None),
        )
        self.assertEqual((invalid.status, invalid.payload), (400, {"error": "invalid_priority"}))

    def test_legacy_sidecar_priority_migrates_only_when_business_value_is_null(self):
        first = self.service.enqueue(
            "phone-a", self._body("enqueue-priority-migrate-1", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}, priority=1),
        )
        second = self.service.enqueue(
            "phone-a", self._body("enqueue-priority-migrate-2", templateId="toy.train",
                                  parameters={"epochs": 2, "mode": "fast"}, priority=5),
        )
        device_hash = self.grants.device_hash("phone-a")
        # Simulate a legacy sidecar-only priority on a row created before v18.
        self.conn.execute(
            "UPDATE gpu_queue SET priority=NULL WHERE queue_id=?", (first["queueId"],)
        )
        self.grants.conn.execute(
            "UPDATE mobile_experiment_queue SET priority=? WHERE device_hash=? AND queue_id=?",
            (7, device_hash, first["queueId"]),
        )
        migrated = self.service.queue("phone-a")
        self.assertEqual(
            self.conn.execute(
                "SELECT priority FROM gpu_queue WHERE queue_id=?", (first["queueId"],)
            ).fetchone()[0],
            7,
        )
        self.assertEqual([item["queueId"] for item in migrated["items"]],
                         [first["queueId"], second["queueId"]])
        self.assertEqual(migrated["items"][0]["priority"], 7)

        # Once the host/business value is explicit, a stale sidecar value is
        # never allowed to overwrite it on a later listing or operation.
        self.conn.execute(
            "UPDATE gpu_queue SET priority=? WHERE queue_id=?", (2, first["queueId"])
        )
        self.grants.conn.execute(
            "UPDATE mobile_experiment_queue SET priority=? WHERE device_hash=? AND queue_id=?",
            (99, device_hash, first["queueId"]),
        )
        authoritative = self.service.queue("phone-a")
        self.assertEqual([item["queueId"] for item in authoritative["items"]],
                         [second["queueId"], first["queueId"]])
        self.assertEqual(authoritative["items"][1]["priority"], 2)
        self.assertEqual(
            self.conn.execute(
                "SELECT priority FROM gpu_queue WHERE queue_id=?", (first["queueId"],)
            ).fetchone()[0],
            2,
        )

    def test_retry_and_resume_default_to_business_priority_with_explicit_fake_launcher(self):
        queued = self.service.enqueue(
            "phone-a", self._body("enqueue-priority-retry", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}, priority=13),
        )
        device_hash = self.grants.device_hash("phone-a")
        self.grants.conn.execute(
            "UPDATE mobile_experiment_queue SET priority=? WHERE device_hash=? AND queue_id=?",
            (91, device_hash, queued["queueId"]),
        )
        self._set_launcher_mode()
        self.background.start_ok = False
        failed = self.service.start("phone-a", self._body(
            "start-priority-retry", queueId=queued["queueId"],
        ))
        self.assertEqual(failed["state"], "LAUNCH_FAILED")

        self.background.start_ok = True
        retried = self.service.retry("phone-a", self._body(
            "retry-priority-default", queueId=queued["queueId"],
        ))
        self.assertEqual(retried["priority"], 13)
        self.assertEqual(
            self.conn.execute(
                "SELECT priority FROM gpu_queue WHERE queue_id=?", (retried["queueId"],)
            ).fetchone()[0],
            13,
        )
        resumed = self.service.resume("phone-a", self._body(
            "resume-priority-default", queueId=queued["queueId"], checkpoint="ckpt-priority",
        ))
        self.assertEqual(resumed["priority"], 13)
        self.assertEqual(
            self.conn.execute(
                "SELECT priority FROM gpu_queue WHERE queue_id=?", (resumed["queueId"],)
            ).fetchone()[0],
            13,
        )

    def test_priority_never_changes_started_item_and_requires_grant(self):
        queued = self.service.enqueue(
            "phone-a", self._body("enqueue-priority-started", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}, priority=7),
        )
        self._set_launcher_mode()
        started = self.service.start("phone-a", self._body("start-priority-started", queueId=queued["queueId"]))
        self.assertEqual(started["state"], "LAUNCHING")
        with self.assertRaises(ExperimentError) as ctx:
            self.service.priority("phone-a", self._body(
                "priority-started", queueId=queued["queueId"], priority=40,
            ))
        self.assertEqual(ctx.exception.code, "queue_not_waiting")
        item = self.service.queue("phone-a")["items"][0]
        self.assertEqual(item["priority"], 7)
        self.assertEqual(item["requestId"], "start-priority-started")

        self.grants.create_grant(
            "phone-b", "toy", ["view", "enqueue"], preferred_actor="codex",
            fallback_actor=None, allow_fallback=False,
        )
        other = self.service.enqueue(
            "phone-b", self._body("enqueue-priority-denied", templateId="toy.train",
                                  parameters={"epochs": 2, "mode": "safe"}),
        )
        with self.assertRaises(ExperimentError) as ctx:
            self.service.priority("phone-b", self._body(
                "priority-denied", queueId=other["queueId"], priority=2,
            ))
        self.assertEqual(ctx.exception.code, "operation_not_granted")

    def test_operation_status_reads_durable_ledger_and_is_device_scoped(self):
        queued = self.service.enqueue(
            "phone-a", self._body("enqueue-operation-ledger", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}),
        )
        done = self.service.operation_status("phone-a", request_id="enqueue-operation-ledger")
        self.assertEqual(done["status"], "DONE")
        self.assertEqual(done["operation"], "enqueue")
        self.assertEqual(done["queueId"], queued["queueId"])
        self.assertEqual(done["observed"], "durable")

        pending_id = "pending-operation-1"
        self.grants.claim_operation(
            self.grants.device_hash("phone-a"), pending_id, "priority", "a" * 64,
            "2026-12-01T00:00:00Z",
        )
        pending = self.service.operation_status("phone-a", request_id=pending_id)
        self.assertEqual((pending["status"], pending["state"], pending["observed"]),
                         ("PENDING", "UNKNOWN", "durable"))

        self.grants.create_grant(
            "phone-b", "toy", ["view"], preferred_actor="codex",
            fallback_actor=None, allow_fallback=False,
        )
        with self.assertRaises(ExperimentError) as ctx:
            self.service.operation_status("phone-b", request_id="enqueue-operation-ledger")
        self.assertEqual(ctx.exception.code, "operation_not_found")

        http = ExperimentHTTP(self.service)
        queried = http.handle(
            "phone-a", "GET",
            "/mobile/v2/experiments/operations?requestId=enqueue-operation-ledger",
        )
        self.assertEqual(queried.status, 200)
        self.assertEqual(queried.payload["queueId"], queued["queueId"])
        missing = http.handle(
            "phone-a", "GET",
            "/mobile/v2/experiments/operations?requestId=missing-operation-1",
        )
        self.assertEqual((missing.status, missing.payload), (404, {"error": "operation_not_found"}))

    def test_stop_requires_linked_run_identity_and_evidence_is_observe_only(self):
        self._set_launcher_mode()
        queued = self.service.enqueue(
            "phone-a", self._body("enqueue-stop", templateId="toy.train",
                                  parameters={"epochs": 3, "mode": "safe"}),
        )
        self.service.start("phone-a", self._body("start-stop", queueId=queued["queueId"]))
        run_key = "a" * 64
        self.conn.execute(
            "INSERT INTO bg_runs(run_key,repo_id,run_dir,script_path,status,pid,started_at,"
            "updated_at,process_started_at,source,orphaned) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (run_key, "toy", str(self.root / "runs" / "run-a"), str(self.entrypoint), "running", 4321,
            "2099-12-01T00:00:01Z", "2099-12-01T00:00:02Z", "2099-12-01T00:00:00Z",
             "background_run", 0),
        )
        gpuq.queue_tick(self.conn, now_ts="2026-12-01T00:01:00Z", pid_alive=lambda _pid: True,
                        launcher=self.background.start)
        stopped = self.service.stop("phone-a", self._body("stop-run", queueId=queued["queueId"]))
        self.assertEqual(stopped["state"], "STOP_REQUESTED")
        self.assertEqual(self.background.stops[0][0], run_key)

        evidence = self.service.speedup_evidence(
            "phone-a", self._body(
                "evidence-1", queueId=queued["queueId"],
                before={"sampleCount": 3, "throughput": 10, "qualityMetric": 0.8},
                after={"sampleCount": 3, "throughput": 7, "qualityMetric": 0.81},
            ),
        )
        self.assertTrue(evidence["result"]["triggered"])
        self.assertEqual(evidence["result"]["action"], "observe_only")
        self.assertFalse(evidence["result"]["canStart"])
        self.assertNotIn("qualityMetric", json.dumps(evidence))

    def test_http_contract_and_grant_boundary(self):
        contract = experiment_http_contract()
        self.assertTrue(contract["serverOwnedTemplate"])
        self.assertIn("command", contract["forbiddenClientFields"])
        self.assertEqual(contract["routes"]["GET /queue"]["prioritySource"], "gpu_queue.priority")
        http = ExperimentHTTP(self.service)
        templates = http.handle("phone-a", "GET", "/mobile/v2/experiments/templates")
        self.assertEqual(templates.status, 200)
        context = http.handle("phone-a", "GET", "/mobile/v2/experiments/start-context?queueId=unknown")
        self.assertEqual(context.status, 404)
        denied = http.handle("unknown-device", "GET", "/mobile/v2/experiments/templates?repoId=toy")
        self.assertEqual(denied.status, 403)
        invalid = http.handle("phone-a", "POST", "/mobile/v2/experiments/enqueue", body={
            "requestId": "http-001", "templateId": "toy.train", "parameters": {"epochs": 2, "mode": "safe"},
            "argv": ["--secret"],
        })
        self.assertEqual(invalid.status, 400)
        self.assertEqual(invalid.payload, {"error": "control_field_forbidden"})

    def test_business_path_cannot_implicitly_create_or_migrate_db(self):
        with self.assertRaises(ExperimentError) as ctx:
            ExperimentService(self.root / "not-configured.db", self.registry, self.grants, self.background)
        self.assertEqual(ctx.exception.code, "business_db_provider_required")
        with self.assertRaises(ExperimentError) as ctx:
            ExistingBusinessDB(self.root / "does-not-exist.db")
        self.assertEqual(ctx.exception.code, "business_db_unavailable")


if __name__ == "__main__":
    unittest.main()
