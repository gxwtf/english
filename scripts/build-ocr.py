"""Package just the Python runtime modules in the same release as the Next build."""
import ast
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo


def glyph_model(source, tree):
    # Do not import the inference stack on the Web build host. Validate the
    # same digest used by the worker before replacing an existing bundle.
    path = source / 'ocr_glyphs.onnx'
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Expected a regular model file: {path}')
    digests = [ast.literal_eval(stmt.value) for stmt in tree.body
               if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
               and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id == 'MODEL_SHA256']
    data = path.read_bytes()
    if digests != [hashlib.sha256(data).hexdigest()]:
        raise ValueError('ocr_glyphs.onnx does not match MODEL_SHA256')
    return data


def build(root):
    source = root / 'paddleocr-service'
    modules = {'server': source / 'server.py', '__main__': source / 'serve.py'}
    modules.update({p.stem: p for p in source.glob('ocr_*.py')})
    target = root / '.next' / 'ocr.pyz'
    target.parent.mkdir(exist_ok=True)
    # One artifact, including lazy imports. gxdeploy keeps old files on a forward switch.
    with TemporaryDirectory(prefix='ocr-build-', dir=target.parent) as folder:
        pending = Path(folder) / target.name
        write_archive(pending, modules, source)
        pending.replace(target)
    print(f'OCR: {len(modules)} modules, .next/ocr.pyz {hashlib.sha256(target.read_bytes()).hexdigest()}')


def write_archive(pending, modules, source):
    with ZipFile(pending, 'w') as out:
        for name, path in sorted(modules.items()):
            if path.is_symlink() or not path.is_file():
                raise ValueError(f'Expected a regular source file: {path}')
            data = path.read_text(encoding='utf-8')
            compile(data, path.name, 'exec')
            tree = ast.parse(data)
            for node in ast.walk(tree):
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
            if name == 'ocr_glyph_review':
                model = ZipInfo('ocr_glyphs.onnx')
                model.create_system = 3
                out.writestr(model, glyph_model(source, tree))


if __name__ == '__main__':
    build(Path(__file__).resolve().parents[1])
