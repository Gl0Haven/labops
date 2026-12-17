import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from labops import mobile
from labops.mobile_api import ApiError
from labops.mobile_chat import ProviderError, _parse_tool_call


class MobileAssistantObserveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labops-assistant-observe-")
        root = Path(self.temp.name)
        self.business = root / "business.sqlite3"
        sqlite3.connect(self.business).close()
        self.credentials = root / "credentials.sqlite3"
        with mobile.CredentialStore(self.credentials) as store:
            pair = store.issue_pairing_code(assistant=True)
            self.token = store.consume_pairing_code(pair.code)
            self.device = store.assistant_device(self.token)
            fingerprint = store.private_run_devices()[0]["device"]
            store.set_private_run_access(fingerprint, enabled=True)
            store.set_assistant_run_project(self.device, "demo-project", enabled=True)
        self.gateway = mobile.MobileGateway(self.business, self.credentials)
        self.api = self.gateway.assistant_api()

    def tearDown(self):
        self.gateway.close()
        self.temp.cleanup()

    def _public_snapshot(self):
        return {
            "generatedAt": "2026-12-02T12:00:00Z",
            "cache": {"stale": False},
            "runs": [{
                "runId": "public-run", "project": "public", "experimentName": "public-exp",
                "summary": "public summary", "status": "running", "progress": {"step": 2},
                "eta": {"status": "estimated", "remainingSeconds": 20},
            }],
            "queue": {"count": 1},
            "host": {"cpu": 0.25, "memory": 0.5, "gpu": [{"utilizationPct": 10, "secret": "drop"}]},
            "evidence": [{"source": "public", "path": "drop"}],
        }

    def _observe(self, rows, *, query=None):
        arguments = {} if query is None else {"query": query}
        with patch.object(self.api, "monitor_snapshot", return_value=self._public_snapshot()), \
             patch("labops.mobile.build_overview", return_value={"runs": rows}):
            return self.api.agent_tool(self.device, "monitor_snapshot", arguments, "observe-1")

    def test_query_filters_after_projection_and_finds_demo_grid_history(self):
        rows = [{
            "privateFallback": True, "project": "demo-project", "state": "completed",
            "experimentName": f"unrelated_{index}", "summary": "private summary",
        } for index in range(11)]
        rows.append({
            "privateFallback": True, "project": "demo-project", "state": "completed",
            "experimentName": "demo_grid_trial_01", "summary": "SECRET private正文",
            "reference": "raw-run-id", "phase": "eval",
            "progress": {"step": 9, "totalSteps": 10, "log": "SECRET"},
            "eta": {"status": "complete", "scope": "experiment", "remainingSeconds": 0,
                    "estimatedFinishAt": "2026-12-02T12:01:00Z"},
            "freshness": {"state": "terminal", "observedAt": "2026-12-02T12:00:00Z"},
        })
        observed = self._observe(rows, query="DEMO-GRID")

        self.assertEqual(observed["runs"], [])
        self.assertEqual(len(observed["privateRuns"]), 1)
        private = observed["privateRuns"][0]
        self.assertEqual(private["experimentName"], "demo_grid_trial_01")
        self.assertEqual(private["status"], "completed")
        self.assertEqual(private["phase"], "eval")
        self.assertNotIn("reference", private)
        self.assertNotIn("summary", private)
        self.assertNotIn("privateFallback", private)
        self.assertNotIn("query", observed["search"])
        self.assertEqual(observed["search"]["scope"], "authorized_private_recent_window")
        self.assertEqual(observed["search"]["matched"], 1)
        encoded = json.dumps(observed, ensure_ascii=False)
        self.assertNotIn("SECRET", encoded)
        self.assertNotIn("raw-run-id", encoded)

        missing = self._observe(rows, query="DEMO-DOES-NOT-EXIST")
        self.assertEqual(missing["privateRuns"], [])
        self.assertEqual(missing["search"]["scope"], "authorized_private_recent_window")
        self.assertEqual(missing["search"]["matched"], 0)
        self.assertEqual(missing["search"]["windowLimit"], 100)
        self.assertNotIn("query", missing["search"])

    def test_no_project_authorization_and_other_pairing_return_no_private_rows(self):
        rows = [{
            "privateFallback": True, "project": "demo-project", "state": "running",
            "experimentName": "demo_live",
        }]
        with mobile.CredentialStore(self.credentials) as store:
            store.set_assistant_run_project(self.device, "demo-project", enabled=False)
        with patch.object(self.api, "monitor_snapshot", return_value=self._public_snapshot()), \
             patch("labops.mobile.build_overview", return_value={"runs": rows}) as build:
            observed = self.api.agent_tool(self.device, "monitor_snapshot", {}, "observe-2")
        self.assertEqual(observed["privateRuns"], [])
        build.assert_not_called()

        with mobile.CredentialStore(self.credentials) as store:
            pair = store.issue_pairing_code(assistant=True)
            other_token = store.consume_pairing_code(pair.code)
            other_device = store.assistant_device(other_token)
        with patch.object(self.api, "monitor_snapshot", return_value=self._public_snapshot()), \
             patch("labops.mobile.build_overview", return_value={"runs": rows}) as build:
            observed = self.api.agent_tool(other_device, "monitor_snapshot", {}, "observe-3")
        self.assertEqual(observed["privateRuns"], [])
        build.assert_not_called()

        with self.assertRaisesRegex(ApiError, "device_revoked"):
            with mobile.CredentialStore(self.credentials) as store:
                store.revoke_token(self.token)
            self.api.agent_tool(self.device, "monitor_snapshot", {}, "observe-4")

    def test_mixed_rows_and_sensitive_experiment_name_are_not_leaked(self):
        rows = [
            {
                "privateFallback": True, "project": "other-project", "state": "running",
                "experimentName": "demo-grid-unauthorized", "summary": "UNAUTHORIZED_SECRET",
            },
            {
                "privateFallback": True, "project": "demo-project", "state": "running",
                "experimentName": r"C:\Users\secret\train.py", "summary": "AUTHORIZED_SECRET",
                "phase": r"C:\private\command.ps1",
            },
            {"privateFallback": False, "project": "demo-project", "state": "running",
             "experimentName": "not-a-private-row", "summary": "drop"},
        ]
        observed = self._observe(rows)
        self.assertEqual(observed["runs"][0]["runId"], "public-run")
        self.assertEqual(observed["queueCount"], 1)
        self.assertEqual(observed["gpu"], [{"utilizationPct": 10}])
        self.assertEqual(len(observed["privateRuns"]), 1)
        private = observed["privateRuns"][0]
        self.assertEqual(private["project"], "demo-project")
        self.assertEqual(private["experimentName"], "实验")
        self.assertNotIn("phase", private)
        encoded = json.dumps(observed, ensure_ascii=False)
        self.assertNotIn("other-project", encoded)
        self.assertNotIn("UNAUTHORIZED_SECRET", encoded)
        self.assertNotIn("AUTHORIZED_SECRET", encoded)
        self.assertNotIn("train.py", encoded)

    def test_expired_eta_is_unavailable_and_history_stays_terminal(self):
        rows = [
            {
                "privateFallback": True, "project": "demo-project", "state": "running",
                "experimentName": "demo_live", "eta": {
                    "status": "unavailable", "remainingSeconds": -1,
                    "estimatedFinishAt": "", "reason": "checkpoint_update_due",
                },
                "freshness": {"state": "stale", "reason": "private detail"},
            },
            {
                "privateFallback": True, "project": "demo-project", "state": "completed",
                "experimentName": "demo_grid_trial_01", "eta": {
                    "status": "complete", "remainingSeconds": 0,
                },
            },
        ]
        observed = self._observe(rows, query="DEMO")
        self.assertEqual([item["status"] for item in observed["privateRuns"]], ["running", "completed"])
        live = observed["privateRuns"][0]
        self.assertEqual(live["eta"], {"status": "unavailable", "remainingSeconds": -1})
        self.assertEqual(live["freshness"]["state"], "stale")
        self.assertNotIn("reason", live["eta"])
        self.assertNotIn("reason", live["freshness"])

    def test_monitor_query_is_optional_and_bounded(self):
        parse = lambda args: _parse_tool_call({
            "id": "observe", "name": "monitor_snapshot", "arguments": json.dumps(args),
        })[2]
        self.assertEqual(parse({}), {})
        self.assertEqual(parse({"query": "DEMO-GRID"}), {"query": "DEMO-GRID"})
        for args in ({"query": "x" * 81}, {"query": None}, {"query": "x", "path": "private"}):
            with self.subTest(args=args), self.assertRaisesRegex(ProviderError, "tool_arguments_invalid"):
                parse(args)


if __name__ == "__main__":
    unittest.main()
