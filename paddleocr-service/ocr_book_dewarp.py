"""Estimate a reversible book curl from the photographed sheet silhouette."""

from dataclasses import dataclass
from functools import cached_property

import cv2 as cv
import numpy as np


@dataclass(frozen=True)
class ColumnWarp:
    """Map rectified coordinates to the source by a positive vertical scale per column."""

    offset: np.ndarray
    scale: np.ndarray
    plane_to_original: np.ndarray | None = None
    fold_columns: np.ndarray | None = None

    @cached_property
    def _original_to_plane(self):
        if self.plane_to_original is not None:
            return np.linalg.inv(self.plane_to_original)
        return None

    def to_original(self, polygon):
        points = np.asarray(polygon, np.float32).copy()
        columns = np.arange(len(self.offset))
        scale = np.interp(points[:, 0], columns, self.scale)
        points[:, 1] = np.interp(points[:, 0], columns, self.offset) + points[:, 1] * scale
        if self.plane_to_original is not None:
            points = cv.perspectiveTransform(points[None], self.plane_to_original)[0]
        return points

    def to_rectified(self, polygon):
        points = np.asarray(polygon, np.float32).copy()
        if self._original_to_plane is not None:
            points = cv.perspectiveTransform(points[None], self._original_to_plane)[0]
        columns = np.arange(len(self.offset))
        scale = np.interp(points[:, 0], columns, self.scale)
        points[:, 1] = (points[:, 1] - np.interp(points[:, 0], columns, self.offset)) / scale
        return points

    def in_fold(self, polygon):
        """Decide page-region ownership from the nonlinear correction alone."""
        if self.fold_columns is None:
            return False
        points = np.asarray(polygon, np.float32)
        if self._original_to_plane is not None:
            points = cv.perspectiveTransform(points[None], self._original_to_plane)[0]
        column = int(np.clip(np.rint(np.median(points[:, 0])), 0, len(self.fold_columns) - 1))
        return bool(self.fold_columns[column])

    def rectify(self, image):
        height, width = image.shape[:2]
        x = np.arange(width, dtype=np.float32)
        y = self.offset + np.arange(height, dtype=np.float32)[:, None] * self.scale
        if self.plane_to_original is not None:
            horizontal, vertical, projective = self.plane_to_original.astype(np.float32)
            divisor = projective[0] * x + projective[1] * y + projective[2]
            mapped_x = (horizontal[0] * x + horizontal[1] * y + horizontal[2]) / divisor
            y = (vertical[0] * x + vertical[1] * y + vertical[2]) / divisor
            x = mapped_x
        else:
            x = np.broadcast_to(x, (height, width))
        return cv.remap(image, x, y, cv.INTER_CUBIC, borderMode=cv.BORDER_CONSTANT, borderValue=(255, 255, 255))


