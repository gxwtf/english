"""Independent character-level cross-check on a local painted row."""

from dataclasses import dataclass
import cv2 as cv
import numpy as np

from ocr_marker_geometry import marker_color


@dataclass
class Strip:
    pixels: np.ndarray
    ink: np.ndarray
    paint: np.ndarray
    to_source: np.ndarray
    crop: tuple
    base: tuple
    span: tuple
    slope: float
    saturation: np.ndarray

    def polygon(self, box=None, extra=2):
        x, y, u, v = self.crop if box is None else box
        rect = np.float32(
            [(x - extra, y - extra), (u + extra, y - extra), (u + extra, v + extra), (x - extra, v + extra)]
        )
        return cv.perspectiveTransform(rect[None], self.to_source)[0]

    def image(self, size=0.66):
        left, top, right, bottom = self.crop
        glyph = self.pixels[top:bottom, left:right]
        h, w = glyph.shape
        scale = min(48 * size / h, 228 / w)
        nh, nw = max(4, round(h * scale)), max(6, round(w * scale))
        rem = round((48 - nh) / 2)
        roi = cv.resize(glyph, (nw, nh), interpolation=cv.INTER_CUBIC)
        return cv.copyMakeBorder(roi, rem, 48 - nh - rem, 7, 240 - nw - 7, cv.BORDER_CONSTANT, value=0)

    def changes(self):
        x0, y0, x1, y1 = self.base
        left, top, right, bottom = self.crop
        return (x0 - left, right - x1, y0 - top, bottom - y1)


def _field(marker, left, right):
    core = marker[37:83]
    columns = np.mean(core, axis=0) > 0.25
    joined = cv.morphologyEx(columns[None].astype(np.uint8), cv.MORPH_CLOSE, np.ones((1, 18), np.uint8))[0] != 0
    spans = np.flatnonzero(np.diff(np.r_[False, joined, False])).reshape(-1, 2)
    if not len(spans):
        return
    x, y = max(spans, key=lambda pair: min(right, pair[1]) - max(left, pair[0]))
    if min(y, right) - max(left, x) < 0.43 * (right - left):
        return
    return int(x), int(y)


