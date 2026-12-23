"""Separate highlighter pigment covering printed letters from a stroke on another line."""
import cv2 as cv
import numpy as np


_MARKER_HUE = np.zeros(256, np.uint8)
_MARKER_HUE[20:40] = 1
_MARKER_HUE[42:88] = 2
_MARKER_HUE[143:177] = 3


def marker_color(pixels):
    """Label bright highlighter families. Keep red rules and neutral paper out of the mask."""
    hsv = cv.cvtColor(pixels, cv.COLOR_BGR2HSV)
    vivid = cv.inRange(hsv, (20, 55, 116), (176, 255, 255))
    classes = cv.LUT(cv.extractChannel(hsv, 0), _MARKER_HUE)
    classes &= vivid
    pink = classes == 3
    if pink.any():
        blue = cv.subtract(cv.extractChannel(pixels, 0), cv.extractChannel(pixels, 1))
        classes[pink & (blue < 8)] = 0
    return classes


def broad_marker(patch):
    """Find one pigment family extending across both the width and height of the ink."""
    if patch is None or min(patch.shape[:2]) < 5:
        return False
    colors = marker_color(patch)
    dominant = np.bincount(colors.ravel(), minlength=4)[1:].argmax() + 1
    paint = colors == dominant
    return (paint.mean() >= .40 and (paint.mean(axis=0) >= .25).mean() >= .62
            and (paint.mean(axis=1) >= .24).mean() >= .79)


def _spill_direction(image, polygon, sample_word, *, pending=False):
    """Locate the outside source of pigment that stops inside a printed row."""
    a, b, c, d = polygon
    down = (d - a + c - b) / 2
    if np.linalg.norm(down) < 7:
        return None
    extent = np.float32([a - down, b - down, c + down, d + down])
    patch = sample_word(image, extent, output_height=120, interpolation=cv.INTER_LINEAR)
    if patch is None:
        return None
    colors = marker_color(patch)
    label = int(np.bincount(colors[40:80].ravel(), minlength=4)[1:].argmax() + 1)
    paint = cv.medianBlur(np.uint8(colors == label), 3)
    gray = patch.max(axis=2)
    dark = gray < .61 * np.quantile(gray, .82)
    for direction in (-1, 1):
        rows = paint if direction < 0 else paint[::-1]
        body = dark[40:80] if direction < 0 else dark[40:80][::-1]
        # Require an uninterrupted broad tail entering *from* the other row
        # and a clear far side. A second line painted in its own right has
        # pigment through the lower part of the glyphs as well.
        profile = rows.mean(axis=1)
        if (profile[16:40].mean() < (.36 if pending else .52)
                or profile[40:50].mean() < (.21 if pending else .34)
                or profile[69:80].mean() > .12 or profile[82:102].mean() > .11):
            continue
        if (profile[19:47] >= (.20 if pending else .34)).mean() < .77:
            continue
        ink = body.mean(axis=1)
        if ink.sum() < 1.5 or ink[21:].sum() < (.25 if pending else .36) * ink.sum():
            continue
        last = np.flatnonzero(profile[40:80] >= .23)
        if not last.size or last[-1] > 27:
            continue
        if ink[last[-1] + 1:].sum() >= (.25 if pending else .34) * ink.sum():
            return direction, label
    return None


