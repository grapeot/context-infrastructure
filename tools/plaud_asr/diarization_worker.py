"""Network-isolated Sherpa speaker-turn worker; emits no speaker vectors."""

from contextlib import redirect_stdout
import ctypes
from importlib.metadata import version
import json
import os
from pathlib import Path
import runpy
import signal
import sys


def main():
    parent = os.getppid()
    if parent == 1 or ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or parent != os.getppid():
        raise RuntimeError('Cannot bind the worker to its parent')
    local = runpy.run_path(str(Path(__file__).with_name('worker.py')))
    local['deny_network']()
    os.environ.update(OMP_NUM_THREADS='2', OPENBLAS_NUM_THREADS='2')
    request = json.load(sys.stdin)
    expected = request['runtime_versions']
    if {name: version(name) for name in expected} != expected:
        raise ValueError('Diarization runtime versions do not match')
    import sherpa_onnx as sherpa

    profile, models = request['profile'], request['models']
    pipeline = sherpa.OfflineSpeakerDiarization(sherpa.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa.OfflineSpeakerSegmentationPyannoteModelConfig(model=models['segmentation']),
            num_threads=2, provider='cpu'),
        embedding=sherpa.SpeakerEmbeddingExtractorConfig(model=models['embedding'], num_threads=2, provider='cpu'),
        clustering=sherpa.FastClusteringConfig(num_clusters=-1, threshold=profile['threshold']),
        min_duration_on=profile['min_duration_on'], min_duration_off=profile['min_duration_off']))
    if pipeline.sample_rate != 16000:
        raise ValueError('Unexpected diarization sample rate')
    result = {'isolation': 'seccomp_socket_denied'}
    if request['action'] == 'probe':
        return result
    if request['action'] != 'run':
        raise ValueError('Unknown worker action')
    waveform = local['decode_mono'](request['audio'])
    if not len(waveform) or abs(len(waveform) - request['samples']) > 1600:
        raise ValueError('Decoded length does not match the archive receipt')
    turns = pipeline.process(waveform).sort_by_start_time()
    return {**result, 'turns': [{'start': turn.start, 'end': turn.end, 'cluster': turn.speaker}
                                 for turn in turns]}


if __name__ == '__main__':
    try:
        original = sys.stdout
        with redirect_stdout(sys.stderr):
            output = main()
        print(json.dumps(output, allow_nan=False), file=original)
    except Exception as exc:
        print(type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)
