"""Validate word evidence against the original photograph's page boundary."""

import cv2 as cv
import numpy as np


def _edge_continues_beyond_word(patch, position, scale, to_right):
    columns = patch.shape[1]
    center = round(position * (columns - 1))
    search = max(3, round(.24 * scale))
    reach = max(4, round(.23 * scale))
    gap = max(1, round(.09 * scale))
    start, stop = max(reach, center - search), min(columns - reach, center + search + 1)
    direction = 1 if to_right else -1
    for top, bottom in ((3, 14), (66, 77)):
        profile = np.median(patch[top:bottom], axis=0)
        for edge in range(start, stop):
            left = np.median(profile[edge - reach:edge - gap], axis=0)
            right = np.median(profile[edge + gap:edge + reach], axis=0)
            difference = right - left
            if direction * difference[0] >= 42 and np.linalg.norm(difference[1:]) >= 13:
                break
        else:
            return False
    return True


def page_edge_without_paint(lab, polygon, *, sample_word):
    """Find a sustained page edge whose color ends outside the printed word."""
    polygon = np.asarray(polygon, dtype=np.float32)
    if polygon.shape != (4, 2):
        return False
    a, b, c, d = polygon
    horizontal = (b - a + c - d) / 2
    vertical = (d - a + c - b) / 2
    width, height = np.linalg.norm(horizontal), np.linalg.norm(vertical)
    if width < 4 or height < 8:
        return False
    margin = horizontal * (.95 * height / width)
    envelope = np.float32([a - margin - .60 * vertical, b + margin - .60 * vertical,
                           c + margin + .60 * vertical, d - margin + .60 * vertical])
    if np.any(envelope < 0) or np.any(envelope >= np.float32(lab.shape[1::-1])):
        return False
    patch = sample_word(lab, envelope, output_height=56, interpolation=cv.INTER_LINEAR)
    if patch is None:
        return False
    columns = patch.shape[1]
    scale = columns * height / (width + 1.90 * height)
    start, end = round(.95 * scale), columns - round(.95 * scale)
    reach = max(4, round(.22 * scale))
    gap = max(1, round(.10 * scale))
    bands = ((3, 15), (20, 35), (41, 53))
    median = np.stack([np.median(patch[top:bottom], axis=0) for top, bottom in bands])
    context = None
    for boundary in (start, end):
        lower = max(reach, boundary - round(.64 * scale))
        upper = min(columns - reach, boundary + round(.64 * scale) + 1)
        for edge in range(lower, upper):
            left = np.median(median[:, edge - reach:edge - gap], axis=1)
            right = np.median(median[:, edge + gap:edge + reach], axis=1)
            move = right - left
            to_right = move[1, 0] > 0
            light = move[:, 0] if to_right else -move[:, 0]
            if light.min() < 52 or np.linalg.norm(move[:, 1:], axis=1).min() < 15:
                continue
            outside = left if to_right else right
            if np.ptp(outside[:, 0]) > 23 or np.linalg.norm(np.ptp(outside[:, 1:], axis=0)) > 14:
                continue
            # Real paint sits on the brighter paper and differs from paper
            # above and below. Color present only on the dark side is scenery.
            if to_right:
                begin, finish = max(start, edge + reach), end
                inside = right
            else:
                begin, finish = start, min(end, edge - reach)
                inside = left
            if finish - begin < max(3, round(.23 * scale)):
                continue
            body = patch[17:39, begin:finish].astype(np.float32)
            shoulders = np.concatenate((patch[4:14, begin:finish], patch[43:53, begin:finish])).astype(np.float32)
            bright = shoulders[..., 0] >= np.quantile(shoulders[..., 0], .55)
            neutral = np.median(shoulders[bright][:, 1:], axis=0)
            contrast = np.linalg.norm(body[..., 1:] - neutral, axis=2)
            pigment = (contrast >= 15) & (body[..., 0] >= min(inside[0, 0], inside[2, 0]) - 48)
            if pigment.mean() >= .13:
                continue
            # A broad stripe can fill the entire word crop and imitate a
            # material boundary. The edge must persist in both outer bands.
            if context is None:
                delta = .48 * vertical
                wider = envelope + np.float32([-delta, -delta, delta, delta])
                if np.any(wider < 0) or np.any(wider >= np.float32(lab.shape[1::-1])):
                    return False
                context = sample_word(lab, wider, output_height=80, interpolation=cv.INTER_LINEAR)
                if context is None:
                    return False
            context_scale = scale * context.shape[1] / columns
            if _edge_continues_beyond_word(context, edge / (columns - 1), context_scale, to_right):
                return True
    return False


