"""Source evidence for type, paint and word boundaries must be local and consistent."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import cv2 as cv
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_confirm_artifacts import suppress_contained_fragments
from ocr_latin_edges import _edge_proposal, _initial_stem, _review_inner
from ocr_latin_review import Glyph, LatinAccentReview, _prefix_proposal, _strip
from ocr_latin_shapes import _accent_form, _crossbar, _diagonal_stem
from ocr_marker_rows import Field, _components, _reliable_anchor
from ocr_pen_geometry import _single_ridge
from ocr_precision_geometry import restore_clipped_stems
from ocr_tight_pairs import _boundaries, _edge_break, _glyph_seam
from ocr_v2 import _sample_word


def _box(x, y, w, h):
    return np.float32([[x, y], [x+w, y], [x+w, y+h], [x, y+h]])


def _word(key, text, confidence, box):
    return dict(id=key, text=text, ocrConfidence=confidence, polygon=box.tolist(),
                decision='auto', markKind='highlight', marked=True)


class GeometryTests(unittest.TestCase):
    def test_diagonal_strip_and_l_shaped_rule_have_different_fill(self):
        image = np.zeros((130, 220), np.uint8)
        field = Field(2, 20, 0., ())
        cv.line(image, (20, 26), (172, 104), 2, 17)
        self.assertEqual(len(list(_components(image, field))), 1)
        image.fill(0)
        cv.line(image, (20, 26), (172, 26), 2, 11)
        cv.line(image, (20, 26), (20, 109), 2, 11)
        self.assertFalse(list(_components(image, field)))

    def test_cross_row_or_low_density_box_cannot_hide_a_band(self):
        seed = _word('a', 'sides', .995, _box(12, 15, 70, 23))
        self.assertTrue(_reliable_anchor(seed))
        self.assertFalse(_reliable_anchor({**seed, 'highlightDensity': .27}))
        self.assertFalse(_reliable_anchor({**seed, 'polygon': _box(12, 8, 70, 71)}))

    def test_only_connected_upper_and_lower_stems_expand_the_body(self):
        img = np.full((140, 260, 3), 240, np.uint8)
        for x in (30, 80, 140, 195):
            img[51:89, x:x+26] = 25
        img[30:52, 30:41] = 25
        img[97:109, 200:210] = 25
        box = _box(24, 50, 205, 40)
        out = restore_clipped_stems(img, box, sample_word=_sample_word)
        np.testing.assert_allclose(out, box)
        img[87:107, 200:210] = 25
        out = restore_clipped_stems(img, box, sample_word=_sample_word)
        self.assertLess(out[:, 1].min(), 33)
        self.assertGreater(out[:, 1].max(), 103)
        np.testing.assert_allclose(out[:, 0], box[:, 0])

    def test_lower_confidence_contained_suffix_is_not_a_second_word(self):
        full = _word('a', 'renew', .99, _box(55, 60, 100, 25))
        short = _word('b', 'new', .89, _box(95, 58, 60, 28))
        other = _word('c', 'new', .89, _box(165, 58, 60, 28))
        r = dict(words=[full, short, other], phrases=[dict(wordIds=['b', 'c'])])
        suppress_contained_fragments(r)
        self.assertFalse(short['marked'])
        self.assertTrue(other['marked'])
        self.assertEqual(r['phrases'][0]['wordIds'], ['a', 'c'])

    def test_different_spelling_and_unrelated_position_do_not_disappear(self):
        full = _word('a', 'renew', .99, _box(55, 60, 100, 25))
        short = _word('b', 'new', .89, _box(55, 58, 55, 28))
        other = _word('c', 'net', .89, _box(95, 58, 55, 28))
        r = dict(words=[full, short, other], phrases=[])
        suppress_contained_fragments(r)
        self.assertTrue(all(w['marked'] for w in r['words']))

    def test_overlapping_case_variants_require_a_stronger_read(self):
        a = _word('a', 'café', .98, _box(10, 12, 82, 28))
        b = _word('b', 'Café', .89, _box(13, 10, 78, 27))
        c = _word('c', 'Café', .98, _box(99, 10, 78, 27))
        d = _word('d', 'CAFÉ', .97, _box(12, 12, 80, 28))
        r = dict(words=[a, b, c, d], phrases=[dict(wordIds=['b', 'c'])])
        suppress_contained_fragments(r)
        self.assertEqual([w['marked'] for w in r['words']], [True, False, True, True])
        self.assertEqual(r['phrases'][0]['wordIds'], ['a', 'c'])

    def test_weak_echo_of_a_single_centered_line_is_not_a_second_stroke(self):
        img = np.full((92, 190, 3), (120, 130, 245), np.uint8)
        level = np.zeros(img.shape[:2], np.uint8)
        box = _box(25, 24, 140, 40)
        level[43:46] = 80
        level[55:57] = 20
        self.assertTrue(_single_ridge(img, box, level))
        level[55:57] = 65
        self.assertFalse(_single_ridge(img, box, level))

    def test_separate_halves_of_one_line_cannot_vote_together(self):
        img = np.full((92, 190, 3), (120, 130, 245), np.uint8)
        level = np.zeros(img.shape[:2], np.uint8)
        level[34:37, :90] = 80
        level[49:52, 90:] = 75
        self.assertTrue(_single_ridge(img, _box(25, 24, 140, 40), level))


class SeamTests(unittest.TestCase):
    def test_brush_change_versus_linear_slant(self):
        y, x = np.indices((80, 250))
        paint = (y >= 6+.06*x) & (y < 72)
        self.assertFalse(_edge_break(paint, 125, 50.))
        paint &= y >= 6+.06*x+5*(x >= 125)
        self.assertTrue(_edge_break(paint, 125, 50.))
        paint[:, 125:] = False
        self.assertFalse(_edge_break(paint, 125, 50.))

    def test_glyph_gap_requires_mark_evidence(self):
        ink = np.zeros((80, 256), np.uint8)
        for x in range(5, 256, 32):
            ink[21:57, x:x+28] = 1
        paint = np.zeros_like(ink, dtype=bool)
        paint[9:72] = True
        self.assertIsNone(_glyph_seam(ink, 'staynear', [4], paint, 50.))
        paint[9:15, 128:] = False
        self.assertEqual(_glyph_seam(ink, 'staynear', [4], paint, 50.), (4, 131, True))

    def test_two_moderately_frequent_stems_still_require_an_unknown_whole(self):
        lex = {'barn': 22, 'yard': 21}
        self.assertEqual(_boundaries('barnyard', lex), [4])
        lex['barnyard'] = 3
        self.assertEqual(_boundaries('barnyard', lex), [])
        self.assertEqual(_boundaries('barnyards', lex), [])


class AccentTests(unittest.TestCase):
    def test_italic_vertical_and_a_real_crossbar(self):
        img = np.zeros((40, 28), np.uint8)
        for y in range(40):
            x = 8-y//5
            img[y, x:x+8] = 1
        img[34:, :27] = 1
        glyph = Glyph(0, 0, 27, 40, int(img.sum()))
        self.assertFalse(_crossbar(img, glyph))
        self.assertFalse(_diagonal_stem(img, glyph, 40, True))
        img.fill(0)
        img[:, 6:12] = 1
        img[34:, :27] = 1
        cv.line(img, (1, 23), (18, 13), 1, 3)
        self.assertTrue(_diagonal_stem(img, glyph, 40, True))

    def test_edge_vote_preserves_rest_and_rejects_other_alphabets(self):
        a = ('École', .97, [.94]*5, ())
        b = ('école', .98, [.98]*5, ())
        self.assertEqual(_edge_proposal('cole', [a, a], True, '\u0301'), 'École')
        self.assertIsNone(_edge_proposal('cole', [a, b], True, '\u0301'))
        self.assertIsNone(_edge_proposal('cols', [a, a], True, '\u0301'))
        self.assertIsNone(_edge_proposal('cole', [('Ωcole', .99, [.99]*5, ())]*4, True, None))
        self.assertIsNone(_edge_proposal('cole', [('École', .99, [.15]+[.98]*4, ())]*4, True, '\u0301'))

    def test_double_marks_need_ink_at_all_changes(self):
        a = ('Été', .98, [.96]*3, ())
        self.assertEqual(_review_inner('Ete', [a]*3, {0, 2}), 'Été')
        self.assertIsNone(_review_inner('Ete', [a]*3, {0}))
        self.assertIsNone(_review_inner('Ete', [a]*2, {0, 2}))
        self.assertIsNone(_review_inner('Ète', [a]*4, {0, 2}))

    def test_capital_stem_requires_height_difference_and_a_vocabulary_match(self):
        blank = np.full((60, 136), 243, np.uint8)
        strip = _strip(blank, blank, _box(28, 8, 78, 40))
        bodies = [Glyph(40, 18, 5, 36, 176), Glyph(50, 16, 5, 38, 184),
                  Glyph(60, 29, 20, 25, 214), Glyph(82, 29, 20, 25, 196),
                  Glyph(104, 29, 11, 25, 137)]
        layers = [(blank, bodies, [])]*4
        self.assertEqual(_initial_stem('llona', strip, layers, {'ilona': 10}), 'Ilona')
        self.assertEqual(_initial_stem('llona', strip, layers, {}), 'llona')
        self.assertEqual(_initial_stem('llama', strip, layers, {'llama': 1, 'ilama': 30}), 'llama')
        bodies[0] = bodies[1]
        self.assertEqual(_initial_stem('llona', strip, layers, {'ilona': 30}), 'llona')

    def test_optional_edge_error_is_transactional(self):
        gray = np.full((76, 124), 210, np.uint8)
        reader = LatinAccentReview(None, __file__)
        word = _word('a', 'Tall', .98, _box(30, 20, 61, 24))

        def fail(gray, mask, mapping, items, *args):
            items[0] = {**items[0], 'text': 'changed'}
            raise RuntimeError('bad optional reader')

        with patch('ocr_latin_edges.review_edges', side_effect=fail), \
                self.assertLogs('ocr_latin_review', level='ERROR'):
            reviewed, stats = reader.review(gray, gray, [word])
        self.assertEqual(reviewed, [word])
        self.assertEqual(stats['latinFailed'], 1)

    def test_caron_circumflex_and_tilted_line_are_distinct(self):
        ink = np.zeros((64, 100), np.uint8)
        body = Glyph(30, 24, 24, 33, 220)
        mark = Glyph(34, 10, 16, 10, 52)
        for left, middle, right, expected in ((10, 19, 10, '\u030c'), (19, 10, 19, '\u0302'),
                                                (19, 15, 10, None)):
            ink.fill(0)
            cv.line(ink, (34, left), (42, middle), 1, 2)
            cv.line(ink, (42, middle), (49, right), 1, 2)
            self.assertEqual(_accent_form(ink, body, mark, 40.), expected)

    def test_curve_and_outline_sample_on_the_same_grid(self):
        image = np.arange(84*130, dtype=np.uint8).reshape(84, 130)
        mask = np.ones_like(image)
        box = _box(32, 25, 72, 24)
        polygon = [[32, 25], [64, 23], [104, 25], [104, 49], [64, 47], [32, 49]]
        expected = _strip(image, mask, box)
        sample = _strip(image, mask, polygon)
        np.testing.assert_array_equal(sample.pixels, expected.pixels)

    def test_restoring_a_prefix_cannot_change_an_unmarked_suffix(self):
        reads = [('Été', .98, (.94, .99, .94), ())]*3
        self.assertIsNone(_prefix_proposal('te', reads, None, 8))
        self.assertEqual(_prefix_proposal('te', reads, None, 8, {1}), 'Été')
        self.assertIsNone(_prefix_proposal('to', reads, None, 8, {1}))
        self.assertIsNone(_prefix_proposal('te', reads[:1], None, 8, {1}))


if __name__ == '__main__':
    unittest.main()
