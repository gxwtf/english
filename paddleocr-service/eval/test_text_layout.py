"""Reading order for full-page OCR, including two-column pages."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_text import order_lines


def line(text, x0, y0, x1, y1):
    return {
        'text': text,
        'box': [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
        'x0': x0, 'y0': y0, 'x1': x1, 'y1': y1,
        'cx': (x0 + x1) / 2, 'cy': (y0 + y1) / 2,
    }


class TextLayoutTests(unittest.TestCase):
    def test_single_column_keeps_vertical_order(self):
        lines = [line('second', 100, 200, 900, 240), line('first', 100, 100, 880, 140)]
        self.assertEqual([item['text'] for item in order_lines(lines, 1000)], ['first', 'second'])

    def test_two_columns_read_left_then_right(self):
        lines = [
            line('right top', 600, 120, 900, 160),
            line('left top', 100, 100, 400, 140),
            line('right bottom', 600, 220, 900, 260),
            line('left bottom', 100, 200, 400, 240),
        ]
        self.assertEqual(
            [item['text'] for item in order_lines(lines, 1000)],
            ['left top', 'left bottom', 'right top', 'right bottom'],
        )

    def test_spanning_heading_precedes_both_columns(self):
        lines = [
            line('left top', 100, 200, 400, 240),
            line('right top', 600, 190, 900, 230),
            line('left bottom', 100, 280, 400, 320),
            line('right bottom', 600, 270, 900, 310),
            line('heading', 100, 100, 900, 140),
        ]
        self.assertEqual(
            [item['text'] for item in order_lines(lines, 1000)],
            ['heading', 'left top', 'left bottom', 'right top', 'right bottom'],
        )


if __name__ == '__main__':
    unittest.main()
