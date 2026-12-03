#!/usr/bin/env python3
"""Plot the six aggregated reports from run_android_matrix.ps1.

Usage: python scripts/plot_android_results.py results/matrix_smoke/aggregated
Requires matplotlib (python -m pip install matplotlib). No Android connection needed.
All latency/RTF and accuracy plots use measured batches only; the warm-up chart
is explicitly separate. Startup observations are not repeated per measured batch.
"""
import argparse
import csv
import math
import statistics as st
from pathlib import Path

ENGINES = ('vosk', 'parakeet')
LABELS = ('Vosk', 'Parakeet')
REPORTS = ('model_summary', 'clip_trials', 'caption_trials', 'run_summary',
           'startup_summary', 'batch_times')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def number(row, field):
    v = float(row[field])
    require(math.isfinite(v) and v >= 0, f'Invalid {field}: {v}')
    return v


def integer(row, field):
    v = number(row, field)
    require(v.is_integer(), f'Expected integer {field}: {v}')
    return int(v)


def close(a, b, label):
    require(math.isclose(a, b, rel_tol=1e-8, abs_tol=1e-8), f'Inconsistent {label}: {a} vs {b}')


def percentile(values, q):
    vals = sorted(values)
    k = (len(vals) - 1) * q
    i = int(k)
    return vals[i] + (vals[min(i + 1, len(vals) - 1)] - vals[i]) * (k - i)


def load_reports(root):
    """Read aggregated CSVs and check the fields consumed by the plots."""
    data = {}
    for name in REPORTS:
        with (Path(root) / f'{name}.csv').open(encoding='utf-8-sig', newline='') as f:
            rows = list(csv.DictReader(f))
        require(bool(rows), f'Empty report: {name}')
        require({r['engine'] for r in rows} == set(ENGINES), f'Wrong engines in {name}')
        data[name] = {e: [r for r in rows if r['engine'] == e] for e in ENGINES}
    common = None
    for e in ENGINES:
        require(len(data['model_summary'][e]) == len(data['startup_summary'][e]) == 1,
                f'{e}: expected one summary and one startup session')
        m = data['model_summary'][e][0]
        clips, caps, runs, batches = (data[k][e] for k in ('clip_trials','caption_trials','run_summary','batch_times'))
        n = integer(m, 'measured_batches')
        require(n > 0 and len(runs) == n, f'{e}: measured batch count mismatch')
        run_ids = set(range(1, n + 1))
        require({integer(r,'run') for r in runs} == run_ids, f'{e}: invalid run IDs')
        names = {r['file'] for r in clips}
        require(len(names) == integer(m,'unique_clips') and len(names) > 0, f'{e}: unique clip count mismatch')
        keys = [(integer(r,'run'), r['file']) for r in clips]
        require(len(keys) == len(set(keys)) and set(keys) == {(i,f) for i in run_ids for f in names}, f'{e}: missing or duplicate clip trials')
        require(len(clips) == integer(m,'clips') == integer(m,'completed'), f'{e}: incomplete clips')
        require(all(integer(r,'caption_count') > 0 for r in clips), f'{e}: missing caption')
        capkeys = [(integer(r,'run'), r['caption_id']) for r in caps]
        require(len(capkeys) == len(set(capkeys)) and {k[0] for k in capkeys} == run_ids, f'{e}: invalid caption IDs')
        require(len(caps) == integer(m,'captions') == sum(integer(r,'caption_count') for r in clips), f'{e}: caption count mismatch')
        for r in caps:
            close(number(r,'queue_ms') + number(r,'translation_ms'), number(r,'post_asr_ms'), 'caption timing')
        for r in clips:
            require(number(r,'audio_s') > 0, 'Nonpositive audio duration')
            close(number(r,'pipeline_ms') / 1000 / number(r,'audio_s'), number(r,'pipeline_rtf'), 'clip RTF')
        p = [number(r,'pipeline_ms') for r in clips]
        for key, val in [('mean',st.mean(p)),('p50',percentile(p,.5)),('p95',percentile(p,.95)),('max',max(p))]:
            close(number(m,'pipeline_ms_'+key),val,f'{e} pipeline {key}')
        audio = sum(number(r,'audio_s') for r in clips)
        close(number(m,'weighted_pipeline_rtf'),sum(p)/1000/audio,'weighted pipeline RTF')
        close(number(m,'weighted_asr_rtf'),sum(number(r,'asr_wall_s') for r in clips)/audio,'weighted ASR RTF')
        close(number(m,'mean_cer'),st.mean(number(r,'source_cer') for r in clips),'mean CER')
        close(number(m,'corpus_wer'),number(m,'word_errors')/number(m,'reference_words'),'corpus WER')
        for key in ('translation_ms','queue_ms','post_asr_ms'):
            close(number(m,key+'_mean'), st.mean(number(r,key) for r in caps),key+' mean')
        for r in runs:
            i = integer(r,'run'); subset = [c for c in clips if integer(c,'run') == i]
            close(number(r,'pipeline_ms_mean'),st.mean(number(c,'pipeline_ms') for c in subset),'run mean')
            require(integer(r,'clips') == len(subset) == len(names), 'Run clip count mismatch')
            require(sum(integer(c,'caption_count') for c in subset) == sum(integer(c,'run') == i for c in caps),'Run caption count mismatch')
        require(all(r['phase'] in ('warmup','measured') for r in batches),'Unknown batch phase')
        warm = sorted(integer(r,'run') for r in batches if r['phase']=='warmup')
        measured = sorted(integer(r,'run') for r in batches if r['phase']=='measured')
        require(warm == list(range(1,len(warm)+1)) and measured == sorted(run_ids),'Missing or duplicate batch')
        for r in batches:
            require(integer(r,'clips') == len(names),'Batch clip count mismatch')
            number(r,'total_pipeline_ms')
            if r['phase']=='measured':
                close(number(r,'total_pipeline_ms'),sum(number(c,'pipeline_ms') for c in clips if c['run']==r['run']),'batch total')
        startup = data['startup_summary'][e][0]
        require(integer(startup,'startup_observations') == 1,'Expected one initialization per engine')
        for k in ('model_unpack_ms','mlkit_ready_ms'): number(startup,k)
        for k in ('corpus_bleu','corpus_chrf'):
            if m[k].strip(): require(number(m,k)<=100,f'Invalid {k}')
        signature = (n, names, len(warm), {(r['run'],r['file'],r['reference_source'],r['reference_english'],number(r,'audio_s')) for r in clips}, {r['backend'] for r in clips})
        require(len(signature[-1])==1,'Mixed benchmark backends')
        require(common is None or common == signature,'Model datasets or configurations differ')
        common = signature
    return data


