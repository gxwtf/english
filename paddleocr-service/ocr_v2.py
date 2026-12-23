"""Printed English word occurrences and their highlighter evidence."""

from dataclasses import dataclass, replace
from functools import lru_cache
from io import BytesIO
import logging
import os
import re
from threading import Lock
import time

import cv2
import numpy as np

from ocr_inline_dashes import repair_inline_dashes
from ocr_printed_rows import printed_row_bounds

_OCR_LOCK = Lock()
_PUNCTUATION = " .,:;!?\"“”'‘’()[]{}«»…"
_ENGLISH = re.compile(r"[A-Za-z]")
_WORD_SEPARATOR = re.compile(r'-{2,}|[—,:;()]')
_MAX_PIXELS = 28_000_000


class InvalidPhoto(ValueError):
    pass


@dataclass
class Word:
    text: str
    line_id: int
    polygon: np.ndarray
    confidence: float
    outline: np.ndarray | None = None
    stroke_read: bool = False
    pen_only: bool = False


@lru_cache(maxsize=1)
def _engine():
    from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR

    threads = int(os.getenv('OCR_V2_CPU_THREADS', '2'))
    params = {
        'Global.use_cls': False,
        'Global.return_word_box': True,
        'Global.text_score': 0.40,
        'Global.max_side_len': 2600,
        'Global.log_level': 'warning',
        'Det.ocr_version': OCRVersion.PPOCRV5,
        'Det.model_type': ModelType.MOBILE,
        'Det.limit_type': 'max',
        'Rec.ocr_version': OCRVersion.PPOCRV5,
        'Rec.model_type': ModelType.MOBILE,
        'Rec.lang_type': LangRec.EN,
        'Rec.rec_batch_num': 12,
        'EngineConfig.onnxruntime.intra_op_num_threads': threads,
        'EngineConfig.onnxruntime.inter_op_num_threads': 1,
    }
    for stage in ('Det', 'Rec'):
        path = os.getenv(f'OCR_V2_{stage.upper()}_MODEL')
        if path:
            params[f'{stage}.model_path'] = path
    engine = RapidOCR(params=params)
    _use_detector_lookup(engine.text_det)
    backend = os.getenv('OCR_V2_BACKEND', 'cpu')
    if backend != 'cpu':
        _enable_acceleration(engine, backend, params, threads)
    return engine


def _use_detector_lookup(detector):
    """Cache the detector's exact float32 normalization for uint8 pixels."""
    make_preprocess = detector.get_preprocess
    values = np.repeat(np.arange(256, dtype=np.uint8).reshape(256, 1, 1), 3, axis=2)
    lookup = make_preprocess(960).normalize(values).astype(np.float32)

    def get_preprocess(max_side):
        preprocess = make_preprocess(max_side)
        original = preprocess.normalize

        def normalize(image):
            if image.dtype == np.uint8 and image.ndim == 3 and image.shape[2] == 3:
                return cv2.LUT(image, lookup)
            return original(image)

        preprocess.normalize = normalize
        return preprocess

    detector.get_preprocess = get_preprocess


def _accelerated_session(path, backend, threads):
    import onnxruntime as ort

    providers = {'cuda': 'CUDAExecutionProvider', 'dml': 'DmlExecutionProvider'}
    provider = providers.get(backend)
    if provider not in ort.get_available_providers():
        raise RuntimeError(f'OCR backend {backend} is not available')
    device = int(os.getenv('OCR_V2_DEVICE_ID', '0'))
    options = ort.SessionOptions()
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.enable_mem_pattern = backend != 'dml'
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(path if isinstance(path, bytes) else str(path), sess_options=options, providers=[
        (provider, {'device_id': device}), 'CPUExecutionProvider',
    ])
    if session.get_providers()[0] != provider:
        raise RuntimeError(f'OCR could not start {backend} device {device}')
    return session


def _enable_acceleration(engine, backend, params, threads):
    for stage, component in (('Det', engine.text_det), ('Rec', engine.text_rec)):
        path = params.get(f'{stage}.model_path')
        if not path:
            raise RuntimeError(f'OCR_V2_{stage.upper()}_MODEL is required with {backend}')
        component.session.session = _accelerated_session(path, backend, threads)


def warmup():
    with _OCR_LOCK:
        # OpenCV's pool is process-wide. Configure it once before accepting
        # requests. Smaller CPU hosts and an explicit lower cap keep theirs.
        if os.getenv('OCR_V2_BACKEND') == 'cuda':
            cv2.setNumThreads(min(8, cv2.getNumThreads()))
        _engine()
        if os.getenv('OCR_V2_LATIN_REC_MODEL'):
            from ocr_glyph_review import reader

            glyphs = reader()
            glyphs.read([np.zeros((48, 240), np.uint8)])
            return glyphs.model_sha256


@lru_cache(maxsize=1)
def _accent_reviewer():
    from ocr_latin_review import LatinAccentReview

    def cuda_session(path):
        return _accelerated_session(path, 'cuda', int(os.getenv('OCR_V2_CPU_THREADS', '2')))

    factory = cuda_session if os.getenv('OCR_V2_BACKEND') == 'cuda' else None
    return LatinAccentReview(_engine().text_rec, os.environ.get('OCR_V2_LATIN_REC_MODEL'), session_factory=factory)


def _read_photo(data):
    if not data or len(data) > 12 * 1024 * 1024:
        raise InvalidPhoto('图片为空或超过 12 MB')
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(BytesIO(data)) as header:
            width, height = header.size
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise InvalidPhoto('无法读取图片') from error
    if min(height, width) < 80 or height * width > _MAX_PIXELS:
        raise InvalidPhoto('图片尺寸超出识别范围')
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise InvalidPhoto('无法读取图片')
    return image


def _working_image(image):
    """Rectify confidently detected page edges and keep the original-pixel map."""
    from server import find_document_contour, four_point_transform

    height, width = image.shape[:2]
    ratio = min(1.0, 1050 / max(height, width))
    small = cv2.resize(image, None, fx=ratio, fy=ratio, interpolation=cv2.INTER_AREA) if ratio < 1 else image
    contour = find_document_contour(small)
    if contour is not None and cv2.isContourConvex(contour):
        area = cv2.contourArea(contour) / (small.shape[0] * small.shape[1])
        x, y, w, h = cv2.boundingRect(contour)
        # Printed boxes or individual strokes can also be quadrilateral.
        if 0.55 <= area <= 0.97 and w >= 0.76 * small.shape[1] and h >= 0.76 * small.shape[0]:
            sx = width / small.shape[1]
            sy = height / small.shape[0]
            points = contour * np.array([sx, sy], dtype=np.float32)
            warped, matrix = four_point_transform(image, points)
            if min(warped.shape[:2]) >= 80:
                return warped, np.linalg.inv(matrix)
    return image, np.eye(3, dtype=np.float64)


def _paper_tiles(lab, tile_size):
    """Sample the bright half of each tile, away from dark print."""
    height, width = lab.shape[:2]
    rows = (height + tile_size - 1) // tile_size
    columns = (width + tile_size - 1) // tile_size
    samples = np.empty((rows, columns, 3), np.float32)
    for row, tile_row in enumerate(np.array_split(lab, rows, axis=0)):
        for column, tile in enumerate(np.array_split(tile_row, columns, axis=1)):
            pixels = tile[::4, ::4].reshape(-1, 3)
            light = pixels[:, 0]
            # Quantile interpolation cannot alter a >= comparison on integer
            # pixels. The upper order statistic gives the exact same subset.
            rank = int(np.ceil(0.62 * (len(light) - 1)))
            bright = pixels[light >= np.partition(light, rank)[rank]]
            # Partition the last, contiguous axis. The two central order
            # statistics reproduce an even-length median exactly in float32.
            axes = np.ascontiguousarray(bright.T)
            lo, hi = (len(bright) - 1) // 2, len(bright) // 2
            axes.partition((lo, hi))
            samples[row, column] = axes[:, lo]
            if hi != lo:
                samples[row, column] += axes[:, hi]
                samples[row, column] *= .5
    return samples


_CHROMA_SQUARES = np.minimum((np.arange(256, dtype=np.int32) - 128) ** 2, 255).astype(np.uint8)


def _color_mask(image, *, lab=None, tiles=None):
    if lab is None:
        lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
    if tiles is None:
        tiles = _paper_tiles(lab, 160)
    dark, light = np.quantile(tiles.reshape(-1, 3), (0.15, 0.75), axis=0)
    uneven = dark[0] < 155 and light[0] - dark[0] >= 60
    height, width = lab.shape[:2]
    if uneven:
        paper = _paper_tiles(lab, 96)
    else:
        paper = tiles[:, :, 1:]
        page = np.median(paper.reshape(-1, 2), axis=0)
        paper = np.clip(paper, page - 5, page + 5)
    local = cv2.resize(paper, (width, height), interpolation=cv2.INTER_LINEAR)
    soft = np.empty((height, width), np.uint8)
    # Limit temporary arrays to a strip even on a 28 MP scan. Separate
    # channels let OpenCV subtract the uint8 pixels directly into float32.
    for top in range(0, height, 128):
        rows = slice(top, top + 128)
        luma, a, b = cv2.split(lab[rows])
        channels = cv2.split(local[rows])
        da = cv2.subtract(a, channels[-2], dtype=cv2.CV_32F)
        db = cv2.subtract(b, channels[-1], dtype=cv2.CV_32F)
        distance = cv2.magnitude(da, db)
        if not uneven:
            # Saturation at 255 preserves the comparison with 4 squared.
            # Neutral pixels next to a tinted paper estimate are not paint.
            squared = cv2.add(cv2.LUT(a, _CHROMA_SQUARES), cv2.LUT(b, _CHROMA_SQUARES))
            soft[rows] = (distance >= 5.5) & (squared >= 16) & (luma >= 95)
            continue
        absolute_a = cv2.subtract(a, 128, dtype=cv2.CV_32F)
        absolute_b = cv2.subtract(b, 128, dtype=cv2.CV_32F)
        absolute_chroma = cv2.magnitude(absolute_a, absolute_b)
        vivid = (distance >= 15) & (absolute_chroma >= 17)
        background = channels[0]
        bright = (luma >= .82 * background) | (vivid & (background >= 230) & (luma >= .70 * background))
        soft[rows] = ((distance >= 8.5) & (absolute_chroma >= 4) & (luma >= 95) & bright
                      & (da * absolute_a + db * absolute_b > 0))
    return cv2.medianBlur(soft, 3), uneven


def _filter_variable_paper_cast(mask, lab, tiles=None):
    if tiles is None:
        tiles = _paper_tiles(lab, 160)
    dark, light = np.quantile(tiles[:, :, 0], (0.15, 0.75))
    paper = tiles[:, :, 1:]
    center = np.median(paper.reshape(-1, 2), axis=0)
    tint = center - 128
    strength = np.linalg.norm(tint)
    if strength < 10 or light - dark < 40:
        return mask

    # On strongly tinted paper, shadows and dark print can weaken the paper's
    # own chroma. Keep deviations across its color axis or stronger dye along it.
    axis = tint / strength
    residual = lab[:, :, 1:].astype(np.float32) - cv2.resize(
        np.clip(paper, center - 5, center + 5), (mask.shape[1], mask.shape[0]), interpolation=cv2.INTER_LINEAR,
    )
    across = np.abs(residual[:, :, 0] * axis[1] - residual[:, :, 1] * axis[0])
    along = residual @ axis
    evidence = cv2.medianBlur(((across >= 5) | (along >= 12)).astype(np.uint8), 3)
    evidence = cv2.erode(evidence, np.ones((1, 5), np.uint8))
    return mask & evidence


def _line_height(polygon):
    return float((np.linalg.norm(polygon[3] - polygon[0]) + np.linalg.norm(polygon[2] - polygon[1])) / 2)


_PAPER_WEIGHT = (np.arange(256, dtype=np.float32) / 255) ** 4


class _PaperEstimate:
    """Reuse downsampled page color for the layout and curved-line scales of one request."""

    def __init__(self, lab):
        height, width = lab.shape[:2]
        self.scale = min(1.0, 1050 / max(height, width))
        thumb = cv2.resize(lab, None, fx=self.scale, fy=self.scale, interpolation=cv2.INTER_AREA)
        luma, a, b = cv2.split(thumb)
        self.weights = cv2.LUT(luma, _PAPER_WEIGHT)
        self.weighted = cv2.merge([cv2.multiply(channel, self.weights, dtype=cv2.CV_32F) for channel in (a, b)])
        self.radius = None
        self.small = None

    def at(self, line_height, width, height):
        radius = max(2, round(.22 * line_height * self.scale))
        if self.radius != radius:
            window = (3, 2 * radius + 1)
            paper = cv2.blur(self.weighted, window)
            denominator = np.maximum(cv2.blur(self.weights, window), 1e-4)
            # Avoid strided scalar broadcasting across the two chroma channels.
            cv2.divide(paper, cv2.merge((denominator, denominator)), dst=paper)
            self.small, self.radius = paper, radius
        return cv2.resize(self.small, (width, height), interpolation=cv2.INTER_LINEAR)


