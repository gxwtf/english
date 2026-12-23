"""Loopback-only v2 worker. systemd supervises one process sharing one CUDA engine."""
import hashlib
import logging
import os
from pathlib import Path
import sys

from flask import Flask
from waitress import serve

from ocr_v2 import warmup
from server import handle_ocr_v2, load_words


def main():
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    revision = hashlib.sha256(Path(sys.argv[0]).read_bytes()).hexdigest()
    backend = os.environ['OCR_V2_BACKEND']
    if backend != 'cuda' or not os.environ.get('CUDA_VISIBLE_DEVICES'):
        raise RuntimeError('Expected a pinned CUDA device')
    for key in ('OCR_V2_DET_MODEL', 'OCR_V2_REC_MODEL', 'OCR_V2_LATIN_REC_MODEL', 'ECDICT_PATH'):
        if not Path(os.environ[key]).is_file():
            raise RuntimeError(f'Missing {key}')
    # _engine verifies the requested ONNX providers, avoiding a silent CPU fallback.
    warmup()
    if not load_words():
        raise RuntimeError('Could not load the OCR dictionary')
    app = Flask('gxenglish-ocr', static_folder=None)
    app.config['MAX_CONTENT_LENGTH'] = 17 * 1024 * 1024
    app.add_url_rule('/v2', view_func=handle_ocr_v2, methods=['POST'])

    @app.get('/health')
    def health():
        return dict(status='ok', service='gxenglish-ocr', backend=backend,
                    model_ready=True, revision=revision, pid=os.getpid())

    port = int(os.environ.get('OCR_SERVICE_PORT', '39821'))
    logging.info('gxenglish-ocr ready on 127.0.0.1:%d, %s, %s', port, backend, revision)
    serve(app, host='127.0.0.1', port=port, threads=2, connection_limit=32,
          max_request_body_size=17 * 1024 * 1024, channel_timeout=30, expose_tracebacks=False)


if __name__ == '__main__':
    main()
