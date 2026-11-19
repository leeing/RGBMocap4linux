"""Build the pinned Kimodo CPU backend; users receive the built module."""
from pathlib import Path
import argparse
import os
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def _run_logged(cmd, log, log_path):
    try:
        subprocess.run(cmd, check=True, stdout=log, stderr=subprocess.STDOUT)
    except subprocess.CalledProcessError:
        log.flush()
        try:
            tail = '\n'.join(log_path.read_text(encoding='utf-8', errors='replace').splitlines()[-60:])
            sys.stderr.write(f'CMake build failed (log: {log_path}):\n{tail}\n')
        except OSError:
            pass
        raise


def main():
    default_build = ROOT / 'build/motion-correction' if os.name == 'nt' else ROOT / '.setup/motion-correction-build'
    parser = argparse.ArgumentParser()
    parser.add_argument('--deps', type=Path, default=ROOT / '.build-inputs/native-deps')
    parser.add_argument('--build-dir', type=Path, default=default_build)
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'third_party/KimodoMotionCorrection/bin')
    parser.add_argument('--python', type=Path, default=Path(sys.executable))
    args = parser.parse_args()

    cmake = shutil.which('cmake')
    if not cmake and os.name == 'nt':
        candidates = list(Path('C:/Program Files (x86)/Microsoft Visual Studio').glob(
            '*/BuildTools/Common7/IDE/CommonExtensions/Microsoft/CMake/CMake/bin/cmake.exe'))
        if candidates:
            cmake = str(candidates[-1])
    if not cmake:
        raise RuntimeError('Install CMake for the developer build')

    source = ROOT / 'third_party/KimodoMotionCorrection'
    build = args.build_dir.resolve()
    build.mkdir(parents=True, exist_ok=True)
    python_exe = str(args.python)
    log_path = build / 'build.log'

    if os.name == 'nt':
        command = [
            cmake, '-S', str(source), '-B', str(build), '-G', 'Visual Studio 17 2022', '-A', 'x64',
            '-DPython3_EXECUTABLE=' + python_exe, '-DCMAKE_EXPORT_NO_PACKAGE_REGISTRY=ON',
            '-DCMAKE_CXX_FLAGS=/utf-8 /EHsc /wd4127 /wd4267',
        ]
        if (args.deps / 'pybind11/share/cmake/pybind11').exists():
            command += ['-Dpybind11_DIR=' + str((args.deps / 'pybind11/share/cmake/pybind11').resolve())]
        if (args.deps / 'eigen-3.4.0').exists():
            command += ['-DFETCHCONTENT_SOURCE_DIR_EIGEN=' + str((args.deps / 'eigen-3.4.0').resolve())]
        with log_path.open('w', encoding='utf-8') as log:
            _run_logged(command, log, log_path)
            _run_logged(
                [cmake, '--build', str(build), '--config', 'Release', '--target', '_motion_correction', '--parallel', '2'],
                log, log_path,
            )
        target = args.output_dir.resolve()
        target.mkdir(parents=True, exist_ok=True)
        copied = []
        for file in (build / 'Release').glob('_motion_correction*.pyd'):
            shutil.copy2(file, target / file.name)
            print(target / file.name)
            copied.append(target / file.name)
        if not copied:
            raise RuntimeError('Native build finished without producing _motion_correction*.pyd')
    else:
        cache_file = build / 'CMakeCache.txt'
        if cache_file.is_file():
            cache_text = cache_file.read_text(encoding='utf-8', errors='replace')
            if f'Python3_EXECUTABLE:FILEPATH={python_exe}' not in cache_text:
                cache_file.unlink()
                shutil.rmtree(build / 'CMakeFiles', ignore_errors=True)

        command = [
            cmake, '-S', str(source), '-B', str(build),
            '-DCMAKE_BUILD_TYPE=Release',
            '-DPython3_EXECUTABLE=' + python_exe,
            '-DPython3_FIND_STRATEGY=LOCATION',
            '-DCMAKE_EXPORT_NO_PACKAGE_REGISTRY=ON',
        ]
        if (args.deps / 'pybind11/share/cmake/pybind11').exists():
            command += ['-Dpybind11_DIR=' + str((args.deps / 'pybind11/share/cmake/pybind11').resolve())]
        elif (build / '_deps/pybind11-src/CMakeLists.txt').is_file():
            command += ['-DFETCHCONTENT_SOURCE_DIR_PYBIND11=' + str((build / '_deps/pybind11-src').resolve())]
        if (args.deps / 'eigen-3.4.0').exists():
            command += ['-DFETCHCONTENT_SOURCE_DIR_EIGEN=' + str((args.deps / 'eigen-3.4.0').resolve())]
        elif (build / '_deps/eigen-src/CMakeLists.txt').is_file():
            command += ['-DFETCHCONTENT_SOURCE_DIR_EIGEN=' + str((build / '_deps/eigen-src').resolve())]

        jobs = str(max(1, os.cpu_count() or 2))
        with log_path.open('w', encoding='utf-8') as log:
            _run_logged(command, log, log_path)
            _run_logged(
                [cmake, '--build', str(build), '--config', 'Release', '--target', '_motion_correction', '-j', jobs],
                log, log_path,
            )

        target = args.output_dir.resolve()
        target.mkdir(parents=True, exist_ok=True)
        candidates = []
        for search_dir in (build, build / 'Release'):
            if search_dir.is_dir():
                candidates.extend(sorted(f for f in search_dir.glob('_motion_correction*.so') if f.is_file()))
        if not candidates:
            raise RuntimeError('Native build finished without producing _motion_correction*.so')
        for file in candidates:
            shutil.copy2(file, target / file.name)
            print(target / file.name)


if __name__ == '__main__':
    main()