def _local_highlight_evidence(lab, mask, line_height, estimate=None):
    """Compare chroma with the paper immediately above and below a line."""
    height, width = mask.shape
    estimate = estimate or _PaperEstimate(lab)
    paper = estimate.at(line_height, width, height)
    offset = max(4, round(1.15 * line_height))
    distinct, strong = np.empty_like(mask), np.empty_like(mask)
    for start in range(0, height, 96):
        stop = min(start + 96, height)
        if start >= offset and stop + offset <= height:
            top = paper[start - offset:stop - offset]
            bottom = paper[start + offset:stop + offset]
        else:
            rows = np.arange(start, stop)
            top = paper[np.maximum(rows - offset, 0)]
            bottom = paper[np.minimum(rows + offset, height - 1)]
        light, a, b = cv2.split(lab[start:stop])
        ta, tb = cv2.split(top)
        ba, bb = cv2.split(bottom)
        for channel, background in ((a, ta), (b, tb), (a, ba), (b, bb)):
            cv2.subtract(channel, background, dst=background, dtype=cv2.CV_32F)
        distance = cv2.min(cv2.magnitude(ta, tb), cv2.magnitude(ba, bb))
        same_direction = ta * ba + tb * bb > 0
        distinct[start:stop] = (distance >= 8) & same_direction
        strong[start:stop] = (distance >= 17) & same_direction & (light >= 95)
    return mask & cv2.medianBlur(distinct, 3), cv2.medianBlur(strong, 3)


def _stroke_boxes(mask, strong, line_height):
    height, width = mask.shape
    scale = min(1.0, 96 / line_height)
    if scale < 1:
        mask = cv2.resize(mask, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
        strong = cv2.resize(strong, (mask.shape[1], mask.shape[0]), interpolation=cv2.INTER_NEAREST)
        line_height *= scale
    to_page = np.float32([width / mask.shape[1], height / mask.shape[0]])
    close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,
                                      (2 * round(0.42 * line_height) + 1, 2 * round(0.11 * line_height) + 1))
    opened = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, max(3, 2 * round(0.05 * line_height) + 1)))
    # Build bands from strong evidence so pen notes cannot link a painted
    # band to the surrounding noise. Retain support from the page mask.
    joined = cv2.morphologyEx(strong, cv2.MORPH_OPEN, opened)
    joined = cv2.morphologyEx(joined, cv2.MORPH_CLOSE, close)
    joined = cv2.morphologyEx(joined, cv2.MORPH_OPEN, opened)
    contours, _ = cv2.findContours(joined, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        (cx, cy), (w, h), angle = cv2.minAreaRect(contour)
        length, depth = max(w, h), min(w, h)
        if not (0.33 * line_height <= depth <= 1.65 * line_height and 1.2 * depth <= length <= 27 * depth):
            continue
        if cv2.contourArea(contour) < 0.36 * w * h:
            continue
        x, y, span, rows = cv2.boundingRect(contour)
        support = np.zeros((rows, span), np.uint8)
        cv2.drawContours(support, [contour - np.array([x, y], np.int32)], 0, 1, cv2.FILLED)
        if cv2.countNonZero(support & mask[y:y + rows, x:x + span]) < 0.20 * w * h:
            continue
        pad = 0.55 * depth
        polygon = cv2.boxPoints(((cx, cy), (w + pad, h + pad), angle))
        # cv2.boxPoints is cyclic, starting at the lowest point. Rotate to
        # top-left with the top edge following the direction of the text.
        first = np.argmin(polygon.sum(axis=1))
        polygon = np.roll(polygon, -first, axis=0)
        axis = polygon[1] - polygon[0]
        if axis[0] <= 1.7 * abs(axis[1]):
            continue
        boxes.append(polygon * to_page)
        if len(boxes) == 24:
            break
    return boxes


def _recover_highlight_bands(engine, gray, mask, strong, line_height, words, lines, variable_paper):
    """Use a confined second read when the line detector clips a painted span."""
    from rapidocr.ch_ppocr_rec.typings import TextRecInput
    from rapidocr.utils.process_img import get_rotate_crop_image

    boxes = _stroke_boxes(mask, strong, line_height)
    if not variable_paper:
        # Leave a detected text line in charge of normal word boundaries.
        # A cropped stroke alone can decode a plausible fragment of a word.
        boxes = [box for box in boxes if not any(
            cv2.pointPolygonTest(line, tuple(box.mean(axis=0)), True) >= -0.23 * line_height
            for line in lines
        )]
    if not boxes:
        return words
    crops = [get_rotate_crop_image(gray, box) for box in boxes]
    pairs = [cv2.cvtColor(patch, cv2.COLOR_GRAY2BGR) for crop in crops for patch in (
        crop, cv2.threshold(crop, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1],
    )]
    with _OCR_LOCK:
        decoded = engine.text_rec(TextRecInput(img=pairs, return_word_box=True))
        result = engine.cal_rec_boxes(pairs, np.repeat(boxes, 2, axis=0), decoded)
    for i, box in enumerate(boxes):
        confidence = min(result.scores[2 * i:2 * i + 2])
        if confidence < 0.84:
            continue
        readings = [_painted_read(mask, gray, snapshot, len(lines) + i, confidence)
                    for snapshot in result.word_results[2 * i:2 * i + 2]]
        local = _agree_on_stroke_words(readings, box)
        if not local:
            continue
        replaced, reliable = [], []
        for word in words:
            overlap, _ = cv2.intersectConvexConvex(word.polygon, box)
            if overlap < 0.35 * min(cv2.contourArea(word.polygon), cv2.contourArea(box)):
                continue
            replaced.append(word)
            width, density = _coverage(mask, word)
            if word.confidence >= 0.82 and width >= 0.54 and density >= 0.21:
                reliable.append(word)
        matches = {}
        for word in reliable:
            choices = [(cv2.intersectConvexConvex(word.polygon, candidate.polygon)[0], index)
                       for index, candidate in enumerate(local)
                       if index not in matches and candidate.text == word.text]
            area, index = max(choices, default=(0, -1))
            if area > 0:
                matches[index] = word
        if len(matches) != len(reliable):
            continue
        if any(candidate.text != word.text and candidate.text in word.text
               and word.confidence >= 0.80 and word.text.isalpha()
               for word in replaced for candidate in local):
            continue
        if len(reliable) == len(local):
            continue
        replaced_ids = {id(word) for word in replaced}
        recovered = [replace(matches[index], line_id=word.line_id)
                     if index in matches else word for index, word in enumerate(local)]
        words = [word for word in words if id(word) not in replaced_ids] + recovered
    return sorted(words, key=lambda word: (word.line_id, word.polygon[:, 0].mean()))


def _painted_read(mask, gray, reading, line_id, confidence):
    words = []
    for text, _, points in reading or ():
        text = text.strip(_PUNCTUATION)
        if points is None or not re.fullmatch(r"[A-Za-z]+(?:[-'’][A-Za-z]+)*", text):
            continue
        polygon = np.asarray(points, np.float32)
        if polygon.shape != (4, 2) or cv2.contourArea(polygon) < 4:
            continue
        word = Word(text, line_id, _ink_box(gray, polygon), float(confidence), outline=polygon, stroke_read=True)
        width, density = _coverage(mask, word)
        if width >= 0.54 and density >= 0.21:
            words.append(word)
    return words


def _agree_on_stroke_words(readings, box):
    first, second = readings
    a, b = ([word.text for word in reading] for reading in readings)
    if a == b:
        return first
    # Adjacent handwriting can seed a spurious apostrophe in one read.
    # Require the same letters and a measurable gap for word boundaries.
    if (not first or not second or len(a) == len(b)
            or re.sub(r"[’']", "", ''.join(a)) != re.sub(r"[’']", "", ''.join(b))):
        return []
    separated = first if len(a) > len(b) else second
    direction = box[1] - box[0]
    direction /= max(np.linalg.norm(direction), 1)
    for left, right in zip(separated, separated[1:]):
        gap = (right.polygon[[0, 3]].mean(axis=0) - left.polygon[[1, 2]].mean(axis=0)) @ direction
        if gap < 0.10 * min(_line_height(left.polygon), _line_height(right.polygon)):
            return []
    return separated


def _text_regions(mask):
    height, width = mask.shape
    full = [(0, 0, width, height)]
    if os.environ.get('OCR_V2_LAYOUT') != 'regions':
        return full
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    regions = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if cv2.contourArea(contour) < max(12, min(height, width) * 0.012):
            continue
        pad = max(20, int(min(w, h) * 3.2))
        left, top, right, bottom = max(0, x - pad), max(0, y - pad), min(width, x + w + pad), min(height, y + h + pad)
        remaining = []
        for a, b, c, d in regions:
            if left <= c and right >= a and top <= d and bottom >= b:
                left, top, right, bottom = min(left, a), min(top, b), max(right, c), max(bottom, d)
            else:
                remaining.append((a, b, c, d))
        regions = remaining + [(left, top, right, bottom)]
    area = sum((r - l) * (b - t) for l, t, r, b in regions)
    if not regions or len(regions) > 7 or area > width * height * 0.58:
        return full
    return sorted(regions, key=lambda region: (region[1], region[0]))


def _nearby_printed_bands(bands, typical):
    """Extend a verified band color to the adjacent rows of the same table."""
    bounds = [cv2.boundingRect(band) for band in bands]
    neighborhoods = []
    for index, (x, y, width, height) in enumerate(bounds):
        aligned = []
        for other, (left, top, span, depth) in enumerate(bounds):
            overlap = min(x + width, left + span) - max(x, left)
            distance = abs(y + height / 2 - top - depth / 2)
            if overlap >= 0.86 * max(width, span) and 1.15 * typical <= distance <= 12 * typical:
                aligned.append(bands[other])
        if not aligned:
            neighborhoods.append(None)
            continue
        center, (a, b), angle = cv2.minAreaRect(np.vstack([bands[index], *aligned]))
        if a < b:
            a += 4.5 * typical
        else:
            b += 4.5 * typical
        neighborhoods.append(np.rint(cv2.boxPoints((center, (a, b), angle))).astype(np.int32))
    return neighborhoods


def _on_band_strokes(lab, band, mask, typical):
    """Find locally stronger, compact ink of the same hue on a printed band."""
    core = cv2.erode(band, np.ones((3, 3), np.uint8), iterations=max(2, round(0.12 * typical))) > 0
    samples = lab[core]
    if len(samples) < 50:
        return None
    bright = samples[samples[:, 0] >= np.quantile(samples[:, 0], 0.42)]
    paint = np.median(bright, axis=0).astype(np.float32)
    direction = paint[1:] - 128
    norm = np.linalg.norm(direction)
    if norm < 7:
        return None
    direction /= norm
    signed = (lab[:, :, 1].astype(np.float32) - paint[1]) * direction[0]
    signed += (lab[:, :, 2].astype(np.float32) - paint[2]) * direction[1]
    variation = np.quantile(abs((bright[:, 1:] - paint[1:]) @ direction), 0.72)
    threshold = max(4.0, 2.6 * variation)
    valid = core & (mask != 0)
    lightness = lab[:, :, 0]
    bright_enough = lightness >= paint[0] - 29
    excess = valid & bright_enough & (signed >= threshold)
    strong = excess | (valid & (signed >= max(12, threshold)) & (lightness >= paint[0] - 45))
    weaker = strong | (valid & bright_enough & (signed >= max(3.0, 1.5 * variation)))
    # Letter ink interrupts the bright dye color. Join across glyph-sized
    # gaps before bounding a stroke and check its support before restoring it.
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * round(0.16 * typical) + 1,
                                                         2 * round(0.08 * typical) + 1))
    restored = np.zeros_like(band)
    for evidence, seeded in ((excess, False), (weaker, True)):
        if seeded and np.array_equal(weaker, excess):
            continue
        joined = cv2.morphologyEx(evidence.astype(np.uint8), cv2.MORPH_CLOSE, kernel)
        count, labels, stats, _ = cv2.connectedComponentsWithStats(joined)
        for index in range(1, count):
            x, y, width, height, area = stats[index]
            if (not 0.36 * typical <= width <= 0.57 * band.shape[1]
                    or not 0.19 * typical <= height <= 1.25 * typical or area < 0.15 * typical ** 2):
                continue
            roi = np.s_[y:y + height, x:x + width]
            part = labels[roi] == index
            support = part & evidence[roi]
            if np.count_nonzero(support) < 0.3 * area:
                continue
            if seeded:
                if np.count_nonzero(part & strong[roi]) < 0.035 * area:
                    continue
                # Broad weak color also occurs at printed glyph edges. Require
                # local paint support before retaining each restored column.
                smooth = max(3, 2 * round(0.06 * typical) + 1)
                gap = max(3, 2 * round(0.08 * typical) + 1)
                columns = cv2.blur(support.mean(axis=0, dtype=np.float32)[None], (smooth, 1)) >= 0.18
                keep = cv2.morphologyEx(columns.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((1, gap), np.uint8))
                part &= keep != 0
            restored[roi] |= (part & core[roi]).astype(np.uint8)
    return restored


