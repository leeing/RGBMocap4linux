"""Initialise the same managed environment used by both RGB MoCap frontends."""
import hashlib
import json
import os
from pathlib import Path
import sys


def configure(root):
    os.environ.pop('PYTHONHOME', None)
    os.environ.pop('PYTHONPATH', None)
    data_root = Path(os.environ.setdefault('RGB_MOCAP_DATA', str(root))).expanduser().resolve()
    os.environ['RGB_MOCAP_DATA'] = str(data_root)
    os.environ['RGB_MOCAP_MANAGED'] = '1'
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    os.environ.setdefault('HF_HOME', str(data_root / 'cache/huggingface'))
    os.environ.setdefault('TORCH_HOME', str(data_root / 'cache/torch'))
    os.environ.setdefault('XDG_CACHE_HOME', str(data_root / 'cache'))
    sys.dont_write_bytecode = True


def verify(root):
    cmd = 'install.cmd' if os.name == 'nt' else './scripts/setup/install_linux.sh'
    if (root/'.setup/git-sync.pending').exists():
        raise RuntimeError(f'Update was not completed. Run {cmd} to repair before launching.')
    try:
        state = json.loads((root/'.setup/git-runtime-state.json').read_text(encoding='utf8'))
        for key, path in [('lock_sha256', 'installer/runtime-lock.json'), ('registry_sha256', 'mocap/runtime_registry.py'),
                          ('support_sha256', 'installer/git-support-lock.json'), ('assets_sha256', 'installer/external-assets.json')]:
            if state[key] != hashlib.sha256((root/path).read_bytes()).hexdigest():
                raise ValueError('Installed dependencies do not match this source version.')
    except (OSError, KeyError, ValueError) as error:
        raise RuntimeError(f'Run {cmd} before launching: ' + str(error)) from None
