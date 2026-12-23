"""Spaces in highlighted text require both a dictionary candidate and visual support."""
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_tight_pairs import _apply, _boundaries, _confirmed, _independent_strokes


class TightPairTest(unittest.TestCase):
    def test_compounds_and_inflections_remain_whole(self):
        vocabulary = {'rain': 70, 'drop': 90, 'drops': 60}
        self.assertEqual(_boundaries('raindrop', vocabulary), [4])
        vocabulary['raindrop'] = 75
        for text in ('raindrop', 'raindrops', 'RainDrop', 'rain-drop'):
            self.assertEqual(_boundaries(text, vocabulary), [])

    def test_height_step_requires_two_wide_paint_fields(self):
        paint = np.zeros((80, 200), bool)
        paint[10:60] = True
        self.assertFalse(_independent_strokes(paint, 100, 50))
        paint[10:20, 100:] = False
        self.assertTrue(_independent_strokes(paint, 100, 50))
        paint[:, 100:] = False
        self.assertFalse(_independent_strokes(paint, 100, 50))

    def test_aligned_views_cannot_change_an_existing_letter(self):
        reads = [('walk', .99)] * 3 + [('away', .98)] * 3 + [('walkaway', .99)] * 3
        self.assertTrue(_confirmed('walkaway', 4, True, reads))
        self.assertFalse(_confirmed('walkaway', 4, False, reads))
        for i, other in ((0, 'wall'), (5, 'way'), (8, 'wall away')):
            changed = reads.copy()
            changed[i] = (other, .99)
            self.assertFalse(_confirmed('walkaway', 4, True, changed))
        reads[:3] = [('walk', .94), ('walk', .99), ('walk', .92)]
        self.assertTrue(_confirmed('walkaway', 4, True, reads))
        reads[2] = ('walk', .66)
        self.assertFalse(_confirmed('walkaway', 4, True, reads))

    def test_split_updates_phrase_members_and_preserves_geometry(self):
        item = dict(id='a', text='keepgoing', polygon=[[0, 0], [90, 0], [90, 20], [0, 20]])
        result = dict(words=[item, {'id': 'b'}], phrases=[dict(wordIds=['a', 'b'])])
        _apply(result, {'a': (4, 4/9)})
        first, second, tail = result['words']
        self.assertEqual((first['text'], second['text']), ('keep', 'going'))
        self.assertEqual(first['polygon'][1], second['polygon'][0])
        self.assertEqual(first['polygon'][2], second['polygon'][3])
        self.assertEqual(result['phrases'], [dict(wordIds=[first['id'], second['id'], tail['id']])])


if __name__ == '__main__':
    unittest.main()
