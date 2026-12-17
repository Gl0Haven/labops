import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from replay_training_eta import replay_file, replay_rows  # noqa: E402


UTC = timezone.utc


def _rows(durations, *, total=40, include_total=True, counter="step"):
    at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    result = []
    for progress in range(len(durations) + 1):
        row = {
            "timestamp": at.isoformat(), counter: progress,
            "phase": "train", "progressScope": "experiment",
        }
        if include_total:
            row["totalSteps" if counter == "step" else "totalEpochs"] = total
        result.append(row)
        if progress < len(durations):
            at += timedelta(seconds=durations[progress])
    return result


class ReplayTrainingEtaTests(unittest.TestCase):
    def test_raxnet_epoch_log_fixture_is_explicitly_converted_to_cumulative_time(self):
        fixture = "\n".join([
            "Epoch: 1/4",
            "1558/1558 [====================] - 10s 6ms/step - loss: 4",
            "Epoch: 2/4",
            "1558/1558 [====================] - 10s 6ms/step - loss: 3",
            "Epoch: 3/4",
            "1558/1558 [====================] - 10s 6ms/step - loss: 2",
            "Epoch: 4/4",
            "1558/1558 [====================] - 10s 6ms/step - loss: 1",
        ])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output.log"
            path.write_text(fixture, encoding="utf-8")
            result = replay_file(path, input_format="raxnet_epoch_log",
                                 min_samples=1, warmup_samples=0)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["counter"], "epoch")
        self.assertEqual(result["target"], 4.0)
        self.assertEqual(result["terminalProgress"], 4.0)
        self.assertEqual(result["sampleCount"], 4)
        self.assertEqual(result["predictionCount"], 2)
        self.assertEqual(result["timeBasis"], "cumulative_epoch_seconds")

    def test_raxnet_epoch_log_fixture_excludes_truncated_terminal(self):
        fixture = "\n".join([
            "Epoch: 1/5",
            "1558/1558 [====================] - 10s 6ms/step - loss: 4",
            "Epoch: 2/5",
            "1558/1558 [====================] - 10s 6ms/step - loss: 3",
            "Epoch: 3/5",
            "1558/1558 [====================] - 10s 6ms/step - loss: 2",
            "Epoch: 4/5",
            "1558/1558 [====================] - 10s 6ms/step - loss: 1",
        ])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output.log"
            path.write_text(fixture, encoding="utf-8")
            result = replay_file(path, input_format="raxnet_epoch_log", min_samples=1)
        self.assertEqual(result["status"], "truncated_before_target")
        self.assertEqual(result["target"], 5.0)
        self.assertEqual(result["terminalProgress"], 4.0)
        self.assertEqual(result["predictionCount"], 0)

    def test_replay_scores_prefixes_and_records_slowdown_without_future_rows(self):
        result = replay_rows(_rows([10] * 20 + [20] * 20), warmup_samples=1)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sampleCount"], 41)
        self.assertGreater(result["predictionCount"], 0)
        self.assertGreater(result["slowdownEvidenceCount"], 0)
        self.assertIsNotNone(result["intervalHitRate"])
        self.assertIn("main", result)
        self.assertIn("tail", result)
        self.assertEqual(result["after20Percent"]["eligibleCount"], 32)
        self.assertEqual(result["after20Percent"]["predictionCount"], 32)

    def test_missing_epoch_duration_invalidates_cumulative_time(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "output.log"
            log.write_text("Epoch: 1/3\n10/10 [] - 10s 5ms/step\n"
                           "Epoch: 3/3\n10/10 [] - 10s 5ms/step\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "missing_or_repeated_epoch_duration"):
                replay_file(log, input_format="raxnet_epoch_log")

    def test_terminal_total_is_not_backfilled_into_missing_prefixes(self):
        rows = _rows([10] * 7, include_total=False)
        rows[-1]["totalSteps"] = 7
        result = replay_rows(rows)
        self.assertEqual(result["status"], "no_estimable_prefix")
        self.assertEqual(result["target"], 7.0)
        self.assertEqual(result["predictionCount"], 0)

    def test_truncated_terminal_is_excluded_even_when_it_has_a_declared_target(self):
        rows = _rows([10] * 7, total=10)
        result = replay_rows(rows)
        self.assertEqual(result["status"], "truncated_before_target")
        self.assertEqual(result["terminalProgress"], 7.0)
        self.assertEqual(result["target"], 10.0)
        self.assertEqual(result["predictionCount"], 0)

    def test_epoch_and_step_totals_cannot_be_interchanged(self):
        rows = _rows([10] * 8, counter="epoch")
        with self.assertRaisesRegex(ValueError, "counter_mismatch_total_steps"):
            replay_rows(rows, total_steps=7)
        result = replay_rows(rows, total_epochs=7)
        self.assertEqual(result["counter"], "epoch")
        self.assertEqual(result["target"], 7.0)

    def test_duplicate_samples_are_ignored_and_raw_fields_are_not_returned(self):
        rows = _rows([10] * 8)
        rows.extend([rows[2], {**rows[2], "secret": "do-not-return"}])
        result = replay_rows(rows, total_steps=7)
        self.assertEqual(result["sampleCount"], 9)
        self.assertNotIn("secret", json.dumps(result))

    def test_missing_total_is_reported_without_fabricating_eta(self):
        result = replay_rows(_rows([10] * 8, include_total=False))
        self.assertEqual(result["status"], "missing_total")
        self.assertEqual(result["predictionCount"], 0)


if __name__ == "__main__":
    unittest.main()
