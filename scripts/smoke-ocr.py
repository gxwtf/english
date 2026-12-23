"""Exercise the worker serving this release, including GPU inference and negatives."""
from base64 import b64encode
from hashlib import sha256
from pathlib import Path
from subprocess import check_output
from zipfile import ZipFile
import sys
import time

import cv2
import numpy as np
import requests


def sample(kind):
    image = np.full((300, 720, 3), 250, np.uint8)
    font = cv2.FONT_HERSHEY_SIMPLEX
    x, y = 240, 161
    phrase = kind == 'phrase'
    target = 'at home' if phrase else 'garden'
    (w, h), _ = cv2.getTextSize(target, font, 1.25, 2)
    if kind in ('highlight', 'phrase', 'large-file', 'large-scan'):
        cv2.rectangle(image, (x-4, y-h-5), (x+w+4, y+8), (44, 245, 255), -1)
    for start, word in ((76, 'Stay' if phrase else 'A little'), (x, target), (x+w+32, 'today' if phrase else 'at home')):
        cv2.putText(image, word, (start, y), font, 1.25, (32, 32, 32), 2, cv2.LINE_AA)
    if kind == 'mixed':
        for fraction in (.24, .53, .81):
            level = round(y - h * fraction)
            cv2.line(image, (x+3, level), (x+w-4, level+1), (83, 74, 204), 1, cv2.LINE_AA)
    if kind == 'circle':
        cv2.ellipse(image, (x+w//2, y-h//2), (w//2+8, h//2+17), 1, 0, 360,
                    (82, 70, 209), 2, cv2.LINE_AA)
    if kind == 'frame':
        cv2.rectangle(image, (x-h, y-h-3), (x+w+h, y+3), (72, 64, 202), 2)
    if kind == 'thin-pen':
        for level in (y-19, y-7):
            cv2.line(image, (x+1, level), (x+w-3, level), (72, 64, 202), 1)
    if kind in ('large-file', 'large-scan'):
        size = (2900, 1320) if kind == 'large-file' else (8400, 3500)
        image = cv2.resize(image, size, interpolation=cv2.INTER_CUBIC)
    level = 0 if kind == 'large-file' else 2
    return cv2.imencode('.png', image, [cv2.IMWRITE_PNG_COMPRESSION, level])[1].tobytes()


def check_text(session, url):
    """A page without highlighter must still be readable by material imports."""
    body = {'image': b64encode(sample('control')).decode('ascii')}
    response = session.post(url + '/text', json=body, timeout=10)
    response.raise_for_status()
    result = response.json()
    if (result.get('status') != 'ok' or result.get('text') != 'A little garden at home'
            or len(result.get('lines', ())) != 1 or len(result['lines'][0].get('box', ())) != 4
            or (result.get('width'), result.get('height')) != (720, 300)):
        raise RuntimeError('OCR full-page reading failed')
    blank = cv2.imencode('.png', np.full((180, 500, 3), 255, np.uint8))[1]
    response = session.post(url + '/text', json={'image': b64encode(blank).decode('ascii')}, timeout=10)
    response.raise_for_status()
    empty = response.json()
    if empty.get('status') != 'empty' or empty.get('text') != '' or empty.get('lines') != []:
        raise RuntimeError('OCR blank page should return no text')
    bad = session.post(url + '/text', json={'image': '!'}, timeout=4)
    if bad.status_code != 400 or bad.json().get('status') != 'error':
        raise RuntimeError('Full-page OCR must reject a malformed upload')
    print('OCR text, blank page and malformed input OK')


def check(session, url, bundle, pid):
    deadline = time.monotonic() + 45
    while True:
        try:
            response = session.get(url + '/health', timeout=2)
            response.raise_for_status()
            break
        except requests.RequestException:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.5)
    health = response.json()
    if (health.get('status') != 'ok' or health.get('service') != 'gxenglish-ocr'
            or not health.get('model_ready') or health.get('backend') != 'cuda'
            or health.get('revision') != sha256(bundle.read_bytes()).hexdigest()
            or health.get('pid') != pid):
        raise RuntimeError('OCR is not serving the expected CUDA process and release')
    cases = ['highlight', 'mixed', 'control', 'phrase']
    # gxdeploy also runs the checkout's hook when serving a previous snapshot.
    with ZipFile(bundle) as archive:
        if 'ocr_pen_loops.py' in archive.namelist():
            cases.append('circle')
        if 'ocr_glyph_review.py' in archive.namelist():
            glyph_sha256 = sha256(archive.read('ocr_glyphs.onnx')).hexdigest()
            if health.get('glyph_sha256') != glyph_sha256:
                raise RuntimeError('Glyph reader is not using this release model')
            print(f'OCR glyph model {glyph_sha256[:12]} OK')
            cases.extend(['frame', 'thin-pen'])
        has_text = 'ocr_text.py' in archive.namelist()
    if has_text:
        check_text(session, url)
    for kind in cases:
        mode = 'mixed' if kind in ('mixed', 'circle', 'frame', 'thin-pen') else 'highlight'
        body = dict(image=b64encode(sample(kind)).decode('ascii'), markMode=mode)
        response = session.post(url + '/v2', json=body, timeout=10)
        response.raise_for_status()
        result = response.json()
        words = [item for item in result['words'] if item['decision'] == 'auto']
        expected = {'control': [], 'frame': [], 'phrase': ['at', 'home']}.get(kind, ['garden'])
        if (result['status'] != 'ok' or [item['text'] for item in words] != expected
                or any(len(item['polygon']) != 4 for item in words)):
            raise RuntimeError(f'OCR {kind} assertion failed')
        if kind == 'phrase' and [w['id'] for w in words] not in [p['wordIds'] for p in result['phrases']]:
            raise RuntimeError('OCR phrase grouping failed')
        print(f'OCR {kind} OK ({result["latencyMs"]} ms)')
    bad = session.post(url + '/v2', json={'image': '!'}, timeout=4)
    if bad.status_code != 400 or bad.json().get('status') != 'retake':
        raise RuntimeError('Invalid input should request a new photo')
    rows = check_output(['nvidia-smi', '--query-compute-apps=pid,gpu_uuid',
                         '--format=csv,noheader,nounits'], text=True)
    devices = [line.split(',')[1].strip() for line in rows.splitlines() if line.split(',')[0].strip() == str(pid)]
    if len(devices) != 1:
        raise RuntimeError('Expected a single GPU for the OCR process')
    gpu = check_output(['nvidia-smi', '-i', devices[0], '--query-gpu=name', '--format=csv,noheader'], text=True)
    if gpu.strip() != 'NVIDIA GeForce RTX 4090':
        raise RuntimeError('OCR is on the wrong GPU')
    print(f'OCR pid={pid} {gpu.strip()} revision={health["revision"][:12]}')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--fixture':
        sys.stdout.buffer.write(sample(sys.argv[2]))
        sys.exit(0)
    with requests.Session() as session:
        session.trust_env = False
        pid = int(check_output(['systemctl', 'show', 'gxenglish-ocr.service', '-p', 'MainPID', '--value']))
        check(session, 'http://127.0.0.1:39821', Path('.next/ocr.pyz'), pid)
