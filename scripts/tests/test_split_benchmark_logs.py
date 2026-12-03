"""Regression tests for Android benchmark batch separation."""
import csv
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from split_benchmark_logs import split_log, write_batches

FILES = ("tts_01.wav", "tts_02.wav")


def fixture(engine="vosk"):
    lines = [f"STARTUP\tengine={engine}\tlang=pt\tmodelUnpackMs=580\tmlkitReadyMs=124"]
    cid = 0
    for phase, batch in [("warmup", 1), ("measured", 1), ("measured", 2)]:
        lines.append(f"BENCHMARK_BEGIN\t{engine}\t{phase}\t{batch}\t2")
        for name in FILES:
            cid += 1
            lines.extend([f"WAV_DONE\t{name}\t3.000\t0.300\t0.100",
                          f"CAPTION\t{cid}\t20\t5\t5\tVocê?\tHello",
                          f"CAPTION_LATENCY\t{cid}\t1\t20\t21",
                          f"WAV_PIPELINE_DONE\t{name}\t325\t1",
                          f"RESULT\t{name}\tVocê?\tHello"])
        lines.append(f"BENCHMARK_END\t{engine}\t{phase}\t{batch}\t2\t0")
    return "\n".join(f"12-02 21:13:51.411 22668 22668 I Metrics : {line}" for line in lines)


class SplitTests(unittest.TestCase):
    def parse(self, text):
        return split_log(text, "vosk", 1, 2, FILES)

    def test_valid_batches_and_exports(self):
        batches = self.parse(fixture())
        self.assertEqual([(b['phase'], b['batch']) for b in batches],
                         [("warmup", 1), ("measured", 1), ("measured", 2)])
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "split"
            write_batches(batches, out, "vosk")
            for path in [out / "warmup/run01.txt", out / "measured/run01.txt", out / "measured/run02.txt"]:
                data = path.read_text(encoding="utf-8")
                self.assertEqual(data.count("STARTUP\t"), 1)
                self.assertEqual(data.count("RESULT\t"), 2)
                self.assertIn("Você?", data)
            with (out / "manifest.csv").open() as f:
                self.assertEqual(len(list(csv.DictReader(f))), 3)
            with self.assertRaises(ValueError):
                write_batches(batches, out, "vosk")

    def test_parakeet(self):
        self.assertEqual(len(split_log(fixture("parakeet"), "parakeet", 1, 2, FILES)), 3)

    def test_truncated_log(self):
        with self.assertRaises(ValueError):
            self.parse(fixture().rsplit("\n", 1)[0])

    def test_missing_complete_clip(self):
        lines = fixture().splitlines()
        with self.assertRaises(ValueError):
            self.parse("\n".join(lines[:2] + lines[7:]))

    def test_duplicate_clip(self):
        with self.assertRaises(ValueError):
            self.parse(fixture().replace("tts_02.wav", "tts_01.wav", 3))

    def test_reported_failure(self):
        with self.assertRaises(ValueError):
            self.parse(fixture().replace("BENCHMARK_END\tvosk\twarmup\t1\t2\t0", "BENCHMARK_END\tvosk\twarmup\t1\t2\t1"))

    def test_wrong_batch_number(self):
        with self.assertRaises(ValueError):
            self.parse(fixture().replace("BENCHMARK_BEGIN\tvosk\tmeasured\t2", "BENCHMARK_BEGIN\tvosk\tmeasured\t3"))

    def test_bad_latency(self):
        with self.assertRaises(ValueError):
            self.parse(fixture().replace("CAPTION_LATENCY\t1\t1\t20\t21", "CAPTION_LATENCY\t1\t1\t20\t99"))

    def test_wrong_engine(self):
        with self.assertRaises(ValueError):
            self.parse(fixture("parakeet"))

    def test_duplicate_startup(self):
        with self.assertRaises(ValueError):
            self.parse(fixture() + "\n" + fixture().splitlines()[0])

    def test_missing_caption(self):
        with self.assertRaises(ValueError):
            self.parse("\n".join(line for line in fixture().splitlines() if "CAPTION_LATENCY\t1\t" not in line))

    def test_extra_batch(self):
        with self.assertRaises(ValueError):
            self.parse(fixture() + "\nBENCHMARK_BEGIN\tvosk\tmeasured\t3\t2")


if __name__ == "__main__":
    unittest.main()
