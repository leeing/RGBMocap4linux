"""An isolated GEM-X package environment over the ExMR CPython installation."""

from functools import lru_cache
from pathlib import Path
import hashlib
import json
import os
import re
import sys

from .paths import ROOT
from .platform_paths import runtime_python, runtime_site_packages

LOCK = 'installer/gemx-runtime-lock.json'
SETUP_FILES = (LOCK, 'tools/setup_gemx.py', 'installer/verify_gemx.py')
NOTICE = 'Close RGB MoCap and run Setup_GEMX.cmd.' if os.name == 'nt' else 'Close RGB MoCap and run ./setup_gemx.sh.'


@lru_cache(maxsize=8)
def identity(root, stamps):
    from .storage import sha256
    return hashlib.sha256(''.join(sha256(root / name) for name in SETUP_FILES).encode()).hexdigest()


def runtime_id(root):
    from .result_artifacts import file_stat
    return identity(root, tuple(tuple(file_stat(root / name)) for name in SETUP_FILES))


def _discover_posix_cuda_libs(gemx_folder: Path, exmr_folder: Path) -> list[str]:
    dirs = []
    seen = set()
    for site in (runtime_site_packages(gemx_folder, '3.12'), runtime_site_packages(exmr_folder, '3.12')):
        if not site.is_dir():
            continue
        nvidia_root = site / 'nvidia'
        if nvidia_root.is_dir():
            for lib_dir in sorted(nvidia_root.glob('*/lib')):
                if lib_dir.is_dir() and any(lib_dir.glob('*.so*')):
                    resolved = str(lib_dir.resolve())
                    if resolved not in seen:
                        seen.add(resolved)
                        dirs.append(str(lib_dir))
        torch_lib = site / 'torch/lib'
        if site == runtime_site_packages(gemx_folder, '3.12') and torch_lib.is_dir():
            resolved = str(torch_lib.resolve())
            if resolved not in seen:
                seen.add(resolved)
                dirs.append(str(torch_lib))
    return dirs


def configuration(root=ROOT):
    root = Path(root).resolve()
    try:
        record = json.loads((root / '.setup/gemx-runtime.json').read_text(encoding='utf-8'))
        generation = record['generation']
        if not re.fullmatch(r'[0-9a-f]{12}-[0-9a-f]{8}', generation) or record['identity'] != runtime_id(root):
            raise ValueError('Runtime generation changed.')
        parent = (root / 'runtime_gemx').resolve()
        folder = (parent / generation).resolve()
        py = (folder / 'Scripts/python.exe') if os.name == 'nt' else runtime_python(folder)
        if parent.parent != root or folder.parent != parent or not py.is_file() or not (folder / 'engine/LICENSE').is_file():
            raise ValueError('Runtime files are missing.')
        base = root / 'runtime_exmr'
        base_py = (base / 'python.exe') if os.name == 'nt' else runtime_python(base)
        venv = folder / 'pyvenv.cfg'
        if not base_py.is_file() or not venv.is_file() or venv.stat().st_size > 16 * 1024:
            raise ValueError('ExMR CPython base is unavailable.')
        settings = {key.strip(): value.strip() for key, _, value in
                    (line.partition('=') for line in venv.read_text(encoding='utf-8').splitlines())}
        if os.name == 'nt':
            valid_home = Path(settings['home']).resolve() == base.resolve()
            isolated = settings['include-system-site-packages'] == 'false'
        else:
            allowed_homes = {base.resolve(), (base / 'bin').resolve(), base_py.resolve().parent}
            valid_home = Path(settings['home']).resolve() in allowed_homes
            isolated = settings.get('include-system-site-packages', '').lower() == 'false'
        if not valid_home or not isolated:
            raise ValueError('The GEM-X environment must use this installation\'s ExMR Python in isolation.')
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError('GEM-X runtime needs setup. ' + NOTICE) from error
    return {**record, 'python': py, 'engine': folder / 'engine', 'folder': folder}


def command(stage, args):
    cfg = configuration()
    env_vars = None
    if os.name != 'nt':
        cuda_dirs = _discover_posix_cuda_libs(cfg['folder'], ROOT / 'runtime_exmr')
        if cuda_dirs:
            existing = [p for p in os.environ.get('LD_LIBRARY_PATH', '').split(os.pathsep) if p]
            merged = cuda_dirs + [p for p in existing if p not in cuda_dirs]
            os.environ['LD_LIBRARY_PATH'] = os.pathsep.join(merged)
    return [str(cfg['python']), '-I', '-B', '-X', 'utf8', '-u',
            str(ROOT / 'gemx_worker_boot.py'), stage, *map(str, args)]


def activate():
    cfg = configuration()
    if os.name == 'nt':
        if Path(sys.executable).resolve() != cfg['python'].resolve():
            raise RuntimeError('GEM-X worker started with the wrong interpreter. ' + NOTICE)
        if sys.version_info[:3] != (3, 12, 10):
            raise RuntimeError('GEM-X requires the verified Python 3.12.10 base. ' + NOTICE)
        if Path(sys.base_prefix).resolve() != (ROOT / 'runtime_exmr').resolve():
            raise RuntimeError('GEM-X Python base has moved. ' + NOTICE)
    else:
        if Path(sys.prefix).resolve() != cfg['folder'].resolve() and Path(sys.executable).resolve() != cfg['python'].resolve():
            raise RuntimeError('GEM-X worker started with the wrong interpreter. ' + NOTICE)
        if sys.version_info[:2] != (3, 12):
            raise RuntimeError('GEM-X requires the verified Python 3.12 base. ' + NOTICE)
        exmr_dir = ROOT / 'runtime_exmr'
        allowed_bases = {exmr_dir.resolve(), runtime_python(exmr_dir).resolve().parent.parent}
        if Path(sys.base_prefix).resolve() not in allowed_bases:
            raise RuntimeError('GEM-X Python base has moved. ' + NOTICE)
        site = runtime_site_packages(cfg['folder'], f'{sys.version_info[0]}.{sys.version_info[1]}')
        if site.is_dir() and str(site) not in sys.path:
            sys.path.insert(0, str(site))
        cuda_dirs = _discover_posix_cuda_libs(cfg['folder'], exmr_dir)
        if cuda_dirs:
            existing = [p for p in os.environ.get('LD_LIBRARY_PATH', '').split(os.pathsep) if p]
            os.environ['LD_LIBRARY_PATH'] = os.pathsep.join(cuda_dirs + [p for p in existing if p not in cuda_dirs])
    sys.path.insert(0, str(cfg['engine']))
    return cfg
