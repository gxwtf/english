"""Find thin printed color bands aligned with typeset rows."""

import cv2
import numpy as np


def _fitted_quad(contour, height):
    hull = cv2.convexHull(contour)
    if cv2.contourArea(contour) < 0.85 * cv2.contourArea(hull):
        return None
    quad = cv2.approxPolyDP(hull, max(1.4, 0.17 * height), True).reshape(-1, 2)
    if len(quad) != 4:
        return None

    # A fitted hull alone misses rough inward edges. Check the color boundary
    # against all sides, in units of the nearby text height.
    points = contour.reshape(-1, 2).astype(np.float32)
    edges = np.roll(quad, -1, axis=0) - quad
    offsets = points[:, None, :] - quad[None, :, :]
    edge_lengths = np.linalg.norm(edges, axis=1)
    if min(edge_lengths) < 1:
        return None
    distances = np.abs(offsets[..., 0] * edges[:, 1] - offsets[..., 1] * edges[:, 0]) / edge_lengths
    if np.quantile(distances.min(axis=1), 0.83) > max(1.8, 0.15 * height):
        return None
    return quad


def _alternating_bands(lab, quad, typical):
    # Resolve adjacent printed bands that the binary chroma mask joins.
    left, right = np.split(quad[np.argsort(quad[:, 0])], 2)
    top_left, bottom_left = left[np.argsort(left[:, 1])]
    top_right, bottom_right = right[np.argsort(right[:, 1])]
    ordered = np.float32([top_left, top_right, bottom_right, bottom_left])
    height = round((np.linalg.norm(bottom_left - top_left) + np.linalg.norm(bottom_right - top_right)) / 2)
    target = np.float32([[0, 0], [95, 0], [95, height - 1], [0, height - 1]])
    matrix = cv2.getPerspectiveTransform(ordered, target)
    strip = cv2.warpPerspective(lab, matrix, (96, height), flags=cv2.INTER_LINEAR)[:, 8:-8]
    sections = strip.reshape(height, 8, 10, 3)
    bright = np.argsort(sections[:, :, :, 0], axis=2)[:, :, 5:, None]
    paper = np.median(np.take_along_axis(sections, bright, axis=2)[:, :, :, 1:], axis=2)
    margin = max(2, round(0.25 * typical))
    # Short paper-colored gaps between bands are not independent stripes.
    padded = np.pad(paper, ((margin, margin), (0, 0), (0, 0)), mode='edge')
    windows = np.lib.stride_tricks.sliding_window_view(padded, 2 * margin + 1, axis=0)
    paper = np.median(windows, axis=-1)
    profile = np.median(paper, axis=1)
    differences = np.linalg.norm(profile[2 * margin:] - profile[:-2 * margin], axis=1)
    boundaries = [0, height - 1]
    steps = np.flatnonzero(np.diff(np.r_[False, differences >= 2.7, False])).reshape(-1, 2)
    for start, stop in steps:
        if stop - start > 0.9 * typical:
            continue
        center = round(np.average(np.arange(start, stop), weights=differences[start:stop])) + margin
        if min(abs(center - boundary) for boundary in boundaries) < 0.72 * typical:
            continue
        direction = profile[center + margin] - profile[center - margin]
        change = paper[center + margin] - paper[center - margin]
        if np.sum(change @ direction >= 0.45 * (direction @ direction)) >= 5:
            boundaries.append(center)

    if len(boundaries) < 3:
        return []
    boundaries.sort()
    centers = [np.median(profile[lo + (hi - lo) // 4:hi - (hi - lo) // 4 + 1], axis=0)
               for lo, hi in zip(boundaries, boundaries[1:])]
    bands = set()
    count = min(3, len(centers))
    for index in range(len(centers) - count + 1):
        thickness = np.diff(boundaries[index:index + count + 1])
        if min(thickness) < 0.9 * typical or max(thickness) > 2.85 * typical or np.ptp(thickness) > 0.63 * typical:
            continue
        first, second = centers[index:index + 2]
        contrast = np.linalg.norm(first - second)
        if count == 2:
            if contrast >= 6:
                bands.update(range(index, index + count))
            continue
        third = centers[index + 2]
        contrast = min(contrast, np.linalg.norm(third - second))
        if contrast >= 3.25 and np.linalg.norm(first - third) <= max(3, 0.45 * contrast):
            bands.update(range(index, index + count))

    inverse = np.linalg.inv(matrix)
    return [cv2.perspectiveTransform(np.float32([[[0, boundaries[i]], [95, boundaries[i]],
                                                  [95, boundaries[i + 1]], [0, boundaries[i + 1]]]]), inverse)[0]
            for i in sorted(bands)]


def _row_plate(lab, mask, row, height, *, reference=None):
    """Locate both sharp edges of a color field even if its mask is broken."""
    top_left, top_right, bottom_right, bottom_left = row
    along = (top_right - top_left + bottom_right - bottom_left) / 2
    across = (bottom_left - top_left + bottom_right - top_right) / 2
    line_width = np.linalg.norm(along)
    end_pad = along * (1.55 * height / line_width)
    row_pad = across * 1.03
    extended = np.float32([top_left - end_pad - row_pad, top_right + end_pad - row_pad,
                           bottom_right + end_pad + row_pad, bottom_left - end_pad + row_pad])
    target = np.float32([[0, 0], [127, 0], [127, 47], [0, 47]])
    matrix = cv2.getPerspectiveTransform(extended, target)
    right_limit = 127 * (line_width + 0.65 * height) / (line_width + 3.1 * height)
    colors = cv2.warpPerspective(mask, matrix, (128, 48), flags=cv2.INTER_NEAREST)
    minimum_coverage = 0.36 if reference is not None else 0.83
    coverage = np.mean(colors[16:32, 14:114].mean(axis=0) > 0.28)
    if coverage < minimum_coverage:
        return None

    band = cv2.warpPerspective(lab, matrix, (128, 48), flags=cv2.INTER_LINEAR)
    sections = band[:, 16:112].reshape(48, 8, 12, 3)
    bright = np.argsort(sections[:, :, :, 0], axis=2)[:, :, 6:, None]
    paper = np.median(np.take_along_axis(sections, bright, axis=2)[:, :, :, 1:], axis=2)
    center = np.median(paper[20:28], axis=0)
    minimum_sections = 7
    interior_tolerance = 2.8
    minimum_contrast = 5.0
    if reference is not None:
        clean_paper, adjacent_pigment = reference
        pigment = np.median(center, axis=0) - clean_paper
        size = np.linalg.norm(pigment)
        adjacent_size = np.linalg.norm(adjacent_pigment)
        if (size < 4.5 or not 0.30 * adjacent_size <= size <= 2.1 * adjacent_size
                or pigment @ adjacent_pigment < 0.87 * size * adjacent_size):
            return None
        minimum_sections = 6
        interior_tolerance = 3.5
        minimum_contrast = 3.0 if coverage >= 0.9 else 3.5
    difference = np.linalg.norm(paper - center, axis=2)
    interior = np.count_nonzero(difference <= interior_tolerance, axis=1) >= minimum_sections
    # A glyph or JPEG fringe can interrupt a flat color for a single sample
    # row. The two independent edge checks still bracket the joined field.
    interior[1:-1] |= interior[:-2] & interior[2:]
    breaks = np.flatnonzero(np.diff(np.r_[False, interior, False])).reshape(-1, 2)
    for top, bottom in breaks:
        if not 5 <= top <= 23 or not 25 <= bottom <= 43 or not 8 <= bottom - top <= 39:
            continue
        lower = np.median(paper[bottom + 1:bottom + 5], axis=0)
        upper = np.median(paper[top - 4:top - 1], axis=0)
        edge_distance = np.minimum(np.linalg.norm(lower - center, axis=1), np.linalg.norm(upper - center, axis=1))
        if np.count_nonzero(edge_distance >= minimum_contrast) < minimum_sections:
            continue

        # Estimate the leading and trailing boundaries from the stable core.
        # Bright samples avoid mistaking glyph edges for changes in paper.
        # Keep enough vertical samples to see the color beside tall glyphs
        # when the rectified stripe has only a few pixels of depth.
        inset = min(2, (bottom - top - 8) // 2)
        core = band[top + inset:bottom - inset]
        intensity = core[:, :, 0]
        light = np.argsort(intensity, axis=0)[len(core) // 2:, :, None]
        column_color = np.median(np.take_along_axis(core, light, axis=0)[:, :, 1:], axis=0)
        columns = np.linalg.norm(column_color - np.median(center, axis=0), axis=1) <= 4.0
        left, right = np.flatnonzero(columns)[[0, -1]] if columns.any() else (128, 0)
        left_limit = max(23, min(32, 127 * 3.55 * height / (line_width + 3.1 * height)))
        # Dark glyphs can interrupt the interior of a fully bracketed stripe.
        minimum_width_support = 0.68 if coverage >= 0.9 and np.all(edge_distance >= 5.0) else 0.82
        if (left < 1 or right > 126 or left > left_limit or right < right_limit
                or np.mean(columns[left:right + 1]) < minimum_width_support):
            continue
        found = np.float32([[[left, top], [right, top], [right, bottom - 1], [left, bottom - 1]]])
        return np.rint(cv2.perspectiveTransform(found, np.linalg.inv(matrix))[0]).astype(np.int32)
    return None


def _find_companion_bands(lab, mask, rows, heights, bounds, typical):
    """Use confirmed stripe colors to recover fragmented neighboring rows."""
    if not bounds:
        return []
    pixels = lab[::20, ::20].reshape(-1, 3)
    paper = np.median(pixels[pixels[:, 0] >= np.quantile(pixels[:, 0], 0.69), 1:], axis=0)
    anchors = []
    for quad in bounds:
        x, y = np.rint(quad.mean(axis=0)).astype(int)
        left, _, width, _ = cv2.boundingRect(quad)
        crop = lab[max(0, y - 5):y + 6, max(0, x - 18):x + 19].reshape(-1, 3)
        if not len(crop):
            continue
        bright = crop[crop[:, 0] >= np.quantile(crop[:, 0], 0.64)]
        pigment = np.median(bright[:, 1:], axis=0) - paper
        if np.linalg.norm(pigment) >= 5:
            anchors.append((left, y, width, pigment))
    companions = []
    for row, height in zip(rows, heights):
        if not 0.65 * typical <= height <= 1.8 * typical:
            continue
        x, _, width, _ = cv2.boundingRect(row)
        point = tuple(row.mean(axis=0))
        if any(cv2.pointPolygonTest(quad, point, False) >= 0 for quad in bounds):
            continue
        nearby = [(abs(point[1] - y), pigment) for left, y, span, pigment in anchors
                  if abs(left - x) <= 0.9 * typical and 0.66 <= width / span <= 1.52
                  and 0.95 * typical < abs(point[1] - y) <= 3.5 * typical]
        if not nearby:
            continue
        nearest = min(nearby, key=lambda item: item[0])[1]
        plate = _row_plate(lab, mask, row, height, reference=(paper, nearest))
        if plate is not None:
            companions.append(plate)
    return companions


def _straight_band_edges(mask, quad, depth):
    """Check both long edges independently of the OCR line endpoints."""
    left, right = np.split(quad[np.argsort(quad[:, 0])], 2)
    top_left, bottom_left = left[np.argsort(left[:, 1])]
    top_right, bottom_right = right[np.argsort(right[:, 1])]
    height = max(12, round(depth))
    target = np.float32([[0, 0], [95, 0], [95, height - 1], [0, height - 1]])
    matrix = cv2.getPerspectiveTransform(np.float32([top_left, top_right, bottom_right, bottom_left]), target)
    strip = cv2.warpPerspective(mask, matrix, (96, height), flags=cv2.INTER_NEAREST)
    occupied = strip[:, 8:-8].reshape(height, 8, 10).mean(axis=2) >= 0.65
    valid = occupied.sum(axis=0) >= 0.72 * height
    if np.count_nonzero(valid) < 7:
        return False
    top = np.argmax(occupied[:, valid], axis=0)
    bottom = np.argmax(occupied[::-1, valid], axis=0)
    return np.ptp(top) <= 2 and np.ptp(bottom) <= 2


def _ends_follow_text(light, quad, typical):
    """A single fluorescent stroke can closely hug both ends of a text line."""
    left, right = np.split(quad[np.argsort(quad[:, 0])], 2)
    top_left, bottom_left = left[np.argsort(left[:, 1])]
    top_right, bottom_right = right[np.argsort(right[:, 1])]
    width = round((np.linalg.norm(top_right - top_left) + np.linalg.norm(bottom_right - bottom_left)) / 2)
    depth = round((np.linalg.norm(bottom_left - top_left) + np.linalg.norm(bottom_right - top_right)) / 2)
    if not 8 <= depth <= 1.45 * typical or width < 2 * depth:
        return False
    source = np.float32([top_left, top_right, bottom_right, bottom_left])
    target = np.float32([[0, 0], [width - 1, 0], [width - 1, depth - 1], [0, depth - 1]])
    matrix = cv2.getPerspectiveTransform(source, target)
    strip = cv2.warpPerspective(light, matrix, (width, depth), flags=cv2.INTER_LINEAR)
    dark = strip < min(155, np.median(strip) - 45)
    # A thin printed rule alone does not carry the vertical ink of a letter.
    ink_columns = np.flatnonzero(dark.sum(axis=0) >= max(2, round(0.11 * depth)))
    if not len(ink_columns):
        return False
    margin = 0.20 * depth
    return ink_columns[0] < margin and width - 1 - ink_columns[-1] < margin


def printed_row_bounds(mask, boxes, typical, image=None, *, lab=None) -> list[np.ndarray]:
    """Return color-band quadrilaterals supported by a nearly full text row."""
    if typical < 3 or not len(boxes):
        return []

    rows = np.asarray(boxes, np.float32)
    horizontal = (rows[:, 1] - rows[:, 0] + rows[:, 2] - rows[:, 3]) / 2
    widths = np.linalg.norm(horizontal, axis=1)
    full_width = widths >= 6 * typical
    rows = rows[full_width]
    if not len(rows):
        return []
    axes = horizontal[full_width] / widths[full_width, None]
    normals = np.column_stack((-axes[:, 1], axes[:, 0]))
    centers = rows.mean(axis=1)
    row_x = np.einsum('nki,ni->nk', rows - centers[:, None, :], axes)
    row_widths = np.ptp(row_x, axis=1)
    row_heights = np.ptp(np.einsum('nki,ni->nk', rows - centers[:, None, :], normals), axis=1)

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    bounds = []
    for contour in contours:
        _, _, width, height = cv2.boundingRect(contour)
        if width < 7 * typical or height < 0.55 * typical or cv2.contourArea(contour) < 3.5 * typical**2:
            continue
        rectangle = cv2.minAreaRect(contour)
        depth, span = sorted(rectangle[1])
        if not 0.58 * typical <= depth <= 14 * typical:
            continue
        quad = _fitted_quad(contour, depth)
        fill = cv2.contourArea(contour) / (depth * span)
        rect_bounds = cv2.boxPoints(rectangle)
        candidates = []
        if image is not None and depth >= 1.6 * typical and span >= 13 * typical and fill >= 0.67:
            if lab is None:
                lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
            candidates = _alternating_bands(lab, rect_bounds if quad is None else quad, typical)
        if not candidates and depth <= 2.9 * typical:
            if quad is not None:
                candidates = [quad]
            elif fill >= 0.82 and span >= 8 * typical:
                # A nearly filled rectangle can have a few ragged JPEG edge
                # pixels while its row anchors still identify the plate.
                candidates = [rect_bounds]

        matched = []
        for band in candidates:
            offsets = band[None, :, :] - centers[:, None, :]
            x = np.einsum('nki,ni->nk', offsets, axes)
            y = np.einsum('nki,ni->nk', offsets, normals)
            left, right = x.min(axis=1), x.max(axis=1)
            top, bottom = y.min(axis=1), y.max(axis=1)
            overlap = np.minimum(right, row_x.max(axis=1)) - np.maximum(left, row_x.min(axis=1))
            edges = np.roll(band, -1, axis=0) - band
            long_edges = np.argsort(np.linalg.norm(edges, axis=1))[-2:]
            axis_error = np.abs(normals @ (edges[long_edges] / np.linalg.norm(edges[long_edges], axis=1)[:, None]).T)
            lead = left - row_x.min(axis=1)
            trail = row_x.max(axis=1) - right
            covers_row = ((overlap >= 0.85 * row_widths)
                          & (top <= -0.22 * row_heights) & (bottom >= 0.22 * row_heights)
                          & (bottom - top <= 2.9 * row_heights) & (axis_error.max(axis=1) <= 0.075))
            aligned = covers_row & (np.abs(lead) <= 1.30 * row_heights) & (trail <= 0.90 * row_heights)
            if len(candidates) == 1 and fill >= 0.90 and not np.any(aligned):
                # Some printed cells omit a short terminal fragment on the
                # same typeset line. Require a tight opposite anchor and both
                # straight field edges before accepting an inset endpoint.
                inset = (((lead > 0) & (lead <= 1.9 * row_heights) & (np.abs(trail) <= 0.75 * row_heights))
                         | ((trail > 0) & (trail <= 1.75 * row_heights) & (np.abs(lead) <= 0.7 * row_heights)))
                partial = covers_row & inset & (overlap >= 0.91 * row_widths) & (axis_error.max(axis=1) <= 0.055)
                if np.any(partial) and _straight_band_edges(mask, band, depth):
                    aligned |= partial
            if np.any(aligned):
                matched.append(np.rint(band).astype(np.int32))
        if len(candidates) == 1 or len(matched) >= min(3, len(candidates)):
            bounds.extend(matched)
    if image is not None:
        if lab is None:
            lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
        for row, width, height in zip(rows, row_widths, row_heights):
            if width < 10 * height or height < 0.7 * typical or height > 1.8 * typical:
                continue
            point = tuple(row.mean(axis=0))
            if any(cv2.pointPolygonTest(poly, point, False) >= 0 for poly in bounds):
                continue
            plate = _row_plate(lab, mask, row, height)
            if plate is not None:
                bounds.append(plate)
        bounds.extend(_find_companion_bands(lab, mask, rows, row_heights, bounds, typical))
        if len(bounds) == 1 and _ends_follow_text(lab[:, :, 0], bounds[0], typical):
            return []
    return bounds
