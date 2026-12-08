"""Original sample coordinates for the offline ASR/LID evaluation."""

from collections import Counter


RATE = 16000


def slices(speech, length, *, maximum=18 * RATE, join_gap=RATE // 2):
    """Prefer VAD boundaries, cap hard splits, and never elide interior samples."""
    out = []
    for item in speech:
        start, end = max(0, int(item['start'])), min(length, int(item['end']))
        if end <= start:
            continue
        if out and start < out[-1][1]:
            start = out[-1][1]
        if start >= end:
            continue
        if out and start - out[-1][1] <= join_gap and end - out[-1][0] <= maximum:
            out[-1] = (out[-1][0], end)
            continue
        while end - start > maximum:
            out.append((start, start + maximum))
            start += maximum
        out.append((start, end))
    return out


def sample_windows(speech, length, *, window=12 * RATE, minimum_voiced=3 * RATE, maximum_windows=5):
    """Pick one bounded contiguous window per voiced-time quantile, not just at the start."""
    speech = slices(speech, length, maximum=length or 1, join_gap=0)
    voiced = sum(b - a for a, b in speech)
    count = min(maximum_windows, max(1, voiced // window), max(1, length // window))

    def at_voiced_offset(offset):
        for start, end in speech:
            if offset < end - start:
                return start + offset
            offset -= end - start
        return speech[-1][1]

    if voiced < minimum_voiced:
        return []
    edges = [0, *(at_voiced_offset(voiced * i // count) for i in range(1, count)), length]
    chosen = []
    for i, (lo, hi) in enumerate(zip(edges, edges[1:])):
        mid = at_voiced_offset(voiced * (2 * i + 1) // (2 * count))
        start = max(lo, min(mid - window // 2, hi - window))
        end = min(start + window, hi)
        coverage = sum(max(0, min(end, b) - max(start, a)) for a, b in speech)
        if coverage >= minimum_voiced:
            chosen.append((start, end, coverage))
    return chosen


def classify(windows, *, score=0.65, margin=0.15):
    """Uncalibrated pilot flags; do not infer sentence-level switches."""
    counts = Counter()
    for item in windows:
        candidates = item['candidates']
        if (len(candidates) >= 2 and candidates[0]['score'] >= score
                and candidates[0]['score'] - candidates[1]['score'] >= margin):
            counts[candidates[0]['language']] += 1
    label = 'unknown'
    if len(counts) >= 2 and sum(n >= 2 for n in counts.values()) >= 2:
        label = 'mixed'
    elif len(counts) == 1 and sum(counts.values()) >= 2:
        label = next(iter(counts))
    return {'label': label, 'strong_window_counts': dict(counts),
            'interpretation': 'evaluation_only_uncalibrated_not_used_for_routing'}
