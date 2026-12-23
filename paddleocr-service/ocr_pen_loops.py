"""Associate red pen loops with print using closed contours and word geometry."""
from dataclasses import dataclass
import math

import cv2 as cv
import numpy as np


@dataclass(frozen=True)
class PenLoop:
    center: np.ndarray
    basis: np.ndarray
    radii: np.ndarray

    def coordinates(self, points):
        return (points - self.center) @ self.basis.T / self.radii


def _oval(contour):
    center, axes, angle = cv.fitEllipse(contour)
    if min(axes) < 9 or not np.isfinite([*center, *axes, angle]).all():
        return None
    theta = math.radians(angle + (90 if axes[1] > axes[0] else 0))
    c, s = math.cos(theta), math.sin(theta)
    if abs(s) > .42 or not 1.12 <= max(axes) / min(axes) <= 14:
        return None
    loop = PenLoop(np.float32(center), np.float32([[c, s], [-s, c]]),
                   np.float32([max(axes), min(axes)]) / 2)
    points = loop.coordinates(contour[:, 0])
    error = np.abs(np.linalg.norm(points, axis=1) - 1)
    median, outer = np.quantile(error, (.5, .85))
    if median > .078 or outer > .145:
        return None
    angles = np.arctan2(points[:, 1], points[:, 0])
    bins = np.histogram(angles[error < .24], bins=36, range=(-math.pi, math.pi))[0]
    if np.count_nonzero(bins) < 30:
        return None
    # A rectangular printed frame can have a low average residual. Its ends
    # stay broad instead of curving back towards the principal axes.
    u, v = np.abs(points.T)
    for ends in (v[u > .87], u[v > .86]):
        if not ends.size or np.quantile(ends, .76) > .60:
            return None
    return loop


def pen_loops(image):
    """Detect hollow rings only. Neither an empty oval nor a red table selects a word."""
    b, g, r = cv.split(image)
    pigment = np.uint8((cv.subtract(r, g) >= 17) & (cv.subtract(r, b) >= 16) & (r >= 60))
    if cv.countNonZero(pigment) < 24:
        return []
    red = cv.morphologyEx(pigment, cv.MORPH_CLOSE, cv.getStructuringElement(cv.MORPH_ELLIPSE, (9, 9)))
    contours, _ = cv.findContours(red, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_NONE)
    loops = []
    examined = 0
    for contour in contours:
        if len(contour) < 24 or len(contour) > 8000:
            continue
        x, y, w, h = cv.boundingRect(contour)
        if h < 12 or not max(18, h) <= w <= 14 * h or h > min(.40 * image.shape[0], 360):
            continue
        examined += 1
        if examined > 512 or len(loops) >= 64:
            break
        loop = _oval(contour)
        if loop is None:
            continue
        yy, xx = np.nonzero(pigment[y:y+h, x:x+w])
        ink = loop.coordinates(np.stack((xx+x, yy+y), axis=1))
        if np.count_nonzero((ink ** 2).sum(axis=1) < .56 ** 2) > .09 * len(ink):
            continue
        loops.append(loop)
    return loops


def _black_print(image, polygon, sample_word):
    patch = sample_word(image, polygon, 36, cv.INTER_LINEAR)
    if patch is None:
        return False
    b, g, r = cv.split(patch)
    light = cv.max(cv.max(b, g), r)
    black = (light < np.percentile(light, 82) - 44) & (cv.subtract(r, cv.min(g, b)) < 36)
    return black.mean() >= .06 and black.any(axis=0).mean() >= .36


def circled_words(image, words, loops, *, sample_word):
    """Select one centered, legible word per loop, independently of crossing strokes."""
    if not loops or not words:
        return {}
    boxes = np.float32([word.polygon for word in words])
    centers = boxes.mean(axis=1)
    selected = {}
    for loop in loops:
        offsets = np.abs(loop.coordinates(centers))
        nearby = np.flatnonzero((offsets[:, 0] < .36) & (offsets[:, 1] < .50))
        for index in sorted(nearby, key=lambda i: float(offsets[i].sum())):
            word = words[index]
            if word.confidence < .88 or sum(ch.isalpha() for ch in word.text) < 2:
                continue
            corners = loop.coordinates(boxes[index])
            width, height = np.ptp(corners, axis=0)
            if not 1.02 <= width <= 2.29 or not .47 <= height <= 2.08:
                continue
            if np.max(np.abs(corners[:, 0])) > 1.30 or not _black_print(image, boxes[index], sample_word):
                continue
            selected[int(index)] = loop
            break
    return selected


def touches_rim(polygon, matched):
    """Identify faint candidate marks produced by the side of a neighboring loop."""
    for loop in matched.values():
        corners = loop.coordinates(polygon)
        x, y = np.abs(corners.mean(axis=0))
        if .74 <= x <= 1.45 and y <= .80 and np.min(np.abs(corners[:, 0])) <= 1.06:
            return True
    return False


def _crossed_gap(gray, edge):
    """The loop should pass through a conspicuous space between two ink runs."""
    height, width = gray.shape
    _, ink = cv.threshold(gray, 0, 1, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    gaps = np.flatnonzero(np.diff(np.r_[False, ink[4:-4].sum(axis=0) <= 1, False])).reshape(-1, 2)
    candidates = [(lo + hi) // 2 for lo, hi in gaps
                  if hi - lo >= .18 * height and min(lo, width - hi) >= .52 * height
                  and lo - .18 * height <= edge * width <= hi + .18 * height]
    return candidates[0] if len(candidates) == 1 else None


def split_circled_words(gray, words, loops, *, sample_word, engine, lock, punctuation):
    """Separate words joined across a loop if both printed halves reproduce the line."""
    from ocr_word_seams import apply_splits

    proposals, crops = [], []
    for index, word in enumerate(words):
        if not (5 <= len(word.text) <= 24 and word.text.isalpha() and word.confidence >= .85):
            continue
        for loop in loops:
            corners = loop.coordinates(word.polygon)
            if abs(corners[:, 1].mean()) > .43:
                continue
            left, right = corners[[0, 3], 0].mean(), corners[[1, 2], 0].mean()
            if not (left * right < 0 and .51 < min(abs(left), abs(right)) <= 1.17
                    and max(abs(left), abs(right)) >= 1.65):
                continue
            edge = (np.sign(left + right) - left) / (right - left)
            patch = sample_word(gray, word.polygon, 48, cv.INTER_CUBIC)
            if patch is None:
                continue
            cut = _crossed_gap(patch, edge)
            if cut is None:
                continue
            proposals.append((index, cut / patch.shape[1]))
            for part in (patch[:, :cut], patch[:, cut:]):
                padded = cv.copyMakeBorder(part, 4, 4, 5, 5, cv.BORDER_CONSTANT, value=245)
                crops.append(cv.cvtColor(padded, cv.COLOR_GRAY2BGR))
            break
        if len(proposals) >= 12:
            break
    apply_splits(words, proposals, crops, engine=engine, lock=lock, punctuation=punctuation)
