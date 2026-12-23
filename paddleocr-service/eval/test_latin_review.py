import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_latin_review import LatinAccentReview, _anchored_proposal
from ocr_v2 import _accent_reviewer


class AnchoredAccentTest(unittest.TestCase):
    def test_cuda_reuses_device_configuration_and_cpu_skips_factory(self):
        self.addCleanup(_accent_reviewer.cache_clear)
        with patch('ocr_v2._engine'), patch('ocr_v2._accelerated_session') as session:
            for backend in ('cpu', 'cuda'):
                _accent_reviewer.cache_clear()
                with patch.dict(os.environ, OCR_V2_BACKEND=backend, OCR_V2_CPU_THREADS='3'):
                    reviewer = _accent_reviewer()
                    if backend == 'cpu':
                        self.assertIsNone(reviewer._session_factory)
                    else:
                        session.assert_not_called()
                        self.assertIs(reviewer._session_factory('latin.onnx'), session.return_value)
                        session.assert_called_once_with('latin.onnx', 'cuda', 3)

    def test_optional_reader_failure_keeps_the_original_word(self):
        reader = LatinAccentReview(None, __file__)
        gray = np.full((50, 100), 240, np.uint8)
        words = [dict(text='paper', decision='auto', polygon=[[15, 10], [70, 10], [70, 30], [15, 30]])]
        with patch('ocr_latin_review._shape_evidence', return_value=({2}, set(), None)), \
                patch.object(reader, '_read', side_effect=RuntimeError('model unavailable')), \
                self.assertLogs('ocr_latin_review', level='ERROR'):
            reviewed, stats = reader.review(gray, np.ones_like(gray), words)
        self.assertEqual(reviewed, words)
        self.assertEqual(stats['latinFailed'], 1)

    def test_recovers_an_omitted_internal_letter(self):
        first = ('garçon', .99, [.99] * 6, [8, 19, 27, 39, 52, 61])
        second = ('garçon', .98, [.98] * 6, [9, 20, 29, 42, 54, 64])
        reads = [first, second]

        self.assertEqual(_anchored_proposal('garon', reads, [0, -2], [40], 20), 'garçon')
        self.assertIsNone(_anchored_proposal('garon', reads, [0, -2], [27], 20))
        self.assertIsNone(_anchored_proposal('garon', reads[:1], [0], [40], 20))

    def test_requires_agreement_and_preserves_other_characters(self):
        columns = [8, 18, 30, 43]
        acute = ('café', .99, [.99] * 4, columns)
        grave = ('cafè', .99, [.99] * 4, columns)
        wrong_stem = ('capé', .99, [.99] * 4, columns)

        self.assertEqual(_anchored_proposal('cafe', [acute, acute], [0, 0], [43], 20), 'café')
        self.assertIsNone(_anchored_proposal('cafe', [acute, grave], [0, 0], [43], 20))
        self.assertIsNone(_anchored_proposal('cafe', [acute, acute, grave, grave], [0] * 4, [43], 20))
        self.assertIsNone(_anchored_proposal('cafe', [wrong_stem, wrong_stem], [0, 0], [43], 20))
        self.assertIsNone(_anchored_proposal('cafè', [acute, acute], [0, 0], [43], 20))


if __name__ == '__main__':
    unittest.main()
