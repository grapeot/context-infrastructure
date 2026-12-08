"""Compare offline candidates to a verified medium run on the same Plaud archive."""

import argparse
from difflib import SequenceMatcher
import fcntl
from html import escape
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from tools.model_management.routing import fingerprint
from .__main__ import (
    HEX, PACKAGE, ROOT, STATE, WorkflowError, archive_source, available_memory_mib,
    now, read, run_isolated, sha256, verify_model_files, write,
)


SHERPA_VERSIONS = {'sherpa-onnx': '1.13.7', 'sherpa-onnx-core': '1.13.7',
                   'av': '19.0.2', 'numpy': '2.5.5'}
PARAKEET = 'parakeet-tdt-0.6b-v3'
CHINESE_CANDIDATES = ('sensevoice-small', 'qwen3-asr-0.6b', 'qwen3-asr-1.7b')
GERMAN_CANDIDATES = (PARAKEET, 'qwen3-asr-0.6b', 'qwen3-asr-1.7b')


def evaluate(stage, runtime, model_dir, audio, source, versions, speech_slices=None,
             *, adapter=None, min_memory_mib=3072):
    if available_memory_mib() < min_memory_mib:
        raise WorkflowError('Insufficient memory for the single offline evaluation worker')
    request = {'stage': stage, 'model_dir': str(model_dir), 'audio': str(audio),
               'duration_seconds': source['duration_seconds'], 'runtime_versions': versions}
    if speech_slices is not None:
        request['speech_slices'] = speech_slices
    if adapter is not None:
        request['adapter'] = adapter
    result = run_isolated(runtime, 'evaluation_worker.py', request, 900)
    if (result.get('network_isolation') != 'seccomp_socket_denied'
            or result.get('runtime_versions') != versions or sha256(audio) != source['sha256']):
        raise WorkflowError('Missing isolation/runtime proof or original audio changed')
    return result


def normal_words(segments):
    return re.findall(r'[^\W_]+', ' '.join(s['text'] for s in segments).casefold())


def comparison(source_link, medium, parakeet, receipt):
    metrics = receipt['metrics']
    stats = f"""Medium：{metrics['medium_seconds']:.2f} 秒；
Parakeet：{metrics['parakeet_seconds']:.2f} 秒，另有共享 VAD {metrics['vad_seconds']:.2f} 秒。
未用人工参考稿，稿件分歧不等于任一模型的错误率。"""
    return render_comparison(
        'Plaud 德语转写对比', source_link,
        (('Whisper medium · 模型段落时间', medium), ('Parakeet V3 · 语音切片时间', parakeet)), stats,
    )