def verify_row_support(image, result, *, sample_word):
    """Look for cross-row artifacts when another word accounts for the paint."""
    from ocr_curved_strokes import _overlap

    candidates = [w for w in result['words'] if w['decision'] == 'auto'
                  and w.get('markKind') == 'highlight' and len(w['polygon']) == 4]
    if len(candidates) < 2:
        return
    # Independently recovered strips have no source text line.
    recovered = {w['id'] for w in candidates if w.get('lineId', 0) < 0 and w.get('highlightDensity', 0.) >= .47}
    rejected = set()
    for word in candidates:
        narrow = len(word['text']) <= 2 and word.get('highlightDensity', 1.) <= .34
        if not narrow and (len(recovered) < 2 or word['id'] in recovered):
            continue
        box = np.float32(word['polygon'])
        a, b, c, d = box
        down, along = (d-a+c-b)/2, (b-a+c-d)/2
        height = np.linalg.norm(down)
        if height < 8:
            continue
        patch = sample_word(image, box, 48, cv.INTER_LINEAR)
        if patch is None:
            continue
        paint = marker_color(patch) != 0
        if narrow and np.linalg.norm(along) < .95*height and .09 <= paint.mean() <= .34:
            # The small detection spans two separate lines. Its pigment is
            # confined to one end, in the row of a complete printed word.
            upper, lower = paint[:18].mean(), paint[-18:].mean()
            if min(upper, lower) <= .07 and max(upper, lower) >= .32:
                for other in candidates:
                    if (len(other['text']) < 3 or other['ocrConfidence'] < .94
                            or other.get('highlightDensity', 0) < .37):
                        continue
                    q, r, s, t = np.float32(other['polygon'])
                    if (height >= 1.9*np.linalg.norm(t-q+s-r)/2
                            and _overlap(box, other['polygon'])[1] >= .18):
                        rejected.add(word['id'])
                        break
        if len(recovered) >= 2 and not paint.any():
            # The paper tint can be mistaken for a continuation into the
            # next line. Require a colorless body and a painted near edge.
            hsv = cv.cvtColor(patch, cv.COLOR_BGR2HSV)
            if np.quantile(hsv[:, :, 1], .85) > 39:
                continue
            region = np.float32([a-down, b-down, c+down, d+down])
            extended = sample_word(image, region, 96, cv.INTER_LINEAR)
            if extended is not None:
                local = marker_color(extended) > 0
                if max(local[:32].mean(), local[64:].mean()) >= .30 and local[32:64].mean() < .02:
                    rejected.add(word['id'])
    if rejected:
        for word in candidates:
            if word['id'] in rejected:
                word.update(decision='reject', marked=False)
        result['phrases'] = [p for p in result['phrases'] if rejected.isdisjoint(p['wordIds'])]


def suppress_line_tails(image, result, *, sample_word):
    """A weak off-center word must also align with an independently marked neighbor."""
    candidates = [w for w in result['words'] if w['decision'] in ('auto', 'confirm') and len(w['polygon']) == 4]
    if len(candidates) < 2:
        return
    rejected = set()
    for word in candidates:
        pending = word['decision'] == 'confirm'
        if (word.get('highlightDensity', 1.) > (.30 if pending else .64)
                or word.get('highlightWidth', 0.) < (.30 if pending else .38)
                or word.get('markKind') != 'highlight'):
            continue
        polygon = np.float32(word['polygon'])
        a, b, c, d = polygon
        along, down = (b - a + c - d) / 2, (d - a + c - b) / 2
        width, height = np.linalg.norm(along), np.linalg.norm(down)
        if height < 7 or width < .55 * height:
            continue
        along, down = along / width, down / height
        center = polygon.mean(axis=0)
        offset = None
        for neighbor in candidates:
            if (word is neighbor or neighbor['decision'] != 'auto' or neighbor['ocrConfidence'] < .90
                    or neighbor.get('highlightDensity', 0.) < .48
                    or neighbor.get('highlightWidth', 0.) < .73):
                continue
            other = np.float32(neighbor['polygon'])
            delta = other.mean(axis=0) - center
            distance = delta @ down
            if not 1.05 * height <= abs(distance) <= 3.3 * height:
                continue
            projection = (other - center) @ along
            if min(.5 * width, projection.max()) - max(-.5 * width, projection.min()) < (.32 if pending else .41) * width:
                continue
            if offset is None:
                offset = _spill_direction(image, polygon, sample_word, pending=pending)
                if not offset:
                    break
            direction, label = offset
            if direction * distance <= 0:
                continue
            sample = sample_word(image, other, interpolation=cv.INTER_LINEAR)
            if sample is not None and (marker_color(sample) == label).mean() >= .36:
                word.update(decision='reject', marked=False)
                rejected.add(word['id'])
                break
    if rejected:
        kept = []
        for phrase in result['phrases']:
            members = []
            for key in phrase['wordIds']:
                if key not in rejected:
                    members.append(key)
                    continue
                if len(members) > 1:
                    kept.append({**phrase, 'wordIds': members})
                members = []
            if len(members) > 1:
                kept.append({**phrase, 'wordIds': members})
        result['phrases'] = kept
        if result['status'] == 'partial' and not any(w['decision'] == 'confirm' for w in result['words']):
            result['status'] = 'ok'
