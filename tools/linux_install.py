"""Deterministic Linux multi-runtime installer & state synchronizer for RGB MoCap."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
BLENDER_VERSION = '4.5.16'
BLENDER_SHA256 = '23432b064977908beb1ab4b7f32f024e7331105c875c187dce002aff84b10c11'
BLENDER_URLS = (
    f'https://mirror.clarkson.edu/blender/release/Blender4.5/blender-{BLENDER_VERSION}-linux-x64.tar.xz',
    f'https://download.blender.org/release/Blender4.5/blender-{BLENDER_VERSION}-linux-x64.tar.xz',
)
PYTORCH_CU128_INDEX = 'https://download.pytorch.org/whl/cu128'
SKIP_POSIX_PACKAGES = frozenset({'win32-setctime', 'win32_setctime', 'pywin32', 'pywinpty'})
ALL_CORE_GROUPS = ('shared', 'gui', 'flow', 'hand', 'htd', 'exmr')
ALGO_TO_GROUPS: dict[str, tuple[str, ...]] = {
    'all': ALL_CORE_GROUPS,
    'shared': ('shared',),
    'base': ('shared',),
    'gui': ('shared', 'gui'),
    'flow': ('shared', 'flow'),
    'flowhmr': ('shared', 'flow'),
    'exmr': ('shared', 'exmr'),
    'sam31': ('shared', 'exmr'),
    'gvhmr': ('shared', 'hand', 'htd'),
    'gvhmr-core': ('shared',),
    'hand': ('shared', 'hand'),
    'htd': ('shared', 'htd'),
}


def resolve_selected_groups(raw_algos: list[str] | None) -> set[str]:
    """Resolve --algo arguments (comma-separated or repeated) into runtime group keys."""
    if not raw_algos:
        return set(ALL_CORE_GROUPS)
    tokens: list[str] = []
    for item in raw_algos:
        for tok in item.split(','):
            t = tok.strip().lower()
            if t:
                tokens.append(t)
    if not tokens:
        return set(ALL_CORE_GROUPS)
    selected: set[str] = set()
    for tok in tokens:
        if tok not in ALGO_TO_GROUPS:
            valid = ', '.join(sorted(ALGO_TO_GROUPS))
            raise ValueError(f"Unsupported --algo value '{tok}'. Choose from: {valid}")
        selected.update(ALGO_TO_GROUPS[tok])
    return selected


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def atomic_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.partial')
    tmp.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def find_uv(explicit: Path | None = None) -> Path:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    which_uv = shutil.which('uv')
    if which_uv:
        candidates.append(Path(which_uv))
    candidates.extend([
        Path.home() / '.local/bin/uv',
        Path('/root/.local/bin/uv'),
        ROOT / '.setup/bootstrap-git/uv',
    ])
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise RuntimeError('uv executable was not found. Run ./scripts/setup/install_linux.sh to bootstrap uv.')


def build_bundled_wheels(dest_wheels_dir: Path) -> dict[str, Path]:
    dest_wheels_dir.mkdir(parents=True, exist_ok=True)
    built: dict[str, Path] = {}
    sources_root = ROOT / 'installer/runtime_sources'
    for src in sorted(sources_root.iterdir()):
        if not src.is_dir():
            continue
        meta_file = src / 'SOURCE_WHEEL.json'
        filename = json.loads(meta_file.read_text(encoding='utf-8'))['filename'] if meta_file.is_file() else (src.name + '.whl')
        wheel_path = dest_wheels_dir / filename
        tmp_wheel = wheel_path.with_name(wheel_path.name + '.partial')
        with zipfile.ZipFile(tmp_wheel, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for item in sorted(src.rglob('*')):
                if not item.is_file() or item.name == 'SOURCE_WHEEL.json':
                    continue
                info = zipfile.ZipInfo(item.relative_to(src).as_posix(), date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                zf.writestr(info, item.read_bytes())
        os.replace(tmp_wheel, wheel_path)
        built[filename] = wheel_path
    return built


def clean_uv_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(('PYTHON', 'PIP_'))}
    env.update(
        PYTHONUTF8='1',
        PYTHONIOENCODING='utf-8',
        PYTHONDONTWRITEBYTECODE='1',
        UV_NO_CONFIG='1',
    )
    if Path('/dev/dxg').exists() and Path('/usr/lib/wsl/lib').is_dir():
        ld = env.get('LD_LIBRARY_PATH', '')
        parts = [p for p in ld.split(':') if p]
        if '/usr/lib/wsl/lib' not in parts:
            env['LD_LIBRARY_PATH'] = ':'.join(['/usr/lib/wsl/lib', *parts])
    return env


def run_cmd(cmd: list[str | Path], *, cwd: Path = ROOT) -> None:
    subprocess.run([str(c) for c in cmd], cwd=str(cwd), env=clean_uv_env(), check=True)


def group_requirement_lines(group: dict, bootstrap_dir: Path, extra_wheels: list[Path] | None = None) -> list[str]:
    lines: list[str] = []
    for pkg in group['packages']:
        if pkg['name'] in SKIP_POSIX_PACKAGES:
            continue
        if pkg.get('bundled'):
            lines.append(str((bootstrap_dir / pkg['bundled']).resolve()))
        else:
            lines.append(f"{pkg['name']}=={pkg['version']}")
    for whl in extra_wheels or []:
        lines.append(str(whl.resolve()))
    return lines


def runtime_group_quick_ok(group: dict) -> bool:
    target = ROOT / group['target']
    if not target.is_dir():
        return False
    if group['key'] in ('shared', 'exmr'):
        py = target / 'bin/python'
        py_mm = '.'.join(group['python'].split('.')[:2])
        site = target / f'lib/python{py_mm}/site-packages'
        if not py.is_file() or not site.is_dir():
            return False
        check_path = site
    else:
        py = ROOT / 'runtime/bin/python'
        if not py.is_file():
            return False
        check_path = target
    code = (
        'import importlib.metadata as m, json, sys; '
        'dists = {d.metadata["Name"].lower().replace("_","-"): d.version for d in m.distributions(path=[sys.argv[1]])}; '
        'expected = json.loads(sys.argv[2]); '
        'missing = [k for k, v in expected.items() if dists.get(k) != v]; '
        'sys.exit(1 if missing else 0)'
    )
    expected = {
        p['name']: p['version']
        for p in group['packages']
        if p['name'] not in SKIP_POSIX_PACKAGES
    }
    res = subprocess.run(
        [str(py), '-I', '-X', 'utf8', '-c', code, str(check_path), json.dumps(expected)],
        cwd=str(ROOT),
        env=clean_uv_env(),
        capture_output=True,
    )
    return res.returncode == 0


def check_gui_xcb_libs() -> None:
    libqxcb = ROOT / 'runtime_gui/PySide6/Qt/plugins/platforms/libqxcb.so'
    qt_lib = ROOT / 'runtime_gui/PySide6/Qt/lib'
    ldd = shutil.which('ldd')
    if not libqxcb.is_file() or not ldd:
        return
    env = clean_uv_env()
    if qt_lib.is_dir():
        parts = [p for p in env.get('LD_LIBRARY_PATH', '').split(':') if p]
        env['LD_LIBRARY_PATH'] = ':'.join([str(qt_lib), *parts])
    res = subprocess.run([ldd, str(libqxcb)], env=env, capture_output=True, text=True)
    missing = [
        line.strip().split()[0]
        for line in res.stdout.splitlines()
        if 'not found' in line
    ]
    if missing:
        print(
            f"[Linux Setup] WARNING: Qt6 XCB plugin (libqxcb.so) is missing system shared libraries: {', '.join(missing)}\n"
            "  Desktop/Xvfb GUI requires XCB system packages. On Debian/Ubuntu, run:\n"
            "  sudo apt-get update && sudo apt-get install -y libegl1 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1",
            flush=True,
        )
    else:
        print('[Linux Setup] Verified Qt6 XCB platform plugin shared libraries (libqxcb.so).', flush=True)


def provision_python_runtimes(
    uv: Path,
    *,
    force: bool = False,
    groups: set[str] | None = None,
) -> None:
    selected = set(ALL_CORE_GROUPS) if groups is None else (set(groups) | {'shared'})
    bootstrap_dir = ROOT / '.setup/bootstrap-git'
    bootstrap_dir.mkdir(parents=True, exist_ok=True)
    uv_dest = bootstrap_dir / 'uv'
    if not uv_dest.exists() or sha256_file(uv_dest) != sha256_file(uv):
        tmp_uv = uv_dest.with_name('uv.partial')
        shutil.copy2(uv, tmp_uv)
        os.chmod(tmp_uv, 0o755)
        os.replace(tmp_uv, uv_dest)

    print(
        f"[Linux Setup] Building deterministic bundled pure-Python wheels "
        f"(selected groups: {', '.join(g for g in ALL_CORE_GROUPS if g in selected)})...",
        flush=True,
    )
    built_wheels = build_bundled_wheels(bootstrap_dir / 'wheels')
    lock = json.loads((ROOT / 'installer/runtime-lock.json').read_text(encoding='utf-8'))
    groups_by_key = {g['key']: g for g in lock['groups']}
    req_dir = ROOT / '.setup/tmp/linux-requirements'
    req_dir.mkdir(parents=True, exist_ok=True)

    # Ensure only the needed managed CPython version(s) are installed via uv
    needed_py = ['3.10.22']
    if 'exmr' in selected:
        needed_py.append('3.12.10')
    for py_ver in needed_py:
        res = subprocess.run([str(uv), 'python', 'find', py_ver], env=clean_uv_env(), capture_output=True, text=True)
        if res.returncode != 0:
            print(f'[Linux Setup] Installing managed CPython {py_ver} via uv...', flush=True)
            run_cmd([uv, 'python', 'install', py_ver])

    # 1. shared -> runtime/ (Python 3.10.22)
    shared = groups_by_key['shared']
    rt_dir = ROOT / 'runtime'
    if not force and runtime_group_quick_ok(shared):
        print('[Linux Setup] Keeping verified runtime/ (shared, Python 3.10.22).', flush=True)
    else:
        print('[Linux Setup] Provisioning runtime/ (shared, Python 3.10.22 + PyTorch 2.7.1+cu128)...', flush=True)
        if rt_dir.exists():
            shutil.rmtree(rt_dir)
        run_cmd([uv, 'venv', rt_dir, '--python', shared['python']])
        # First install PyTorch CUDA 12.8 wheels with deps to pull Linux nvidia-*-cu12 & triton wheels
        run_cmd([
            uv, 'pip', 'install', '--python', rt_dir / 'bin/python',
            '--extra-index-url', PYTORCH_CU128_INDEX,
            '--index-strategy', 'unsafe-best-match',
            'torch==2.7.1+cu128', 'torchvision==0.22.1+cu128', 'torchaudio==2.7.1+cu128',
        ])
        # Now pin exact shared lock versions + bundled wheels with --no-deps
        opencc_whl = built_wheels.get('opencc_python_reimplemented-0.1.7-py2.py3-none-any.whl')
        extra = [opencc_whl] if opencc_whl else []
        shared_req = req_dir / 'shared.txt'
        shared_req.write_text('\n'.join(group_requirement_lines(shared, bootstrap_dir, extra)) + '\n', encoding='utf-8')
        run_cmd([
            uv, 'pip', 'install', '--python', rt_dir / 'bin/python',
            '--extra-index-url', PYTORCH_CU128_INDEX,
            '--index-strategy', 'unsafe-best-match',
            '--no-deps', '-r', shared_req,
        ])

    # 2. Overlays over shared: gui, flow, hand, htd
    for key in ('gui', 'flow', 'hand', 'htd'):
        if key not in selected:
            continue
        grp = groups_by_key[key]
        ov_dir = ROOT / grp['target']
        if not force and runtime_group_quick_ok(grp):
            print(f"[Linux Setup] Keeping verified {grp['target']}/ ({key} overlay).", flush=True)
            continue
        print(f"[Linux Setup] Provisioning {grp['target']}/ ({key} overlay)...", flush=True)
        if ov_dir.exists():
            shutil.rmtree(ov_dir)
        ov_dir.mkdir(parents=True, exist_ok=True)
        ov_req = req_dir / f'{key}.txt'
        ov_req.write_text('\n'.join(group_requirement_lines(grp, bootstrap_dir)) + '\n', encoding='utf-8')
        run_cmd([
            uv, 'pip', 'install', '--python', rt_dir / 'bin/python',
            '--target', ov_dir,
            '--extra-index-url', PYTORCH_CU128_INDEX,
            '--index-strategy', 'unsafe-best-match',
            '--no-deps', '-r', ov_req,
        ])
    if 'gui' in selected:
        check_gui_xcb_libs()

    # 3. exmr -> runtime_exmr/ (Python 3.12.10)
    if 'exmr' in selected:
        exmr = groups_by_key['exmr']
        exmr_dir = ROOT / 'runtime_exmr'
        if not force and runtime_group_quick_ok(exmr):
            print('[Linux Setup] Keeping verified runtime_exmr/ (exmr, Python 3.12.10).', flush=True)
        else:
            print('[Linux Setup] Provisioning runtime_exmr/ (exmr, Python 3.12.10 + PyTorch 2.8.0+cu128)...', flush=True)
            if exmr_dir.exists():
                shutil.rmtree(exmr_dir)
            run_cmd([uv, 'venv', exmr_dir, '--python', exmr['python']])
            run_cmd([
                uv, 'pip', 'install', '--python', exmr_dir / 'bin/python',
                '--extra-index-url', PYTORCH_CU128_INDEX,
                '--index-strategy', 'unsafe-best-match',
                'torch==2.8.0+cu128', 'torchvision==0.23.0+cu128',
            ])
            exmr_req = req_dir / 'exmr.txt'
            exmr_req.write_text('\n'.join(group_requirement_lines(exmr, bootstrap_dir)) + '\n', encoding='utf-8')
            run_cmd([
                uv, 'pip', 'install', '--python', exmr_dir / 'bin/python',
                '--extra-index-url', PYTORCH_CU128_INDEX,
                '--index-strategy', 'unsafe-best-match',
                '--no-deps', '-r', exmr_req,
            ])


def resolve_blender_tarball(explicit: Path | None = None) -> Path:
    cache_dir = ROOT / '.setup/support-downloads'
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f'blender-{BLENDER_VERSION}-linux-x64.tar.xz'
    candidates = [
        *( [Path(explicit)] if explicit else [] ),
        Path('/tmp/blender-4.5-linux-x64.tar.xz'),
        Path(f'/tmp/blender-{BLENDER_VERSION}-linux-x64.tar.xz'),
        cached,
    ]
    for cand in candidates:
        if cand.is_file():
            digest = sha256_file(cand)
            if digest == BLENDER_SHA256:
                return cand
            if explicit and cand == Path(explicit):
                raise ValueError(f'Blender archive SHA-256 mismatch for {cand}: got {digest}, expected {BLENDER_SHA256}')
    # Download from official mirrors
    partial = cached.with_name(cached.name + '.partial')
    last_err: Exception | None = None
    for url in BLENDER_URLS:
        try:
            print(f'[Linux Setup] Downloading Blender {BLENDER_VERSION} LTS from {url} ...', flush=True)
            req = urllib.request.Request(url, headers={'User-Agent': 'RGBMoCap-LinuxSetup/1'})
            with urllib.request.urlopen(req, timeout=60) as resp, partial.open('wb') as out:
                shutil.copyfileobj(resp, out, 4 * 1024 * 1024)
            if sha256_file(partial) != BLENDER_SHA256:
                raise ValueError('Downloaded Blender archive failed SHA-256 check')
            os.replace(partial, cached)
            return cached
        except Exception as exc:
            last_err = exc
            partial.unlink(missing_ok=True)
    raise RuntimeError(f'Could not download Blender {BLENDER_VERSION} LTS: {last_err}')


def provision_blender(explicit_tarball: Path | None = None, *, skip: bool = False, force: bool = False) -> None:
    if skip:
        print('[Linux Setup] Skipping Blender runtime_character/ setup (--skip-blender).', flush=True)
        return
    rc_dir = ROOT / 'runtime_character'
    blender_bin = rc_dir / 'blender'
    receipt = rc_dir / 'RGBMOCAP_RUNTIME.json'
    if not force and blender_bin.is_file() and os.access(blender_bin, os.X_OK) and receipt.is_file():
        res = subprocess.run([str(blender_bin), '--version'], capture_output=True, text=True)
        if res.returncode == 0 and 'Blender 4.5.' in res.stdout:
            print(f"[Linux Setup] Keeping verified runtime_character/ ({res.stdout.splitlines()[0]}).", flush=True)
            return
    tarball = resolve_blender_tarball(explicit_tarball)
    print(f'[Linux Setup] Extracting verified {tarball.name} into runtime_character/ ...', flush=True)
    stage_dir = ROOT / '.setup/tmp/runtime_character_stage'
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(['tar', '-xJf', str(tarball), '--strip-components=1', '-C', str(stage_dir)], check=True)
    staged_bin = stage_dir / 'blender'
    if not staged_bin.is_file() or not os.access(staged_bin, os.X_OK):
        raise RuntimeError('Extracted Blender archive does not contain an executable blender binary.')
    ver = subprocess.run([str(staged_bin), '--version'], capture_output=True, text=True, check=True)
    if 'Blender 4.5.' not in ver.stdout:
        raise RuntimeError(f'Unexpected Blender version in archive: {ver.stdout.splitlines()[:1]}')
    atomic_json(stage_dir / 'RGBMOCAP_RUNTIME.json', {
        'family': 'Blender 4.5 LTS',
        'executable_sha256': sha256_file(staged_bin),
        'source': 'https://www.blender.org/download/lts/4-5/',
        'licenses': 'license/',
    })
    if rc_dir.exists():
        shutil.rmtree(rc_dir)
    os.replace(stage_dir, rc_dir)
    print(f"[Linux Setup] Blender staged: {ver.stdout.splitlines()[0]}", flush=True)


def stage_external_assets() -> None:
    print('[Linux Setup] Verifying/downloading 25 auxiliary body assets...', flush=True)
    py = ROOT / 'runtime/bin/python'
    runner = str(py) if py.is_file() else sys.executable
    run_cmd([runner, ROOT / 'tools/stage_assets.py', '--download'])


def sync_runtime_lock_registry_hash() -> dict:
    lock_path = ROOT / 'installer/runtime-lock.json'
    lock = json.loads(lock_path.read_text(encoding='utf-8'))
    reg_sha = sha256_file(ROOT / 'mocap/runtime_registry.py')
    if lock.get('registry_sha256') != reg_sha:
        print(f'[Linux Setup] Updating installer/runtime-lock.json registry_sha256 -> {reg_sha}', flush=True)
        lock['registry_sha256'] = reg_sha
        lock.pop('id', None)
        lock['id'] = hashlib.sha256(json.dumps(lock, sort_keys=True).encode()).hexdigest()
        atomic_json(lock_path, lock)
    return lock


def build_native_motion_correction() -> None:
    py = ROOT / 'runtime/bin/python'
    if not py.is_file():
        raise RuntimeError('runtime/bin/python is missing; provision runtimes first.')
    bin_dir = ROOT / 'third_party/KimodoMotionCorrection/bin'
    existing = list(bin_dir.glob('_motion_correction*.so')) if bin_dir.is_dir() else []
    if existing:
        res = subprocess.run(
            [str(py), '-I', '-X', 'utf8', '-c',
             'import sys; sys.path.insert(0, sys.argv[1]); from mocap.correction import backend; assert backend().rgb_mocap_anatomical_version == 1',
             str(ROOT)],
            cwd=str(ROOT),
            env=clean_uv_env(),
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            print(f'[Linux Setup] Keeping verified native motion correction ({existing[0].name}).', flush=True)
            return
    print('[Linux Setup] Building native _motion_correction C++17 solver...', flush=True)
    run_cmd([py, ROOT / 'tools/build_motion_correction.py'])


def verify_and_write_receipts(
    *,
    verify_all: bool = False,
    groups: set[str] | None = None,
    skip_camera_alignment: bool = False,
) -> None:
    selected = set(ALL_CORE_GROUPS) if groups is None else (set(groups) | {'shared'})
    is_partial = selected != set(ALL_CORE_GROUPS)
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / 'tools'))
    from installer import engine
    from runtime_support import cache_dependency_files, prepared_lock
    from runtime_verification import reuse as reuse_verification, save as save_verification
    from session_lock import app_lock

    cache_dependency_files(ROOT)
    with app_lock(ROOT):
        pending = ROOT / '.setup/git-sync.pending'
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text('Run ./scripts/setup/install_linux.sh to complete or retry.\n', encoding='utf-8')

        sync_runtime_lock_registry_hash()
        build_native_motion_correction()

        resources = ROOT / '.setup/bootstrap-git'
        lock = prepared_lock(resources)
        for origin, name in [
            (ROOT / 'installer/engine.py', 'engine.py'),
            (ROOT / 'installer/verify_runtime.py', 'verify_runtime.py'),
            (ROOT / 'mocap/runtime_registry.py', 'runtime_registry.py'),
        ]:
            shutil.copy2(origin, resources / name)
        ids = engine.group_ids(lock)

        # Preserve previously verified reports for non-selected groups if their directories exist
        existing_reports: dict[str, dict] = {}
        receipt_file = ROOT / 'SETUP_RECEIPT.json'
        if is_partial and receipt_file.is_file():
            try:
                prev = json.loads(receipt_file.read_text(encoding='utf-8'))
                if isinstance(prev.get('runtimes'), dict):
                    existing_reports = prev['runtimes']
            except Exception:
                existing_reports = {}

        # Verify selected profiles via verify_runtime.py (RECORD SHA-256 hashes + runtime_registry.activate + imports)
        checked, retained = reuse_verification(ROOT, lock, ids, force=verify_all)
        reports: dict[str, dict] = {}
        logs_dir = ROOT / '.setup/logs'
        logs_dir.mkdir(parents=True, exist_ok=True)
        for grp in lock['groups']:
            key = grp['key']
            if key not in selected:
                if key in existing_reports and (ROOT / grp['target']).is_dir():
                    reports[key] = existing_reports[key]
                else:
                    print(f"[Linux Setup] Skipping profile '{key}' (not in selected --algo set).", flush=True)
                continue
            if key in checked:
                reports[key] = checked[key]
                print(
                    f"[Linux Setup] Reusing recent verified profile '{key}' "
                    f"(checked_files={reports[key]['checked_files']}, torch={reports[key]['torch']}, numpy={reports[key]['numpy']}).",
                    flush=True,
                )
            else:
                reports[key] = engine.verify_group(ROOT, grp, ROOT, None, logs_dir)
                print(
                    f"[Linux Setup] Profile '{key}' verified "
                    f"(checked_files={reports[key]['checked_files']}, torch={reports[key]['torch']}, numpy={reports[key]['numpy']}).",
                    flush=True,
                )
        if 'gui' in selected:
            check_gui_xcb_libs()

        # Verify native correction + FlowSAM source contract
        native_code = (
            'import sys; sys.path.insert(0, sys.argv[1]); '
            'from mocap.runtime_registry import activate; activate(sys.argv[1], "shared"); '
            'from mocap.correction import backend; assert backend().rgb_mocap_anatomical_version == 1; '
            'from mocap.flow_sam import source_identity; source_identity(True); '
            'print("Native correction and application sources verified")'
        )
        run_cmd([ROOT / 'runtime/bin/python', '-I', '-X', 'utf8', '-B', '-c', native_code, str(ROOT)])

        for folder_name in ('models', 'projects'):
            (ROOT / folder_name).mkdir(exist_ok=True)

        # Write SETUP_RECEIPT.json BEFORE optional_support (Camera alignment reads SETUP_RECEIPT.json)
        atomic_json(ROOT / 'SETUP_RECEIPT.json', {
            'schema': 1,
            'id': lock['id'],
            'version': lock['version'],
            'runtimes': reports,
            'group_ids': {k: v for k, v in ids.items() if k in reports},
            'models_included': False,
        })

        # Build support_inventory across runtime_character, tools/bin, third_party/KimodoMotionCorrection/bin
        inventory = []
        for root_rel in ('runtime_character', 'third_party/KimodoMotionCorrection/bin', 'tools/bin'):
            base_dir = ROOT / root_rel
            if not base_dir.is_dir():
                continue
            for p in sorted(base_dir.rglob('*')):
                if p.is_file() and not p.is_symlink():
                    st = p.stat()
                    inventory.append({
                        'path': p.relative_to(ROOT).as_posix(),
                        'stat': [st.st_size, st.st_mtime_ns],
                    })

        atomic_json(ROOT / '.setup/git-runtime-state.json', {
            'lock_sha256': sha256_file(ROOT / 'installer/runtime-lock.json'),
            'registry_sha256': sha256_file(ROOT / 'mocap/runtime_registry.py'),
            'support_sha256': sha256_file(ROOT / 'installer/git-support-lock.json'),
            'assets_sha256': sha256_file(ROOT / 'installer/external-assets.json'),
            'support_inventory': inventory,
        })

        pending.unlink(missing_ok=True)

        try:
            save_verification(ROOT, lock, ids, reports, retained)
        except Exception as exc:
            print(f'[Linux Setup] Note: runtime verification cache skipped: {exc}', flush=True)

        # Prepare Camera alignment overlay using runtime/bin/python when Flow or full install is selected
        if skip_camera_alignment or (is_partial and 'flow' not in selected):
            print('[Linux Setup] Skipping optional Camera Alignment overlay for selected --algo set.', flush=True)
        else:
            print('[Linux Setup] Preparing Camera Alignment support overlay...', flush=True)
            opt_code = (
                'import sys; sys.path.insert(0, sys.argv[1]); '
                'from mocap.runtime_registry import activate; activate(sys.argv[1], "shared"); '
                'from tools.optional_support import prepare; prepare(sys.argv[1])'
            )
            run_cmd([ROOT / 'runtime/bin/python', '-I', '-X', 'utf8', '-B', '-c', opt_code, str(ROOT)])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--uv', type=Path, default=None, help='Explicit path to uv binary.')
    parser.add_argument(
        '--algo',
        action='append',
        default=None,
        metavar='ALGO',
        help=(
            'Selectively install runtimes for specific algorithm(s) instead of all 6 profiles. '
            'Repeatable or comma-separated: all, flow, exmr, gvhmr, gvhmr-core, sam31, gui, shared (default: all).'
        ),
    )
    parser.add_argument('--blender-tarball', type=Path, default=None, help='Path to Blender 4.5 Linux x64 .tar.xz.')
    parser.add_argument('--skip-blender', action='store_true', help='Skip Blender 4.5 extraction.')
    parser.add_argument('--skip-camera-alignment', action='store_true', help='Skip optional Camera Alignment overlay.')
    parser.add_argument('--force-reinstall', action='store_true', help='Recreate selected runtime directories from scratch.')
    parser.add_argument('--verify-only', action='store_true', help='Only verify selected runtimes and refresh receipts.')
    parser.add_argument('--verify-all', action='store_true', help='Force full runtime verification.')
    parser.add_argument('--phase', choices=('all', 'runtimes', 'finalize'), default='all')
    args = parser.parse_args()

    selected_groups = resolve_selected_groups(args.algo)
    uv = find_uv(args.uv)
    if args.phase in ('all', 'runtimes') and not args.verify_only:
        provision_python_runtimes(uv, force=args.force_reinstall, groups=selected_groups)
        provision_blender(args.blender_tarball, skip=args.skip_blender, force=args.force_reinstall)
        stage_external_assets()
    if args.phase in ('all', 'finalize'):
        verify_and_write_receipts(
            verify_all=args.verify_all,
            groups=selected_groups,
            skip_camera_alignment=args.skip_camera_alignment,
        )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
