#!/usr/bin/env python3
"""Aggregate validated Android benchmark runs. One session per engine, Portuguese WAVs.

Input layout: metrics_<engine>.txt, <engine>_batches/, <engine>_scored/runNN/.
Only measured batches contribute to model statistics. Startup is counted once per engine.
Requires the existing score_metrics.py, split_benchmark_logs.py and latency_metrics.py.
SacreBLEU is optional; corpus BLEU/chrF are blank if unavailable.
"""
import argparse
import csv
import math
import statistics as st
from pathlib import Path

from split_benchmark_logs import EXPECTED_FILES, EVENT, require, split_log
from score_metrics import normalize, edit_distance, MODEL_NAMES, wer, cer
from latency_metrics import _percentile

ENGINES = ('vosk', 'parakeet')


def read_csv(path):
    with path.open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def read_log(path):
    return path.read_text(encoding='utf-8-sig')


def same(a, b):
    return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9)


def keyed(rows, key, expected, label):
    result = {r[key]: r for r in rows}
    require(len(result) == len(rows) and set(result) == set(expected), f'{label}: missing/duplicate keys')
    return result


def stats(values, prefix):
    require(bool(values) and all(math.isfinite(v) for v in values), f'Invalid {prefix} values')
    return {prefix + '_' + k: v for k, v in (
        ('mean', st.mean(values)), ('p50', _percentile(values, .5)),
        ('p95', _percentile(values, .95)), ('max', max(values)),
        ('sample_sd', st.stdev(values) if len(values) > 1 else None))}


def summarize(files, caps, sacrebleu=None):
    audio = sum(r['audio_s'] for r in files)
    asr = sum(r['asr_wall_s'] for r in files)
    pipe = sum(r['pipeline_ms'] for r in files)
    refs = [normalize(r['reference_source']).split() for r in files]
    hyps = [normalize(r['source_prediction']).split() for r in files]
    words = sum(map(len, refs))
    errors = sum(edit_distance(r, h) for r, h in zip(refs, hyps))
    result = dict(clips=len(files), unique_clips=len({r['file'] for r in files}),
                  completed=sum(r['caption_count'] > 0 for r in files), captions=len(caps),
                  total_audio_s=audio, total_asr_s=asr, total_pipeline_ms=pipe,
                  weighted_asr_rtf=asr/audio, weighted_pipeline_rtf=pipe/1000/audio,
                  reference_words=words, word_errors=errors, corpus_wer=errors/words,
                  mean_cer=st.mean(r['source_cer'] for r in files),
                  mean_sentence_chrf=st.mean(r['chrf'] for r in files) if all(r['chrf'] is not None for r in files) else None,
                  corpus_bleu=None, corpus_chrf=None)
    if sacrebleu is not None:
        predictions = [r['english_prediction'] for r in files]
        references = [[r['reference_english'] for r in files]]
        result['corpus_bleu'] = sacrebleu.corpus_bleu(predictions, references).score
        result['corpus_chrf'] = sacrebleu.corpus_chrf(predictions, references).score
    for metric, rows in [('asr_rtf', files), ('pipeline_ms', files), ('pipeline_rtf', files),
                         ('queue_ms', caps), ('translation_ms', caps), ('post_asr_ms', caps)]:
        result.update(stats([r[metric] for r in rows], metric))
    return result


