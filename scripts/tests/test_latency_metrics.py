"""Regression tests for Android latency CSV reporting (standard library only)."""
import contextlib
import csv
import io
import sys
import tempfile
import unittest
from pathlib import Path

# Supports `python -m unittest discover -s scripts/tests -v` from repo root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from latency_metrics import write_latency_reports


def batch():
    """A fresh, deterministic fixture with two WAVs and one caption each."""
    return {
        "STARTUP": [["engine=vosk", "lang=pt", "modelUnpackMs=100", "mlkitReadyMs=50"]],
        "WAV_DONE": [["a.wav", "2.000", "0.250", "0.125"],
                     ["b.wav", "4.000", "0.800", "0.200"]],
        "RESULT": [["a.wav", "bom dia", "good morning"],
                   ["b.wav", "olá", "hello"]],
        "CAPTION": [["1", "30", "7", "12", "bom dia", "good morning"],
                    ["2", "50", "3", "5", "olá", "hello"]],
        "CAPTION_LATENCY": [["1", "10", "30", "40"], ["2", "0", "50", "50"]],
        "WAV_PIPELINE_DONE": [["a.wav", "300", "1"], ["b.wav", "900", "1"]],
    }


class LatencyMetricsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.out = Path(self.temp.name)
        self.events = batch()

    def write(self, engines=None):
        with contextlib.redirect_stdout(io.StringIO()):
            write_latency_reports({"vosk": self.events} if engines is None else engines, self.out)

    def rows(self, filename):
        with (self.out / filename).open(newline="", encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))

    def test_valid_batch_summary_and_percentiles(self):
        self.write()
        rows = self.rows("android_latency_summary.csv")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["engine"], "vosk")
        for field, expected in {
            "files": 2, "files_with_captions": 2, "captions": 2,
            "total_audio_s": 6, "total_asr_s": 1.05,
            "total_pipeline_ms": 1200, "weighted_pipeline_rtf": 0.2,
            "pipeline_ms_mean": 600, "pipeline_ms_p50": 600,
            "pipeline_ms_p95": 870, "pipeline_ms_max": 900,
            "pipeline_rtf_mean": 0.1875,
            "queue_ms_mean": 5, "queue_ms_p95": 9.5,
            "translation_ms_p50": 40, "post_asr_ms_p50": 45,
        }.items():
            with self.subTest(field=field):
                self.assertAlmostEqual(float(row[field]), expected)

    def test_per_file_and_per_caption_exports(self):
        self.write()
        files = self.rows("android_latency_by_file.csv")
        captions = self.rows("android_latency_by_caption.csv")
        self.assertEqual([r["file"] for r in files], ["a.wav", "b.wav"])
        self.assertAlmostEqual(float(files[0]["pipeline_rtf"]), 0.15)
        self.assertAlmostEqual(float(files[1]["pipeline_rtf"]), 0.225)
        self.assertEqual([r["caption_id"] for r in captions], ["1", "2"])
        self.assertEqual(int(captions[0]["post_asr_ms"]), 40)

    def test_legacy_log_does_not_create_latency_csvs(self):
        del self.events["CAPTION_LATENCY"]
        del self.events["WAV_PIPELINE_DONE"]
        self.write()
        self.assertEqual(list(self.out.iterdir()), [])

    def test_startup_only_engine_is_ignored(self):
        self.write({"parakeet": {"STARTUP": [["engine=parakeet"]]}, "vosk": self.events})
        self.assertEqual([r["engine"] for r in self.rows("android_latency_summary.csv")], ["vosk"])

    def test_two_engines_remain_separate(self):
        self.write({"vosk": self.events, "parakeet": batch()})
        self.assertEqual({r["engine"] for r in self.rows("android_latency_summary.csv")}, {"vosk", "parakeet"})
        self.assertEqual(len(self.rows("android_latency_by_file.csv")), 4)
        self.assertEqual(len(self.rows("android_latency_by_caption.csv")), 4)

    def test_missing_startup_is_rejected(self):
        del self.events["STARTUP"]
        with self.assertRaisesRegex(ValueError, "missing STARTUP"):
            self.write()

    def test_duplicate_wav_is_rejected(self):
        self.events["WAV_DONE"].append(self.events["WAV_DONE"][0][:])
        with self.assertRaisesRegex(ValueError, "repeated key"):
            self.write()
        self.assertEqual(list(self.out.iterdir()), [])

    def test_missing_result_is_rejected(self):
        self.events["RESULT"].pop()
        with self.assertRaisesRegex(ValueError, "missing or unmatched WAV/RESULT"):
            self.write()

    def test_missing_pipeline_event_is_rejected(self):
        self.events["WAV_PIPELINE_DONE"].pop()
        with self.assertRaisesRegex(ValueError, "missing or unmatched WAV/RESULT"):
            self.write()

    def test_missing_caption_latency_is_rejected(self):
        self.events["CAPTION_LATENCY"].pop()
        with self.assertRaisesRegex(ValueError, "IDs differ"):
            self.write()

    def test_incorrect_latency_arithmetic_is_rejected(self):
        self.events["CAPTION_LATENCY"][0][3] = "41"
        with self.assertRaisesRegex(ValueError, "inconsistent latency"):
            self.write()

    def test_translation_disagreement_is_rejected(self):
        self.events["CAPTION"][0][1] = "31"
        with self.assertRaisesRegex(ValueError, "inconsistent latency"):
            self.write()

    def test_negative_latency_is_rejected(self):
        self.events["CAPTION_LATENCY"][0] = ["1", "-1", "30", "29"]
        with self.assertRaisesRegex(ValueError, "inconsistent latency"):
            self.write()

    def test_invalid_audio_duration_is_rejected(self):
        for duration in ("0", "-1", "nan", "inf"):
            with self.subTest(duration=duration):
                self.events["WAV_DONE"][0][1] = duration
                with self.assertRaisesRegex(ValueError, "invalid timing or count"):
                    self.write()

    def test_invalid_caption_count_is_rejected(self):
        self.events["WAV_PIPELINE_DONE"][0][2] = "2"
        with self.assertRaisesRegex(ValueError, "caption counts do not match"):
            self.write()

    def test_malformed_event_is_rejected(self):
        self.events["CAPTION_LATENCY"][0].pop()
        with self.assertRaisesRegex(ValueError, "expected 4 fields"):
            self.write()

    def test_zero_caption_file_is_counted_as_incomplete(self):
        self.events["WAV_PIPELINE_DONE"][1][2] = "0"
        self.events["RESULT"][1] = ["b.wav", "", ""]
        self.events["CAPTION"].pop()
        self.events["CAPTION_LATENCY"].pop()
        self.write()
        row = self.rows("android_latency_summary.csv")[0]
        self.assertEqual(int(row["files"]), 2)
        self.assertEqual(int(row["files_with_captions"]), 1)
        self.assertEqual(int(row["captions"]), 1)
        self.assertEqual(float(row["translation_ms_p95"]), 30)
        self.assertEqual(int(self.rows("android_latency_by_file.csv")[1]["caption_count"]), 0)

    def test_no_captions_leaves_caption_stats_blank(self):
        self.events["CAPTION"] = []
        self.events["CAPTION_LATENCY"] = []
        for row in self.events["WAV_PIPELINE_DONE"]:
            row[2] = "0"
        for row in self.events["RESULT"]:
            row[1:] = ["", ""]
        self.write()
        row = self.rows("android_latency_summary.csv")[0]
        self.assertEqual(int(row["files_with_captions"]), 0)
        self.assertEqual(row["translation_ms_p95"], "")
        self.assertFalse((self.out / "android_latency_by_caption.csv").exists())


if __name__ == "__main__":
    unittest.main()
