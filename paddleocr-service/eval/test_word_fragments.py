"""Guard the local OCR reread of a single-letter fragment."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_low_confidence import reread_source_clipped_words
from ocr_v2 import Word, _reread_word_fragments


class WordFragmentTests(unittest.TestCase):
    def setUp(self):
        self.gray = np.full((50, 100), 230, np.uint8)
        self.gray[14:27, 36:39] = 30
        self.gray[14:27, 42:45] = 30
        self.gray[16:27, 47:50] = 30
        self.mask = np.zeros_like(self.gray)
        self.mask[11:30, 35:39] = 1

    def words(self, fragment):
        return [Word(text, 0, np.float32([[left, 10], [right, 10], [right, 32], [left, 32]]), 0.80)
                for text, left, right in [('on', 10, 30), (fragment, 34, 41), ('own', 59, 85)]]

    @patch('ocr_v2._engine')
    def test_agreeing_reads_extend_the_fragment(self, get_engine):
        get_engine.return_value.text_rec.return_value = SimpleNamespace(txts=('its', 'its'), scores=(0.99, 0.99))
        words = self.words('i')
        _reread_word_fragments(self.gray, self.mask, words)
        self.assertEqual([word.text for word in words], ['on', 'its', 'own'])
        self.assertGreater(words[1].polygon[:, 0].max(), 50)

    @patch('ocr_v2._engine')
    def test_preserve_legitimate_letters_and_require_matching_reads(self, get_engine):
        get_engine.return_value.text_rec.return_value = SimpleNamespace(txts=('its', 'is'), scores=(0.99, 0.99))
        for fragment in ('I', 'a'):
            _reread_word_fragments(self.gray, self.mask, self.words(fragment))
        get_engine.assert_not_called()
        words = self.words('i')
        _reread_word_fragments(self.gray, self.mask, words)
        self.assertEqual(words[1].text, 'i')

    def test_source_reread_accepts_automatic_curve_results_without_coverage(self):
        curve = {
            'id': 'curve-0',
            'decision': 'auto',
            'text': 'example',
            'ocrConfidence': 0.83,
            'polygon': [[10, 10], [50, 10], [50, 24], [10, 24]],
        }
        sample_word, engine = Mock(), Mock()
        reread_source_clipped_words(np.repeat(self.gray[:, :, None], 3, axis=2), [curve],
                                   sample_word=sample_word, engine=engine, lock=None, punctuation='')
        sample_word.assert_not_called()
        engine.assert_not_called()
        self.assertEqual(curve['text'], 'example')


if __name__ == '__main__':
    unittest.main()
