"""Printed full-page text recognition for material imports.

The photo-word pipeline (``ocr_v2``) only reads lines touched by highlighter
paint or pen marks. Material imports need every printed line of a page, so
this module runs the same PP-OCRv5 engine over the whole (rectified) page and
orders the detected lines for reading.
"""

import time

import cv2
import numpy as np

from ocr_v2 import (
    _OCR_LOCK,
    _engine,
    _read_photo,
    _text_gray,
    _working_image,
)

_MAX_SIDE = 2600


def _bounds(line):
    xs = [point[0] for point in line['box']]
    ys = [point[1] for point in line['box']]
    return min(xs), min(ys), max(xs), max(ys)


def _line_record(text, score, box):
    box = np.asarray(box, dtype=np.float32)
    if box.ndim != 2 or box.shape[1] != 2 or len(box) < 2:
        return None
    text = str(text or '').strip()
    if not text:
        return None
    x0, y0, x1, y1 = _bounds({'box': box.tolist()})
    if x1 <= x0 or y1 <= y0:
        return None
    return {
        'text': text,
        'score': round(float(score), 4),
        'box': box.round(2).tolist(),
        'x0': x0,
        'y0': y0,
        'x1': x1,
        'y1': y1,
        'cx': (x0 + x1) / 2,
        'cy': (y0 + y1) / 2,
    }


def _column_split(lines, width):
    """Return the x position between two text columns, or None for one column."""
    # A full-width heading spans both columns and would blur the center
    # clusters, so only look at ordinary (column-width) lines.
    core = [line for line in lines if line['x1'] - line['x0'] < width * 0.55]
    if len(core) < 4:
        core = lines
    if len(core) < 4:
        return None
    ordered = sorted(core, key=lambda line: line['cx'])
    centers = [line['cx'] for line in ordered]
    gaps = [(centers[index + 1] - centers[index], index) for index in range(len(centers) - 1)]
    gap, index = max(gaps, key=lambda item: item[0])
    if gap < max(24.0, width * 0.08):
        return None
    if index + 1 < 2 or len(core) - index - 1 < 2:
        return None
    split = (centers[index] + centers[index + 1]) / 2
    margin = max(8.0, width * 0.03)
    crossing = sum(
        1 for line in core
        if line['x0'] < split - margin and line['x1'] > split + margin
    )
    if crossing > max(1, int(len(core) * 0.25)):
        return None
    return split


def _by_position(lines):
    return sorted(lines, key=lambda line: (line['y0'], line['x0']))


def order_lines(lines, width):
    """Order detected lines for reading, handling a two-column page.

    Full-width lines (for example a heading) split the page into horizontal
    bands; inside each band the left column is read before the right column.
    """
    split = _column_split(lines, width)
    if split is None:
        return _by_position(lines)

    margin = max(8.0, width * 0.03)
    spanning = []
    left = []
    right = []
    for line in lines:
        if line['x0'] < split - margin and line['x1'] > split + margin:
            spanning.append(line)
        elif line['cx'] < split:
            left.append(line)
        else:
            right.append(line)
    left = _by_position(left)
    right = _by_position(right)
    if not spanning:
        return left + right

    spanning.sort(key=lambda line: line['cy'])
    ordered = []
    left_used = [False] * len(left)
    right_used = [False] * len(right)
    previous_y = float('-inf')
    for span in spanning:
        boundary = span['cy']
        for column, used in ((left, left_used), (right, right_used)):
            for index, line in enumerate(column):
                if not used[index] and previous_y <= line['cy'] <= boundary:
                    used[index] = True
                    ordered.append(line)
        ordered.append(span)
        previous_y = boundary
    for column, used in ((left, left_used), (right, right_used)):
        for index, line in enumerate(column):
            if not used[index]:
                ordered.append(line)
    return ordered


def _scan(image):
    working, _ = _working_image(image)
    height, width = working.shape[:2]
    gray = _text_gray(working)
    scale = min(1.0, _MAX_SIDE / max(height, width))
    if scale < 1:
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    text_image = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    # 整页印刷文字的行距很紧，默认 DB 参数（膨胀 + unclip 1.6）会把相邻行连成
    # 一个检测框，导致识别结果丢行、错行；关掉膨胀、收紧外扩并略降置信度阈值，
    # 让每一行保持独立。只在本函数持锁期间生效，结束恢复，避免影响识词流水线。
    engine = _engine()
    # The engine mutates per-call configuration, so share the OCR lock.
    with _OCR_LOCK:
        post = engine.text_det.postprocess_op
        saved = (post.box_thresh, post.unclip_ratio, post.dilation_kernel)
        post.box_thresh = min(post.box_thresh, 0.45)
        post.unclip_ratio = min(post.unclip_ratio, 1.2)
        post.dilation_kernel = None
        try:
            result = engine(text_image)
        finally:
            post.box_thresh, post.unclip_ratio, post.dilation_kernel = saved
    lines = []
    for text, score, box in zip(result.txts or (), result.scores or (), result.boxes if result.boxes is not None else ()):
        if scale < 1:
            box = np.asarray(box, dtype=np.float32) / scale
        record = _line_record(text, score, box)
        if record is None:
            continue
        lines.append(record)
    ordered = order_lines(lines, width)
    return working, ordered


def recognize_text(data):
    started = time.perf_counter()
    image = _read_photo(data)
    working, lines = _scan(image)
    text = '\n'.join(line['text'] for line in lines)
    height, width = working.shape[:2]
    return {
        'status': 'ok' if text else 'empty',
        'width': int(image.shape[1]),
        'height': int(image.shape[0]),
        'pageWidth': int(width),
        'pageHeight': int(height),
        'text': text,
        'lines': [
            {'text': line['text'], 'score': line['score'], 'box': line['box']}
            for line in lines
        ],
        'latencyMs': round((time.perf_counter() - started) * 1000, 1),
    }
