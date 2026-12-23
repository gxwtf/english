"""Exercise colored inline callout separation without OCR or a dictionary."""

from pathlib import Path
import sys
import unittest

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_inline_annotations import separate_inline_annotations, split_inline_annotation
from ocr_v2 import Word, _coverage, _ink_box, _sample_word, _text_gray


class InlineAnnotationTests(unittest.TestCase):
    def sample(self, *, fill=True, color=(42, 60, 157), y=32, suffix='®', offset=0):
        body = 'Quorvane'
        image = np.full((94, 310, 3), 234, dtype=np.uint8)
        font = cv2.FONT_HERSHEY_SIMPLEX
        width = cv2.getTextSize(body, font, 1.05, 2)[0][0]
        end = 22 + width
        center = (end + 11 + offset, y)
        cv2.rectangle(image, (16, 17), (center[0] + 15, 70), (50, 237, 241), -1)
        cv2.putText(image, body, (22, 58), font, 1.05, (32, 32, 32), 2, cv2.LINE_AA)
        cv2.circle(image, center, 10, color, -1 if fill else 2, cv2.LINE_AA)
        if fill:
            cv2.putText(image, '3', (center[0] - 5, center[1] + 5), font, .41,
                        (197, 233, 243), 1, cv2.LINE_AA)
        else:
            cv2.putText(image, 'R', (center[0] - 5, center[1] + 5), font, .41,
                        color, 1, cv2.LINE_AA)
        polygon = np.float32([[20, 25], [center[0] + 11, 25], [center[0] + 11, 62], [20, 62]])
        return image, Word(body + suffix, 7, polygon, .97, outline=polygon.copy()), end

    def separate(self, image, word):
        words = [word]
        separate_inline_annotations(image, _text_gray(image), words, sample_word=_sample_word, ink_box=_ink_box)
        return words[0]

    def test_raised_badge_is_removed_without_altering_body_or_image(self):
        for color in ((42, 60, 157), (157, 68, 30)):
            with self.subTest(color=color):
                image, word, end = self.sample(color=color)
                before = image.copy()
                result = self.separate(image, word)
                self.assertEqual(result.text, 'Quorvane')
                self.assertEqual((result.line_id, result.confidence), (word.line_id, word.confidence))
                self.assertGreaterEqual(result.polygon[:, 0].max(), end - 3)
                self.assertLess(result.polygon[:, 0].max(), word.polygon[:, 0].max() - 10)
                self.assertLess(result.outline[:, 0].max(), word.outline[:, 0].max() - 10)
                np.testing.assert_array_equal(image, before)

    def test_outline_trademark_and_neutral_trademark_are_preserved(self):
        for color in ((42, 60, 157), (32, 32, 32)):
            image, word, _ = self.sample(color=color, fill=False)
            self.assertIs(self.separate(image, word), word)

    def test_baseline_or_unattached_badge_is_preserved(self):
        for options in ({'y': 51}, {'offset': 24}):
            image, word, _ = self.sample(**options)
            self.assertIs(self.separate(image, word), word)

    def test_alphabetic_suffix_is_preserved(self):
        image, word, _ = self.sample(suffix='Q')
        self.assertIs(self.separate(image, word), word)

    def test_filled_circled_prefix_is_separate_from_body(self):
        image = np.full((90, 150, 3), 237, dtype=np.uint8)
        font = cv2.FONT_HERSHEY_SIMPLEX
        cv2.circle(image, (39, 42), 14, (141, 69, 23), -1, cv2.LINE_AA)
        cv2.putText(image, '2', (34, 48), font, .5, (226, 226, 226), 1, cv2.LINE_AA)
        cv2.putText(image, 'It', (57, 58), font, 1.2, (27, 27, 27), 2, cv2.LINE_AA)
        polygon = np.float32([[28, 25], [86, 25], [86, 62], [28, 62]])
        word = Word('②It', 8, polygon, .87)
        result = self.separate(image, word)
        self.assertEqual(result.text, 'It')
        self.assertGreater(result.polygon[:, 0].min(), 50)
        self.assertAlmostEqual(result.polygon[:, 0].max(), 86, places=3)


class EmbeddedAnnotationTests(unittest.TestCase):
    def sample(self, *, fill=True, badge_y=32, second_baseline=58):
        first, second = 'Quorvane', 'Velumen'
        image = np.full((94, 395, 3), 234, dtype=np.uint8)
        mask = np.zeros(image.shape[:2], dtype=np.uint8)
        font = cv2.FONT_HERSHEY_SIMPLEX
        scale = .92

        def width(text):
            return cv2.getTextSize(text, font, scale, 2)[0][0]

        def positions(text, start):
            advances = np.array([0, *(width(text[:i + 1]) for i in range(len(text)))])
            return start + (advances[1:] + advances[:-1]) / 2

        head = 23
        badge_x = head + width(first) + 12
        tail = badge_x + 18
        end = tail + width(second) + 1
        cv2.rectangle(image, (18, 19), (badge_x + 11, 69), (50, 237, 241), -1)
        cv2.rectangle(mask, (18, 19), (badge_x + 11, 69), 1, -1)
        cv2.putText(image, first, (head, 58), font, scale, (32, 32, 32), 2, cv2.LINE_AA)
        cv2.putText(image, second, (tail, second_baseline), font, scale, (32, 32, 32), 2, cv2.LINE_AA)
        color = (42, 60, 157)
        cv2.circle(image, (badge_x, badge_y), 10, color, -1 if fill else 2, cv2.LINE_AA)
        cv2.putText(image, '3' if fill else 'R', (badge_x - 5, badge_y + 5), font, .41,
                    (197, 233, 243) if fill else color, 1, cv2.LINE_AA)
        polygon = np.float32([[21, 25], [end, 25], [end, 64], [21, 64]])
        columns = np.r_[positions(first, head), badge_x, positions(second, tail)]
        return image, mask, polygon, first + '®' + second, columns, badge_x

    def test_each_body_gets_its_own_polygon_and_highlight_evidence(self):
        image, mask, polygon, text, columns, badge_x = self.sample()
        parts = split_inline_annotation(image, polygon, text, columns, sample_word=_sample_word)
        self.assertIsNotNone(parts)
        words = [Word(text[start:end], 1, piece, .96) for start, end, piece in parts]
        self.assertEqual([word.text for word in words], ['Quorvane', 'Velumen'])
        self.assertLess(words[0].polygon[:, 0].max(), badge_x - 5)
        self.assertGreater(words[1].polygon[:, 0].min(), badge_x + 5)
        self.assertGreater(_coverage(mask, words[0])[0], .9)
        self.assertLess(_coverage(mask, words[1])[0], .1)

    def test_requires_layout_and_a_raised_badge_between_aligned_words(self):
        for options in ({'fill': False}, {'badge_y': 50}, {'second_baseline': 75}):
            with self.subTest(options=options):
                image, _, polygon, text, columns, _ = self.sample(**options)
                self.assertIsNone(split_inline_annotation(image, polygon, text, columns, sample_word=_sample_word))
        image, _, polygon, text, columns, _ = self.sample()
        index = text.index('®')
        misaligned = np.r_[np.linspace(columns[0], 65, index + 1), columns[index + 1:]]
        for invalid in ([], misaligned):
            self.assertIsNone(split_inline_annotation(image, polygon, text, invalid, sample_word=_sample_word))


if __name__ == '__main__':
    unittest.main()
