from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import cv2 as cv
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ocr_curved_strokes import (
    Band, _overlap, merge_curved_read, read_clipped_prefix, read_left_clipped_word, replace_clipped_fragments,
)


def occurrence(word_id, text, left, *, decision='auto', line_id=3, top=0, width=20, height=15, confidence=0.92):
    right, bottom = left + width, top + height
    return {
        'id': word_id, 'text': text, 'lineId': line_id, 'decision': decision,
        'marked': decision == 'auto', 'ocrConfidence': confidence, 'markKind': 'highlight',
        'polygon': [[left, top], [right, top], [right, bottom], [left, bottom]],
    }


class CurvedStrokeMergeTest(unittest.TestCase):
    def test_corrected_phrase_member_preserves_occurrence_and_order(self):
        words = [occurrence('a', 'by', 0), occurrence('b', 'meens', 24), occurrence('c', 'of', 48)]
        result = merge_curved_read(words, words[1]['polygon'], 'means', 0.99, 3, 0)
        self.assertEqual([(word['id'], word['text'], word['lineId']) for word in result],
                         [('a', 'by', 3), ('b', 'means', 3), ('c', 'of', 3)])

    def test_colored_fragment_does_not_override_a_full_read(self):
        words = [occurrence('a', 'foreground', 0, decision='reject')]
        result = merge_curved_read(words, words[0]['polygon'], 'ground', 0.99, 5, 0)
        self.assertIs(result, words)

    def test_curve_covering_two_baselines_does_not_overwrite_a_word(self):
        words = [occurrence('a', 'hinge', 45, width=70),
                 occurrence('b', 'oil', 0, line_id=4, top=25, width=14, height=12)]
        polygon = [[-3, 21], [25, 21], [41, -2], [123, -2], [123, 17], [41, 17], [25, 42], [-3, 42]]
        iou, containment = _overlap(polygon, words[1]['polygon'])
        self.assertLess(iou, 0.12)
        self.assertGreater(containment, 0.95)
        self.assertIs(merge_curved_read(words, polygon, 'oilhinge', 0.97, 4, 0), words)

    def test_different_detector_line_ids_can_share_one_sloping_baseline(self):
        words = [occurrence('a', 'hinge', 45, width=70), occurrence('b', 'oil', 0, line_id=4, width=14)]

        def tilted(points):
            return [[x, y + 0.27 * x] for x, y in points]

        for word in words:
            word['polygon'] = tilted(word['polygon'])
        polygon = tilted([[-6, -5], [123, -5], [123, 20], [-6, 20]])
        result = merge_curved_read(words, polygon, 'hinged', 0.97, 4, 0)
        self.assertEqual([word['text'] for word in result], ['hinged', 'oil'])

    def test_unanimous_same_row_fragment_repair_is_preserved(self):
        words = [occurrence('a', 'sta', 0, confidence=0.79), occurrence('b', 'way', 55, confidence=0.78)]
        polygon = [[-1, -1], [76, -1], [76, 16], [-1, 16]]
        result = replace_clipped_fragments(words, polygon, 'stairway', 0.97, 5, 0)
        self.assertEqual([word['text'] for word in result], ['stairway'])

    def test_clipped_prefix_requires_two_agreeing_extended_crops(self):
        image = np.full((50, 110), 255, np.uint8)
        band = Band(15, np.full(75, 16, np.float32), np.full(75, 33, np.float32), 17)
        engine = Mock()
        engine.text_rec.return_value = SimpleNamespace(txts=['impact', 'impact'], scores=[0.97, 0.99])
        self.assertEqual(read_clipped_prefix(engine, image, band, 'mpact', [('Impact', 0.95)], ''),
                         ('impact', 0.97))
        self.assertEqual(len(engine.text_rec.call_args.args[0].img), 2)


class CurvedPrefixTest(unittest.TestCase):
    def setUp(self):
        self.image = np.full((90, 240), 255, np.uint8)
        self.engine = Mock()
        self.engine.text_rec.return_value = SimpleNamespace(txts=['rebuild'] * 3, scores=[.99, .98, .97])

    def draw(self, text, left):
        cv.putText(self.image, text, (left, 54), cv.FONT_HERSHEY_SIMPLEX, 1.25, 0, 3, cv.LINE_AA)

    def band(self, left):
        return Band(left, np.full(180 - left, 23, np.float32), np.full(180 - left, 55, np.float32), 32)

    def test_two_missing_letters_are_restored_in_three_extended_views(self):
        self.draw('rebuild', 36)
        band, word, confidence = read_left_clipped_word(self.engine, self.image, self.band(75), 'build', '')
        self.assertLess(band.left, 42)
        self.assertEqual((word, confidence), ('rebuild', .97))
        self.assertEqual(len(self.engine.text_rec.call_args.args[0].img), 3)

    def test_disagreement_leaves_the_original_word_intact(self):
        self.draw('rebuild', 36)
        self.engine.text_rec.return_value.txts = ['rebuild', 'rebuild', 'build']
        self.assertIsNone(read_left_clipped_word(self.engine, self.image, self.band(75), 'build', ''))

    def test_word_gap_does_not_attach_an_unmarked_neighbor(self):
        self.draw('re', 36)
        self.draw('build', 99)
        self.assertIsNone(read_left_clipped_word(self.engine, self.image, self.band(98), 'build', ''))
        self.engine.text_rec.assert_not_called()


if __name__ == '__main__':
    unittest.main()
