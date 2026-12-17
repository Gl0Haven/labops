"""Regression tests for background-thread and timestamp robustness in the mobile gateway."""

import threading
import unittest
from unittest import mock

from labops import mobile_host
from labops.mobile_api import _created_before
from labops.mobile_experiments import ExperimentError


class CreatedBeforeTests(unittest.TestCase):
    def test_aware_instants_compare(self):
        self.assertTrue(_created_before("2026-12-01T00:00:00Z", "2026-12-02T00:00:00+00:00"))
        self.assertFalse(_created_before("2026-12-03T00:00:00Z", "2026-12-02T00:00:00Z"))

    def test_mixed_naive_and_aware_does_not_raise_or_suppress(self):
        # The reminder thread used to die on TypeError here.
        self.assertFalse(_created_before("2026-12-01T00:00:00", "2026-12-02T00:00:00Z"))
        self.assertFalse(_created_before("2026-12-01T00:00:00Z", "2026-12-02T00:00:00"))

    def test_malformed_values_do_not_suppress(self):
        self.assertFalse(_created_before("not-a-time", "2026-12-02T00:00:00Z"))
        self.assertFalse(_created_before(None, "2026-12-02T00:00:00Z"))


class BackgroundTransportRestartTests(unittest.TestCase):
    def test_failed_start_is_retried_on_next_call(self):
        transport = mobile_host._McpBackgroundTransport(startup_timeout=2.0)
        attempts = []

        def failing_paths():
            attempts.append(threading.current_thread().name)
            raise ExperimentError("background_host_unavailable", status=503)

        with mock.patch.object(transport, "_server_paths", side_effect=failing_paths):
            for _ in range(2):
                with self.assertRaises(ExperimentError):
                    transport._ensure()
                transport._thread.join(timeout=2.0)
        self.assertEqual(len(attempts), 2)

    def test_started_session_that_died_is_not_restarted(self):
        transport = mobile_host._McpBackgroundTransport(startup_timeout=0.1)
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        transport._thread = dead
        transport._session_started = True
        transport._error = RuntimeError("stdio closed")
        transport._ready.set()
        with self.assertRaises(ExperimentError):
            transport._ensure()
        self.assertIs(transport._thread, dead)


if __name__ == "__main__":
    unittest.main()