def _brush_slope(paint):
    width = paint.shape[1]
    core = paint[8:-8]
    top = core.argmax(axis=0)
    bottom = core.shape[0] - core[::-1].argmax(axis=0)
    valid = (top > 0) & (bottom < core.shape[0]) & (bottom - top >= 17) & (core.sum(axis=0) >= 8)
    if valid.mean() < 0.66:
        return 0.0
    x = np.flatnonzero(valid)
    lo, hi = x[: len(x) // 4], x[-len(x) // 4 :]
    slopes = []
    for edge in (top, bottom):
        tilt = (np.median(edge[hi]) - np.median(edge[lo])) / (np.median(hi) - np.median(lo))
        residual = edge[x] - tilt * x
        if np.median(np.abs(residual - np.median(residual))) > 3.0:
            return 0.0
        slopes.append(tilt)
    tilt = float(np.mean(slopes))
    if abs(slopes[0] - slopes[1]) >= 0.115 or abs(tilt) > 0.43 or abs(tilt) * width < 7:
        return 0.0
    return tilt


def sample_strip(image, polygon, *, extend=True):
    """Keep a 40 pixel word body with a row of context above and below it."""
    pts = np.float32(polygon)
    if pts.ndim == 2 and pts.shape[1] == 2 and len(pts) > 4 and len(pts) % 2 == 0:
        # A curved baseline samples only the two long edges. A dewarped
        # quadrilateral samples all four sides. The wrong ordering collapses
        # one pair of sides into tiny line segments.
        corners = pts[[0, len(pts) // 2 - 1, len(pts) // 2, -1]]
        if len(pts) % 4 == 0:
            quarters = np.ascontiguousarray(pts[::len(pts) // 4])
            if cv.contourArea(quarters) > cv.contourArea(corners):
                corners = quarters
        pts = corners
    if pts.shape != (4, 2) or not np.isfinite(pts).all():
        return
    a, b, c, d = pts
    along, down = (b - a + c - d) / 2, (d - a + c - b) / 2
    w, h = np.linalg.norm(along), np.linalg.norm(down)
    if h < 7 or not 0.85 <= w / h <= 16:
        return
    side = along * (1.38 * h / w)
    src = np.float32([a - down - side, b - down + side, c + down + side, d + down - side])
    width = round(40 * w / h) + 110
    target = np.float32([[0, 0], [width - 1, 0], [width - 1, 119], [0, 119]])
    mat = cv.getPerspectiveTransform(src, target)
    back = cv.getPerspectiveTransform(target, src)
    patch = cv.warpPerspective(image, mat, (width, 120), flags=cv.INTER_CUBIC, borderValue=(255, 255, 255))
    colors = marker_color(patch)
    left, right = 55, width - 55
    label = np.bincount(colors[40:80, left:right].reshape(-1), minlength=4)[1:].argmax() + 1
    paint = colors == label
    center = paint[40:80, left:right]
    if center.mean() < 0.20 or (center.mean(axis=0) > 0.12).mean() < 0.42:
        return
    coverage = _field(paint, left, right)
    if not coverage:
        return
    start, end = coverage
    if not extend or start <= 2:
        start = min(max(start, left - 4), left + 2)
    if not extend or end >= width - 2:
        end = max(min(end, right + 4), right - 2)
    if end - start < 24:
        return
    # A short word along a page fold can have a different baseline from
    # the OCR line. Fit both pigment edges, never a single protruding tip.
    slope = _brush_slope(paint[:, start:end])
    if slope:
        flatten = np.float64([[1, 0, 0], [-slope, 1, slope * (start + end) / 2], [0, 0, 1]])
        mat = flatten @ mat
        back = back @ np.linalg.inv(flatten)
        patch = cv.warpPerspective(image, mat, (width, 120), flags=cv.INTER_CUBIC, borderValue=(255, 255, 255))
        paint = marker_color(patch) == label
    blue, green, red = cv.split(patch)
    gray = cv.max(blue, cv.max(green, red))
    hue, sat, val = cv.split(cv.cvtColor(patch, cv.COLOR_BGR2HSV))
    rail = ((hue <= 15) | (hue >= 172)) & (sat >= 131) & (val >= 72)
    rule = (rail[:, start:end].mean(axis=1) > 0.39)[:, None]
    rule = cv.dilate(np.uint8(rule), np.ones((5, 1), np.uint8)) != 0
    dark, paper = np.quantile(gray[35:85, start:end], (0.055, 0.85)).astype(float).tolist()
    if paper < 110 or paper - dark < 50:
        return
    intensity = ((paper - gray.astype(np.float32)) / (paper - dark)).clip(0.0, 1.0)
    intensity[rule & rail] = 0
    binary = (intensity >= 0.53).astype(np.uint8)
    binary[:, :start] = 0
    binary[:, end:] = 0
    _, _, stats, centers = cv.connectedComponentsWithStats(binary)
    if len(stats) > 140:
        return
    x, y, g, h, area = stats[1:].T
    cy = centers[1:, 1]
    body = (
        (h >= 12)
        & (g >= 2)
        & (area >= 25)
        & (area >= 0.085 * g * h)
        & (y <= 71)
        & (y + h >= 49)
        & (cy > 32)
        & (cy < 88)
        & (h < 96)
    )
    if np.sum(body) < 2:
        return
    low, high = y[body].min(), (y + h)[body].max()
    if not 13 <= high - low <= 99:
        return
    # Include detached marks whose distance is small relative to a letter.
    near = np.min(np.maximum(x[:, None] - (x + g)[body], x[body] - (x + g)[:, None]), axis=1) <= 1
    # Ignore dust or letters from a neighboring line in the padding.
    color = cv.dilate(np.uint8(paint), np.ones((9, 9), np.uint8))
    nearby = color[y + h // 2, x + g // 2] > 0
    additions = (
        near
        & nearby
        & (y > 1)
        & (y + h < 119)
        & (h >= 2)
        & (area >= 6)
        & (h <= 0.64 * (high - low))
        & (g <= 0.95 * (high - low))
        & (y + h >= low - max(8, 0.41 * (high - low)))
        & (y <= high + 0.24 * (high - low))
    )
    accepted = body | additions
    x0, x1 = int(x[accepted].min()), int((x + g)[accepted].max())
    t, b = int(y[accepted].min()), int((y + h)[accepted].max())
    if not 15 <= b - t < 104 or x1 - x0 < 22 or x1 - x0 > 13 * (b - t):
        return
    return Strip(
        np.rint(255 * intensity).astype(np.uint8),
        binary,
        paint,
        back,
        (x0, t, x1, b),
        (left, 40, right, 80),
        (start, end),
        slope,
        sat,
    )