def render(data, out):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.ticker import MaxNLocator
    out = Path(out)
    require(not out.exists() or (out.is_dir() and not any(out.iterdir())), f'Choose a new or empty graph directory: {out}')
    out.mkdir(parents=True,exist_ok=True)
    models = [data['model_summary'][e][0] for e in ENGINES]
    n = integer(models[0],'measured_batches'); unique = integer(models[0],'unique_clips')
    context = f'Unpaced WAV · debug Android instrumentation · {unique} unique clips × {n} measured batches per model'
    files = []
    plt.rcParams.update({'font.size':11,'axes.spines.top':False,'axes.spines.right':False,'figure.facecolor':'white','axes.titleweight':'bold'})

    def finish(fig, ax, name, title, ylabel, note=context):
        ax.set_title(title,loc='left',pad=15)
        ax.set_ylabel(ylabel)
        ax.grid(axis='y',alpha=.22); ax.set_axisbelow(True)
        fig.text(.02,.025,note,fontsize=9,color='0.35',wrap=True)
        fig.tight_layout(rect=(0,.07,1,1))
        path=out/f'{name}.png'; fig.savefig(path,dpi=200,bbox_inches='tight',pad_inches=.18); plt.close(fig); files.append(path)

    def grouped(name,title,ylabel,labels,values,fmt='.1f',limit=None,note=context,reference=None):
        fig,ax=plt.subplots(figsize=(9,5.2)); x=list(range(len(labels))); width=.35
        for i,(e,vals) in enumerate(zip(LABELS,values)):
            bars=ax.bar([j+(i-.5)*width for j in x],vals,width,label=e)
            ax.bar_label(bars,labels=[format(v,fmt) for v in vals],padding=3,fontsize=9)
        ax.set_xticks(x,labels); ax.legend(frameon=False,loc='upper right'); ax.set_ylim(0,limit or max(max(v) for v in values)*1.32 or 1)
        if reference is not None: ax.axhline(reference,ls='--',color='0.4',lw=1)
        finish(fig,ax,name,title,ylabel,note)

    grouped('01_pipeline_latency','Full WAV pipeline latency','Milliseconds',['Mean','P50','P95','Maximum'],[[number(m,'pipeline_ms_'+k) for k in ('mean','p50','p95','max')] for m in models])
    fig,ax=plt.subplots(figsize=(8,5.2))
    samples=[[number(r,'pipeline_ms') for r in data['clip_trials'][e]] for e in ENGINES]
    bp=ax.boxplot(samples,patch_artist=True,showmeans=True)
    ax.set_xticks([1,2],LABELS)
    for i,box in enumerate(bp['boxes']): box.set_facecolor(f'C{i}'); box.set_alpha(.35)
    ax.set_ylim(bottom=0)
    finish(fig,ax,'02_latency_distribution','Full pipeline latency distribution','Milliseconds',context+' · box: IQR; line: median; triangle: mean; whiskers: 1.5×IQR')
    grouped('03_weighted_rtf','Weighted real-time factor','Processing time / audio duration',['ASR','Full pipeline'],[[number(m,'weighted_asr_rtf'),number(m,'weighted_pipeline_rtf')] for m in models],'.4f',note=context+' · lower is better; RTF 1.0 = real time (outside plotted scale if faster)')
    grouped('04_transcription_accuracy','Transcription error rates','Error rate (%)',['Corpus WER','Mean per-clip CER'],[[100*number(m,'corpus_wer'),100*number(m,'mean_cer')] for m in models],'.2f',note=context+' · lower is better; repeated clips do not increase linguistic diversity')
    if all(m[k].strip() for m in models for k in ('corpus_bleu','corpus_chrf')):
        grouped('05_translation_quality','End-to-end translation similarity','Score (0–100)',['Corpus BLEU','Corpus chrF'],[[number(m,'corpus_bleu'),number(m,'corpus_chrf')] for m in models],'.1f',limit=110,note=context+' · higher is better; scores are not percent accuracy')
    else:
        print('Skipping translation quality plot: corpus BLEU/chrF unavailable.')
    fig,ax=plt.subplots(figsize=(9,5.2))
    for e,label in zip(ENGINES,LABELS):
        b=sorted(data['batch_times'][e],key=lambda r:(r['phase']!='warmup',integer(r,'run')))
        labs=[('Warm-up ' if r['phase']=='warmup' else 'Run ')+r['run'] for r in b]
        ax.plot(range(len(b)),[number(r,'total_pipeline_ms')/1000 for r in b],marker='o',label=label)
    ax.set_xticks(range(len(labs)),labs,rotation=35 if len(labs)>8 else 0,ha='right' if len(labs)>8 else 'center'); ax.legend(frameon=False); ax.set_ylim(bottom=0)
    finish(fig,ax,'06_warmup_effect','Warm-up and measured batch processing','Sum of clip processing times (s)','Unpaced WAV · startup excluded · warm-up batches shown here only, not included in measured summaries')
    fig,ax=plt.subplots(figsize=(10,5.4)); names=sorted({r['file'] for r in data['clip_trials']['vosk']}); x=list(range(len(names)))
    for e,label in zip(ENGINES,LABELS):
        ax.plot(x,[st.mean(number(r,'pipeline_ms') for r in data['clip_trials'][e] if r['file']==f) for f in names],marker='o',label=label)
    ax.set_xticks(x,[Path(f).stem for f in names],rotation=45,ha='right'); ax.set_ylim(bottom=0); ax.legend(frameon=False)
    finish(fig,ax,'07_per_recording_latency','Mean pipeline latency by recording','Milliseconds')
    grouped('08_model_startup','Model and translation initialization','Milliseconds',['Model initialization','ML Kit ready'],[[number(data['startup_summary'][e][0],k) for k in ('model_unpack_ms','mlkit_ready_ms')] for e in ENGINES],'.0f',note='One startup observation per model session · not independent repeated startup trials')
    fig,ax=plt.subplots(figsize=(9,5.2))
    for e,label in zip(ENGINES,LABELS):
        r=sorted(data['run_summary'][e],key=lambda r:integer(r,'run')); ax.plot([integer(a,'run') for a in r],[number(a,'pipeline_ms_mean') for a in r],marker='o',label=label)
    ax.xaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel('Measured batch')

    max_latency = max(
        number(r, 'pipeline_ms_mean')
        for e in ENGINES
        for r in data['run_summary'][e]
    )

    ax.set_ylim(0, max_latency * 1.15)
    ax.legend(frameon=False)
    finish(fig,ax,'09_run_variability','Run-to-run mean pipeline latency','Milliseconds')
    grouped('10_translation_stages','Translation-stage mean latency','Milliseconds',['Queue','ML Kit','Post-ASR total'],[[number(m,k+'_mean') for k in ('queue_ms','translation_ms','post_asr_ms')] for m in models],'.2f',note=context+' · post-ASR total includes queue and translation; not speech-to-display latency')
    (out/'README.txt').write_text(context+'\nAll figures are derived from the aggregated CSVs.\nWarm-up and startup are displayed separately. No live speech or glasses display latency is measured.\nTranslation quality scores are reference similarity, not accuracy percentages.\n',encoding='utf-8')
    return files


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('aggregated',type=Path,help='Directory containing six aggregated CSV reports')
    p.add_argument('--out',type=Path,help='New output directory (default: sibling graphs/)')
    a=p.parse_args()
    try:
        data=load_reports(a.aggregated)
        files=render(data,a.out or a.aggregated.parent/'graphs')
    except ImportError as e:
        p.exit(1,f'Missing plotting dependency: {e}. Install matplotlib.\n')
    except (ValueError,KeyError,TypeError,OSError,ZeroDivisionError) as e:
        p.exit(1,f'Plotting rejected: {e}\n')
    print(f'Generated {len(files)} graphs in {files[0].parent}')


if __name__=='__main__':
    main()
