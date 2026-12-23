"""Verify adjacency and confidence boundaries for OCR phrase candidates."""

from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_v2 import Word, _highlight_phrases


def word(text, x, width, line=0, y=8):
    return Word(text, line, np.float32([[x, y], [x + width, y], [x + width, y + 12], [x, y + 12]]), 1.0)


def group(mask, words, decisions):
    occurrences = [{'id': f'w{i + 1}', 'decision': decision} for i, decision in enumerate(decisions)]
    return _highlight_phrases(mask, words, occurrences)


class PhraseGroupingTests(unittest.TestCase):
    def setUp(self):
        self.mask = np.zeros((48, 110), np.uint8)

    def test_ordinary_space_and_pending_neighbor(self):
        words = [word('rests', 8, 22), word('on', 36, 12), word('its', 51, 15)]
        self.assertEqual(group(self.mask, words, ['auto', 'auto', 'confirm']), [{'wordIds': ['w1', 'w2']}])

    def test_wider_space_needs_paint(self):
        words = [word('rest', 8, 22), word('on', 40, 12)]
        self.assertEqual(group(self.mask, words, ['auto', 'auto']), [])
        self.mask[8:21, 30:41] = 1
        self.assertEqual(group(self.mask, words, ['auto', 'auto']), [{'wordIds': ['w1', 'w2']}])

    def test_word_and_line_boundaries(self):
        self.mask[:] = 1
        words = [word('go', 9, 12), word('right', 25, 20), word('on', 50, 12),
                 word('home', 65, 21, line=1, y=24)]
        self.assertEqual(group(self.mask, words, ['auto', 'reject', 'auto', 'auto']), [])


if __name__ == '__main__':
    unittest.main()
