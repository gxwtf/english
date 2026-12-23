"""Exercise the worker serving this release, including GPU inference and negatives."""
from base64 import b64encode
from hashlib import sha256
from pathlib import Path
from subprocess import check_output
import time

import cv2
import numpy as np
import requests


def sample(kind):
    image = np.full((300, 720, 3), 250, np.uint8)
    font = cv2.FONT_HERSHEY_SIMPLEX
    x, y = 240, 161
    (w, h), _ = cv2.getTextSize('garden', font, 1.25, 2)
    if kind == 'highlight':
        cv2.rectangle(image, (x-4, y-h-5), (x+w+4, y+8), (44, 245, 255), -1)
    for start, word in ((76, 'A little'), (x, 'garden'), (x+w+32, 'at home')):
        cv2.putText(image, word, (start, y), font, 1.25, (32, 32, 32), 2, cv2.LINE_AA)
    if kind == 'mixed':
        for fraction in (.24, .53, .81):
            level = round(y - h * fraction)
            cv2.line(image, (x+3, level), (x+w-4, level+1), (83, 74, 204), 1, cv2.LINE_AA)
    return b64encode(cv2.imencode('.png', image)[1]).decode('ascii')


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
    for kind in ('highlight', 'mixed', 'control'):
        body = dict(image=sample(kind), markMode='mixed' if kind == 'mixed' else 'highlight')
        response = session.post(url + '/v2', json=body, timeout=10)
        response.raise_for_status()
        result = response.json()
        words = [item for item in result['words'] if item['decision'] == 'auto']
        expected = [] if kind == 'control' else ['garden']
        if (result['status'] != 'ok' or [item['text'] for item in words] != expected
                or any(len(item['polygon']) != 4 for item in words)):
            raise RuntimeError(f'OCR {kind} assertion failed')
        print(f'OCR {kind} OK ({result["latencyMs"]} ms)')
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
    with requests.Session() as session:
        session.trust_env = False
        pid = int(check_output(['systemctl', 'show', 'gxenglish-ocr.service', '-p', 'MainPID', '--value']))
        check(session, 'http://127.0.0.1:39821', Path('.next/ocr.pyz'), pid)
