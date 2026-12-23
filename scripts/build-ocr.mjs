import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const python = process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
execFileSync(python, ['-B', fileURLToPath(new URL('./build-ocr.py', import.meta.url))], { stdio: 'inherit' });
