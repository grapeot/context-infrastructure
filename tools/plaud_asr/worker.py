"""Isolated subprocess entry: install a fail-closed Linux network filter."""

from contextlib import redirect_stdout
import ctypes
import errno
from importlib.metadata import version
import json
import os
import resource
import socket
import sys
from time import perf_counter


def deny_network():
    # libseccomp is a host dependency; there is deliberately no weaker fallback.
    lib = ctypes.CDLL('libseccomp.so.2')
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_syscall_resolve_name.restype = ctypes.c_int
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.restype = None
    ctx = lib.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise RuntimeError('Cannot initialize the offline filter')
    try:
        for name in (b'socket', b'connect', b'accept', b'accept4', b'sendto', b'sendmsg',
                     b'sendmmsg', b'io_uring_setup', b'io_uring_enter', b'io_uring_register'):
            syscall = lib.seccomp_syscall_resolve_name(name)
            if syscall < 0 or lib.seccomp_rule_add(ctx, 0x00050000 | errno.EPERM, syscall, 0):
                raise RuntimeError('Cannot configure the offline filter')
        # Set the filter before importing engine dependencies or creating threads.
        if lib.seccomp_load(ctx):
            raise RuntimeError('Cannot install the offline filter')
    finally:
        lib.seccomp_release(ctx)
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    except PermissionError as exc:
        if exc.errno == errno.EPERM:
            return
        raise
    else:
        probe.close()
        raise RuntimeError('Offline filter did not deny network socket creation')


def decode_mono(path):
    import av
    import numpy as np

    frames = []
    with av.open(path, mode='r', format='ogg') as media:
        sampler = av.AudioResampler(format='fltp', layout='mono', rate=16000)
        for frame in media.decode(audio=0):
            frames.extend(f.to_ndarray().reshape(-1) for f in sampler.resample(frame))
        frames.extend(f.to_ndarray().reshape(-1) for f in sampler.resample(None))
    return np.concatenate(frames)


def transcribe(request):
    parameters = dict(request['parameters'])
    threads = parameters.pop('cpu_threads')
    os.environ.update(OMP_NUM_THREADS=str(threads), OPENBLAS_NUM_THREADS=str(threads))
    versions = {package: version(package) for package in request['runtime_versions']}
    if versions != request['runtime_versions']:
        raise RuntimeError('Runtime versions differ from the catalog')
    from faster_whisper import WhisperModel

    start = perf_counter()
    model = WhisperModel(request['model_dir'], device='cpu', compute_type='int8',
                         cpu_threads=threads, num_workers=1, local_files_only=True)
    load = perf_counter() - start
    start = perf_counter()
    waveform = decode_mono(request['audio'])
    if abs(len(waveform) / 16000 - request['duration_seconds']) > 0.1:
        raise ValueError('Decoded audio length differs from the original receipt')
    segments, info = model.transcribe(waveform, language=None, **parameters)
    entries = [
        {'start_seconds': round(s.start, 3), 'end_seconds': round(s.end, 3), 'text': s.text}
        for s in segments
    ]
    return {
        'runtime_versions': versions,
        'network_isolation': 'seccomp_socket_denied',
        'language_detection': {'method': 'asr_single_result_not_routed', 'language': info.language,
                               'score': info.language_probability, 'window_seconds': None},
        'timestamp_basis': 'original_audio_seconds',
        'timestamp_granularity': 'segment',
        'segments': entries,
        'metrics': {'model_load_seconds': round(load, 3),
                    'transcription_seconds': round(perf_counter() - start, 3),
                    'peak_rss_mib': round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)},
    }


if __name__ == '__main__':
    try:
        deny_network()
        if sys.argv[1:] == ['--probe']:
            print('seccomp_socket_denied')
        else:
            request = json.load(sys.stdin)
            with redirect_stdout(sys.stderr):
                result = transcribe(request)
            print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    except Exception as exc:
        # Provider/library messages may include private text or local paths.
        print(type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)
