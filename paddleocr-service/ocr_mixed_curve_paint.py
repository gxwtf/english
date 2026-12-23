"""Require a broad field of bright dye before accepting a curved highlighter read."""

import numpy as np

from ocr_curved_strokes import crop_curved


def has_broad_curve_paint(lab, ink_band):
    """Measure light, chromatic paint against the adjacent paper in line coordinates."""
    patch = crop_curved(lab, ink_band, 0, .75, .75).astype(np.float32)
    height = patch.shape[0]
    shoulder = np.concatenate((patch[:round(.23 * height)], patch[round(.77 * height):])).reshape(-1, 3)
    # crop_curved pads with an L-only scalar outside the photograph.
    shoulder = shoulder[np.any(shoulder[:, 1:] != 0, axis=1)]
    if not len(shoulder):
        return False
    paper_lightness = np.quantile(shoulder[:, 0], .80)
    paper_chroma = np.median(shoulder[shoulder[:, 0] >= paper_lightness - 12, 1:], axis=0)
    body = patch[round(.30 * height):round(.70 * height)]
    chroma = np.linalg.norm(body[:, :, 1:] - paper_chroma, axis=2)
    paint = (chroma >= 10) & (body[:, :, 0] >= .76 * paper_lightness) & np.any(body[:, :, 1:] != 0, axis=2)
    return (paint.mean() >= .22 and (paint.mean(axis=0) >= .25).mean() >= .52
            and (paint.mean(axis=1) >= .40).mean() >= .20)
