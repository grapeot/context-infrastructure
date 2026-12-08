"""Network-isolated, bounded audio work for the Plaud background queue."""

from contextlib import redirect_stdout
import ctypes
from importlib.metadata import version
import json
import os
from pathlib import Path
import runpy
import signal
import sys


RATE = 16000
BLOCK = 90 * RATE
MARGIN = 10 * RATE


def decode(source, output, total):
    import av

    sampler = av.AudioResampler(format='s16', layout='mono', rate=RATE)
    count = 0
    with av.open(source, mode='r', format='ogg') as media, open(output, 'wb') as out:
        def append(frames):
            nonlocal count
            for frame in frames:
                data = frame.to_ndarray().reshape(-1).astype('<i2', copy=False)
                out.write(data.tobytes())
                count += len(data)
                if count > total + RATE // 10:
                    raise ValueError('Decoded length exceeds the archive receipt')

        for frame in media.decode(audio=0):
            append(sampler.resample(frame))
        append(sampler.resample(None))
        if abs(count - total) > RATE // 10 or count == 0:
            raise ValueError('Decoded length differs from archive receipt')
        out.flush()
        os.fsync(out.fileno())
    return {'samples': count}


def load_samples(path, start, end):
    import numpy as np

    with open(path, 'rb') as f:
        f.seek(2 * start)
        raw = f.read(2 * (end - start))
    if len(raw) != 2 * (end - start):
        raise ValueError('PCM cache truncated')
    return np.frombuffer(raw, dtype='<i2').astype('float32') / 32768


def vad(audio):
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    return get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=350, min_speech_duration_ms=250,
                                                    speech_pad_ms=120, max_speech_duration_s=18))


def choose_end(start, total, speech, block=BLOCK, margin=MARGIN):
    """Choose a quiet cut near the work budget; a hard cut never discards samples."""
    desired = start + block
    if total <= desired + margin:
        return total, 'end_of_audio'
    low, high = desired - margin, desired + margin
    previous = start
    possible = []
    for a, b in [*speech, (high, high)]:
        lo, hi = max(low, previous), min(high, a)
        if lo < hi and hi - lo >= RATE // 5:
            possible.append((lo + hi) // 2)
        previous = max(previous, b)
    if possible:
        return min(possible, key=lambda x: abs(x - desired)), 'quiet_boundary'
    return desired, 'hard_boundary'


def sample_ranges(total, width=12 * RATE, limit=9):
    count = min(limit, max(1, total // width))
    edges = [total * i // count for i in range(count + 1)]
    return [((a + b - min(width, b - a)) // 2, (a + b + min(width, b - a)) // 2)
            for a, b in zip(edges, edges[1:])]


def lid(path, total, model_dir, files):
    from faster_whisper import WhisperModel

    model = WhisperModel(model_dir, device='cpu', compute_type='int8',
                         cpu_threads=2, num_workers=1, local_files_only=True)
    windows = []
    for start, end in sample_ranges(total):
        waveform = load_samples(path, start, end)
        voiced = sum(b - a for a, b in files['slices'](vad(waveform), len(waveform), join_gap=0))
        entry = {'start_sample': start, 'end_sample': end, 'voiced_samples': voiced, 'candidates': []}
        if voiced >= 3 * RATE:
            _, _, probabilities = model.detect_language(audio=waveform, vad_filter=False)
            entry['candidates'] = [
                {'language': lang, 'score': round(float(probability), 6)}
                for lang, probability in sorted(probabilities, key=lambda item: -item[1])[:3]
            ]
        windows.append(entry)
    return {'windows': windows}


def plan_chunk(path, start, total, files):
    bound = min(total, start + BLOCK + MARGIN)
    speech = [(start + a, start + b) for a, b in
              files['slices'](vad(load_samples(path, start, bound)), bound - start)]
    end, reason = choose_end(start, total, speech)
    return {'end_sample': end, 'boundary': reason,
            'speech': [[a, min(b, end)] for a, b in speech if a < end]}


def recognize(req):
    start, end = req['start_sample'], req['end_sample']
    if not 0 <= start < end or end - start > BLOCK + MARGIN:
        raise ValueError('Invalid inference block range')
    waveform = load_samples(req['pcm'], start, end)
    if req['model_id'] == 'whisper-medium':
        from faster_whisper import WhisperModel
        engine = WhisperModel(req['model_dir'], device='cpu', compute_type='int8',
                              cpu_threads=2, num_workers=1, local_files_only=True)
        segments, _ = engine.transcribe(waveform, beam_size=5, temperature=0.0, vad_filter=True)
        def point(seconds):
            return min(end, max(start, start + round(seconds * RATE)))
        return [{'start_sample': point(s.start), 'end_sample': point(s.end), 'text': s.text,
                 'granularity': 'model_segment'} for s in segments]
    if req['model_id'] != 'sensevoice-small':
        raise ValueError('Unsupported background ASR model')
    import sherpa_onnx
    model_dir = Path(req['model_dir'])
    engine = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model_dir / 'model.int8.onnx'), tokens=str(model_dir / 'tokens.txt'),
        language='zh', use_itn=True, num_threads=2, provider='cpu', sample_rate=RATE,
    )
    out = []
    last = start
    for a, b in req['speech']:
        if not (last <= a < b <= end and b - a <= 18 * RATE):
            raise ValueError('Invalid voiced slice')
        stream = engine.create_stream()
        stream.accept_waveform(RATE, waveform[a-start:b-start])
        engine.decode_stream(stream)
        out.append({'start_sample': a, 'end_sample': b, 'text': stream.result.text,
                    'granularity': 'vad_slice'})
        last = b
    return out


def main():
    parent = os.getppid()
    if parent == 1 or ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or parent != os.getppid():
        raise RuntimeError('Cannot bind the worker to its scheduler process')
    root = Path(__file__).resolve().parent
    base = runpy.run_path(str(root / 'worker.py'))
    base['deny_network']()
    os.environ.update(OMP_NUM_THREADS='2', OPENBLAS_NUM_THREADS='2')
    if sys.argv[1:] == ['--probe']:
        return {'isolation': 'seccomp_socket_denied'}
    req = json.load(sys.stdin)
    expected = req['runtime_versions']
    if {k: version(k) for k in expected} != expected:
        raise ValueError('Background runtime does not match pinned versions')
    files = runpy.run_path(str(root / 'speech_windows.py'))
    action = req['action']
    if action == 'probe':
        if req['module'] == 'faster_whisper':
            import faster_whisper
        elif req['module'] == 'sherpa_onnx':
            import sherpa_onnx
        else:
            raise ValueError('Unknown probe target')
        result = {}
    elif action == 'decode':
        result = decode(req['audio'], req['pcm'], req['expected_samples'])
    elif action == 'lid':
        result = lid(req['pcm'], req['samples'], req['model_dir'], files)
    elif action == 'plan_chunk':
        result = plan_chunk(req['pcm'], req['start_sample'], req['samples'], files)
    elif action == 'asr':
        result = {'segments': recognize(req)}
    else:
        raise ValueError('Unknown background action')
    return {'isolation': 'seccomp_socket_denied', **result}


if __name__ == '__main__':
    try:
        # Keep dependency progress/noise out of the result protocol.
        original = sys.stdout
        with redirect_stdout(sys.stderr):
            output = main()
        print(json.dumps(output, ensure_ascii=False, allow_nan=False), file=original)
    except Exception as exc:
        print(type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)