def render_comparison(title, source_link, columns, stats):
    link = escape(source_link, quote=True)
    sections = []
    for name, result in columns:
        text = []
        for s in result['segments']:
            start = s['start_seconds']
            label = f'{int(start // 60):02}:{start % 60:06.3f}'
            text.append(f'<p><button type="button" data-start="{start}">{label}</button> {escape(s["text"])}</p>')
        sections.append(f'<article><h2>{escape(name)}</h2>{"".join(text)}</article>')
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<style>
:root{{color-scheme:light dark}}body{{max-width:96rem;margin:2rem auto;padding:0 1rem;font:1rem/1.6 system-ui}}
.pair{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,19rem),1fr));gap:1.5rem}}
article{{border:1px solid GrayText;border-radius:.5rem;padding:0 1rem;overflow-wrap:anywhere}}
button{{font:inherit;cursor:pointer}}audio{{width:min(100%,36rem)}}@media(max-width:45rem){{.pair{{grid-template-columns:1fr}}}}
</style><h1>{escape(title)}</h1><p>{escape(stats)}</p>
<p>点时间戳可以回听；结果使用同一原音，但各流程的切片和解码可能不同。</p>
<audio controls preload="metadata"><source src="{link}" type="audio/ogg"></audio>
<p><a href="{link}">打开原音文件</a></p><div class="pair">{"".join(sections)}</div>
<script>
document.addEventListener('click', event => {{
    const marker = event.target.closest('button[data-start]');
    if (!marker) return;
    const audio = document.querySelector('audio');
    audio.currentTime = Number(marker.dataset.start);
    audio.play().catch(() => {{}});
}});
</script></html>
"""


def run(asr_key, lid_keys, baseline_id, candidates=(PARAKEET,), *, language='de'):
    if not HEX.fullmatch(baseline_id):
        raise WorkflowError('Baseline must be a completed local medium run ID')
    candidates = tuple(dict.fromkeys(candidates))
    allowed = {'de': GERMAN_CANDIDATES, 'zh': CHINESE_CANDIDATES}
    parakeet_comparison = language == 'de' and candidates == (PARAKEET,)
    if not candidates or not set(candidates) <= set(allowed.get(language, ())):
        raise WorkflowError('Choose only candidates supported for this evaluation')
    target = STATE / 'asr'
    base = target / 'runs' / baseline_id
    if base.is_symlink() or any((base / name).is_symlink() for name in ('receipt.json', 'transcript.json')):
        raise WorkflowError('Invalid baseline path')
    baseline = read(base / 'receipt.json')
    if (baseline.get('status') != 'completed'
            or baseline['identity']['model_id'] != 'whisper-medium'
            or sha256(base / 'transcript.json') != baseline['artifact_sha256']['transcript.json']):
        raise WorkflowError('Baseline is not a verified medium transcript')
    medium = read(base / 'transcript.json')
    eval_dir = target / 'evaluation'
    runs = eval_dir / 'runs'
    runs.mkdir(mode=0o700, parents=True, exist_ok=True)
    deployment = read(target / 'deployment.json')
    tiny_python = ROOT / deployment['models']['whisper-medium']['python']
    sherpa_python = eval_dir / '.venv/bin/python'
    if not tiny_python.is_file() or not sherpa_python.is_file():
        raise WorkflowError('Prepared local evaluation runtimes are required')
    catalog = read(PACKAGE / 'models.json')['models']
    tiny = catalog['whisper-tiny']
    assets = eval_dir / '.cache/models'
    for model in ('whisper-tiny', *candidates):
        verify_model_files(assets / model, catalog[model])
    output_names = {model: ('parakeet.json' if model == PARAKEET else f'{model}.json') for model in candidates}
    artifacts = ('lid.json', *output_names.values(), 'review.html')
    sherpa_versions = SHERPA_VERSIONS
    keys = list(dict.fromkeys([asr_key, *lid_keys]))
    if len(keys) > 5:
        raise WorkflowError('Pilot permits up to five explicitly selected sources')
    with (target / 'manual.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sources = [archive_source(STATE, key) for key in keys]
        if any(source['duration_seconds'] > 300 for _, source in sources):
            raise WorkflowError('Evaluation is limited to five-minute archives')
        audio, source = sources[0]
        if source != baseline['identity']['source']:
            raise WorkflowError('Comparison and medium baseline must reference the same archive version')
        identity = {'sources': [s for _, s in sources], 'medium_run_id': baseline_id,
                    'models': [tiny, *(catalog[model] for model in candidates)], 'runtime': sherpa_versions,
                    'implementation': {f: sha256(PACKAGE / f)
                                       for f in ('evaluation_worker.py', 'speech_windows.py', 'worker.py')}}
        # Preserve identities for the existing Parakeet and Chinese trial receipts.
        if language == 'de' and not parakeet_comparison:
            identity['evaluation_language'] = language
        run_id = fingerprint(identity)
        final = runs / run_id
        if final.exists():
            saved = read(final / 'receipt.json')
            if (saved['identity'] != identity
                    or any(sha256(final / n) != saved['artifact_sha256'][n]
                           for n in artifacts)):
                raise WorkflowError('Existing evaluation failed verification; not overwriting')
            return {'status': 'reused', 'review': str(final / 'review.html'), **saved['summary']}
        evidence = []
        for path, obj in sources:
            answer = evaluate('lid', tiny_python, assets / 'whisper-tiny', path, obj,
                              catalog['whisper-medium']['runtime_versions'])
            evidence.append({'source': obj, **answer})
        intervals = evidence[0]['speech_slices']
        if not intervals:
            raise WorkflowError('No detected speech in the comparison source')
        results = {}
        for model in candidates:
            results[model] = evaluate(
                'asr', sherpa_python, assets / model, audio, source, sherpa_versions, intervals,
                adapter=catalog[model]['adapter'], min_memory_mib=6144 if model == 'qwen3-asr-1.7b' else 3072,
            )
            if len(results[model]['segments']) != len(intervals):
                raise WorkflowError('Unexpected evaluation slice count')
        metrics = {'medium_seconds': baseline['metrics']['transcription_seconds'],
                   'medium_peak_rss_mib': baseline['metrics']['peak_rss_mib'],
                   'vad_seconds': evidence[0]['vad_seconds'],
                   'audio_seconds': source['duration_seconds']}
        if parakeet_comparison:
            result = results[PARAKEET]
            metrics.update(parakeet_seconds=result['transcription_seconds'],
                           parakeet_peak_rss_mib=result['peak_rss_mib'],
                           parakeet_model_load_seconds=result['model_load_seconds'],
                           parakeet_decode_seconds=result['decode_seconds'],
                           token_similarity_not_accuracy=round(SequenceMatcher(
                        None, normal_words(medium['segments']), normal_words(result['segments']),
                        autojunk=False).ratio(), 4))
        else:
            metrics['candidates'] = {
                model: {k: result[k] for k in ('transcription_seconds', 'peak_rss_mib',
                                               'model_load_seconds', 'decode_seconds')}
                for model, result in results.items()
            }
        summary = {'metrics': metrics, 'lid': [
            {'duration_seconds': row['source']['duration_seconds'],
             'label': row['summary']['label'], 'windows': len(row['windows']),
             'top_labels': [w['candidates'][0]['language'] for w in row['windows']],
             'top_scores': [w['candidates'][0]['score'] for w in row['windows']],
             'lid_seconds': row['lid_seconds']} for row in evidence]}
        receipt = {'identity': identity, 'finished_at': now(), 'metrics': metrics, 'summary': summary,
                   'quality_status': 'no_human_reference_not_eligible_for_automatic_routing'}
        with tempfile.TemporaryDirectory(prefix='.stage-', dir=runs) as temp:
            staging = Path(temp) / 'result'
            staging.mkdir(mode=0o700)
            write(staging / 'lid.json', evidence)
            for model, output in results.items():
                write(staging / output_names[model], output)
            source_link = os.path.relpath(audio, final)
            if parakeet_comparison:
                page = comparison(source_link, medium, results[PARAKEET], receipt)
            else:
                labels = {PARAKEET: 'Parakeet V3', 'sensevoice-small': 'SenseVoice Small', 'qwen3-asr-0.6b': 'Qwen3-ASR 0.6B',
                          'qwen3-asr-1.7b': 'Qwen3-ASR 1.7B'}
                timings = [f'medium {metrics["medium_seconds"]:.2f} 秒']
                timings.extend(f'{labels[model]} {output["transcription_seconds"]:.2f} 秒'
                               for model, output in results.items())
                title = 'Plaud 德语录音离线转写对比' if language == 'de' else 'Plaud 中文录音离线转写对比'
                page = render_comparison(title, source_link,
                                         [('Whisper medium · 模型段落时间', medium), *(
                                             (labels[model] + ' · 语音切片时间', output)
                                             for model, output in results.items())],
                                         '；'.join(timings) + '。未经人工校对，耗时不含候选模型加载。')
            (staging / 'review.html').write_text(page, encoding='utf-8')
            receipt['artifact_sha256'] = {name: sha256(staging / name)
                                          for name in artifacts}
            write(staging / 'receipt.json', receipt)
            staging.rename(final)
        return {'status': 'completed', 'review': str(final / 'review.html'), **summary}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--german-source-key', help='German comparison; defaults to Parakeet')
    source.add_argument('--chinese-source-key', help='Chinese comparison with explicitly chosen candidates')
    parser.add_argument('--candidate', action='append', choices=(PARAKEET, *CHINESE_CANDIDATES))
    parser.add_argument('--lid-source-key', action='append', default=[])
    parser.add_argument('--medium-run-id', required=True)
    args = parser.parse_args()
    if args.chinese_source_key and not args.candidate:
        parser.error('Chinese evaluation requires explicit --candidate values')
    os.umask(0o077)
    try:
        print(json.dumps(run(args.german_source_key or args.chinese_source_key, args.lid_source_key,
                             args.medium_run_id, tuple(args.candidate or [PARAKEET]),
                             language='de' if args.german_source_key else 'zh')))
    except WorkflowError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f'Evaluation stopped ({type(error).__name__})', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
