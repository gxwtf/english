"""Package just the Python runtime modules in the same release as the Next build."""
import ast
import hashlib
from pathlib import Path
from zipfile import ZipFile, ZipInfo


def build(root):
    source = root / 'paddleocr-service'
    modules = {'server': source / 'server.py', '__main__': source / 'serve.py'}
    modules.update({p.stem: p for p in source.glob('ocr_*.py')})
    target = root / '.next' / 'ocr.pyz'
    target.parent.mkdir(exist_ok=True)
    # One artifact, including lazy imports. gxdeploy keeps old files on a forward switch.
    pending = target.with_suffix('.tmp')
    with ZipFile(pending, 'w') as out:
        for name, path in sorted(modules.items()):
            if path.is_symlink() or not path.is_file():
                raise ValueError(f'Expected a regular source file: {path}')
            data = path.read_text(encoding='utf-8')
            compile(data, path.name, 'exec')
            for node in ast.walk(ast.parse(data)):
                if isinstance(node, ast.ImportFrom):
                    required = [node.module or '']
                elif isinstance(node, ast.Import):
                    required = [item.name for item in node.names]
                else:
                    continue
                for module in required:
                    if module.startswith('ocr_') and module not in modules:
                        raise ValueError(f'{path.name}: missing {module}')
            info = ZipInfo(name + '.py')
            info.create_system = 3
            out.writestr(info, data.encode('utf-8'))
    pending.replace(target)
    print(f'OCR: {len(modules)} modules, .next/ocr.pyz {hashlib.sha256(target.read_bytes()).hexdigest()}')


if __name__ == '__main__':
    build(Path(__file__).resolve().parents[1])
