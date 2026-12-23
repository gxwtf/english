"""Production bundle and geometry regressions. No GPU or external PP-OCR models required."""
from contextlib import nullcontext, redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from zipfile import ZipFile

import cv2 as cv
import numpy as np

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
from ocr_glyph_pairs import _one_repeated_letter, _pigment_step, confirm_pairs
from ocr_glyph_review import MODEL_SHA256, Read, _accent_repair, _evidence
from ocr_marker_geometry import _recover_connected_paint
from ocr_photo_rectification import _subdivide
from ocr_source_strip import sample_strip
from ocr_v2 import _distinct_word_gap, _sample_word


class BundleTest(unittest.TestCase):
    def test_only_the_verified_model_ships_and_a_failed_build_preserves_the_previous_package(self):
        build = runpy.run_path(str(SOURCE.parent / 'scripts' / 'build-ocr.py'))['build']
        model = (SOURCE / 'ocr_glyphs.onnx').read_bytes()
        self.assertEqual(sha256(model).hexdigest(), MODEL_SHA256)
        with TemporaryDirectory() as folder, redirect_stdout(StringIO()):
            root = Path(folder)
            src = root / 'paddleocr-service'
            src.mkdir()
            (src / 'serve.py').write_text('import ocr_glyph_review\n')
            (src / 'server.py').write_text('pass\n')
            (src / 'ocr_glyph_review.py').write_text(f'MODEL_SHA256 = {MODEL_SHA256!r}\n')
            (src / 'old.onnx').write_bytes(b'unrelated model')
            weights = src / 'ocr_glyphs.onnx'
            weights.write_bytes(model)
            build(root)
            bundle = root / '.next' / 'ocr.pyz'
            original = bundle.read_bytes()
            with ZipFile(bundle) as archive:
                self.assertEqual(archive.read(weights.name), model)
                self.assertNotIn('old.onnx', archive.namelist())
            build(root)
            self.assertEqual(bundle.read_bytes(), original)
            for content in (b'corrupted', None):
                if content is None:
                    weights.unlink()
                else:
                    weights.write_bytes(content)
                with self.assertRaises(ValueError):
                    build(root)
                self.assertEqual(bundle.read_bytes(), original)
                self.assertEqual(list(bundle.parent.iterdir()), [bundle])


