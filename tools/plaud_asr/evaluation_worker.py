"""Separate worker for experimental LID and ASR; no production route changes."""

from contextlib import redirect_stdout
from importlib.metadata import version
import json
import os
from pathlib import Path
import resource
import runpy
import sys
from time import perf_counter


def output(request):
    root = Path(__file__).resolve().parent
    base = runpy.run_path(str(root / 'worker.py'))
    base['deny_network']()
    os.environ.update(OMP_NUM_THREADS='2', OPENBLAS_NUM_THREADS='2')
    expected = request['runtime_versions']
    if {pkg: version(pkg) for pkg in expected} != expected:
        raise ValueError('Unverified evaluation runtime')
    decode = base['decode_mono']
    windows = runpy.run_path(str(root / 'speech_windows.py'))
    rate = windows['RATE']
    stage, path = request['stage'], Path(request['model_dir'])
    started = perf_counter()
    if stage == 'lid':
        from faster_whisper import WhisperModel
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        engine = WhisperModel(str(path), device='cpu', compute_type='int8',
                              cpu_threads=2, num_workers=1, local_files_only=True)
    elif stage == 'asr':
        import sherpa_onnx
        recognizer = sherpa_onnx.OfflineRecognizer
        args = {'provider': 'cpu', 'num_threads': 2, 'sample_rate': rate, 'decoding_method': 'greedy_search'}
        adapter = request.get('adapter', 'sherpa-onnx-nemo')
        if adapter == 'sherpa-onnx-nemo':
            engine = recognizer.from_transducer(
                encoder=str(path / 'encoder.int8.onnx'), decoder=str(path / 'decoder.int8.onnx'),
                joiner=str(path / 'joiner.int8.onnx'), tokens=str(path / 'tokens.txt'),
                model_type='nemo_transducer', **args)
        elif adapter == 'sherpa-onnx-sensevoice':
            engine = recognizer.from_sense_voice(
                model=str(path / 'model.int8.onnx'), tokens=str(path / 'tokens.txt'),
                language='zh', use_itn=True, **args)
        elif adapter == 'sherpa-onnx-qwen3-asr':
            engine = recognizer.from_qwen3_asr(
                conv_frontend=str(path / 'conv_frontend.onnx'), encoder=str(path / 'encoder.int8.onnx'),
                decoder=str(path / 'decoder.int8.onnx'), tokenizer=str(path / 'tokenizer'),
                max_total_len=512, max_new_tokens=192, **args)
        else:
            raise ValueError('Unsupported evaluation adapter')
    else:
        raise ValueError('Unsupported stage')
    loaded = perf_counter()
    waveform = decode(request['audio'])
    if abs(len(waveform) / rate - request['duration_seconds']) > 0.1:
        raise ValueError('Decoded length does not match archive receipt')
    decoded = perf_counter()
    if stage == 'lid':
        vad = get_speech_timestamps(waveform, VadOptions(min_silence_duration_ms=350, min_speech_duration_ms=250,
                                                         speech_pad_ms=120, max_speech_duration_s=18))
        slices = windows['slices'](vad, len(waveform))
        vad_finished = perf_counter()
        evidence = []
        for start, end, voiced in windows['sample_windows'](vad, len(waveform)):
            _, _, probabilities = engine.detect_language(audio=waveform[start:end], vad_filter=False)
            evidence.append({
                'start_sample': start, 'end_sample': end, 'voiced_samples': voiced,
                'candidates': [{'language': lang, 'score': round(float(probability), 6)}
                               for lang, probability in sorted(probabilities, key=lambda x: -x[1])[:3]],
            })
        result = {'sample_rate': rate, 'total_samples': len(waveform), 'speech_slices': slices,
                  'windows': evidence, 'summary': windows['classify'](evidence),
                  'vad_seconds': round(vad_finished - decoded, 3),
                  'lid_seconds': round(perf_counter() - vad_finished, 3)}
    else:
        segments = []
        last_end = 0
        for start, end in request['speech_slices']:
            if not last_end <= start < end <= len(waveform) or end - start > 18 * rate:
                raise ValueError('Invalid slice offsets')
            stream = engine.create_stream()
            stream.accept_waveform(rate, waveform[start:end])
            engine.decode_stream(stream)
            segments.append({'start_seconds': round(start / rate, 3), 'end_seconds': round(end / rate, 3),
                             'text': stream.result.text})
            last_end = end
        result = {'timestamp_basis': 'original_audio_seconds',
                  'timestamp_granularity': 'vad_slice', 'segments': segments,
                  'transcription_seconds': round(perf_counter() - decoded, 3)}
    result.update(runtime_versions=expected, network_isolation='seccomp_socket_denied',
                  model_load_seconds=round(loaded - started, 3),
                  decode_seconds=round(decoded - loaded, 3),
                  peak_rss_mib=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1))
    return result


if __name__ == '__main__':
    try:
        request = json.load(sys.stdin)
        with redirect_stdout(sys.stderr):
            result = output(request)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    except Exception as exc:
        print(type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)
