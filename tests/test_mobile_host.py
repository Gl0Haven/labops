import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from labops import gpuq
from labops.db import initialize
from labops.mobile import CredentialStore
from labops.mobile_experiments import ExperimentError
from labops.mobile_host import (
    GRANT_DB_FILENAME,
    BackgroundRunStdio,
    HostConfigStore,
    InstalledBackgroundAdapter,
    add_template,
    build_parser,
    dispatch,
    grant_device,
    list_devices,
    load_experiments,
    _decode_transport_result,
)


class FixtureBackground:
    def __init__(self, *, host_ready=True, parameter_transport="none"):
        self.host_ready = host_ready
        self.parameter_transport = parameter_transport
        self.calls = []
        self.pid = 4123
        self.started_at = "2026-12-01T00:00:00.0000000Z"

    def call(self, method, params):
        self.calls.append((method, dict(params)))
        if method == "background_host_status":
            return {
                "ownerAccountReady": self.host_ready,
                "wmiAvailable": self.host_ready,
                "hostReady": self.host_ready,
                "psEdition": "Core",
                "psVersion": "7.6.9",
                "account": "LABOPS\\owner",
                "accountSid": "S-1-5-21-fixture",
                "parameterTransport": self.parameter_transport,
            }
        if method == "background_start":
            return {
                "pid": self.pid,
                "processStartedAtUtc": self.started_at,
                "runDirectory": params["runDirectory"],
            }
        if method == "background_get":
            return {
                "status": "running",
                "pid": self.pid,
                "runDirectory": params["runDirectory"],
                "processIdentityMatches": True,
                "processStartedAtUtc": self.started_at,
            }
        if method == "background_stop":
            return {"action": "stopped", "status": "stopped", "exitCode": None}
        raise AssertionError(method)


class MobileHostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-mobile-host-")
        self.root = Path(self.temp.name) / "assistant"
        self.root.mkdir()
        self.repo = Path(self.temp.name) / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        self.entry = self.repo / "scripts" / "train.ps1"
        self.entry.write_text("Write-Output 'fixture'\n", encoding="utf-8")
        self.launcher = Path(self.temp.name) / "launcher.ps1"
        self.launcher.write_text("Write-Output 'fixture launcher'\n", encoding="utf-8")
        self.business_path = Path(self.temp.name) / "labops.db"
        self.conn = initialize(self.business_path)
        self.conn.execute(
            "INSERT INTO repos(repo_id,path,main_ref,trusted_for_exec,confidential,created_at) "
            "VALUES(?,?,?,?,?,?)",
            ("toy", str(self.repo), "refs/heads/main", 1, 0, "2026-12-01T00:00:00Z"),
        )
        self.conn.execute(
            "INSERT INTO meta(key,value) VALUES('queue_launch_mode','launcher') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        self.conn.execute(
            "INSERT INTO meta(key,value) VALUES('queue_launcher_script',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(self.launcher),),
        )
        self.credentials_path = Path(self.temp.name) / "mobile-credentials.db"
        self.credentials = CredentialStore(self.credentials_path)
        code = self.credentials.issue_pairing_code(assistant=True)
        token = self.credentials.consume_pairing_code(code.code)
        self.assertIsNotNone(token)
        self.device_id = self.credentials.conn.execute(
            "SELECT device_id FROM assistant_devices ORDER BY device_id LIMIT 1"
        ).fetchone()[0]
        self._roots = patch.object(gpuq, "_ALLOWED_ENTRY_ROOTS", (self.repo,))
        self._roots.start()
        self.services = []

    def tearDown(self):
        for service in self.services:
            service.close()
            service.grants.close()
        self._roots.stop()
        self.credentials.close()
        self.conn.close()
        self.temp.cleanup()

    def template(self, *, template_id="toy.train", parameter_transport="none", parameters=None):
        return {
            "templateId": template_id,
            "repoId": "toy",
            "title": "Fixture training",
            "entrypoint": "scripts/train.ps1",
            "context": "fixture host template",
            "runPrefix": "toy-train",
            "parameterTransport": parameter_transport,
            "parameters": parameters or [],
        }

    def grant(self, *, allow_fallback=False):
        return grant_device(
            self.root,
            self.business_path,
            self.credentials_path,
            device_id=self.device_id,
            repo_id="toy",
            operations=("view", "enqueue", "start", "stop", "retry", "resume", "cancel", "evidence"),
            allow_fallback=allow_fallback,
        )

    def add_and_load(self, template, *, fake=None):
        add_template(self.root, self.business_path, template)
        self.grant()
        service = load_experiments(
            self.root,
            self.business_path,
            background_transport=fake or FixtureBackground(),
        )
        self.assertIsNotNone(service)
        self.services.append(service)
        return service

    def test_missing_config_is_unconfigured_and_does_not_create_business_db(self):
        missing = Path(self.temp.name) / "missing.db"
        self.assertIsNone(load_experiments(self.root, missing))
        self.assertFalse(missing.exists())

    def test_load_uses_existing_db_templates_and_paired_grant(self):
        service = self.add_and_load(self.template())
        result = service.templates(self.device_id)
        self.assertEqual([item["templateId"] for item in result["templates"]], ["toy.train"])
        self.assertTrue((self.root / GRANT_DB_FILENAME).is_file())
        self.assertNotIn("entrypoint", json.dumps(result))

    def test_grant_requires_existing_active_paired_device(self):
        with self.assertRaises(ExperimentError) as error:
            grant_device(
                self.root,
                self.business_path,
                Path(self.temp.name) / "missing-credentials.db",
                device_id="unpaired-device",
                repo_id="toy",
                operations=("view",),
            )
        self.assertEqual((error.exception.status, error.exception.code), (403, "paired_device_required"))

    def test_parameterized_codex_template_is_not_silently_started(self):
        service = self.add_and_load(self.template(
            template_id="toy.codex",
            parameter_transport="codex",
            parameters=[{"name": "epochs", "type": "int", "minimum": 1, "maximum": 10}],
        ))
        queued = service.enqueue(
            self.device_id,
            {"requestId": "host-codex-enqueue", "templateId": "toy.codex", "parameters": {"epochs": 2}},
        )
        with self.assertRaises(ExperimentError) as error:
            service.start(self.device_id, {"requestId": "host-codex-start", "queueId": queued["queueId"]})
        self.assertEqual(error.exception.code, "codex_dispatch_required")

    def test_queue_context_requires_host_capability_before_start(self):
        fake = FixtureBackground(parameter_transport="none")
        HostConfigStore(self.root, create=True).set_host(parameter_transport="queue_context")
        service = self.add_and_load(self.template(
            template_id="toy.context",
            parameter_transport="queue_context",
            parameters=[{"name": "epochs", "type": "int", "minimum": 1, "maximum": 10}],
        ), fake=fake)
        queued = service.enqueue(
            self.device_id,
            {"requestId": "host-context-enqueue", "templateId": "toy.context", "parameters": {"epochs": 2}},
        )
        result = service.start(self.device_id, {"requestId": "host-context-start", "queueId": queued["queueId"]})
        self.assertEqual(result["state"], "LAUNCH_FAILED")
        self.assertEqual([name for name, _ in fake.calls], ["background_host_status"])

    def test_fallback_records_the_grant_actor_and_not_a_ds_identity(self):
        fake = FixtureBackground()
        HostConfigStore(self.root, create=True).set_host(allow_fallback=True)
        add_template(self.root, self.business_path, self.template(template_id="toy.fallback"))
        grant_device(
            self.root, self.business_path, self.credentials_path,
            device_id=self.device_id, repo_id="toy", operations=("view", "enqueue", "start"),
            preferred_actor="codex", fallback_actor="secretary", allow_fallback=True,
        )
        service = load_experiments(self.root, self.business_path, background_transport=fake)
        self.assertIsNotNone(service)
        self.services.append(service)
        queued = service.enqueue(
            self.device_id,
            {"requestId": "host-fallback-enqueue", "templateId": "toy.fallback",
             "parameters": {}, "fallback": True},
        )
        result = service.start(
            self.device_id,
            {"requestId": "host-fallback-start", "queueId": queued["queueId"], "fallback": True},
        )
        self.assertEqual(result["owner"], {"actor": "secretary", "fallbackUsed": True})
        self.assertTrue(result["dispatchAccepted"])
        self.assertNotIn(result["owner"]["actor"], {"codex", "opus", "deepseek"})

    def test_adapter_calls_only_allowlisted_private_methods_and_checks_identity(self):
        fake = FixtureBackground(parameter_transport="queue_context")
        adapter = InstalledBackgroundAdapter(BackgroundRunStdio(fake), parameter_transport="queue_context")
        run_dir = str(self.repo / "runs" / "fixture")
        result = adapter.start({
            "entrypoint": str(self.entry), "working_dir": str(self.repo),
            "context": json.dumps({"parameters": {"epochs": 2}}), "created_by": "secretary",
        }, run_dir)
        self.assertEqual((result["ok"], result["identityVerified"], result["acceptedActor"]), (True, True, "secretary"))
        self.assertEqual(
            [name for name, _ in fake.calls],
            ["background_host_status", "background_start", "background_get"],
        )
        with self.assertRaises(ExperimentError) as error:
            BackgroundRunStdio(fake).call("subprocess", {})
        self.assertEqual((error.exception.status, error.exception.code), (403, "background_method_not_allowed"))

    def test_adapter_rejects_codex_identity_before_start(self):
        fake = FixtureBackground()
        adapter = InstalledBackgroundAdapter(BackgroundRunStdio(fake))
        result = adapter.start({
            "entrypoint": str(self.entry), "working_dir": str(self.repo),
            "context": "{}", "created_by": "codex",
        }, str(self.repo / "runs" / "handoff"))
        self.assertEqual((result["ok"], result["error"]), (False, "actor_dispatch_unavailable"))
        self.assertEqual([name for name, _ in fake.calls], ["background_host_status"])

    def test_ambiguous_start_stays_pending_without_a_retry(self):
        class Ambiguous(FixtureBackground):
            def call(self, method, params):
                value = super().call(method, params)
                if method == "background_start":
                    raise ExperimentError("background_call_timeout", status=503)
                return value

        fake = Ambiguous()
        adapter = InstalledBackgroundAdapter(BackgroundRunStdio(fake))
        result = adapter.start({
            "entrypoint": str(self.entry), "working_dir": str(self.repo),
            "context": "{}", "created_by": "secretary",
        }, str(self.repo / "runs" / "ambiguous"))
        self.assertEqual(result, {"ok": True, "identityPending": True, "outcome": "outcome_unverified"})
        self.assertEqual([name for name, _ in fake.calls], ["background_host_status", "background_start"])

    def test_stdio_callback_type_error_is_one_attempt_only(self):
        calls = []

        def invoke(method, params):
            calls.append((method, params))
            raise TypeError("fixture callback failure")

        with self.assertRaises(ExperimentError) as error:
            BackgroundRunStdio(invoke).call("background_host_status", {})
        self.assertEqual(error.exception.code, "background_host_unavailable")
        self.assertEqual(len(calls), 1)

    def test_mcp_error_decoding_accepts_snake_and_camel_case(self):
        with self.assertRaises(ExperimentError) as error:
            _decode_transport_result({
                "isError": True,
                "content": [{"text": json.dumps({"code": "grant_required", "message": "private"})}],
            })
        self.assertEqual((error.exception.code, error.exception.status), ("grant_required", 403))

        class SnakeError:
            is_error = True
            content = [{"text": json.dumps({"code": "outcome_unverified", "message": "private"})}]

        with self.assertRaises(ExperimentError) as error:
            _decode_transport_result(SnakeError())
        self.assertEqual((error.exception.code, error.exception.status), ("outcome_unverified", 503))

    def test_device_list_exposes_only_non_secret_pairing_metadata(self):
        devices = list_devices(self.credentials_path)
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["deviceId"], self.device_id)
        self.assertTrue(devices[0]["active"])
        self.assertNotIn("token", json.dumps(devices[0]).lower())

    def test_cli_device_list_uses_paired_credentials_db(self):
        parsed = build_parser().parse_args([
            "--root", str(self.root), "--credentials-db", str(self.credentials_path),
            "device", "list",
        ])
        result = dispatch(parsed)
        self.assertEqual(result["devices"][0]["deviceId"], self.device_id)

    def test_host_identity_failure_does_not_call_background_start(self):
        fake = FixtureBackground(host_ready=False)
        adapter = InstalledBackgroundAdapter(BackgroundRunStdio(fake))
        result = adapter.start({
            "entrypoint": str(self.entry), "working_dir": str(self.repo), "context": "{}",
        }, str(self.repo / "runs" / "bad"))
        self.assertEqual((result["ok"], result["error"]), (False, "background_host_unavailable"))
        self.assertEqual([name for name, _ in fake.calls], ["background_host_status"])

    def test_local_cli_writes_templates_and_host_grants_not_client_payload(self):
        template = self.template(template_id="toy.cli")
        template_file = Path(self.temp.name) / "template.json"
        template_file.write_text(json.dumps(template), encoding="utf-8")
        parsed = build_parser().parse_args([
            "--root", str(self.root), "--business-db", str(self.business_path),
            "template", "add", "--file", str(template_file),
        ])
        result = dispatch(parsed)
        self.assertEqual(result["template"]["templateId"], "toy.cli")
        parsed = build_parser().parse_args([
            "--root", str(self.root), "--business-db", str(self.business_path),
            "--credentials-db", str(self.credentials_path), "grant", "add",
            "--device-id", self.device_id, "--repo-id", "toy", "--operations", "view,enqueue",
        ])
        result = dispatch(parsed)
        self.assertIn("grantId", result["grant"])
        config = HostConfigStore(self.root).read()
        self.assertEqual([item["templateId"] for item in config["templates"]], ["toy.cli"])
        self.assertNotIn("deviceId", json.dumps(config))


if __name__ == "__main__":
    unittest.main()