class GlyphTest(unittest.TestCase):
    def test_near_equal_gaps_require_sustained_spacing_between_glyphs(self):
        # These alignments have the same average and the same two longest
        # single steps. Only the second has extra room across the seam.
        isolated = np.array([2, 3, 2, 1, 3, 2, 2, 1, 2])
        sustained = np.array([2, 1, 2, 2, 3, 3, 2, 1, 2])
        self.assertFalse(_distinct_word_gap(4, 3, 14, isolated, 4))
        self.assertTrue(_distinct_word_gap(4, 3, 14, sustained, 4))
        self.assertFalse(_distinct_word_gap(3, 3, 14, sustained, 4))
        self.assertTrue(_distinct_word_gap(5, 3, 14, isolated, 4))

    def test_pigment_step_needs_two_stable_color_fields_and_clean_paper(self):
        height, cut = 40, 60
        shape = (72, cut * 2)
        strip = SimpleNamespace(paint=np.ones(shape, bool), pixels=np.zeros(shape, np.uint8),
                                saturation=np.full(shape, 130, np.uint8))
        self.assertFalse(_pigment_step(strip, cut, height))
        for direction in (1, -1):
            strip.saturation[:] = 130 + direction * (np.arange(2 * cut) - cut)
            self.assertFalse(_pigment_step(strip, cut, height))
            strip.saturation[:] = 130 + direction * 16 * (np.arange(2 * cut) >= cut)
            self.assertTrue(_pigment_step(strip, cut, height))
        strip.pixels[:, :cut] = 90
        self.assertFalse(_pigment_step(strip, cut, height))
        strip.pixels[:] = 0
        strip.paint[:, cut:] = False
        self.assertFalse(_pigment_step(strip, cut, height))

    def test_diaeresis_requires_two_separate_dots_at_similar_heights(self):
        ink = np.zeros((40, 24), np.uint8)
        strip = SimpleNamespace(ink=ink, crop=(0, 0, 24, 40))
        ink[15:38, 10:14] = 1
        ink[3:7, 10:14] = 1
        self.assertTrue(_evidence(strip, [12], 0))
        self.assertFalse(_evidence(strip, [12], 0, double_dot=True))
        ink[3:7] = 0
        ink[3:7, 5:9] = 1
        ink[4:8, 15:19] = 1
        self.assertTrue(_evidence(strip, [12], 0, double_dot=True))
        ink[4:8, 15:19] = 0
        ink[10:14, 15:19] = 1
        self.assertFalse(_evidence(strip, [12], 0, double_dot=True))

    def test_duplicate_glyph_is_not_a_general_edit_distance_rule(self):
        self.assertTrue(_one_repeated_letter('wilive', 'willive'))
        self.assertFalse(_one_repeated_letter('wilive', 'wilxive'))
        self.assertFalse(_one_repeated_letter('walking', 'working'))
        self.assertFalse(_one_repeated_letter('wilive', 'willlive'))

    def test_ordinary_kerning_does_not_qualify_as_a_word_break(self):
        box = [[0, 0], [90, 0], [90, 24], [0, 24]]
        for original, a, b, separate, spaces, expected in (
            ('watchlist', 'watch', 'list', False, 0, ['watchlist']),
            ('fullscreen', 'full', 'screen', False, 1, ['fullscreen']),
            ('walkaway', 'walk', 'away', True, 0, ['walk', 'away']),
            ('willive', 'will', 'live', False, 3, ['will', 'live']),
            ('willive', 'will', 'live', False, 0, ['willive']),
        ):
            with self.subTest(original=original, spaces=spaces):
                values = [a]*3 + [b]*3 + [a+' '+b]*spaces + [a+b]*(3-spaces)
                decoded = SimpleNamespace(txts=values, scores=[.999]*len(values))
                engine = SimpleNamespace(text_rec=lambda batch: decoded)
                result = dict(words=[dict(id='w', text=original, polygon=box)], phrases=[])
                images = [np.zeros((32, 32, 3), np.uint8)]*9
                proposal = (a+b, len(a), len(a)/len(a+b), separate, images)
                confirm_pairs(result, [(0, box, proposal)], lambda: engine, nullcontext())
                self.assertEqual([w['text'] for w in result['words']], expected)
                if len(expected) == 2:
                    self.assertEqual(result['phrases'], [{'wordIds': ['w-left', 'w-right']}])

    def test_decomposed_mark_does_not_index_past_the_reader_alignment(self):
        reads = [Read('Café', .99, np.ones(4), np.arange(4))]*3
        self.assertFalse(_accent_repair('Cafe\u0301', 'Café', None, reads, {}))

    def test_connected_paint_requires_an_original_anchor_in_either_reading_order(self):
        image = np.full((340, 300, 3), 245, np.uint8)
        words = []
        for j in range(4):
            y = 30 + j*66
            cv.rectangle(image, (48, y-5), (206, y+35), (45, 245, 255), -1)
            cv.putText(image, 'open', (56, y+25), cv.FONT_HERSHEY_SIMPLEX, 1.2, (23, 23, 23), 2, cv.LINE_AA)
            words.append(dict(text='open', id=j, decision='auto' if j == 0 else 'confirm', markKind='highlight',
                              highlightWidth=.9, ocrConfidence=.995, polygon=[[50,y],[200,y],[200,y+30],[50,y+30]]))
        for rows in (words, words[::-1]):
            result = dict(words=[dict(w) for w in rows], status='partial')
            _recover_connected_paint(image, result, _sample_word)
            self.assertEqual({w['id'] for w in result['words'] if w['decision'] == 'auto'}, {0, 1})
            self.assertEqual(result['status'], 'partial')
        box = np.float32(words[0]['polygon'])
        plain = sample_strip(image, box)
        self.assertIsNotNone(plain)
        long_edges = np.concatenate([np.linspace(a,b,16) for a,b in (box[:2],box[2:])])
        for outline in (_subdivide(box), long_edges):
            curved = sample_strip(image, outline)
            self.assertIsNotNone(curved)
            np.testing.assert_array_equal(plain.image(), curved.image())


if __name__ == '__main__':
    unittest.main()
