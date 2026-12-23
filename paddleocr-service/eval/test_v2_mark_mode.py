"""Keep the previous mixed endpoint and the explicit photo mode available."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import app


class V2MarkModeTests(unittest.TestCase):
    @patch('ocr_v2.recognize', return_value={'status': 'ok'})
    def test_missing_mark_mode_uses_the_mixed_api(self, recognize):
        response = app.test_client().post('/v2', json={'image': 'YQ=='})
        self.assertEqual(response.status_code, 200)
        recognize.assert_called_once_with(b'a', mark_mode='mixed')

    @patch('ocr_v2.recognize', return_value={'status': 'ok'})
    def test_explicit_highlighter_mode_reaches_the_engine(self, recognize):
        response = app.test_client().post('/v2', json={'image': 'YQ==', 'markMode': 'highlight'})
        self.assertEqual(response.status_code, 200)
        recognize.assert_called_once_with(b'a', mark_mode='highlight')

    @patch('ocr_v2.recognize')
    def test_invalid_mark_mode_is_a_client_error(self, recognize):
        response = app.test_client().post('/v2', json={'image': 'YQ==', 'markMode': ['highlight']})
        self.assertEqual(response.status_code, 400)
        recognize.assert_not_called()
