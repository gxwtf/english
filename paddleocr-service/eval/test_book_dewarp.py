"""Exercise the inverse map and original-photo validation of new reads."""

from pathlib import Path
import sys
import unittest

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_book_dewarp import ColumnWarp, source_paint_fraction
from ocr_photo_rectification import merge_rectified_page
from ocr_source_word_geometry import page_edge_without_paint, suppress_wide_brush_tails
from ocr_v2 import _sample_word
from ocr_word_seams import _seam


class BookDewarpTests(unittest.TestCase):
    def test_wide_brush_end_preserves_a_deliberately_marked_short_word(self):
        def word(text, left, right, coverage):
            return {'id': text, 'text': text, 'lineId': 0, 'decision': 'auto', 'marked': True,
                    'ocrConfidence': .99, 'highlightWidth': coverage, 'highlightDensity': .65,
                    'polygon': [[left, 40], [right, 40], [right, 60], [left, 60]]}

        for start, retained in ((42, True), (51, False)):
            with self.subTest(start=start):
                mark = np.zeros((100, 180), np.uint8)
                mark[26:74, start:150] = 1
                words = [word('a', 40, 58, .60), word('leaf', 65, 100, .95), word('bud', 106, 142, .95)]
                result = {'words': words, 'phrases': [{'wordIds': ['a', 'leaf', 'bud']}]}
                suppress_wide_brush_tails(mark, result, color_mask=lambda image, lab: (image, False),
                                          sample_word=_sample_word)
                self.assertEqual(words[0]['marked'], retained)
                self.assertEqual(words[0]['decision'], 'auto' if retained else 'reject')
                expected = ['a', 'leaf', 'bud'] if retained else ['leaf', 'bud']
                self.assertEqual(result['phrases'], [{'wordIds': expected}])

    def test_split_requires_both_an_ink_gap_and_a_paint_boundary(self):
        gray = np.full((36, 128), 224, np.uint8)
        for start, end in ((2, 14), (17, 32), (35, 48), (51, 61), (68, 79), (82, 96), (99, 111), (114, 126)):
            gray[12:30, start:end] = 70
        paint = np.zeros_like(gray)
        paint[:, :65] = 1
        self.assertEqual(_seam(gray, paint), 64)
        self.assertIsNone(_seam(gray, np.ones_like(paint)))

        gray[12:30, 61:68] = 70
        self.assertIsNone(_seam(gray, paint))

    def test_word_boundary_needs_a_color_step_beyond_the_painted_line(self):
        paper = (246, 128, 138)
        pink = (193, 164, 126)
        lab = np.full((160, 240, 3), paper, dtype=np.uint8)
        word = np.float32([[36, 66], [172, 66], [172, 92], [36, 92]])
        lab[49:109, 23:157] = pink
        self.assertFalse(page_edge_without_paint(lab, word, sample_word=_sample_word))

        lab[:, :157] = pink
        self.assertTrue(page_edge_without_paint(lab, word, sample_word=_sample_word))

    def test_projective_and_column_coordinates_round_trip(self):
        x = np.linspace(0, 1, 320, dtype=np.float32)
        warp = ColumnWarp(42 * np.sin(x), .77 + .19 * x,
                          np.float32([[1, .04, 12], [.025, 1, 3], [.0001, .00004, 1]]))
        box = np.float32([[31, 54], [93, 54], [93, 82], [31, 82]])
        original = warp.to_original(box)
        np.testing.assert_allclose(warp.to_rectified(original), box, atol=.002)

    def test_fold_output_needs_paint_after_mapping_back(self):
        warp = ColumnWarp(np.full(180, 8, np.float32), np.ones(180, np.float32),
                          fold_columns=np.arange(180) < 90)

        def word(word_id, text, x, y):
            return {'id': word_id, 'text': text, 'decision': 'auto', 'marked': True, 'lineId': 2,
                    'ocrConfidence': .99, 'polygon': [[x, y], [x + 24, y], [x + 24, y + 15], [x, y + 15]]}

        original = {'width': 180, 'height': 120, 'status': 'ok', 'phrases': [{'wordIds': ['left', 'right']}],
                    'words': [word('left', 'fragment', 22, 40), word('right', 'stable', 121, 41)]}
        flattened = {'words': [word('fixed', 'complete', 22, 32), word('unmarked', 'noise', 24, 65)],
                     'phrases': []}
        mask = np.zeros((120, 180), np.uint8)
        cv2.rectangle(mask, (22, 40), (46, 55), 1, -1)
        result = merge_rectified_page(original, flattened, warp, mask, source_paint_fraction)
        self.assertEqual([(item['text'], item['decision']) for item in result['words']],
                         [('stable', 'auto'), ('complete', 'auto')])
        self.assertEqual(result['phrases'], [])
        self.assertEqual(result['words'][-1]['polygon'][0], [22.0, 40.0])

    def test_complete_read_can_replace_two_fragments_on_the_same_painted_row(self):
        warp = ColumnWarp(np.zeros(150, np.float32), np.ones(150, np.float32),
                          fold_columns=np.zeros(150, bool))

        def word(word_id, text, left, right):
            return {'id': word_id, 'text': text, 'decision': 'auto', 'lineId': 5, 'ocrConfidence': .99,
                    'polygon': [[left, 20], [right, 20], [right, 39], [left, 39]]}

        original = {'width': 150, 'height': 80, 'status': 'ok', 'phrases': [],
                    'words': [word('left', 'frag', 30, 57), word('right', 'ment', 60, 87)]}
        flattened = {'words': [word('complete', 'fragment', 30, 87)], 'phrases': []}
        mask = np.zeros((80, 150), np.uint8)
        mask[18:43, 26:91] = 1
        result = merge_rectified_page(original, flattened, warp, mask, source_paint_fraction)
        self.assertEqual([item['text'] for item in result['words']], ['fragment'])

    def test_fold_merge_resolves_partial_when_last_confirmation_is_discarded(self):
        warp = ColumnWarp(np.zeros(120, np.float32), np.ones(120, np.float32),
                          fold_columns=np.arange(120) < 60)
        pending = {'id': 'left', 'text': 'noise', 'decision': 'confirm', 'lineId': 3,
                   'polygon': [[15, 20], [39, 20], [39, 32], [15, 32]]}
        mask = np.zeros((80, 120), np.uint8)
        original = {'width': 120, 'height': 80, 'status': 'partial', 'phrases': [], 'words': [pending]}
        result = merge_rectified_page(original, {'phrases': [], 'words': []}, warp, mask, source_paint_fraction)
        self.assertEqual(result['words'], [])
        self.assertEqual(result['status'], 'ok')

        original.update(status='retake')
        result = merge_rectified_page(original, {'phrases': [], 'words': []}, warp, mask, source_paint_fraction)
        self.assertEqual(result['status'], 'retake')
