"""Additional Android latency reports for single-batch-per-engine metrics logs."""
import csv
import math
import statistics
from pathlib import Path


def _percentile(values, q):
    if not values:
        return None
    values = sorted(values)
    k = (len(values) - 1) * q
    lo = int(k)
    return values[lo] + (values[min(lo + 1, len(values) - 1)] - values[lo]) * (k - lo)


def _unique(events, name, columns):
    result = {}
    for fields in events:
        if len(fields) != columns:
            raise ValueError(f"{name}: expected {columns} fields, got {len(fields)}")
        key = fields[0]
        if key in result:
            raise ValueError(f"{name}: repeated key {key!r}; collect one batch per engine per log")
        result[key] = fields[1:]
    return result


def _write(path, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def write_latency_reports(by_engine, out):
    """Keep original reports unchanged; add timing CSVs for instrumented WAV batches.

    Older logs with neither new event type are supported (no extra reports).
    Reject duplicate or inconsistent instrumented events rather than silently
    overwriting trials. Collect WAV-only logs, with a STARTUP event per engine.
    """
    file_rows, caption_rows, summary_rows = [], [], []
    for engine, m in by_engine.items():
        if not (m.get("CAPTION_LATENCY") or m.get("WAV_PIPELINE_DONE")):
            continue

        if not m.get("STARTUP"):
            raise ValueError(f"{engine}: missing STARTUP")
        wav = _unique(m.get("WAV_DONE", []), "WAV_DONE", 4)
        pipe = _unique(m.get("WAV_PIPELINE_DONE", []), "WAV_PIPELINE_DONE", 3)
        result = _unique(m.get("RESULT", []), "RESULT", 3)
        captions = _unique(m.get("CAPTION", []), "CAPTION", 6)
        latency = _unique(m.get("CAPTION_LATENCY", []), "CAPTION_LATENCY", 4)

        if not wav or set(wav) != set(pipe) or set(wav) != set(result):
            raise ValueError(f"{engine}: missing or unmatched WAV/RESULT events")
        if set(captions) != set(latency):
            raise ValueError(f"{engine}: CAPTION and CAPTION_LATENCY IDs differ")

        files, caps = [], []
        for name, (audio, asr, asr_rtf) in wav.items():
            audio, asr, asr_rtf = map(float, (audio, asr, asr_rtf))
            pipeline_ms, count = map(int, pipe[name])
            if (not all(math.isfinite(v) for v in (audio, asr, asr_rtf))
                    or audio <= 0 or min(asr, asr_rtf, pipeline_ms, count) < 0):
                raise ValueError(f"{engine}/{name}: invalid timing or count")
            files.append({
                "engine": engine, "file": name, "audio_s": audio,
                "asr_wall_s": asr, "asr_rtf": asr_rtf,
                "pipeline_ms": pipeline_ms, "pipeline_rtf": pipeline_ms / 1000 / audio,
                "caption_count": count,
            })

        for cid, (queue, translation, post_asr) in latency.items():
            queue, translation, post_asr = map(int, (queue, translation, post_asr))
            if (min(queue, translation, post_asr) < 0
                    or queue + translation != post_asr
                    or int(captions[cid][0]) != translation):
                raise ValueError(f"{engine}/caption {cid}: inconsistent latency")
            caps.append({
                "engine": engine, "caption_id": cid, "queue_ms": queue,
                "translation_ms": translation, "post_asr_ms": post_asr,
            })

        if sum(r["caption_count"] for r in files) != len(caps):
            raise ValueError(f"{engine}: WAV caption counts do not match logged captions; "
                             "capture a WAV-only batch without microphone captions")

        audio_s = sum(r["audio_s"] for r in files)
        pipeline_ms = sum(r["pipeline_ms"] for r in files)
        summary = {
            "engine": engine, "files": len(files),
            "files_with_captions": sum(r["caption_count"] > 0 for r in files),
            "captions": len(caps), "total_audio_s": audio_s,
            "total_asr_s": sum(r["asr_wall_s"] for r in files),
            "total_pipeline_ms": pipeline_ms,
            "weighted_pipeline_rtf": pipeline_ms / 1000 / audio_s,
        }
        for metric, rows in (("pipeline_ms", files), ("pipeline_rtf", files),
                             ("queue_ms", caps), ("translation_ms", caps),
                             ("post_asr_ms", caps)):
            values = [r[metric] for r in rows]
            summary.update({
                metric + "_mean": statistics.mean(values) if values else None,
                metric + "_p50": _percentile(values, .5),
                metric + "_p95": _percentile(values, .95),
                metric + "_max": max(values) if values else None,
            })

        file_rows.extend(files)
        caption_rows.extend(caps)
        summary_rows.append(summary)

    if not summary_rows:
        print("No new latency events; original metrics only.")
        return

    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    _write(out / "android_latency_by_file.csv", file_rows)
    if caption_rows:
        _write(out / "android_latency_by_caption.csv", caption_rows)
    _write(out / "android_latency_summary.csv", summary_rows)

    for row in summary_rows:
        print(f"\n== {row['engine']} additional latency")
        print(f"Files with captions: {row['files_with_captions']}/{row['files']}")
        print(f"Weighted full-pipeline RTF: {row['weighted_pipeline_rtf']:.4f}")
        for metric in ("pipeline_ms", "queue_ms", "translation_ms", "post_asr_ms"):
            def fmt(suffix):
                val = row[metric + suffix]
                return "n/a" if val is None else f"{val:.2f}"
            print(f"{metric}: mean={fmt('_mean')} p50={fmt('_p50')} "
                  f"p95={fmt('_p95')} max={fmt('_max')}")
    print(f"Additional latency CSVs written to {out}")