def _paper_edges(image):
    height, width = image.shape[:2]
    blue, green, red = cv.split(image)
    peak = cv.max(cv.max(blue, green), red)
    shadow = cv.min(cv.min(blue, green), red)
    floor = max(42, .43 * np.median(peak))
    sheet = ((shadow >= floor) & (cv.subtract(peak, shadow) <= .23 * peak + 9)).astype(np.uint8)
    kernel = cv.getStructuringElement(cv.MORPH_ELLIPSE, (max(5, round(.014 * width) | 1), max(5, round(.015 * height) | 1)))
    sheet = cv.morphologyEx(cv.medianBlur(sheet, 3), cv.MORPH_CLOSE, kernel)
    contours, _ = cv.findContours(sheet, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    contour = max(contours, key=cv.contourArea)
    if cv.contourArea(contour) < .48 * height * width:
        return None
    silhouette = cv.drawContours(np.zeros_like(sheet), [contour], 0, 1, cv.FILLED)
    valid = np.flatnonzero(silhouette.sum(axis=0) >= .64 * height)
    if len(valid) < .64 * width:
        return None
    top = silhouette[:, valid].argmax(axis=0)
    bottom = height - 1 - silhouette[::-1, valid].argmax(axis=0)
    return valid, top, bottom, silhouette


def _smoothed_edges(columns, edge, coordinates, smooth):
    values = np.interp(coordinates, columns, edge).astype(np.float32)
    return cv.GaussianBlur(values[None], (0, 0), sigmaX=smooth).ravel()


def _printed_rule(image, rim):
    """Find a long, thin print rule with contrast on both sides of the ink."""
    height, width = image.shape[:2]
    roi = image[:round(.24 * height)]
    blue, green, red = cv.split(roi)
    chroma = cv.subtract(red, cv.min(blue, green))
    gray = cv.cvtColor(roi, cv.COLOR_BGR2GRAY)
    # Local contrast suppresses saturated furniture and the broad spine shadow.
    warm_ridge = cv.subtract(chroma, cv.medianBlur(chroma, 11))
    dark_ridge = cv.subtract(cv.medianBlur(gray, 9), gray)
    ink = ((warm_ridge >= 15) | ((gray <= 112) & (dark_ridge >= 36))).astype(np.uint8)
    y = np.arange(len(roi))[:, None]
    ink[(y < rim + 5) | (y > rim + .155 * height)] = 0
    for angle in (-1, 0, 1):
        slope = np.zeros((5, 9), np.uint8)
        cv.line(slope, (0, 2 - 2 * angle), (8, 2 + 2 * angle), 1, 2)
        ink |= cv.morphologyEx(ink, cv.MORPH_CLOSE, slope)
    count, labels, stats, _ = cv.connectedComponentsWithStats(ink)
    for i in sorted(range(1, count), key=lambda label: -stats[label, cv.CC_STAT_WIDTH]):
        left, top, span, depth, area = stats[i]
        if span < .52 * width:
            break
        if depth > .14 * height or area > 7 * span:
            continue
        rows, columns = np.nonzero(labels[top:top + depth, left:left + span] == i)
        support = np.bincount(columns, minlength=span)
        reliable = np.flatnonzero((support > 0) & (support <= 8))
        if len(reliable) < .86 * span:
            continue
        centerline = np.bincount(columns, weights=rows, minlength=span)[reliable] / support[reliable] + top
        return reliable + left, centerline
    return None


def _paper_plane(edges):
    """Remove camera perspective using the straight outer paper edges."""
    columns, top, bottom, silhouette = edges
    height, width = silhouette.shape
    span = columns[-1] - columns[0]
    stable = (columns >= columns[0] + .47 * span) & (columns <= columns[0] + .89 * span)
    rows = np.arange(round(.23 * height), round(.76 * height))
    rows = rows[silhouette[rows].sum(axis=1) >= .65 * width]
    if len(rows) < .37 * height:
        return None
    left = silhouette[rows].argmax(axis=1)
    right = width - 1 - silhouette[rows, ::-1].argmax(axis=1)
    horizontal = [np.polyfit(columns[stable], side[stable], 1) for side in (top, bottom)]
    vertical = [np.polyfit(rows, side, 1) for side in (left, right)]
    if any(np.quantile(abs(side - np.polyval(line, rows)), .85) > .009 * width
           for line, side in zip(vertical, (left, right))):
        return None
    if any(np.quantile(abs(side[stable] - np.polyval(line, columns[stable])), .85) > .009 * height
           for line, side in zip(horizontal, (top, bottom))):
        return None

    def corner(vertical_line, horizontal_line):
        sx, ox = vertical_line
        sy, oy = horizontal_line
        x = (ox + sx * oy) / (1 - sx * sy)
        return x, sy * x + oy

    points = np.float32([corner(vertical[i], horizontal[j]) for i, j in ((0, 0), (1, 0), (1, 1), (0, 1))])
    if not np.isfinite(points).all() or cv.contourArea(points) < .48 * width * height:
        return None
    x0, x1 = (np.polyval(line, height / 2) for line in vertical)
    y0, y1 = (np.polyval(line, width / 2) for line in horizontal)
    rectangle = np.float32([[x0, y0], [x1, y0], [x1, y1], [x0, y1]])
    if np.max(abs(points - rectangle)) > .22 * max(height, width):
        return None
    return cv.getPerspectiveTransform(points, rectangle)


def _align_printed_rows(image, offset, scale, left, span):
    """Refine the edge estimate with the phase of repeated printed baselines."""
    height, width = image.shape[:2]
    coarse = ColumnWarp(offset.astype(np.float32), scale.astype(np.float32)).rectify(image)
    gray = coarse.max(axis=2)
    local_paper = cv.GaussianBlur(gray, (0, 0), .006 * height)
    ink = (cv.subtract(local_paper, gray) >= 30).astype(np.float32)
    body_y = np.arange(height, dtype=np.float32)
    body = (body_y >= .16 * height) & (body_y <= .77 * height)
    anchor = ink[:, int(left + .36 * span):int(left + .45 * span)].mean(axis=1)
    reference = anchor[body] * np.hanning(np.count_nonzero(body))
    wavelengths = np.linspace(.019 * height, .046 * height, 110)
    waves = np.exp(-2j * np.pi * body_y[body, None] / wavelengths)
    resonance = abs(reference @ waves) / max(reference.sum(), 1)
    best = int(np.argmax(resonance))
    if resonance[best] < .20:
        return offset, scale

    xs = np.arange(int(left + .11 * span), int(left + .46 * span), max(4, round(.009 * width)))
    half = max(6, round(.009 * width))
    runs = np.array([ink[:, max(0, x - half):min(width, x + half + 1)].mean(axis=1) for x in xs])
    period = wavelengths[best]
    wave = np.exp(-2j * np.pi * body_y / period)
    window_centers = np.array([.25, .45, .646]) * height
    corrections = []
    for center in window_centers:
        weights = (body * np.exp(-((body_y - center) / (.11 * height)) ** 2)).astype(np.float32)
        coefficients = runs @ (weights * wave)
        reliable = (abs(coefficients) >= .14 * (runs @ weights)) & (runs @ weights > 2)
        good = np.flatnonzero(reliable)
        if len(good) < .62 * len(xs) or good[-1] < len(xs) - 4:
            return offset, scale
        phases = np.unwrap(np.angle(coefficients[good]))
        phase_anchor = np.median(phases[-4:])
        shifts = -(phases - phase_anchor) * period / (2 * np.pi)
        local = np.interp(xs, xs[good], shifts)
        if np.quantile(abs(local), .89) > .055 * height:
            return offset, scale
        corrections.append(local)

    if max(np.max(np.abs(variant)) for variant in corrections) <= .14 * period:
        return offset, scale
    residual_scale, residual_offset = np.linalg.lstsq(
        np.column_stack((window_centers, np.ones(len(window_centers)))), np.asarray(corrections), rcond=None
    )[0]
    grid = np.arange(width)
    extent = np.r_[max(0, xs[0] - .08 * span), xs, min(width - 1, xs[-1] + .035 * span)]
    delta = _smoothed_edges(extent, np.r_[0, np.clip(residual_offset, -.065 * height, .065 * height), 0], grid, .009 * width)
    stretch = _smoothed_edges(extent, np.r_[0, np.clip(residual_scale, -.09, .09), 0], grid, .009 * width)
    return offset + scale * delta, scale * (1 + stretch)


def estimate_book_warp(image):
    """Use visible page edges and a stable side of the sheet to remove book curl."""
    height, width = image.shape[:2]
    if min(height, width) < 320:
        return None
    reduction = min(1.0, 950 / max(height, width))
    small = cv.resize(image, None, fx=reduction, fy=reduction, interpolation=cv.INTER_AREA) if reduction < 1 else image
    edges = _paper_edges(small)
    if edges is None:
        return None
    small_height, small_width = small.shape[:2]
    planar = _paper_plane(edges)
    inverse = None
    if planar is not None:
        corrected = cv.warpPerspective(small, planar, (small_width, small_height), flags=cv.INTER_LINEAR)
        planar_edges = _paper_edges(corrected)
        if planar_edges is not None:
            edges, small = planar_edges, corrected
            factor = np.diag([small_width / width, small_height / height, 1])
            inverse = np.linalg.inv(factor) @ np.linalg.inv(planar) @ factor
    valid, observed_top, observed_bottom, _ = edges
    x = np.arange(small_width)
    span = valid[-1] - valid[0]
    core = (valid >= valid[0] + .48 * span) & (valid <= valid[0] + .91 * span)
    reference_top = np.polyval(np.polyfit(valid[core], observed_top[core], 1), x)
    reference_bottom = np.polyval(np.polyfit(valid[core], observed_bottom[core], 1), x)
    smoothed_top = _smoothed_edges(valid, observed_top, x, .008 * small_width)
    smoothed_bottom = _smoothed_edges(valid, observed_bottom, x, .008 * small_width)
    top_displacement = smoothed_top - reference_top
    bottom_displacement = smoothed_bottom - reference_bottom
    inside = (x >= valid[0] + .085 * span) & (x <= valid[0] + .32 * span)
    informative = inside & (bottom_displacement < -.019 * small_height) & (top_displacement < -.008 * small_height)
    if np.count_nonzero(informative) < .035 * span or np.quantile(bottom_displacement[inside], .25) > -.055 * small_height:
        return None
    # A folded end of the sheet can disappear above a tight camera crop.
    # Estimate its missing edge displacement from the shared visible bend.
    ratio = np.quantile(top_displacement[informative] / bottom_displacement[informative], .78)
    if not .10 <= ratio <= .78:
        return None
    top = np.minimum(smoothed_top, reference_top + ratio * np.minimum(bottom_displacement, 0))
    rule = _printed_rule(small, smoothed_top)
    if rule is not None:
        rule_columns, rule_rows = rule
        stable_rule = (rule_columns >= valid[0] + .48 * span) & (rule_columns <= valid[0] + .91 * span)
        if np.count_nonzero(stable_rule) >= .20 * span:
            reference_top = np.polyval(np.polyfit(rule_columns[stable_rule], rule_rows[stable_rule], 1), x)
            top = _smoothed_edges(rule_columns, rule_rows, x, .005 * small_width)
    bottom = smoothed_bottom
    middle = int(valid[0] + .70 * span)
    flat_top, flat_bottom = reference_top[middle], reference_bottom[middle]
    flat_height = flat_bottom - flat_top
    if flat_height < .64 * small_height:
        return None
    scale = np.clip((bottom - top) / flat_height, .68, 1.22)
    offset = top - flat_top * scale
    offset, scale = _align_printed_rows(small, offset, scale, valid[0], span)
    displacement = offset + np.float32([[.24 * small_height], [.75 * small_height]]) * (scale - 1)
    stable = (x >= valid[0] + .52 * span) & (x <= valid[0] + .90 * span)
    baseline = np.median(displacement[:, stable], axis=1, keepdims=True)
    fold = (np.max(abs(displacement - baseline), axis=0) >= .016 * small_height) & (x <= valid[0] + .49 * span)
    sample = np.arange(width) * (small_width / width)
    return ColumnWarp(
        np.interp(sample, x, offset).astype(np.float32) * (height / small_height),
        np.interp(sample, x, scale).astype(np.float32),
        inverse,
        np.interp(sample, x, fold) >= .5,
    )


def yellow_highlight_mask(image):
    return yellow_mask_from_lab(cv.cvtColor(image, cv.COLOR_BGR2LAB))


def yellow_mask_from_lab(lab):
    return cv.inRange(lab, (95, 0, 145), (255, 129, 255)) != 0


def source_paint_fraction(mask, polygon):
    points = np.rint(polygon).astype(np.int32)
    x, y, width, height = cv.boundingRect(points)
    x0, y0 = max(x, 0), max(y, 0)
    x1, y1 = min(x + width, mask.shape[1]), min(y + height, mask.shape[0])
    if x1 <= x0 or y1 <= y0:
        return 0.
    region = np.zeros((y1 - y0, x1 - x0), np.uint8)
    cv.fillPoly(region, [points - (x0, y0)], 1)
    return float(mask[y0:y1, x0:x1][region != 0].mean()) if region.any() else 0.