def _remove_printed_panels(image, mask, boxes, *, lab=None):
    heights = [_line_height(box) for box in boxes]
    if not heights or not np.any(mask):
        return mask
    typical = float(np.median(heights))
    if typical <= 0:
        return mask
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    panels = printed_row_bounds(mask, boxes, typical, image, lab=lab)
    row_neighborhoods = _nearby_printed_bands(panels, typical)
    for label in range(1, count):
        x, y, width, height, area = stats[label]
        if min(width, height) < 1.55 * typical or area < 5 * typical ** 2:
            continue
        pixels = cv2.findNonZero((labels[y:y + height, x:x + width] == label).astype(np.uint8))
        hull = cv2.convexHull(pixels)
        rectangle = cv2.minAreaRect(hull)
        side_a, side_b = rectangle[1]
        if min(side_a, side_b) < 2.55 * typical or area < 0.65 * side_a * side_b:
            continue
        if area < 0.72 * cv2.contourArea(hull):
            continue
        bounds = np.rint(cv2.boxPoints(rectangle)).astype(np.int32) + [x, y]
        panels.append(bounds.astype(np.int32))
    if not panels:
        return mask

    # Re-estimate clean paper after locating the blocks. Their tint can bias
    # the tile estimate and make surrounding neutral glyph edges look colored.
    if lab is None:
        lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
    inside = np.zeros_like(mask)
    for bounds in panels:
        cv2.fillConvexPoly(inside, bounds, 1)
    samples = lab[::6, ::6][inside[::6, ::6] == 0]
    if not len(samples):
        return mask
    bright = samples[samples[:, 0] >= np.quantile(samples[:, 0], 0.66)]
    paper = np.median(bright[:, 1:], axis=0).astype(np.float32)
    chroma = lab[:, :, 1:].astype(np.float32)
    filtered = mask.copy()
    residual = chroma - paper
    # Dark lettering desaturates paper at its edges. Those pixels follow the
    # same color axis between the clean paper and neutral ink.
    paper_cast = paper - 128
    neutral = chroma - 128
    if paper_cast @ paper_cast > 4:
        mix = np.clip((neutral @ paper_cast) / (paper_cast @ paper_cast), 0, 1.10)
        neutral -= mix[:, :, None] * paper_cast
    filtered[cv2.magnitude(neutral[:, :, 0], neutral[:, :, 1]) < 5.5] = 0
    retained_strokes = []
    for index, bounds in enumerate(panels):
        padding = max(3, round(0.50 * typical))
        neighborhood = row_neighborhoods[index] if index < len(row_neighborhoods) else None
        x, y, w, h = cv2.boundingRect(bounds if neighborhood is None else neighborhood)
        top, bottom = max(0, y - padding), min(mask.shape[0], y + h + padding)
        left, right = max(0, x - padding), min(mask.shape[1], x + w + padding)
        polygon = bounds - np.array([left, top], np.int32)
        box_mask = np.zeros((bottom - top, right - left), np.uint8)
        cv2.fillConvexPoly(box_mask, polygon, 1)
        roi = np.s_[top:bottom, left:right]
        tinted = (box_mask == 1) & (mask[roi] == 1)
        if not np.any(tinted):
            continue
        if index < len(row_neighborhoods):
            restored = _on_band_strokes(lab[roi], box_mask, mask[roi], typical)
            if restored is not None and cv2.countNonZero(restored):
                retained_strokes.append((roi, restored))
        # Printed paper, dark glyph edges, and the resampled outline follow
        # the same color axis. Keep distinct fluorescent ink over the block.
        pigment = np.median(chroma[roi][tinted], axis=0) - paper
        variance = np.linalg.norm(pigment)
        if variance < 6:
            continue
        field = residual[roi]
        filtered_roi = filtered[roi]
        if neighborhood is not None:
            cv2.fillConvexPoly(box_mask, neighborhood - np.array([left, top], np.int32), 1)
        cv2.polylines(box_mask, [polygon], True, 2, padding)
        max_mix = np.where(box_mask == 2, 1.65, 1.28)
        mix = np.clip((field @ pigment) / (variance * variance), -0.30, max_mix)
        delta = field - mix[:, :, None] * pigment
        filtered_roi[(box_mask > 0) & (cv2.magnitude(delta[:, :, 0], delta[:, :, 1]) < 8.0)] = 0
    for roi, restored in retained_strokes:
        filtered[roi] |= restored
    return filtered


