import unittest

from tools.plaud_asr.speech_windows import RATE, classify, sample_windows, slices


def voice(start, end):
    return {'start': int(start * RATE), 'end': int(end * RATE)}


def evidence(language, score, alternative):
    return {'candidates': [{'language': language, 'score': score},
                           {'language': 'en' if language != 'en' else 'de', 'score': alternative}]}


class SpeechWindowsTest(unittest.TestCase):
    def test_long_span_hard_cap_without_eliding_original_samples(self):
        bounds = slices([voice(5, 50)], 55 * RATE)
        self.assertEqual(bounds, [(5 * RATE, 23 * RATE), (23 * RATE, 41 * RATE), (41 * RATE, 50 * RATE)])

    def test_merging_and_clipping_respect_original_coordinates(self):
        bounds = slices([voice(-1, 3), voice(3.2, 7), voice(9, 13)], 12 * RATE)
        self.assertEqual(bounds, [(0, 7 * RATE), (9 * RATE, 12 * RATE)])

    def test_windows_cover_later_speech_not_just_beginning(self):
        windows = sample_windows([voice(10, 52), voice(75, 120)], 130 * RATE)
        self.assertEqual(len(windows), 5)
        self.assertLess(windows[0][0], 40 * RATE)
        self.assertGreater(windows[-1][0], 75 * RATE)
        self.assertTrue(all(b <= c for (_, b, _), (c, _, _) in zip(windows, windows[1:])))
        self.assertTrue(all(end - start <= 12 * RATE and voiced >= 3 * RATE
                            for start, end, voiced in windows))
        self.assertEqual(sample_windows([voice(10, 11)], 100 * RATE), [])

    def test_single_or_conflicting_windows_do_not_force_route(self):
        de, zh, uncertain = evidence('de', .9, .05), evidence('zh', .9, .05), evidence('de', .7, .61)
        self.assertEqual(classify([de])['label'], 'unknown')
        self.assertEqual(classify([de, de, uncertain])['label'], 'de')
        self.assertEqual(classify([de, de, zh])['label'], 'unknown')
        self.assertEqual(classify([de, de, zh, zh])['label'], 'mixed')
