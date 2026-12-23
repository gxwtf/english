"""Pen geometry should not depend on a page, OCR model or particular vocabulary."""
from pathlib import Path
import sys
import unittest

import cv2 as cv
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_pen_geometry import _color_evidence, _single_ridge
from ocr_pen_loops import _crossed_gap, circled_words, pen_loops, touches_rim
from ocr_v2 import Word, _sample_word


RED = (72, 64, 202)


def box(x, y, w, h):
    return np.float32([[x, y], [x+w, y], [x+w, y+h], [x, y+h]])


def print_sample():
    image = np.full((220, 480, 3), 245, np.uint8)
    cv.putText(image, 'open', (166, 115), cv.FONT_HERSHEY_SIMPLEX, 1.3, (23, 23, 23), 2, cv.LINE_AA)
    return image


class PenLoopTests(unittest.TestCase):
    def test_loop_requires_centered_black_type(self):
        image = print_sample()
        cv.ellipse(image, (216, 109), (66, 29), 3, 0, 360, RED, 2, cv.LINE_AA)
        cv.ellipse(image, (60, 109), (51, 28), 1, 0, 360, RED, 2, cv.LINE_AA)
        loops = pen_loops(image)
        self.assertEqual(len(loops), 2)
        words = [Word('open', 0, box(166, 93, 98, 31), .99),
                 Word('blank', 0, box(20, 94, 80, 30), .99),
                 Word('rest', 0, box(278, 93, 76, 31), .99)]
        found = circled_words(image, words, loops, sample_word=_sample_word)
        self.assertEqual(set(found), {0})
        self.assertTrue(touches_rim(box(276, 94, 9, 30), found))
        self.assertFalse(touches_rim(box(302, 94, 20, 30), found))
        words[0].confidence = .48
        self.assertFalse(circled_words(image, words, loops, sample_word=_sample_word))

    def test_reject_rectangles_solid_print_and_half_loops(self):
        for shape in ('rectangle', 'solid', 'half', 'rule'):
            image = print_sample()
            if shape == 'rectangle':
                cv.rectangle(image, (150, 80), (282, 138), RED, 2)
            elif shape == 'rule':
                cv.line(image, (160, 130), (290, 130), RED, 3)
            else:
                cv.ellipse(image, (216, 109), (66, 29), 0, 0, 360 if shape == 'solid' else 190,
                           RED, -1 if shape == 'solid' else 2)
            with self.subTest(shape=shape):
                self.assertFalse(pen_loops(image))

    def test_gap_must_be_at_loop_edge(self):
        gray = np.full((48, 180), 245, np.uint8)
        gray[10:38, 4:75] = gray[10:38, 92:172] = 35
        self.assertEqual(_crossed_gap(gray, .49), 83)
        self.assertIsNone(_crossed_gap(gray, .67))
        gray[:, 70:98] = 25
        self.assertIsNone(_crossed_gap(gray, .49))

    def test_peak_separation_survives_jpeg(self):
        for levels in ((105,), (96, 112)):
            image = print_sample()
            for level in levels:
                cv.line(image, (160, level), (265, level + 3), RED, 2, cv.LINE_AA)
            data = cv.imencode('.jpg', image, [cv.IMWRITE_JPEG_QUALITY, 78])[1]
            image = cv.imdecode(data, cv.IMREAD_COLOR)
            strength = _color_evidence(image)[3]
            self.assertEqual(_single_ridge(image, box(166, 89, 95, 36), strength), len(levels) == 1)
