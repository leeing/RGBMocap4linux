"""Cross-platform runtime, interpreter, subprocess, and process-metric helpers."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path


def runtime_python(env_dir: Path | str) -> Path:
    env_dir = Path(env_dir)
    if os.name == 'nt':
        for rel in ('python.exe', 'Scripts/python.exe'):
            candidate = env_dir / rel
            if candidate.is_file():
                return candidate
        return env_dir / 'python.exe'
    for rel in ('bin/python', 'bin/python3'):
        candidate = env_dir / rel
        if candidate.is_file():
            return candidate
    return env_dir / 'bin/python'


def dev_python(venv_dir: Path | str) -> Path:
    venv_dir = Path(venv_dir)
    if os.name == 'nt':
        return venv_dir / 'Scripts/python.exe'
    for rel in ('bin/python', 'bin/python3'):
        candidate = venv_dir / rel
        if candidate.is_file():
            return candidate
    return venv_dir / 'bin/python'


def runtime_site_packages(env_dir: Path | str, py_ver: str) -> Path:
    env_dir = Path(env_dir)
    if os.name == 'nt':
        return env_dir / 'Lib/site-packages'
    major_minor = '.'.join(str(py_ver).split('.')[:2])
    return env_dir / f'lib/python{major_minor}/site-packages'


def no_window_flags() -> int:
    return getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000) if os.name == 'nt' else 0


def process_peak_rss(proc=None) -> int:
    if proc is None:
        import psutil
        proc = psutil.Process()
    info = proc.memory_info()
    if hasattr(info, 'peak_wset'):
        return int(info.peak_wset)
    try:
        status_path = Path(f'/proc/{proc.pid}/status')
        if status_path.is_file():
            for line in status_path.read_text(encoding='ascii', errors='ignore').splitlines():
                if line.startswith('VmHWM:'):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
    except (OSError, ValueError):
        pass
    return int(info.rss)


def process_private_bytes(proc=None) -> int:
    if proc is None:
        import psutil
        proc = psutil.Process()
    info = proc.memory_info()
    return int(getattr(info, 'private', info.rss))


def process_handle_count(proc=None) -> int:
    if proc is None:
        import psutil
        proc = psutil.Process()
    if hasattr(proc, 'num_handles'):
        return int(proc.num_handles())
    if hasattr(proc, 'num_fds'):
        return int(proc.num_fds())
    return 0


def configure_headless_opengl() -> None:
    """Configure PyOpenGL/pyrender/pyglet for headless workers without X11 or legacy libGLU."""
    if os.name == 'nt':
        os.environ['PYOPENGL_PLATFORM'] = 'win32'
        return
    os.environ.setdefault('PYOPENGL_PLATFORM', 'egl')
    import importlib.util
    if importlib.util.find_spec('pyglet') is None:
        return
    try:
        import ctypes
        import pyglet
        import pyglet.lib

        pyglet.options['shadow_window'] = False
        if not os.environ.get('DISPLAY'):
            pyglet.options['headless'] = True
        orig_load = pyglet.lib.load_library
        if not getattr(orig_load, '_rgb_mocap_headless_safe', False):
            def _safe_load_library(*names, **kwargs):
                try:
                    return orig_load(*names, **kwargs)
                except ImportError:
                    if names and names[0] in ('GLU', 'GL', 'EGL'):
                        return ctypes.CDLL(None)
                    raise

            _safe_load_library._rgb_mocap_headless_safe = True  # type: ignore[attr-defined]
            pyglet.lib.load_library = _safe_load_library
    except Exception:
        pass