def _ink_box(gray, polygon, *, keep_extents=False, strip_empty_margin=False):
    sample = _sample_word(gray, polygon, output_height=32, interpolation=cv2.INTER_LINEAR)
    if sample is None:
        return polygon
    _, ink = cv2.threshold(sample, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    if np.ptp(sample) < 35 or not 0.04 <= ink.mean() <= 0.62:
        return polygon
    support = np.flatnonzero(np.sum(ink, axis=1) >= max(1, sample.shape[1] * 0.065))
    if len(support) < 5 or support[-1] - support[0] < 6:
        return polygon
    first, last = support[[0, -1]]
    if strip_empty_margin:
        span = last - first + 1
        if (max(first, 31 - last) < 10 or not 9 <= span <= 23
                or len(support) < 0.88 * span or ink[first:last + 1].sum() < 0.95 * ink.sum()):
            return polygon
    if keep_extents and last - first <= 13 and sample.shape[1] >= 72:
        # A long word's central rows can outweigh the few letters with
        # ascenders or descenders. Keep ink connected to the accepted body.
        _, labels, stats, _ = cv2.connectedComponentsWithStats(ink)
        connected = np.unique(labels[first:last + 1])
        body = stats[connected[connected != 0]]
        body = body[(body[:, cv2.CC_STAT_AREA] >= 6) & (body[:, cv2.CC_STAT_WIDTH] >= 2)]
        if len(body):
            first = max(first - 7, min(first, body[:, cv2.CC_STAT_TOP].min()))
            last = min(last + 7, max(last, (body[:, cv2.CC_STAT_TOP] + body[:, cv2.CC_STAT_HEIGHT] - 1).max()))
    top, bottom = max(0, first - 1) / 31, min(31, last + 1) / 31
    a, b, c, d = polygon
    refined = np.array([a + (d - a) * top, b + (c - b) * top,
                        b + (c - b) * bottom, a + (d - a) * bottom], np.float32)
    return refined


def _span_polygon(polygon, start, end, length, columns):
    if start == 0 and end == length:
        return polygon
    if len(columns) == length and length >= 2 and columns[-1] > columns[0]:
        step = (columns[-1] - columns[0]) / (length - 1)
        width = columns[-1] - columns[0] + step
        left = (columns[start] - columns[0]) / width
        right = (columns[end - 1] - columns[0] + step) / width
    else:
        left, right = start / length, end / length
    a, b, c, d = polygon
    return np.array([a + (b - a) * left, a + (b - a) * right,
                     d + (c - d) * right, d + (c - d) * left], np.float32)


def _fit_shifted_ink_row(gray, polygon):
    """Refine the displayed extent when a coherent text row crosses the box."""
    a, b, c, d = polygon
    height = _line_height(polygon)
    width = (np.linalg.norm(b - a) + np.linalg.norm(c - d)) / 2
    if height < 8 or width < 2 * height:
        return polygon
    padding = 0.4
    extended = np.float32([a - padding * (d - a), b - padding * (c - b),
                           c + padding * (c - b), d + padding * (d - a)])
    extent = np.array([gray.shape[1] - 1, gray.shape[0] - 1])
    if np.any(extended < 0) or np.any(extended > extent):
        return polygon
    sample = _sample_word(gray, extended, output_height=48, interpolation=cv2.INTER_LINEAR)
    if sample is None or np.ptp(sample) < 35:
        return polygon
    _, ink = cv2.threshold(sample, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    row_ink = ink.sum(axis=1)
    peak = 11 + int(np.argmax(row_ink[11:37]))
    if row_ink[peak] < 0.25 * sample.shape[1]:
        return polygon
    supported = row_ink >= int(0.40 * row_ink[peak])
    runs = np.flatnonzero(np.diff(np.r_[False, supported, False])).reshape(-1, 2)
    start, stop = next((left, right) for left, right in runs if left <= peak < right)
    if not 8 <= stop - start <= 23:
        return polygon
    count, labels, stats, _ = cv2.connectedComponentsWithStats(ink)
    body_counts = np.bincount(labels[start:stop].ravel(), minlength=count)
    body = stats[1:][(body_counts[1:] > 0.50 * stats[1:, cv2.CC_STAT_AREA])
                     & (stats[1:, cv2.CC_STAT_HEIGHT] >= 5) & (stats[1:, cv2.CC_STAT_AREA] >= 8)]
    if len(body) < 3:
        return polygon
    span = (body[:, cv2.CC_STAT_LEFT] + body[:, cv2.CC_STAT_WIDTH]).max() - body[:, cv2.CC_STAT_LEFT].min()
    if span < 0.72 * sample.shape[1]:
        return polygon
    first = body[:, cv2.CC_STAT_TOP].min()
    last = (body[:, cv2.CC_STAT_TOP] + body[:, cv2.CC_STAT_HEIGHT] - 1).max()
    original_top = 47 * padding / (1 + 2 * padding)
    if (not 14 <= last - first <= 29 or abs((first + last) / 2 - 23.5) < 4.5
            or max(abs(first - original_top), abs(last - (47 - original_top))) < 6.5):
        return polygon
    top, bottom = np.array([first - 1, last + 1]) * (1 + 2 * padding) / 47 - padding
    return np.float32([a + (d - a) * top, b + (c - b) * top,
                       b + (c - b) * bottom, a + (d - a) * bottom])


def _single_letter_box(gray, polygon):
    a, b, c, d = polygon
    horizontal = (b - a + c - d) * 0.25
    extended = np.float32([a - horizontal, b + horizontal, c + horizontal, d - horizontal])
    sample = _sample_word(gray, extended, output_height=40, interpolation=cv2.INTER_LINEAR)
    if sample is None or sample.shape[1] < 12 or np.ptp(sample) < 35:
        return polygon
    _, ink = cv2.threshold(sample, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    support = ink[4:-4].mean(axis=0) >= 0.22
    runs = np.flatnonzero(np.diff(np.r_[False, support, False])).reshape(-1, 2)
    width = sample.shape[1]
    centers = [(left + right - 1) / 2 for left, right in runs if 0.06 * width <= right - left <= 0.48 * width]
    if not centers:
        return polygon
    midpoint = (width - 1) / 2
    center = min(centers, key=lambda value: abs(value - midpoint))
    offset = (center - midpoint) / (width - 1)
    if not 0.05 <= abs(offset) <= 0.28:
        return polygon
    return polygon + horizontal * (4 * np.clip(offset, -0.22, 0.22))


def _word_spans(text):
    start = 0
    for separator in _WORD_SEPARATOR.finditer(text):
        yield start, separator.start()
        start = separator.end()
    yield start, len(text)


def _distinct_word_gap(width, runner_up, average, advances, index):
    """Check whether an apparent one-pixel lead survives CTC quantization."""
    if advances[index] > np.max(np.delete(advances, index)):
        return True
    if width <= runner_up:
        return False
    if width >= .35 * average or width > runner_up + 1:
        return True
    # A single long CTC step can borrow a column from either neighbor.
    # Average over the adjacent steps to distinguish that rounding effect
    # from a sustained separation of the two word bodies.
    return np.mean(advances[index - 1:index + 2]) >= 1.26 * np.mean(advances)


def _tight_word_boundary(mask, polygon, text, columns, advances, boundaries, gaps, average):
    """Find a narrow word space supported by both layout and transcription."""
    plain = text.isalpha()
    if len(text) < 7 or not (plain or '\N{EN DASH}' in text):
        return []
    step = float(np.mean(advances))
    if step <= 0:
        return []
    possibilities = []
    for left, right in gaps:
        gap_width = right - left
        if gap_width < 2:
            continue
        center = (left + right) / 2
        index = int(np.argmin(abs(center - boundaries)))
        if abs(center - boundaries[index]) > .32 * average:
            continue
        cut = index + 1
        before, after = text[:cut], text[cut:]
        case_transition = before.islower() and after[:2].isupper()
        minimum_gap = .16 if case_transition else .20
        required_advance = 1.10 if case_transition else 1.26
        if gap_width < minimum_gap * average or advances[index] < required_advance * step:
            continue
        if not (plain and min(len(before), len(after)) >= 3 or case_transition):
            continue
        parts = (_span_polygon(polygon, 0, cut, len(text), columns),
                 _span_polygon(polygon, cut, len(text), len(text), columns))
        support = [_coverage(mask, Word('', 0, part, 0)) for part in parts]
        if max(w for w, _ in support) < .72 or max(d for _, d in support) < .28:
            continue
        if case_transition and support[0][0] <= .20 and support[1][0] >= .80:
            return [cut]
        if plain:
            # Fully highlighted compounds can have a wide letter pair.
            # Defer tied gaps to the source-strip check, which can see both
            # highlighter edges and reread each side separately.
            if min(w for w, _ in support) >= .72:
                others = [b-a for a, b in gaps if a != left and a >= .45*average
                          and b <= len(text)*average - .45*average]
                if others and not _distinct_word_gap(gap_width, max(others), average, advances, index):
                    continue
            possibilities.append(cut)
    if not possibilities:
        return []

    from server import load_words

    vocabulary = load_words()
    lower = text.casefold()
    if lower in vocabulary:
        return []
    known_pairs = sorted({cut for cut in possibilities if lower[:cut] in vocabulary and lower[cut:] in vocabulary})
    return known_pairs if len(known_pairs) == 1 else []


def _split_visible_gaps(gray, mask, polygon, text, columns, *, narrow_only=False):
    """Recover a space omitted by the recognizer when the ink has a word gap."""
    if len(text) < 5 or len(columns) != len(text):
        return []
    sentence = re.fullmatch(r"[A-Za-z]{2,}\.([A-Z][a-z]{2,})", text)
    if not sentence and not text.replace('-', '').replace('\N{EN DASH}', '').isalpha():
        return []
    sample = _sample_word(gray, polygon, output_height=40, interpolation=cv2.INTER_LINEAR)
    if sample is None or sample.shape[1] < len(text):
        return []
    _, ink = cv2.threshold(sample, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    width = ink.shape[1]
    advance = width / len(text)
    cols = np.asarray(columns, dtype=float)
    step = (cols[-1] - cols[0]) / (len(text) - 1)
    if step <= 0:
        return []
    boundaries = ((cols[:-1] + cols[1:]) / 2 - cols[0] + step / 2) * width / (cols[-1] - cols[0] + step)
    white = np.sum(ink[3:-3], axis=0) == 0
    gaps = np.flatnonzero(np.diff(np.r_[False, white, False])).reshape(-1, 2)
    if sentence:
        # Only split a period inside a read at a wide printed space with
        # a matching paint edge. Keep domains and initials intact.
        cut = sentence.start(1)
        if (cols[cut] - cols[cut - 1] < 1.2 * step
                or not any(right - left >= .5 * advance and
                           abs((left + right) / 2 - boundaries[cut - 1]) <= .55 * advance
                           for left, right in gaps)):
            return []
        parts = [_span_polygon(polygon, start, end, len(text), columns)
                 for start, end in ((0, cut - 1), (cut, len(text)))]
        widths = sorted(_coverage(mask, Word('', 0, part, 0))[0] for part in parts)
        return [cut] if widths[0] <= .15 and widths[1] >= .80 else []
    if narrow_only:
        return _tight_word_boundary(mask, polygon, text, columns, np.diff(cols), boundaries, gaps, advance)
    breaks = []
    for left, right in gaps:
        if left < 0.50 * advance or right > width - 0.50 * advance or right - left < 0.50 * advance:
            continue
        center = (left + right) / 2
        index = int(np.argmin(abs(center - boundaries)))
        if abs(center - boundaries[index]) > 0.6 * advance or cols[index + 1] - cols[index] < step:
            continue
        if len(text) >= 8 and text.isalpha() and left >= 1.4 * advance and right <= width - 1.4 * advance:
            breaks.append(index + 1)
            continue
        # At the ends of short tokens, require the blank to separate an
        # independently marked span from the adjacent unmarked glyphs.
        before, after = (_span_polygon(polygon, lo, hi, len(text), columns)
                         for lo, hi in ((0, index + 1), (index + 1, len(text))))
        coverage = [_coverage(mask, Word('', 0, part, 0)) for part in (before, after)]
        if max(value[0] for value in coverage) >= 0.72 and min(value[0] for value in coverage) <= 0.18:
            breaks.append(index + 1)
    if breaks:
        cuts = [0, *sorted(set(breaks)), len(text)]
        for start, stop in zip(cuts, cuts[1:]):
            if stop - start < 7:
                continue
            part = _span_polygon(polygon, start, stop, len(text), columns)
            breaks.extend(start + cut for cut in _split_visible_gaps(
                gray, mask, part, text[start:stop], columns[start:stop], narrow_only=True,
            ))
        return sorted(set(breaks))
    return _tight_word_boundary(mask, polygon, text, columns, np.diff(cols), boundaries, gaps, advance)


def _production_boundaries(text, transcript):
    tokens = [m.group() for m in re.finditer(r"[^\W\d_]+", transcript)]
    if len(tokens) < 2:
        return []
    boundaries = np.cumsum([0, *map(len, tokens)]).tolist()
    continuous = ''.join(tokens)
    start = continuous.find(text)
    if start < 0 or continuous.find(text, start + 1) >= 0:
        return []
    end = start + len(text)
    if start not in boundaries or end not in boundaries:
        return []
    return [point - start for point in boundaries if start < point < end]


def _marked_dash_spans(mask, polygon, text, columns):
    if not re.fullmatch(r'[A-Za-z]{2,}-[A-Za-z]{2,}', text):
        return []
    dash = text.index('-')
    spans = [(0, dash), (dash + 1, len(text))]
    support = [_coverage(mask, Word('', 0, _span_polygon(polygon, start, stop, len(text), columns), 0))
               for start, stop in spans]
    weaker, stronger = sorted(support)
    # A dash between differently marked tokens may be decoded as an
    # ordinary hyphen. Preserve compounds when both sides share the paint.
    return spans if weaker[0] <= 0.12 and stronger[0] >= 0.78 and stronger[1] >= 0.40 else []


def _layout_boxes(engine, image):
    height, width = image.shape[:2]
    limit = int(os.getenv('OCR_V2_LAYOUT_MAX_SIDE', '1280'))
    scale = min(1.0, max(736, min(2000, limit)) / max(height, width))
    thumbnail = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else image
    result = engine.text_det(thumbnail)
    if result.boxes is None:
        return []
    return np.asarray(result.boxes, np.float32) * np.array([width / thumbnail.shape[1], height / thumbnail.shape[0]], np.float32)


def _text_gray(image):
    blue, green, red = cv2.split(image)
    return cv2.max(cv2.max(blue, green), red)


def _detect_words(image, mask, uneven=False, *, gray=None, lab=None, paper_tiles=None, red_possible=False,
                  estimate=None):
    from rapidocr.ch_ppocr_rec.typings import TextRecInput
    from rapidocr.utils.process_img import get_rotate_crop_image

    from ocr_inline_annotations import split_inline_annotation
    from ocr_pen_words import has_red_line_evidence

    if gray is None:
        gray = _text_gray(image)
    text_image = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    local_mask = strong = None
    variable_paper = False

    # OCR engines mutate call configuration. Share one warm instance and run
    # its CPU kernels with a fixed thread count to bound concurrent work.
    with _OCR_LOCK:
        engine = _engine()
        boxes = []
        regions = _text_regions(mask)
        for left, top, right, bottom in regions:
            shift = np.array([left, top], np.float32)
            boxes.extend(box + shift for box in _layout_boxes(engine, text_image[top:bottom, left:right]))
        if boxes:
            mask = _remove_printed_panels(image, mask, boxes, lab=lab)
        panel_filtered_mask = mask
        typical = float(np.median([_line_height(box) for box in boxes])) if boxes else max(10, min(mask.shape) / 53)
        if paper_tiles is not None and typical >= 5 and cv2.countNonZero(mask):
            local_mask, strong = _local_highlight_evidence(lab, mask, typical, estimate)
            dark, light = np.quantile(paper_tiles.reshape(-1, 3), (0.10, 0.90), axis=0)
            variable_paper = light[0] - dark[0] >= 26 and np.linalg.norm(light[1:] - dark[1:]) >= 11
            # The uneven-light mask already uses local paper color. Applying
            # both filters would erase a stroke whose hue is shared by a
            # nearby, independently highlighted line.
            if variable_paper and not uneven:
                mask = local_mask
        selected_ids = []
        selected_boxes = []
        red_ids = []
        red_boxes = []
        for line_id, polygon in enumerate(boxes):
            polygon = np.asarray(polygon, np.float32)
            sample = _sample_word(mask, polygon)
            has_highlight = sample is not None and np.any(sample[4:20].mean(axis=0) >= 0.25)
            if has_highlight:
                selected_ids.append(line_id)
                selected_boxes.append(polygon)
            elif red_possible and has_red_line_evidence(image, polygon, _sample_word):
                red_ids.append(line_id)
                red_boxes.append(polygon)

        recognized_rows = []
        for line_ids, line_boxes, pen_only in ((selected_ids, selected_boxes, False), (red_ids, red_boxes, True)):
            if not line_boxes:
                continue
            crops = [get_rotate_crop_image(text_image, box) for box in line_boxes]
            recognized = engine.text_rec(TextRecInput(img=crops, return_word_box=True))
            if pen_only:
                from ocr_pen_words import review_obscured_lines

                recognized = review_obscured_lines(engine, image, line_boxes, recognized)
            # RapidOCR exposes character confidences in WordInfo (including
            # spaces). Its word-box convenience output does not aggregate them.
            raw_info = recognized.word_results
            result = engine.cal_rec_boxes(crops, np.asarray(line_boxes), recognized)
            recognized_rows.extend((*row, pen_only) for row in zip(
                crops, line_ids, result.txts, result.scores, raw_info, result.word_results,
            ))

    words = []
    pen_words = []
    if not recognized_rows:
        if strong is not None:
            words = _recover_highlight_bands(engine, gray, local_mask, strong, typical, words, boxes, variable_paper)
        return words, mask, len(boxes) or int(bool(words) or _has_print_detail(image))
    production_enabled = os.environ.get('OCR_V2_PRODUCTION_RECHECK') == '1'
    production_called = False
    for crop, line_id, transcript, line_score, info, line_words, pen_only in recognized_rows:
        offset = 0
        second_read = ''
        for index, (text, _, points) in enumerate(line_words):
            raw_start = transcript.find(text, offset)
            if raw_start >= 0:
                offset = raw_start + len(text)
            if points is None or not _ENGLISH.search(text):
                continue
            polygon = np.asarray(points, np.float32)
            if polygon.shape != (4, 2) or not np.isfinite(polygon).all() or cv2.contourArea(polygon) < 4:
                continue
            columns = info.word_cols[index] if len(info.word_cols) == len(line_words) else ()
            confidences = info.confs[raw_start:raw_start + len(text)] if raw_start >= 0 else ()
            text, columns, confidences = repair_inline_dashes(
                gray, mask, polygon, text, columns, confidences, sample_word=_sample_word,
            )
            spans = []
            for first, last in _word_spans(text):
                raw = text[first:last]
                surface = raw.strip(_PUNCTUATION)
                if not _ENGLISH.search(surface):
                    continue
                head = first + len(raw) - len(raw.lstrip(_PUNCTUATION))
                end = head + len(surface)
                part = _span_polygon(polygon, head, end, len(text), columns)
                part_columns = columns[head:end]
                breaks = _split_visible_gaps(gray, mask, part, surface, part_columns)
                if production_enabled and not breaks and len(surface) >= 9 and surface.isalpha():
                    evidence = Word(surface, line_id, _ink_box(gray, part), 0)
                    width_coverage, color_density = _coverage(mask, evidence)
                    if 0.27 <= width_coverage < 0.84 and color_density >= 0.14:
                        if not production_called:
                            from ocr_vision import read_production_line

                            second_read = read_production_line(crop)
                            production_called = True
                        breaks = _production_boundaries(surface, second_read)
                if breaks:
                    cuts = [first, *(head + cut for cut in breaks), last]
                    spans.extend(zip(cuts, cuts[1:]))
                else:
                    dash_spans = _marked_dash_spans(mask, part, surface, part_columns)
                    spans.extend([(head + start, head + stop) for start, stop in dash_spans] or [(first, last)])
            for start, end in spans:
                raw = text[start:end]
                surface = raw.strip(_PUNCTUATION)
                if not _ENGLISH.search(surface):
                    continue
                head = start + len(raw) - len(raw.lstrip(_PUNCTUATION))
                tail = head + len(surface)
                if any(not char.isascii() or char == '*' for char in surface):
                    body = _span_polygon(polygon, head, tail, len(text), columns)
                    pieces = split_inline_annotation(image, body, surface, columns[head:tail], sample_word=_sample_word)
                    if pieces:
                        for left, right, outline in pieces:
                            scores = confidences[head + left:head + right]
                            confidence = float(np.mean(scores)) if len(scores) else float(line_score)
                            word = Word(surface[left:right], line_id, _ink_box(gray, outline, keep_extents=True),
                                        confidence, outline=outline, pen_only=pen_only)
                            (pen_words if pen_only else words).append(word)
                        continue
                scores = confidences[start:end]
                confidence = float(np.mean(scores)) if scores else float(line_score)
                span = _span_polygon(polygon, start, end, len(text), columns)
                word = Word(surface, line_id, _ink_box(gray, span), confidence, outline=span, pen_only=pen_only)
                (pen_words if pen_only else words).append(word)
    if selected_boxes and uneven:
        strokes = _read_isolated_strokes(gray, mask, boxes)
        for stroke in strokes:
            words = [word for word in words if not _overlaps_stroke(word, stroke)]
            words.append(stroke)
        words.sort(key=lambda word: (word.line_id, word.polygon[:, 0].mean()))
    elif selected_boxes:
        _repair_stroke_words(gray, mask, boxes, words)
    if strong is not None:
        words = _recover_highlight_bands(engine, gray, local_mask, strong, typical, words, boxes, variable_paper)
    if pen_words:
        words = sorted([*words, *pen_words], key=lambda word: (word.line_id, word.polygon[:, 0].mean()))
    if mask is local_mask and panel_filtered_mask is not mask:
        _restore_clipped_highlight(mask, panel_filtered_mask, lab, gray, words)
        _recover_uncovered_highlights(engine, gray, lab, panel_filtered_mask, mask, boxes, typical, words)
    return words, mask, len(boxes)


def _sample_word(image, polygon, output_height=24, interpolation=cv2.INTER_NEAREST):
    polygon = np.asarray(polygon, dtype=np.float32)
    if polygon.shape != (4, 2):
        return None
    top, right, bottom, left = polygon
    width = (np.linalg.norm(right - top) + np.linalg.norm(bottom - left)) / 2
    height = (np.linalg.norm(left - top) + np.linalg.norm(bottom - right)) / 2
    if height < 1:
        return None
    output_width = int(np.clip(round(width / height * output_height), 4, 480))
    target = np.array([[0, 0], [output_width - 1, 0], [output_width - 1, output_height - 1],
                       [0, output_height - 1]], np.float32)
    matrix = cv2.getPerspectiveTransform(polygon, target)
    return cv2.warpPerspective(image, matrix, (output_width, output_height), flags=interpolation)


def _word_box_inside_paint_band(mask, polygon):
    sample = _sample_word(mask, polygon, output_height=32)
    if sample is None:
        return polygon
    rows = sample.mean(axis=1)
    runs = np.flatnonzero(np.diff(np.r_[False, rows >= 0.25, False])).reshape(-1, 2)
    if len(runs) != 1:
        return polygon
    start, stop = runs[0]
    if start < 4 or stop > 28 or not 8 <= stop - start <= 19 or rows[start:stop].mean() < 0.48:
        return polygon
    # A narrow color band entirely inside a tall box identifies the marked
    # row when the detector has merged it with adjacent print.
    top, bottom = (start - 1) / 31, stop / 31
    a, b, c, d = polygon
    return np.float32([a + (d - a) * top, b + (c - b) * top,
                       b + (c - b) * bottom, a + (d - a) * bottom])


def _coverage(mask, word):
    sample = _sample_word(mask, word.polygon)
    if sample is None:
        return 0.0, 0.0
    body = sample[4:20]
    column_support = body.mean(axis=0)
    width_coverage = float(np.mean(column_support >= 0.25))
    density = float(body.mean())
    return width_coverage, density


def _copy_paint_inside_word(mask, coarse, polygon):
    left, top, span, height = cv2.boundingRect(polygon)
    right, bottom = min(mask.shape[1], left + span), min(mask.shape[0], top + height)
    left, top = max(0, left), max(0, top)
    if right <= left or bottom <= top:
        return
    inside = np.zeros((bottom - top, right - left), np.uint8)
    cv2.fillConvexPoly(inside, np.rint(polygon - [left, top]).astype(np.int32), 1)
    mask[top:bottom, left:right] |= coarse[top:bottom, left:right] & inside


def _recover_uncovered_highlights(engine, gray, lab, coarse, mask, boxes, typical, words):
    from ocr_uncovered_highlights import read_uncovered_bands, uncovered_highlight_bands

    heights = [_line_height(box) for box in boxes]
    bands = uncovered_highlight_bands(lab, coarse, boxes, heights, typical)
    if not bands:
        return
    with _OCR_LOCK:
        readings = read_uncovered_bands(engine, gray, bands, _PUNCTUATION)
    established = [word.polygon for word in words if word.confidence >= .90 and not word.pen_only
                   and all(value >= limit for value, limit in zip(_coverage(mask, word), (.54, .21)))]
    for index, (text, confidence, outline) in enumerate(readings):
        center = tuple(outline.mean(axis=0))
        if any(cv2.pointPolygonTest(polygon, center, False) >= 0 for polygon in established):
            continue
        polygon = _ink_box(gray, outline, keep_extents=True)
        word = Word(text, len(boxes) + index, polygon, confidence, outline=outline, stroke_read=True)
        width, density = _coverage(coarse, word)
        if width < .80 or density < .35:
            continue
        _copy_paint_inside_word(mask, coarse, polygon)
        words.append(word)
        established.append(polygon)


def _restore_clipped_highlight(mask, coarse, lab, gray, words):
    """Restore a painted word when one adjacent line supplied a false paper reference."""
    for word in words:
        if word.pen_only or word.confidence < .985 or _line_height(word.polygon) < 12:
            continue
        width, density = _coverage(mask, word)
        if not (.24 <= width < .54 and .10 <= density < .21):
            continue
        coarse_width, coarse_density = _coverage(coarse, word)
        if coarse_width < .85 or coarse_density < .52 or _is_line_spill(coarse, gray, word):
            continue
        polygon = word.polygon
        a, b, c, d = polygon
        vertical_left, vertical_right = d - a, c - b
        surround = np.float32([a - vertical_left, b - vertical_right, c + vertical_right, d + vertical_left])
        color = _sample_word(lab, surround, 72, cv2.INTER_LINEAR)
        coarse_patch = _sample_word(coarse, surround, 72)
        if color is None or coarse_patch is None:
            continue

        def paper_chroma(start, stop):
            strip = color[start:stop].reshape(-1, 3)
            light = strip[:, 0]
            return np.median(strip[light >= np.quantile(light, .55), 1:], axis=0)

        painted = paper_chroma(29, 44)
        # A real stripe can share the hue of paint on the next line. Require a
        # clean shoulder on the other side and a clear chromatic step to it.
        if not any(coarse_patch[start:stop].mean() <= .24
                   and np.linalg.norm(painted - paper_chroma(start, stop)) >= 24
                   for start, stop in ((8, 24), (48, 64))):
            continue
        _copy_paint_inside_word(mask, coarse, polygon)


def _has_reversed_color_print(lab, polygon):
    sample = _sample_word(lab, polygon, 32, cv2.INTER_LINEAR)
    if sample is None:
        return False
    light, a, b = (channel.astype(np.float32) for channel in cv2.split(sample[5:27]))
    chroma = cv2.magnitude(a - 128, b - 128)
    dark_background = (chroma >= 35) & (light < 185)
    light_type = (chroma < 12) & (light >= 196)
    dark_type = (chroma < 18) & (light <= 130)
    return dark_background.mean() >= .64 and light_type.mean() >= .06 and dark_type.mean() <= .03


def _is_line_spill(mask, gray, word):
    color = _sample_word(mask, word.polygon)
    glyph = _sample_word(gray, word.polygon, interpolation=cv2.INTER_LINEAR)
    if color is None or glyph is None or np.ptp(glyph) < 35:
        return False
    color_rows = color[4:20].mean(axis=1)
    _, ink = cv2.threshold(glyph, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    ink_rows = ink[4:20].mean(axis=1)
    if not color_rows.any() or not ink_rows.any():
        return False
    rows = np.arange(16)
    return abs(np.average(rows, weights=color_rows) - np.average(rows, weights=ink_rows)) > 4.5


def _refit_after_spill(mask, gray, word):
    if word.confidence < 0.995:
        return None
    sample = _sample_word(gray, word.polygon, output_height=48, interpolation=cv2.INTER_LINEAR)
    if sample is None or np.ptp(sample) < 35:
        return None
    _, ink = cv2.threshold(sample, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    rows = ink.mean(axis=1)
    support = rows >= max(0.09, 0.28 * rows.max())
    runs = np.flatnonzero(np.diff(np.r_[False, support, False])).reshape(-1, 2)
    if not len(runs):
        return None
    weights = np.array([rows[lo:hi].sum() for lo, hi in runs])
    selected = int(np.argmax(weights))
    first, stop = runs[selected]
    if (weights[selected] < 0.72 * weights.sum() or not 12 <= stop - first <= 27
            or min(first, 48 - stop) > 5 or max(first, 48 - stop) < 16):
        return None
    top, bottom = max(0, first - 1) / 47, min(47, stop) / 47
    a, b, c, d = word.polygon
    polygon = np.float32([a + (d - a) * top, b + (c - b) * top,
                          b + (c - b) * bottom, a + (d - a) * bottom])
    fitted = replace(word, polygon=polygon, outline=None)
    covered, density = _coverage(mask, fitted)
    if covered < 0.27 or density < 0.17 or _is_line_spill(mask, gray, fitted):
        return None
    return fitted, covered, density


def _is_brush_tail(mask, words, items, index):
    item = items[index]
    if item['decision'] != 'confirm' or item['highlightWidth'] > 0.46:
        return False
    sample = _sample_word(mask, words[index].polygon)
    if sample is None:
        return False
    bands = np.array_split(sample[4:20], 3, axis=1)
    near_left, center, near_right = (float(band.mean()) for band in bands)
    for offset, edge, far_edge in ((-1, near_left, near_right), (1, near_right, near_left)):
        neighbor = index + offset
        if not 0 <= neighbor < len(items) or items[neighbor]['lineId'] != item['lineId']:
            continue
        if items[neighbor]['decision'] == 'auto' and items[neighbor]['highlightWidth'] >= 0.76:
            if center <= .17 and edge >= .40 and far_edge < .10:
                return True
            if len(item['text']) == 1 and edge >= .18 and edge + center >= .61 and far_edge < .08:
                left, right = sorted((index, neighbor))
                if _painted_seam(mask, words[left].polygon, words[right].polygon) >= .72:
                    return True
    return False


def _overlaps_stroke(word, stroke):
    if word.line_id != stroke.line_id:
        return False
    overlap, _ = cv2.intersectConvexConvex(word.polygon, stroke.polygon)
    return overlap >= 0.42 * min(cv2.contourArea(word.polygon), cv2.contourArea(stroke.polygon))


def _read_isolated_strokes(gray, mask, boxes, targets=None):
    """Read compact marked spans where a shadow or adjacent note can disrupt a line."""
    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    _, _, stats, centers = cv2.connectedComponentsWithStats(mask)
    lines = [(i, np.asarray(box, np.float32), _line_height(box)) for i, box in enumerate(boxes)
             if np.linalg.norm(box[1] - box[0]) >= 5 * _line_height(box)]
    crops = []
    spans = []
    minimum_aspect = 1.0 if targets is not None else 1.2
    for label in np.argsort(-stats[1:, cv2.CC_STAT_AREA])[:32] + 1:
        x, y, width, height, area = map(int, stats[label])
        if height < 9 or not minimum_aspect <= width / height <= 6.5 or area < 0.52 * width * height:
            continue
        point = tuple(centers[label])
        supported = [(line_id, cv2.pointPolygonTest(box, point, True) / line_height)
                     for line_id, box, line_height in lines if 0.48 * line_height <= height <= 1.25 * line_height]
        if not supported:
            continue
        line_id, margin = max(supported, key=lambda candidate: candidate[1])
        if margin < 0.13:
            continue
        inset = max(1, round(0.07 * height))
        left, right, top, bottom = x + inset, x + width - inset, y + inset, y + height - inset
        polygon = np.array([[left, top], [right, top], [right, bottom], [left, bottom]], np.float32)
        if targets is not None:
            candidate = Word('', line_id, polygon, 0)
            if not any(_overlaps_stroke(target, candidate) for target in targets):
                continue
        crop = gray[top:bottom, left:right]
        _, binary = cv2.threshold(crop, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        crops.extend(cv2.cvtColor(img, cv2.COLOR_GRAY2BGR) for img in (crop, binary))
        spans.append((line_id, polygon))
    if not crops:
        return []
    with _OCR_LOCK:
        decoded = _engine().text_rec(TextRecInput(img=crops, return_word_box=False))
    words = []
    for index, (line_id, polygon) in enumerate(spans):
        first, second = decoded.txts[2 * index:2 * index + 2]
        confidence = min(decoded.scores[2 * index:2 * index + 2])
        if first == second and confidence >= 0.985 and 3 <= len(first) <= 24 and first.isascii() and first.isalpha():
            words.append(Word(first, line_id, polygon, float(confidence)))
    return words


def _isolated_word_span(gray, word, stroke):
    start = word.text.find(stroke.text)
    end = start + len(stroke.text)
    if start < 0 or word.text == stroke.text or word.text.find(stroke.text, start + 1) != -1:
        return False
    glyphs = _sample_word(gray, word.polygon, output_height=40, interpolation=cv2.INTER_LINEAR)
    if glyphs is None:
        return False
    span = glyphs.shape[1]
    transform = cv2.getPerspectiveTransform(word.polygon, np.float32([[0, 0], [span - 1, 0],
                                                                     [span - 1, 39], [0, 39]]))
    position = cv2.perspectiveTransform(stroke.polygon[None], transform)[0][:, 0]
    advance = span / len(word.text)
    if abs(position.mean() - (start + end) / 2 * advance) > 1.0 * advance:
        return False
    _, ink = cv2.threshold(glyphs, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    blank = np.count_nonzero(ink[6:-6], axis=0) <= 1
    runs = np.flatnonzero(np.diff(np.r_[False, blank, False])).reshape(-1, 2)
    spaces = [(left + right) / 2 for left, right in runs if right - left >= 0.40 * advance]
    edges = []
    if start > 0:
        edges.append(position.min())
    if end < len(word.text):
        edges.append(position.max())
    return all(any(abs(gap - edge) <= 0.70 * advance for gap in spaces)
               for edge in edges)


def _repair_stroke_words(gray, mask, boxes, words):
    candidates = []
    for index, word in enumerate(words):
        could_be_joined = len(word.text) >= 6 and word.text.isalpha()
        if word.confidence >= 0.78 and not could_be_joined:
            continue
        width, density = _coverage(mask, word)
        weak = word.confidence < 0.78 and width >= 0.75 and density >= 0.44
        joined = could_be_joined and 0.14 <= width <= 0.82 and density >= 0.115
        if weak or joined:
            candidates.append((index, word, weak))
    if not candidates:
        return
    strokes = _read_isolated_strokes(gray, mask, boxes, [word for _, word, _ in candidates])
    for index, word, weak in candidates:
        matches = []
        for stroke in strokes:
            if not _overlaps_stroke(word, stroke):
                continue
            if weak:
                matches.append(stroke)
                continue
            if not 3 <= len(stroke.text) <= len(word.text) - 2:
                continue
            if _isolated_word_span(gray, word, stroke):
                matches.append(stroke)
                continue
            if len(word.text) < 10 or not 4 <= len(stroke.text) <= len(word.text) - 3:
                continue
            left, right = word.polygon[:, 0].min(), word.polygon[:, 0].max()
            middle = stroke.polygon[:, 0].mean()
            if word.text.startswith(stroke.text) and middle < left + 0.45 * (right - left):
                matches.append(stroke)
            if word.text.endswith(stroke.text) and middle > left + 0.55 * (right - left):
                matches.append(stroke)
        if len(matches) == 1:
            words[index] = matches[0]


def _reread_words(gray, words, coverage):
    from rapidocr.ch_ppocr_rec.typings import TextRecInput
    from rapidocr.utils.process_img import get_rotate_crop_image

    candidates = [word for word, (width, density) in zip(words, coverage)
                  if width >= 0.75 and density >= 0.42 and 0.72 <= word.confidence <= 0.96
                  and 4 <= len(word.text) <= 20 and word.text.isascii() and word.text.isalpha()]
    if not candidates:
        return
    crops = []
    sampled_words = []
    for word in sorted(candidates, key=lambda word: word.confidence)[:16]:
        a, b, c, d = word.polygon
        horizontal = (b - a + c - d) * 0.03
        vertical = (d - a + c - b) * 0.075
        expanded = np.asarray([a - horizontal - vertical, b + horizontal - vertical,
                               c + horizontal + vertical, d - horizontal + vertical], dtype=np.float32)
        if _line_height(expanded) < 2 or np.linalg.norm(expanded[1] - expanded[0]) < 2:
            continue
        crop = get_rotate_crop_image(gray, expanded)
        _, binary = cv2.threshold(crop, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        crops.extend(cv2.cvtColor(img, cv2.COLOR_GRAY2BGR) for img in (crop, binary))
        sampled_words.append(word)
    if not crops:
        return
    with _OCR_LOCK:
        decoded = _engine().text_rec(TextRecInput(img=crops, return_word_box=False))
    for index, word in enumerate(sampled_words):
        first, second = decoded.txts[2 * index:2 * index + 2]
        confidence = min(decoded.scores[2 * index:2 * index + 2])
        if (first == second and len(first) == len(word.text) and first.isascii() and first.isalpha()
                and confidence >= 0.985 and confidence - word.confidence >= 0.05
                and sum(a != b for a, b in zip(first, word.text)) == 1):
            word.text, word.confidence = first, float(confidence)


def _fragment_crop(gray, previous, fragment, following):
    a, b, c, d = fragment.polygon
    axis = (b - a + c - d) / 2
    width = np.linalg.norm(axis)
    height = _line_height(fragment.polygon)
    if height < 8 or not 1 <= width <= 0.55 * height:
        return None
    axis /= width
    start, end = (a + d) / 2, (b + c) / 2
    before = (start - (previous.polygon[1] + previous.polygon[2]) / 2) @ axis
    after = ((following.polygon[0] + following.polygon[3]) / 2 - end) @ axis
    if before < 0 or not 0.35 * height <= after <= 1.15 * height:
        return None
    leading = min(0.07 * height, 0.5 * before)
    extension = after - 0.15 * height
    baseline = (d - a + c - b) * 0.065
    polygon = np.float32([a - leading * axis, b + extension * axis,
                          c + extension * axis - baseline, d - leading * axis - baseline])
    sample = _sample_word(gray, polygon, output_height=40, interpolation=cv2.INTER_LINEAR)
    if sample is None or np.ptp(sample) < 35:
        return None
    binary = cv2.threshold(sample, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
    columns = np.flatnonzero(np.count_nonzero(binary[4:34] == 0, axis=0) >= 2)
    split = round((leading + width) * (sample.shape[1] - 1) / (leading + width + extension))
    head, tail = columns[columns < split], columns[columns >= split]
    # There must be visible printed ink beyond the fragment and no full word
    # space between it and the additional glyphs.
    if not len(head) or len(tail) < 5 or tail[0] - head[-1] > 8:
        return None
    return polygon, sample, binary


def _reread_word_fragments(gray, mask, words):
    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    crops, proposals = [], []
    for index in range(1, len(words) - 1):
        previous, word, following = words[index - 1:index + 2]
        if (previous.line_id != word.line_id or following.line_id != word.line_id
                or word.pen_only or len(word.text) != 1 or not 'b' <= word.text <= 'z' or word.confidence >= 0.92):
            continue
        coverage, density = _coverage(mask, word)
        if coverage < 0.20 or density < 0.08:
            continue
        candidate = _fragment_crop(gray, previous, word, following)
        if candidate is None:
            continue
        polygon, sample, binary = candidate
        for patch in (sample, binary):
            padded = cv2.copyMakeBorder(patch, 5, 5, 6, 6, cv2.BORDER_CONSTANT, value=255)
            crops.append(cv2.cvtColor(padded, cv2.COLOR_GRAY2BGR))
        proposals.append((index, polygon))
        if len(proposals) == 12:
            break
    if not crops:
        return
    with _OCR_LOCK:
        decoded = _engine().text_rec(TextRecInput(img=crops, return_word_box=False))
    for i, (index, polygon) in enumerate(proposals):
        word = words[index]
        first, second = decoded.txts[2 * i:2 * i + 2]
        confidence = min(decoded.scores[2 * i:2 * i + 2])
        if first == second and first.startswith(word.text) and re.fullmatch(r'[a-z]{2,6}', first) and confidence >= 0.96:
            words[index] = Word(first, word.line_id, _ink_box(gray, polygon), float(confidence))


def _original_polygon(polygon, inverse, width, height):
    original = cv2.perspectiveTransform(polygon[None], inverse)[0]
    original[:, 0] = np.clip(original[:, 0], 0, width)
    original[:, 1] = np.clip(original[:, 1], 0, height)
    return np.round(original.astype(float), 2).tolist()


def _has_print_detail(image):
    height, width = image.shape[:2]
    scale = min(1.0, 480 / max(height, width))
    overview = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(overview, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 45, 105)
    return cv2.countNonZero(edges) >= max(85, edges.size * 0.0015)


def _painted_seam(mask, left, right):
    gap = right[0] - left[1]
    if gap @ (left[1] - left[0]) <= 0 or np.linalg.norm(gap) > 1.10 * max(_line_height(left), _line_height(right)):
        return 0.0
    seam = np.asarray([left[1], right[0], right[3], left[2]], np.float32)
    sample = _sample_word(mask, seam)
    return float(np.mean(sample[3:21].mean(axis=0) >= 0.24)) if sample is not None else 0.0


def _promote_continuous_strokes(mask, words, occurrences):
    """Keep legible words joined to a confident one by a continuous stroke."""
    size = len(words)
    for direction in (1, -1):
        ordered = range(1, size) if direction == 1 else range(size - 2, -1, -1)
        for index in ordered:
            previous = index - direction
            word, adjacent = words[index], words[previous]
            item, anchor = occurrences[index], occurrences[previous]
            if (item['decision'] != 'confirm' or anchor['decision'] != 'auto'
                    or item['ocrConfidence'] < 0.995 or word.line_id != adjacent.line_id):
                continue
            left, right = (adjacent.polygon, word.polygon) if direction == 1 else (word.polygon, adjacent.polygon)
            if _painted_seam(mask, left, right) >= 0.72:
                item['decision'] = 'auto'
    for i in range(1, size - 1):
        previous, item, following = occurrences[i - 1:i + 2]
        if (words[i].pen_only or item['decision'] != 'reject' or item['ocrConfidence'] < 0.995 or item['highlightWidth'] < 0.35
                or item['highlightDensity'] < 0.15 or previous['decision'] != 'auto' or following['decision'] != 'auto'
                or previous['lineId'] != item['lineId'] or following['lineId'] != item['lineId']):
            continue
        left, center, right = (word.polygon for word in words[i - 1:i + 2])
        if min(_painted_seam(mask, left, center), _painted_seam(mask, center, right)) >= 0.82:
            item['decision'] = 'auto'
            item['marked'] = True


def _continues_under_word(mask, word, first, second):
    if min(_painted_seam(mask, word.outline, first.outline),
           _painted_seam(mask, first.outline, second.outline)) < .80:
        return False
    a, b, c, d = word.polygon
    horizontal, vertical = b - a, d - a
    below = np.float32([a - .45 * horizontal + .72 * vertical, b + .30 * horizontal + .72 * vertical,
                        c + .30 * horizontal + .65 * vertical, d - .45 * horizontal + .65 * vertical])
    sample = _sample_word(mask, below)
    if sample is None or sample.shape[1] < 32:
        return False
    width = sample.shape[1]
    outside = sample[:, round(.10 * width):round(.24 * width)].mean(axis=1)
    inside = sample[:, round(.40 * width):round(.82 * width)].mean(axis=1)
    edge = (outside <= .10) & (inside >= .90)
    runs = np.flatnonzero(np.diff(np.r_[False, edge, False])).reshape(-1, 2)
    return any(start <= 9 and end - start >= 8 for start, end in runs)


def _offset_end_is_connected(mask, words, occurrences, index):
    """Check a vertically displaced tip against two well-painted words on the same line."""
    word, item = words[index], occurrences[index]
    if (word.pen_only or word.outline is None or word.confidence < .85 or len(word.text) < 2
            or item['highlightWidth'] < .75 or not .21 <= item['highlightDensity'] <= .45):
        return False
    sample = _sample_word(mask, word.polygon)
    if sample is None or min(band.mean() for band in np.array_split(sample[4:20], 3, axis=1)) < .17:
        return False
    for direction in (-1, 1):
        near, far = index + direction, index + 2 * direction
        if not 0 <= far < len(words):
            continue
        if any(words[i].line_id != word.line_id or words[i].outline is None
               or occurrences[i]['decision'] != 'auto' or occurrences[i]['ocrConfidence'] < .95
               or occurrences[i]['highlightWidth'] < .80 or occurrences[i]['highlightDensity'] < .50
               for i in (near, far)):
            continue
        left, center, right = (words[i] for i in sorted((index, near, far)))
        if min(_painted_seam(mask, left.polygon, center.polygon),
               _painted_seam(mask, center.polygon, right.polygon),
               _painted_seam(mask, left.outline, center.outline),
               _painted_seam(mask, center.outline, right.outline)) >= .80:
            return True
    return False


def _restore_offset_strokes(mask, words, occurrences, excluded, spill_candidates=()):
    """Recover offset paint verified by independent neighboring marks."""
    for index in spill_candidates:
        item = occurrences[index]
        if index not in excluded and item['decision'] == 'reject' and _offset_end_is_connected(
                mask, words, occurrences, index):
            item.update(decision='auto', marked=True)
    auto = tuple(item['decision'] == 'auto' for item in occurrences)
    for index in range(1, len(words) - 1):
        item = occurrences[index]
        word = words[index]
        if (index in excluded or word.pen_only or word.outline is None
                or item['decision'] != 'reject' or item['ocrConfidence'] < .995):
            continue
        left, right = words[index - 1], words[index + 1]
        if left.line_id != word.line_id or right.line_id != word.line_id or right.outline is None or not auto[index + 1]:
            continue
        if auto[index - 1] and left.outline is not None and item['highlightWidth'] >= .24 and item['highlightDensity'] >= .15:
            if min(_painted_seam(mask, left.polygon, word.polygon), _painted_seam(mask, word.polygon, right.polygon)) < .72:
                continue
            width, density = _coverage(mask, replace(word, polygon=word.outline))
            if (width >= .90 and density >= .35 and min(_painted_seam(mask, left.outline, word.outline),
                                                        _painted_seam(mask, word.outline, right.outline)) >= .85):
                item.update(decision='auto', marked=True)
            continue
        if index + 2 >= len(words) or not auto[index + 2]:
            continue
        previous, following = occurrences[index - 1], occurrences[index + 2]
        second = words[index + 2]
        if (second.line_id == word.line_id and second.outline is not None and previous['decision'] == 'reject'
                and previous['highlightWidth'] <= .08 and item['highlightWidth'] <= .05
                and min(occurrences[index + 1]['highlightDensity'], following['highlightDensity']) >= .30
                and _continues_under_word(mask, word, right, second)):
            item.update(decision='auto', marked=True)


def _nearby_phrase_words(mask, left, right):
    if left.line_id != right.line_id:
        return False
    a, b = left.polygon, right.polygon
    axis = a[1] - a[0] + a[2] - a[3]
    width = np.linalg.norm(axis)
    if width < 1:
        return False
    axis /= width
    height = max(_line_height(a), _line_height(b))
    gap = (b[0] + b[3] - a[1] - a[2]) / 2
    along = gap @ axis
    across = gap @ np.array([-axis[1], axis[0]], np.float32)
    if not -0.22 * height <= along <= 1.10 * height or abs(across) > 0.50 * height:
        return False
    # A dictionary phrase may be marked word by word. Require paint between
    # words only when their gap is wider than ordinary word spacing.
    return along <= 0.65 * height or _painted_seam(mask, a, b) >= 0.72


def _highlight_phrases(mask, words, occurrences):
    groups = []
    active = None
    for index, occurrence in enumerate(occurrences):
        if occurrence['decision'] != 'auto':
            active = None
            continue
        if active is None or not _nearby_phrase_words(mask, words[index - 1], words[index]):
            active = []
            groups.append(active)
        active.append(occurrence['id'])
    return [{'wordIds': group} for group in groups if len(group) >= 2]


def _recover_curved_occurrences(gray, lab, mask, occurrences, inverse, width, height, *, red_print=(),
                                mixed=False, estimate=None):
    from ocr_curved_strokes import (
        _overlap, agreement, has_distorted_text, independent_bands, ink_outline, merge_curved_read,
        paint_bands, read_bands, read_clipped_prefix, read_left_clipped_word, replace_clipped_fragments,
        trim_context_dash,
    )

    scale = max(12, min(mask.shape) / 60)
    local, strong = _local_highlight_evidence(lab, mask, scale, estimate)
    bands = paint_bands(local, strong, scale)
    independent = independent_bands(mask, local, strong, scale)
    if not has_distorted_text(bands + independent):
        return occurrences
    sources = [(band, False) for band in bands] + [(band, True) for band in independent]
    with _OCR_LOCK:
        engine = _engine()
        reads = read_bands(engine, gray, [band for band, _ in sources], _PUNCTUATION)
        accepted = []
        for (band, is_independent), alternatives in zip(sources, reads):
            text, confidence, votes = agreement(alternatives)
            if not text:
                continue
            extended = read_left_clipped_word(engine, gray, band, text, _PUNCTUATION)
            if extended is not None:
                band, text, confidence = extended
                votes = 3
            elif votes <= 3:
                restored = read_clipped_prefix(engine, gray, band, text, alternatives, _PUNCTUATION)
                if restored is not None:
                    text, confidence = restored
                    votes = 2
            text = trim_context_dash(engine, gray, band, text)
            accepted.append((band, is_independent, text, confidence, votes))
    if mixed:
        from ocr_mixed_curve_paint import has_broad_curve_paint

    for index, (band, is_independent, text, confidence, votes) in enumerate(accepted):
        ink_band = ink_outline(gray, band)
        if mixed and not has_broad_curve_paint(lab, ink_band):
            continue
        outline = ink_band.polygon()
        polygon = _original_polygon(outline, inverse, width, height)
        if any(word['text'].casefold() == text.casefold() and _overlap(polygon, word['polygon'])[1] >= .55
               for word in red_print):
            continue
        if is_independent and any(
            word['decision'] == 'auto' and word['text'] == text and _overlap(polygon, word['polygon'])[0] >= 0.30
            for word in occurrences
        ):
            continue
        updated = merge_curved_read(occurrences, polygon, text, confidence, votes, index)
        if updated is occurrences:
            updated = replace_clipped_fragments(occurrences, polygon, text, confidence, votes, index)
        occurrences = updated
    return occurrences


def recognize(data, *, mark_mode='mixed'):
    started = time.perf_counter()
    image = _read_photo(data)
    warp = None
    source_lab = None
    if mark_mode == 'highlight':
        from ocr_book_dewarp import estimate_book_warp, yellow_highlight_mask

        if np.count_nonzero(yellow_highlight_mask(image[::4, ::4])) >= 20:
            warp = estimate_book_warp(image)
    result = _recognize_image(image, mark_mode, started, recover_rows=mark_mode == 'highlight' and warp is None)
    if warp is not None:
        from ocr_book_dewarp import source_paint_fraction, yellow_mask_from_lab
        from ocr_photo_rectification import merge_rectified_page

        revisiting = time.perf_counter()
        flattened = warp.rectify(image)
        review = _recognize_image(flattened, mark_mode, revisiting, recover_rows=False, split_paint_edges=True)
        source_lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
        result = merge_rectified_page(result, review, warp, yellow_mask_from_lab(source_lab), source_paint_fraction)
        result['stagesMs']['rectify'] = round((time.perf_counter() - revisiting) * 1000, 1)
    elif mark_mode == 'highlight':
        from ocr_local_highlight_rows import recover_local_highlight_rows
        from ocr_marker_rows import recover_marker_rows
        from ocr_photo_rectification import merge_rectified_strips
        from ocr_pink_highlight_rows import recover_adjacent_pink_rows

        checking = time.perf_counter()
        width, height = result['width'], result['height']
        for reader, start, votes in ((recover_marker_rows, 5000, 3), (recover_local_highlight_rows, 3000, 2),
                                     (recover_adjacent_pink_rows, 4000, 2)):
            extra = {}
            if reader is recover_marker_rows and os.environ.get('OCR_V2_LATIN_REC_MODEL'):
                extra['accent_review'] = _accent_reviewer
            proposals = reader(
                image, result['words'], grayscale=_text_gray, engine=_engine, lock=_OCR_LOCK,
                layout_boxes=_layout_boxes, sample_word=_sample_word, punctuation=_PUNCTUATION, **extra,
            )
            if not proposals:
                continue
            result['words'] = merge_rectified_strips(
                result['words'], proposals, lambda polygon: np.clip(polygon, 0, [width - 1, height - 1]).round(2).tolist(),
                votes=votes, start_index=start,
            )
            if not any(word['decision'] == 'confirm' for word in result['words']):
                result['status'] = 'ok'
        result['stagesMs']['localRows'] = round((time.perf_counter() - checking) * 1000, 1)
    if mark_mode == 'highlight':
        from ocr_confirm_artifacts import suppress_confirm_artifacts, suppress_contained_fragments
        from ocr_marker_geometry import suppress_line_tails, verify_row_support
        from ocr_precision_geometry import restore_clipped_stems
        from ocr_low_confidence import reread_source_clipped_words
        from ocr_photo_rectification import filter_source_edges
        from ocr_source_word_geometry import suppress_wide_brush_tails

        checking = time.perf_counter()
        filter_source_edges(image, result, sample_word=_sample_word, lab=source_lab)
        suppress_line_tails(image, result, sample_word=_sample_word)
        suppress_wide_brush_tails(image, result, color_mask=_color_mask, sample_word=_sample_word, lab=source_lab)
        reread_source_clipped_words(image, result['words'], sample_word=_sample_word, engine=_engine, lock=_OCR_LOCK,
                                    punctuation=_PUNCTUATION)
        suppress_confirm_artifacts(image, result, sample_word=_sample_word, lab=source_lab)
        verify_row_support(image, result, sample_word=_sample_word)
        suppress_contained_fragments(result)
        for item in result['words']:
            if (item['decision'] != 'auto' or len(item['polygon']) != 4 or len(item['text']) < 3
                    or item['ocrConfidence'] < .95 or item.get('highlightDensity', 0.) < .48
                    or item.get('highlightWidth', 0.) < .72):
                continue
            outline = np.float32(item['polygon'])
            adjusted = restore_clipped_stems(image, outline, sample_word=_sample_word)
            if adjusted is not outline:
                item['polygon'] = np.clip(adjusted.astype(float), (0, 0),
                                          (image.shape[1]-1, image.shape[0]-1)).round(2).tolist()
        if any(w['decision'] == 'auto' and len(w['text']) >= 6 for w in result['words']):
            from ocr_tight_pairs import review_tight_pairs
            from server import load_words

            review_tight_pairs(image, result, load_words(), sample_word=_sample_word, engine=_engine, lock=_OCR_LOCK)
        if os.getenv('OCR_V2_LATIN_REC_MODEL') and any(w['decision'] == 'auto' for w in result['words']):
            from ocr_glyph_review import review_glyphs
            from server import load_words

            # A failed secondary read must not discard the original page or
            # leave phrase ids pointing at a half-applied split.
            reviewed = dict(result, words=[dict(w) for w in result['words']])
            try:
                review_glyphs(image, reviewed, load_words(), _OCR_LOCK, _engine)
                suppress_contained_fragments(reviewed)
            except Exception:
                logging.exception('Glyph review failed, keeping first-pass words')
            else:
                result = reviewed
        ended = time.perf_counter()
        result['stagesMs']['sourceReview'] = round((ended - checking) * 1000, 1)
        result['latencyMs'] = round((ended - started) * 1000, 1)
    return result


def _recognize_image(image, mark_mode, started, *, recover_rows, split_paint_edges=False):
    height, width = image.shape[:2]
    working, inverse = _working_image(image)
    prepared = time.perf_counter()

    lab = cv2.cvtColor(working, cv2.COLOR_BGR2LAB)
    tiles = _paper_tiles(lab, 160)
    mask, uneven = _color_mask(working, lab=lab, tiles=tiles)
    raw_mask = mask
    masked = time.perf_counter()
    # Locate all lines at page scale and transcribe only the lines touched by
    # chroma candidates. Crop those lines at the original working resolution.
    working_gray = None
    cast_corrected = False
    color_pixels = cv2.countNonZero(mask)
    from ocr_pen_geometry import red_pigment

    # Keep every scanline when horizontal pen strokes matter. Two thin
    # parallel lines can both fall between the same two sampled rows.
    red_sample = working[:, ::4] if mark_mode == 'mixed' else working[::4, ::4]
    red_possible = np.count_nonzero(red_pigment(red_sample)) >= 4
    read_red_pen = red_possible and mark_mode == 'mixed'
    if not color_pixels and not read_red_pen:
        words, line_count = [], int(_has_print_detail(working))
    else:
        working_gray = _text_gray(working)
        estimate = _PaperEstimate(lab) if color_pixels else None
        words, mask, line_count = _detect_words(working, mask, uneven, gray=working_gray, lab=lab,
                                                paper_tiles=tiles, red_possible=read_red_pen, estimate=estimate)
        if not uneven and words and color_pixels >= 0.025 * mask.size:
            corrected = _filter_variable_paper_cast(mask, lab, tiles)
            cast_corrected = corrected is not mask
            mask = corrected
    if words:
        from ocr_inline_annotations import separate_inline_annotations

        separate_inline_annotations(working, working_gray, words, sample_word=_sample_word, ink_box=_ink_box)
        _reread_word_fragments(working_gray, mask, words)
        from ocr_low_confidence import reread_low_confidence_words

        reread_low_confidence_words(working_gray, mask, words, coverage=_coverage, sample_word=_sample_word,
                                    ink_box=_ink_box, engine=_engine, lock=_OCR_LOCK)
    if recover_rows and working_gray is not None:
        from ocr_painted_word_rows import merge_painted_words, painted_word_boxes, read_painted_word_boxes

        outlines = painted_word_boxes(working_gray, lab, raw_mask)
        if outlines:
            reads = read_painted_word_boxes(_engine(), _OCR_LOCK, working_gray, outlines, _PUNCTUATION)
            merge_painted_words(words, reads, mask, Word, coverage=_coverage, lab=lab)
    printed_rails = None
    if recover_rows and red_possible and any(
        len(word.text) >= 6 and word.confidence >= .90 and .25 <= _coverage(raw_mask, word)[0] <= .74
        for word in words
    ):
        from ocr_ruled_highlights import printed_rail_traces

        printed_rails = printed_rail_traces(working)
    if words and (split_paint_edges or printed_rails or recover_rows):
        from ocr_word_seams import split_painted_words

        split_painted_words(working_gray, lab, raw_mask, words, coverage=_coverage, sample_word=_sample_word,
                            engine=_engine, lock=_OCR_LOCK, punctuation=_PUNCTUATION,
                            image=working if recover_rows else None)
    loops = []
    if read_red_pen and words:
        from ocr_pen_loops import circled_words, pen_loops, split_circled_words, touches_rim
        from ocr_pen_words import split_partial_strokes

        split_partial_strokes(working, words, sample_word=_sample_word, engine=_engine,
                              lock=_OCR_LOCK, punctuation=_PUNCTUATION)
        loops = pen_loops(working)
        if loops:
            split_circled_words(working_gray, words, loops, sample_word=_sample_word, engine=_engine,
                                lock=_OCR_LOCK, punctuation=_PUNCTUATION)
    coverage = [_coverage(mask, word) for word in words]
    if words:
        _reread_words(working_gray, words, coverage)
    circled = {}
    if read_red_pen and words:
        from ocr_pen_words import reread_pen_words

        for index in reread_pen_words(_engine(), _OCR_LOCK, working, working_gray, words, coverage,
                                     _sample_word, _ink_box, _PUNCTUATION):
            coverage[index] = _coverage(mask, words[index])
        circled = circled_words(working, words, loops, sample_word=_sample_word)
    recognized = time.perf_counter()

    from ocr_pen_geometry import (
        adjacent_red_strokes, has_yellow_highlight, printed_red_word, red_stroke_evidence, single_red_correction,
    )
    from ocr_precision_geometry import crosses_colored_page_edge, refine_printed_word

    def retained_pen(word, density):
        if raw_mask is mask:
            return True
        _, raw_density = _coverage(raw_mask, word)
        return raw_density < .16 or density >= .30 * raw_density

    occurrences = []
    excluded_ink = set()
    spill_candidates = []
    red_print = []
    pen_words = set()
    for index, (word, (covered, density)) in enumerate(zip(words, coverage)):
        decision = 'reject'
        if not word.pen_only and (covered >= 0.54 and density >= 0.21
                or covered >= 0.52 and density >= 0.30 and word.confidence >= 0.995):
            decision = 'auto' if word.confidence >= 0.72 else 'confirm'
        elif not word.pen_only and covered >= 0.27 and density >= 0.17 and (not uneven or word.confidence >= 0.55):
            decision = 'confirm'
        reversed_print = decision != 'reject' and density >= .55 and _has_reversed_color_print(lab, word.polygon)
        page_edge = (mark_mode == 'highlight' and decision != 'reject' and word.confidence < .90
                     and len(word.text) <= 3 and crosses_colored_page_edge(lab, word.polygon, sample_word=_sample_word))
        if reversed_print or page_edge:
            decision = 'reject'
            excluded_ink.add(index)
        ring = index in circled and not reversed_print
        pen_tracks = (read_red_pen and not reversed_print and not ring and (decision != 'auto' or density < .32)
                      and word.confidence >= (.84 if decision == 'confirm' and density >= .18 else .88)
                      and retained_pen(word, density) and red_stroke_evidence(working, word.polygon))
        strong_highlight = decision == 'auto' and covered >= .72 and density >= .32
        printed_word = False
        if red_possible and (decision != 'reject' or pen_tracks or ring):
            printed_word = printed_red_word(working, word.polygon, strong_highlight=strong_highlight)
            correction = not ring and single_red_correction(working, word.polygon, confirmed_tracks=pen_tracks)
            if correction and strong_highlight:
                correction = not has_yellow_highlight(working, word.polygon)
                if correction and covered >= .80 and density >= .50:
                    from ocr_marker_geometry import broad_marker

                    patch = _sample_word(working, word.polygon, 48, cv2.INTER_LINEAR)
                    if patch is not None and broad_marker(patch[8:40]):
                        correction = False
                if correction and recover_rows:
                    from ocr_ruled_highlights import printed_rail_traces, touches_printed_rail

                    if printed_rails is None:
                        printed_rails = printed_rail_traces(working)
                    correction = not touches_printed_rail(word.polygon, printed_rails)
            if printed_word or correction:
                decision = 'reject'
                excluded_ink.add(index)
                pen_tracks = False
                ring = False
        if ring or pen_tracks:
            decision = 'auto'
        elif circled and decision == 'confirm' and density < .30 and touches_rim(word.polygon, circled):
            decision = 'reject'
            excluded_ink.add(index)
        if pen_tracks:
            pen_words.add(index)
        clean_band = word.stroke_read and covered >= 0.75 and density >= 0.35
        if decision != 'reject' and not clean_band and not (pen_tracks or ring) and _is_line_spill(mask, working_gray, word):
            # A clipped local mask can shift the apparent stripe off the ink.
            # Preserve the read only when the original chroma and glyphs agree.
            raw_support = strong_highlight and raw_mask is not mask and has_yellow_highlight(working, word.polygon)
            if raw_support:
                raw_width, raw_density = _coverage(raw_mask, word)
                raw_support = raw_width >= .85 and raw_density >= .48 and not _is_line_spill(raw_mask, working_gray, word)
            if not raw_support:
                fitted = _refit_after_spill(mask, working_gray, word) if decision == 'auto' else None
                if fitted is None:
                    if decision == 'auto' and mark_mode == 'highlight':
                        spill_candidates.append(index)
                    decision = 'reject'
                else:
                    word, covered, density = fitted
                    words[index] = word
                    decision = 'auto' if (covered >= 0.54 and density >= 0.21
                                          or covered >= 0.52 and density >= 0.30) else 'confirm'

        polygon = word.polygon
        if decision != 'reject':
            if len(word.text) == 1:
                polygon = _single_letter_box(working_gray, polygon)
            elif word.outline is not None and _line_height(polygon) <= 0.48 * _line_height(word.outline):
                polygon = _ink_box(working_gray, word.outline, keep_extents=True)
            if cast_corrected and decision == 'auto':
                polygon = _word_box_inside_paint_band(mask, polygon)
            if decision == 'auto':
                trimmed = _ink_box(working_gray, polygon, strip_empty_margin=True)
                polygon = _fit_shifted_ink_row(working_gray, polygon) if trimmed is polygon else trimmed
                # Two glyphs do not give enough evidence to tighten the row.
                if mark_mode == 'highlight' and len(word.text) >= 3:
                    polygon = refine_printed_word(working, raw_mask, polygon, sample_word=_sample_word)
                elif (pen_tracks and pen_tracks.get('outer')
                      and _line_height(polygon) < 1.15*_line_height(word.polygon)):
                    # Recover tall stems and descenders from the same columns
                    # as the two lines. Never use pigment alone as the box.
                    a, b, c, d = word.polygon
                    expanded = np.float32([a-.50*(d-a), b-.50*(c-b), c+.50*(c-b), d+.50*(d-a)])
                    fitted = _ink_box(working_gray, expanded, keep_extents=True)
                    if fitted is not expanded and _line_height(fitted) > _line_height(polygon):
                        polygon = fitted
        occurrence = {
            'id': f'w{index + 1}',
            'lineId': word.line_id,
            'text': word.text,
            'polygon': _original_polygon(polygon, inverse, width, height),
            'decision': decision,
            'marked': decision != 'reject',
            'markKind': 'highlight',
            'ocrConfidence': round(word.confidence, 4),
            'highlightWidth': round(covered, 4),
            'highlightDensity': round(density, 4),
        }
        occurrences.append(occurrence)
        if printed_word or reversed_print or page_edge:
            red_print.append(occurrence)

    for index, (word, occurrence) in enumerate(zip(words, occurrences)):
        if index not in circled and _is_brush_tail(mask, words, occurrences, index):
            occurrence['decision'] = 'reject'
            occurrence['marked'] = False

    _promote_continuous_strokes(mask, words, occurrences)
    for index in excluded_ink:
        occurrences[index]['decision'] = 'reject'
        occurrences[index]['marked'] = False
    _restore_offset_strokes(mask, words, occurrences, excluded_ink, spill_candidates)
    for anchor_index in sorted(pen_words):
        anchor = words[anchor_index]
        for index in (anchor_index - 1, anchor_index + 1):
            if not 0 <= index < len(words) or index in excluded_ink:
                continue
            word, occurrence = words[index], occurrences[index]
            if (occurrence['decision'] != 'auto' and word.line_id == anchor.line_id and word.confidence >= .9
                    and retained_pen(word, coverage[index][1])
                    and adjacent_red_strokes(working, word.polygon, anchor.polygon)):
                occurrence['decision'] = 'auto'
                occurrence['marked'] = True
    candidates = [(word, occurrence) for word, occurrence in zip(words, occurrences)
                  if occurrence['decision'] == 'confirm']

    aligned = time.perf_counter()
    if candidates:
        from ocr_vision import review

        review(working, candidates)
    phrases = _highlight_phrases(mask, words, occurrences)
    # Later curved reads can change both the order and number of occurrences.
    pen_ids = {occurrences[i]['id'] for i in pen_words if occurrences[i]['decision'] == 'auto'}
    if working_gray is not None and cv2.countNonZero(mask):
        updated = _recover_curved_occurrences(working_gray, lab, mask, occurrences, inverse, width, height,
                                              red_print=red_print, mixed=mark_mode == 'mixed', estimate=estimate)
        if recover_rows and red_possible:
            from ocr_photo_rectification import merge_rectified_strips
            from ocr_ruled_highlights import recover_ruled_highlights, suppress_ruled_artifacts

            proposals = recover_ruled_highlights(_engine(), _OCR_LOCK, working, working_gray, _PUNCTUATION)
            updated = merge_rectified_strips(
                updated, proposals, lambda polygon: _original_polygon(polygon, inverse, width, height), votes=3,
            )
            updated = suppress_ruled_artifacts(working, updated, np.linalg.inv(inverse), proposals,
                                                sample_word=_sample_word, rail_traces=printed_rails)
        if updated is not occurrences:
            visible = {word['id'] for word in updated if word['decision'] == 'auto'}
            phrases = [group for group in phrases if all(word_id in visible for word_id in group['wordIds'])]
            occurrences = updated
    reviewed = time.perf_counter()
    has_automatic_words = any(word['decision'] == 'auto' for word in occurrences)
    if working_gray is not None and has_automatic_words:
        from ocr_dictionary_review import review_unknown_words
        from server import load_words

        review_unknown_words(_engine(), _OCR_LOCK, working_gray, inverse, occurrences, load_words(),
                             _sample_word, _PUNCTUATION)
    dictionary_checked = time.perf_counter()
    if working_gray is not None and has_automatic_words and os.environ.get('OCR_V2_LATIN_REC_MODEL'):
        # Rectification can join a detached diacritic to the letter beneath it.
        # Read the original ink and project the paint mask only inside each crop.
        accent_gray = working_gray if working is image else _text_gray(image)
        paint_transform = None if working is image else inverse
        original = occurrences
        occurrences, _ = _accent_reviewer().review(accent_gray, mask, original, mask_to_gray=paint_transform,
                                                    vocabulary=load_words())
        # A pen stroke may resemble a macron. Inpainting can also introduce a
        # short bar. Only retain a change supported by both views.
        revised = [i for i, word in enumerate(original)
                   if word['id'] in pen_ids and word['text'] != occurrences[i]['text']]
        if revised:
            from ocr_pen_words import suppress_pen_for_accents

            checks = [original[i] for i in revised[:16]]
            clean = suppress_pen_for_accents(image, accent_gray, [w['polygon'] for w in checks])
            verified, _ = _accent_reviewer().review(clean, mask, checks, mask_to_gray=paint_transform,
                                                     vocabulary=load_words())
            for j, i in enumerate(revised):
                if j >= len(verified) or verified[j]['text'] != occurrences[i]['text']:
                    occurrences[i] = original[i]
    ended = time.perf_counter()
    stages = {
        'prepare': round((prepared - started) * 1000, 1),
        'mask': round((masked - prepared) * 1000, 1),
        'ocr': round((recognized - masked) * 1000, 1),
        'align': round((aligned - recognized) * 1000, 1),
        'review': round((reviewed - aligned) * 1000, 1),
        'dictionary': round((dictionary_checked - reviewed) * 1000, 1),
        'accent': round((ended - dictionary_checked) * 1000, 1),
    }
    has_text = line_count or any(w['decision'] == 'auto' for w in occurrences)
    status = 'retake' if not has_text else 'partial' if any(w['decision'] == 'confirm' for w in occurrences) else 'ok'
    return {
        'status': status,
        'width': width,
        'height': height,
        'words': occurrences,
        'phrases': phrases,
        'stagesMs': stages,
        'latencyMs': round((ended - started) * 1000, 1),
    }