def _at_wide_stroke_end(mask, polygon, direction, *, sample_word):
    a, b, c, d = polygon
    horizontal = (b - a + c - d) / 2
    vertical = (d - a + c - b) / 2
    width, height = np.linalg.norm(horizontal), np.linalg.norm(vertical)
    if height < 7 or not .30 * height <= width <= 1.7 * height:
        return False
    margin = horizontal * (height / width)
    envelope = np.float32([a - margin - 1.22 * vertical, b + margin - 1.22 * vertical,
                           c + margin + 1.22 * vertical, d - margin + 1.22 * vertical])
    patch = sample_word(mask, envelope, output_height=80)
    if patch is None:
        return False
    if direction < 0:
        patch = patch[:, ::-1]
    thickness = patch.sum(axis=0)
    step = (len(thickness) - 1) / (width / height + 2)
    finish = len(thickness) - 1 - step
    anchor = round(finish + .35 * step)
    depth = np.median(thickness[round(finish + .22 * step):round(finish + .90 * step)])
    depth_to_height = depth * 3.44 / patch.shape[0]
    if depth_to_height < 2.0 or thickness[anchor] < .65 * depth:
        return False
    # Follow the single continuous stroke from the neighboring word back
    # to its end. A broad chisel tip extends beyond its central writing band.
    gaps = np.flatnonzero(thickness[:anchor] < .30 * depth)
    if not len(gaps):
        return False
    edge = ((gaps[-1] + 1) / step - 1) * height
    # A genuinely marked narrow glyph can have a clipped outer edge.
    # For such glyphs require the whole painted part to fit within the tip.
    clearance = edge + .20 * depth_to_height * height
    return edge >= .20 * width and clearance >= (width if width < height else .82 * width)


def suppress_wide_brush_tails(image, result, *, color_mask, sample_word, lab=None):
    """Remove a short neighbor only when a broad stroke ends inside its glyphs."""
    rows = {}
    for word in result['words']:
        if word['decision'] == 'auto' and word['lineId'] >= 0 and len(word['polygon']) == 4:
            rows.setdefault(word['lineId'], []).append((word, np.float32(word['polygon'])))
    mask = None
    discarded = set()
    for line in rows.values():
        line.sort(key=lambda item: item[1][:, 0].mean())
        for index, (word, polygon) in enumerate(line):
            if (not 1 <= len(word['text']) <= 2 or not word['text'].isalpha()
                    or word['ocrConfidence'] < .94 or not .27 <= word.get('highlightWidth', 0) <= .83):
                continue
            height = np.linalg.norm((polygon[3] - polygon[0] + polygon[2] - polygon[1]) / 2)
            directions = []
            for offset in (-1, 1):
                if not 0 <= index + offset < len(line):
                    continue
                neighbor, nearby = line[index + offset]
                if (len(neighbor['text']) < 3 or neighbor.get('highlightWidth', 0) < .76
                        or neighbor.get('highlightDensity', 0) < .32):
                    continue
                left, right = (polygon, nearby) if offset > 0 else (nearby, polygon)
                separation = right[[0, 3]].mean(axis=0) - left[[1, 2]].mean(axis=0)
                if -.13 * height <= separation[0] <= .78 * height and abs(separation[1]) <= .57 * height:
                    directions.append(offset)
            if len(directions) == 1:
                if mask is None:
                    mask, _ = color_mask(image, lab=lab)
                if _at_wide_stroke_end(mask, polygon, directions[0], sample_word=sample_word):
                    word.update(decision='reject', marked=False)
                    discarded.add(word['id'])
    if discarded:
        groups = []
        for phrase in result['phrases']:
            run = []
            for word_id in phrase['wordIds']:
                if word_id in discarded:
                    if len(run) >= 2:
                        groups.append({**phrase, 'wordIds': run})
                    run = []
                else:
                    run.append(word_id)
            if len(run) >= 2:
                groups.append({**phrase, 'wordIds': run})
        result['phrases'] = groups