def collect(root, warmups, repetitions, sacrebleu=None, expected=EXPECTED_FILES):
    root = Path(root)
    all_files, all_caps, runs, models, startups, batch_times = [], [], [], [], [], []
    reference_set, durations, backend = {}, {}, None
    for engine in ENGINES:
        batches = split_log(read_log(root / f'metrics_{engine}.txt'), engine, warmups, repetitions, expected)
        base = root / f'{engine}_batches'
        manifest = read_csv(base / 'manifest.csv')
        expected_manifest = [{'engine':engine, 'phase':b['phase'], 'batch':str(b['batch']),
                              'files':str(len(expected)), 'log':f"{b['phase']}/run{b['batch']:02d}.txt",
                              'startup_scope':'shared_session'} for b in batches]
        require(manifest == expected_manifest, f'{engine}: manifest mismatch')
        kv = dict(f.split('=', 1) for f in EVENT.search(batches[0]['lines'][0]).group(2).split('\t'))
        startups.append(dict(engine=engine, startup_observations=1, model_unpack_ms=int(kv['modelUnpackMs']), mlkit_ready_ms=int(kv['mlkitReadyMs'])))
        model_files, model_caps = [], []
        for b in batches:
            phase, run = b['phase'], b['batch']
            label = f'{engine}/{phase}/run{run:02d}'
            require(read_log(base / phase / f'run{run:02d}.txt').splitlines() == b['lines'], f'{label}: split log mismatch')
            events = {k:[v for ev,v in b['events'] if ev == k] for k in ('WAV_DONE','WAV_PIPELINE_DONE','RESULT','CAPTION_LATENCY')}
            wav = {f[0]:f[1:] for f in events['WAV_DONE']}
            pipe = {f[0]:f[1:] for f in events['WAV_PIPELINE_DONE']}
            res = {f[0]:f[1:] for f in events['RESULT']}
            batch_times.append(dict(engine=engine, phase=phase, run=run, clips=len(expected),
                                    total_pipeline_ms=sum(int(v[0]) for v in pipe.values())))
            if phase != 'measured':
                continue
            directory = root / f'{engine}_scored' / f'run{run:02d}'
            acc = keyed(read_csv(directory/'android_by_file.csv'), 'file', expected, label)
            timings = keyed(read_csv(directory/'android_latency_by_file.csv'), 'file', expected, label)
            trials = keyed(read_csv(directory/'android_trials.csv'), 'sample_id', [Path(n).stem for n in expected], label)
            caps = keyed(read_csv(directory/'android_latency_by_caption.csv'), 'caption_id', [f[0] for f in events['CAPTION_LATENCY']], label)
            files, captions = [], []
            for name in expected:
                a, t, tr = acc[name], timings[name], trials[Path(name).stem]
                au, wall, rtf = map(float, wav[name]); ms, count = map(int, pipe[name])
                source, english = res[name]
                require(a['engine']==t['engine']==engine and tr['model']==MODEL_NAMES.get(engine, engine) and tr['language']=='pt', f'{label}: wrong engine/language')
                backend = backend or tr['backend']
                require(bool(backend) and tr['backend']==backend, f'{label}: inconsistent backend')
                require(a['source_prediction']==source and a['english_prediction']==english, f'{label}/{name}: prediction mismatch')
                ref = (a['reference_source'], a['reference_english'], a['use_case'])
                require(all(v.strip() for v in ref[:2]) and bool(normalize(ref[0])), f'{label}/{name}: missing references')
                require(reference_set.setdefault(name, ref)==ref and same(durations.setdefault(name, au),au), f'{label}/{name}: changed reference/audio duration')
                checks = [(t['audio_s'],au),(t['asr_wall_s'],wall),(t['asr_rtf'],rtf),(t['pipeline_ms'],ms),(t['caption_count'],count),(t['pipeline_rtf'],ms/1000/au),(a['audio_s'],au),(a['wall_s'],wall),(a['rtf'],rtf),(a['source_wer'],wer(ref[0],source)),(a['source_cer'],cer(ref[0],source))]
                require(all(same(x,y) for x,y in checks), f'{label}/{name}: CSV value mismatch')
                require(all(tr[k]==a[k] for k in ('reference_source','source_prediction','reference_english','english_prediction')) and all(same(tr[k],a[k]) for k in ('source_wer','source_cer','rtf')), f'{label}/{name}: trial CSV mismatch')
                chrf = float(a['chrf']) if a['chrf'] else None
                require(chrf is None or 0 <= chrf <= 100, f'{label}/{name}: invalid chrF')
                if sacrebleu is not None and chrf is not None:
                    require(same(chrf,sacrebleu.sentence_chrf(english,[ref[1]]).score), f'{label}/{name}: chrF mismatch')
                files.append(dict(engine=engine, run=run, backend=backend, file=name, use_case=ref[2], reference_source=ref[0], source_prediction=source, reference_english=ref[1], english_prediction=english, source_wer=float(a['source_wer']),source_cer=float(a['source_cer']),chrf=chrf,audio_s=au,asr_wall_s=wall,asr_rtf=rtf,pipeline_ms=ms,pipeline_rtf=ms/1000/au,caption_count=count))
            for cid,q,t,p in events['CAPTION_LATENCY']:
                q,t,p=map(int,(q,t,p)); c=caps[cid]
                require(c['engine']==engine and all(same(c[k],v) for k,v in [('queue_ms',q),('translation_ms',t),('post_asr_ms',p)]), f'{label}: caption CSV mismatch')
                captions.append(dict(engine=engine, run=run, caption_id=cid, queue_ms=q,translation_ms=t,post_asr_ms=p))
            summary=summarize(files,captions,sacrebleu)
            prior=read_csv(directory/'android_latency_summary.csv')
            require(len(prior)==1 and prior[0]['engine']==engine, f'{label}: summary mismatch')
            aliases={'files':'clips','files_with_captions':'completed'}
            require(all(same(v,summary[aliases.get(k,k)]) for k,v in prior[0].items() if k!='engine'), f'{label}: latency summary mismatch')
            runs.append(dict(engine=engine, run=run, **summary))
            model_files.extend(files); model_caps.extend(captions)
        model_summary=summarize(model_files,model_caps,sacrebleu)
        run_means=[r['pipeline_ms_mean'] for r in runs if r['engine']==engine]
        models.append(dict(engine=engine, measured_batches=repetitions, **model_summary,
                           batch_mean_pipeline_ms_sample_sd=st.stdev(run_means) if len(run_means)>1 else None))
        all_files.extend(model_files); all_caps.extend(model_caps)
    return {'clip_trials.csv':all_files,'caption_trials.csv':all_caps,'run_summary.csv':runs,
            'model_summary.csv':models,'startup_summary.csv':startups,'batch_times.csv':batch_times}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('root',type=Path);ap.add_argument('--warmups',type=int,required=True)
    ap.add_argument('--repetitions',type=int,required=True);ap.add_argument('--out',type=Path,required=True)
    a=ap.parse_args()
    try:
        import sacrebleu
    except ImportError:
        sacrebleu=None
    try:
        require(not a.out.exists() or (a.out.is_dir() and not any(a.out.iterdir())), 'Choose a new, empty output directory')
        reports=collect(a.root,a.warmups,a.repetitions,sacrebleu)
        a.out.mkdir(parents=True,exist_ok=True)
        for name,rows in reports.items():
            with (a.out/name).open('w',encoding='utf-8-sig',newline='') as f:
                w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
    except (ValueError,OSError,KeyError,TypeError,ZeroDivisionError) as e:
        ap.exit(1,f'Aggregation rejected: {e}\n')
    if sacrebleu is None: print('SacreBLEU unavailable: corpus BLEU/chrF not calculated.')
    for r in reports['model_summary.csv']:
        print(f"{r['engine']}: {r['completed']}/{r['clips']} clips; corpus WER={r['corpus_wer']:.4f}; pipeline mean={r['pipeline_ms_mean']:.2f} ms; p50={r['pipeline_ms_p50']:.2f}; p95={r['pipeline_ms_p95']:.2f}; weighted RTF={r['weighted_pipeline_rtf']:.4f}")
    print(f'Wrote {len(reports)} reports to {a.out}')

if __name__=='__main__': main()
