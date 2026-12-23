"""Merge dewarped readings in the coordinate system of the supplied photograph."""

import cv2 as cv
import numpy as np

from ocr_curved_strokes import _overlap, merge_curved_read


def _subdivide(polygon):
    contour = np.float32(polygon)
    if len(contour) > 4:
        return contour
    end = np.roll(contour, -1, axis=0)
    steps = np.linspace(0, 1, 8, endpoint=False, dtype=np.float32)
    return (contour[:, None, :] + (end - contour)[:, None, :] * steps[None, :, None]).reshape(-1, 2)


def _visible_phrases(groups, words):
    shown = {word['id'] for word in words if word['decision'] == 'auto'}
    return [group for group in groups if all(word_id in shown for word_id in group['wordIds'])]


def _joined_original_fragments(words, text, polygon, mask, surface_fraction):
    if len(text) < 5 or not text.isalpha():
        return ()
    fragments = [word for word in words if word['decision'] == 'auto' and len(word['text']) >= 2
                 and _overlap(polygon, word['polygon'])[1] >= .57]
    if len(fragments) != 2 or fragments[0]['lineId'] != fragments[1]['lineId']:
        return ()
    fragments.sort(key=lambda word: min(point[0] for point in word['polygon']))
    left, right = fragments
    if left['text'] + right['text'] != text:
        return ()
    a, b = (np.float32(word['polygon']) for word in fragments)
    if a.shape != (4, 2) or b.shape != (4, 2):
        return ()
    gap = ((b[0] + b[3]) - (a[1] + a[2])) / 2
    advance = np.ptp(np.asarray(polygon)[:, 0]) / len(text)
    if gap[0] < -0.20 * advance or np.linalg.norm(gap) > .68 * advance:
        return ()
    seam = np.float32([a[1], b[0], b[3], a[2]])
    if gap[0] > 2 and surface_fraction(mask, seam) < .40:
        return ()
    return left['id'], right['id']


def merge_rectified_page(original, flattened, warp, source_mask, surface_fraction):
    """Keep words from the photograph and recover the parts straightened by the warp."""
    words = [word for word in original['words'] if not warp.in_fold(word['polygon'])]
    width, height = original['width'], original['height']
    projected = []
    for number, word in enumerate(flattened['words']):
        if word['decision'] != 'auto' or word['ocrConfidence'] < .88:
            continue
        polygon = warp.to_original(_subdivide(word['polygon']))
        polygon = np.clip(polygon, 0, [width - 1, height - 1]).round(2)
        if surface_fraction(source_mask, polygon) < .24:
            continue
        outline = polygon.tolist()
        available = words
        if not warp.in_fold(polygon):
            if word['ocrConfidence'] < .96:
                continue
            fragments = _joined_original_fragments(words, word['text'], outline, source_mask, surface_fraction)
            if not fragments:
                continue
            available = [item for item in words if item['id'] not in fragments]
        revised = merge_curved_read(available, outline, word['text'], word['ocrConfidence'], 3, 2000 + number)
        if revised is available and available is not words:
            continue
        words = revised
        projected.append((word['id'], word['text'], outline))
    original['words'] = words

    # Carry groups from the flattened reading when every word remains visible
    # after association with the original photograph.
    ids = {}
    for word_id, text, polygon in projected:
        candidates = [(_overlap(polygon, word['polygon'])[0], word['id']) for word in words
                      if word['decision'] == 'auto' and word['text'] == text]
        overlap, current_id = max(candidates, default=(0.0, ''))
        if overlap > .30:
            ids[word_id] = current_id
    phrases = _visible_phrases(original['phrases'], words)
    dedup = {tuple(group['wordIds']) for group in phrases}
    for group in flattened['phrases']:
        mapped = tuple(ids.get(word_id) for word_id in group['wordIds'])
        if all(mapped) and len(set(mapped)) == len(mapped) and mapped not in dedup:
            phrases.append({'wordIds': list(mapped)})
            dedup.add(mapped)
    original['phrases'] = phrases
    if any(word['decision'] == 'confirm' for word in words):
        original['status'] = 'partial'
    elif original['status'] != 'retake' or any(word['decision'] == 'auto' for word in words):
        original['status'] = 'ok'
    return original


def merge_rectified_strips(occurrences, proposals, original_polygon, *, votes, start_index=1000):
    for i, (_, text, confidence, polygon, covered, density) in enumerate(proposals):
        projected = original_polygon(polygon)
        revised = merge_curved_read(occurrences, projected, text, confidence, votes, start_index + i)
        if revised is occurrences:
            continue
        for word in revised:
            if word['polygon'] is projected:
                word.update(highlightWidth=round(covered, 4), highlightDensity=round(density, 4))
                break
        occurrences = revised
    return occurrences


def filter_source_edges(image, result, *, sample_word, lab=None):
    from ocr_source_word_geometry import page_edge_without_paint

    candidates = [word for word in result['words'] if word['decision'] != 'reject']
    if not candidates:
        return
    if lab is None:
        lab = cv.cvtColor(image, cv.COLOR_BGR2LAB)
    rejected = False
    for word in candidates:
        if page_edge_without_paint(lab, word['polygon'], sample_word=sample_word):
            word.update(decision='reject', marked=False)
            rejected = True
    if rejected:
        result['phrases'] = _visible_phrases(result['phrases'], result['words'])
        if result['status'] == 'partial' and all(word['decision'] != 'confirm' for word in candidates):
            result['status'] = 'ok'
