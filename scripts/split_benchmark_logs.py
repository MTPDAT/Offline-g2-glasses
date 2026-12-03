#!/usr/bin/env python3
"""Split one Android instrumentation invocation into validated, scorer-ready batches.

Each output log includes the original session STARTUP (not a new startup measurement).
Warm-ups are preserved under warmup/ and measured batches under measured/.
The input must contain one engine, one startup and complete, ordered batch markers.
"""
import argparse
import csv
import math
import re
from pathlib import Path

EVENT = re.compile(r"(?:^|\bMetrics\s*:\s*)(STARTUP|BENCHMARK_BEGIN|BENCHMARK_END|WAV_DONE|WAV_PIPELINE_DONE|CAPTION|CAPTION_LATENCY|RESULT)\t(.*)$")
EXPECTED_FILES = tuple(f"tts_{i:02d}.wav" for i in range(1, 13))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate_batch(events, expected_files):
    """Validate completeness per clip, not merely the total number of events."""
    current = []
    completed = []
    seen_ids = set()
    widths = {"WAV_DONE": 4, "WAV_PIPELINE_DONE": 3, "CAPTION": 6,
              "CAPTION_LATENCY": 4, "RESULT": 3}
    for event, fields in events:
        require(event in widths and len(fields) == widths[event], f"Malformed {event}")
        current.append((event, fields))
        if event != "RESULT":
            continue
        name, source, english = fields
        require(bool(source.strip() and english.strip()), f"{name}: empty result")
        grouped = {key: [f for e, f in current if e == key] for key in widths}
        for key in ("WAV_DONE", "WAV_PIPELINE_DONE"):
            require(len(grouped[key]) == 1 and grouped[key][0][0] == name,
                    f"{name}: missing, duplicate or mismatched {key}")
        _, audio, wall, rtf = grouped["WAV_DONE"][0]
        audio, wall, rtf = map(float, (audio, wall, rtf))
        require(all(math.isfinite(v) for v in (audio, wall, rtf)) and audio > 0
                and wall >= 0 and rtf >= 0, f"{name}: invalid ASR timing")
        _, pipeline, count = grouped["WAV_PIPELINE_DONE"][0]
        pipeline, count = int(pipeline), int(count)
        require(pipeline >= 0 and count > 0, f"{name}: invalid pipeline timing/count")
        caps = grouped["CAPTION"]
        latency = grouped["CAPTION_LATENCY"]
        require(len(caps) == len(latency) == count, f"{name}: caption count mismatch")
        cap_ids = [f[0] for f in caps]
        latency_ids = [f[0] for f in latency]
        require(len(set(cap_ids)) == count and set(cap_ids) == set(latency_ids)
                and not seen_ids.intersection(cap_ids), f"{name}: duplicate/mismatched caption IDs")
        seen_ids.update(cap_ids)
        translations = {f[0]: int(f[1]) for f in caps}
        for cid, queue, translate, post in latency:
            q, t, p = map(int, (queue, translate, post))
            require(min(q, t, p) >= 0 and q + t == p and translations[cid] == t,
                    f"{name}: inconsistent caption latency")
        require(all(f[4].strip() and f[5].strip() for f in caps), f"{name}: empty caption")
        completed.append(name)
        current = []
    require(not current, "Incomplete final clip (missing RESULT)")
    require(tuple(completed) == tuple(expected_files),
            f"Dataset mismatch: expected {list(expected_files)}, got {completed}")


def split_log(text, engine, warmups, repetitions, expected_files=EXPECTED_FILES):
    require(engine in ("vosk", "parakeet"), "Unsupported engine")
    require(0 <= warmups <= 10 and 1 <= repetitions <= 100, "Invalid batch counts")
    plan = [("warmup", n) for n in range(1, warmups + 1)] + [
        ("measured", n) for n in range(1, repetitions + 1)]
    startup = None
    batches = []
    active = None
    for number, line in enumerate(text.splitlines(), 1):
        match = EVENT.search(line)
        if not match:
            continue
        event, fields = match.group(1), match.group(2).split("\t")
        if event == "STARTUP":
            require(startup is None and active is None and not batches, "Expected exactly one STARTUP")
            kv = dict(f.split("=", 1) for f in fields if "=" in f)
            require(kv.get("engine") == engine and kv.get("lang") == "pt", "STARTUP engine/language mismatch")
            require(all(k in kv and int(kv[k]) >= 0 for k in ("modelUnpackMs", "mlkitReadyMs")), "Invalid STARTUP timing")
            startup = line
        elif event == "BENCHMARK_BEGIN":
            require(startup is not None and active is None, f"Line {number}: unexpected BEGIN")
            require(len(fields) == 4 and len(batches) < len(plan), "Unexpected batch marker")
            phase, index = plan[len(batches)]
            require(fields == [engine, phase, str(index), str(len(expected_files))],
                    f"Line {number}: BEGIN does not match expected plan")
            active = {"phase": phase, "batch": index, "lines": [startup, line], "events": []}
        elif event == "BENCHMARK_END":
            require(active is not None, f"Line {number}: END without BEGIN")
            require(fields == [engine, active["phase"], str(active["batch"]), str(len(expected_files)), "0"],
                    f"Line {number}: END mismatch or reported failures")
            validate_batch(active["events"], expected_files)
            active["lines"].append(line)
            batches.append(active)
            active = None
        else:
            require(active is not None, f"Line {number}: {event} outside benchmark batch")
            active["lines"].append(line)
            active["events"].append((event, fields))
    require(startup is not None and active is None and len(batches) == len(plan),
            f"Incomplete run: expected {len(plan)} batches, found {len(batches)} complete")
    return batches


def write_batches(batches, out, engine):
    out = Path(out)
    # Never mix old and new trials. Validate all input before creating any output.
    require(not out.exists() or (out.is_dir() and not any(out.iterdir())),
            f"Output directory is not empty: {out}; choose a new directory")
    out.mkdir(parents=True, exist_ok=True)
    manifest = []
    for batch in batches:
        phase, index = batch["phase"], batch["batch"]
        rel = Path(phase) / f"run{index:02d}.txt"
        dest = out / rel
        dest.parent.mkdir(exist_ok=True)
        dest.write_text("\n".join(batch["lines"]) + "\n", encoding="utf-8")
        manifest.append({"engine": engine, "phase": phase, "batch": index,
                         "files": sum(e == "RESULT" for e, _ in batch["events"]),
                         "log": rel.as_posix(), "startup_scope": "shared_session"})
    with (out / "manifest.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(manifest[0]))
        writer.writeheader()
        writer.writerows(manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--engine", choices=("vosk", "parakeet"), required=True)
    parser.add_argument("--warmups", type=int, required=True)
    parser.add_argument("--repetitions", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        batches = split_log(args.log.read_text(encoding="utf-8-sig"), args.engine,
                            args.warmups, args.repetitions)
        write_batches(batches, args.out, args.engine)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Benchmark log rejected: {exc}\n")
    print(f"Validated {len(batches)} batches: {args.warmups} warm-up, {args.repetitions} measured")
    print(f"Measured recordings: {args.repetitions * len(EXPECTED_FILES)}")
    print(f"Split logs and manifest written to {args.out}")


if __name__ == "__main__":
    main()
