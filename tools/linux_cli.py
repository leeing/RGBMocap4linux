#!/usr/bin/env python3
"""Headless Linux CLI for RGB MoCap: system diagnostics, model management, and full mocap pipeline."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="backslashreplace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("RGB_MOCAP_MANAGED", "1")
_DATA_ROOT = Path(os.environ.setdefault("RGB_MOCAP_DATA", str(ROOT))).expanduser().resolve()
os.environ["RGB_MOCAP_DATA"] = str(_DATA_ROOT)
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
os.environ.setdefault("HF_HOME", str(_DATA_ROOT / "cache/huggingface"))
os.environ.setdefault("TORCH_HOME", str(_DATA_ROOT / "cache/torch"))
os.environ.setdefault("XDG_CACHE_HOME", str(_DATA_ROOT / "cache"))
sys.dont_write_bytecode = True

if Path("/dev/dxg").exists() and Path("/usr/lib/wsl/lib").is_dir():
    _ld_parts = [p for p in os.environ.get("LD_LIBRARY_PATH", "").split(":") if p]
    if "/usr/lib/wsl/lib" not in _ld_parts:
        os.environ["LD_LIBRARY_PATH"] = ":".join(["/usr/lib/wsl/lib", *_ld_parts])


GIB = 1024 ** 3
MIB = 1024 ** 2
MOCAP_PREFIX = "@@MOCAP@@"

MODEL_GROUP_ALIASES = {
    "exmr": "exmr",
    "flow": "flowhmr",
    "flowhmr": "flowhmr",
    "gvhmr": "gvhmr",
    "sam31": "sam31",
    "gemx": "gemx",
    "phmr": "prompthmr",
    "prompthmr": "prompthmr",
    "mamma": "mamma",
    "all": "all",
}

UPSTREAM_SUBCOMMANDS = (
    "check",
    "reconstruct",
    "correct",
    "contacts",
    "face",
    "character",
    "export",
    "project",
    "prepare-preview",
    "preview",
    "reference-fbx",
    "stream",
    "batch",
    "open",
)


def _resolve_upstream_passthrough(argv: list[str]) -> list[str] | None:
    """Return cli_boot.py argv for upstream subcommands or 'upstream <args...>', else None."""
    if not argv:
        return None
    if argv[0] == "upstream":
        return list(argv[1:])
    if argv[0] in UPSTREAM_SUBCOMMANDS:
        return list(argv)
    return None


def _exec_upstream_cli(upstream_args: list[str]) -> None:
    """Replace the current process with cli_boot.py so upstream CLI handles invocation directly."""
    py_bin = ROOT / "runtime/bin/python"
    runner = str(py_bin) if py_bin.is_file() else sys.executable
    cmd = [runner, "-I", "-X", "utf8", str(ROOT / "cli_boot.py"), *upstream_args]
    os.execv(runner, cmd)


def _activate_shared(*, allow_uninstalled: bool = False) -> dict | None:
    from mocap.runtime_registry import activate

    try:
        return activate(ROOT, "shared")
    except Exception as exc:
        if allow_uninstalled:
            return None
        raise RuntimeError(
            f"Shared Linux runtime is not ready ({exc}). Run './scripts/setup/install_linux.sh' to complete installation."
        ) from None


def _resolve_profile_python(folder_name: str) -> Path:
    env_dir = ROOT / folder_name
    try:
        from mocap.platform_paths import runtime_python

        return runtime_python(env_dir)
    except ImportError:
        if os.name == "nt":
            return env_dir / "python.exe"
        cand = env_dir / "bin/python"
        return cand if cand.exists() else env_dir / "bin/python3"


def _read_os_pretty_name() -> str:
    os_release = Path("/etc/os-release")
    if os_release.is_file():
        try:
            for line in os_release.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
    return platform.platform()


def _detect_wsl2() -> dict:
    kernel = platform.release()
    has_dxg = Path("/dev/dxg").exists()
    wsl_lib_dir = Path("/usr/lib/wsl/lib").is_dir()
    is_wsl = has_dxg or ("microsoft" in kernel.lower()) or ("wsl" in kernel.lower())
    ld_paths = [p for p in os.environ.get("LD_LIBRARY_PATH", "").split(":") if p]
    return {
        "is_wsl2": is_wsl,
        "dev_dxg": has_dxg,
        "wsl_lib_dir": wsl_lib_dir,
        "wsl_lib_in_ld_path": "/usr/lib/wsl/lib" in ld_paths,
        "wslg_available": Path("/mnt/wslg").is_dir() or Path("/tmp/.X11-unix/X0").exists(),
    }


def _access_kind(model) -> tuple[str, bool]:
    """Return (label, is_auto_downloadable) for a mocap.models.Model entry."""
    is_auto = bool(model.download_url or model.drive_id)
    if is_auto:
        return ("auto (URL)" if model.download_url else "auto (GDrive)", True)
    url = (model.url or "").lower()
    if "is.tue.mpg.de" in url:
        return ("gated (MPI-IS license)", False)
    if "huggingface.co" in url:
        return ("gated (HuggingFace)", False)
    return ("manual import", False)


def _group_spec(group: str) -> tuple[set[str], set[str]]:
    """Return (required_keys, optional_keys) for a normalized model group."""
    from mocap.models import MODELS_LIST, STAGE_REQUIREMENTS

    if group == "exmr":
        req = set()
        for st in ("track", "exmr_preprocess", "exmr_features", "exmr", "export"):
            req.update(STAGE_REQUIREMENTS.get(st, ()))
        opt = {"person_reid", "sam31_people"}
        return req, opt - req
    if group == "flowhmr":
        req = set()
        for st in ("track", "flow_features", "flowhmr", "flow_export"):
            req.update(STAGE_REQUIREMENTS.get(st, ()))
        opt = {"flow_vggt", "flow_metadata", "person_reid", "sam31_people", "hand_hamer", "hand_mean", "mano_right"}
        return req, opt - req
    if group == "gvhmr":
        req = set()
        for st in ("track", "features", "gvhmr", "export"):
            req.update(STAGE_REQUIREMENTS.get(st, ()))
        opt = set()
        for st in ("pva", "refine", "footmr", "handflow", "people", "sam31_people"):
            opt.update(STAGE_REQUIREMENTS.get(st, ()))
        return req, opt - req
    if group == "sam31":
        return set(STAGE_REQUIREMENTS.get("sam31_people", ())), set()
    if group == "gemx":
        return set(STAGE_REQUIREMENTS.get("gemx_assets", ())), set()
    if group == "prompthmr":
        req = set(STAGE_REQUIREMENTS.get("prompthmr_assets", ()))
        opt = set(STAGE_REQUIREMENTS.get("prompthmr_camera_assets", ())) - req
        return req, opt
    if group == "mamma":
        all_keys = set(STAGE_REQUIREMENTS.get("mamma_assets", ()))
        opt = {"flow_vggt", "pear_geocalib"} & all_keys
        return all_keys - opt, opt
    all_keys = {m.key for m in MODELS_LIST}
    base_req = set()
    for g in ("exmr", "flowhmr", "gvhmr"):
        r, _ = _group_spec(g)
        base_req.update(r)
    return base_req, all_keys - base_req


def _models_for_download_group(group: str, *, core_only: bool = False):
    from mocap.models import MODELS_LIST

    req, opt = _group_spec(group)
    if group == "all":
        wanted = {m.key for m in MODELS_LIST if m.key != "sam31_people"}
    elif core_only:
        wanted = set(req)
    else:
        wanted = set(req) | (opt - ({"sam31_people"} if group != "sam31" else set()))
        if group == "flowhmr":
            # Match GUI Model Manager: don't pull HaMeR weights for FlowHMR unless requested explicitly
            wanted -= {"hand_hamer", "hand_mean", "mano_right"}
    return [m for m in MODELS_LIST if m.key in wanted]


# ---------------------------------------------------------------------------
# Subcommand: doctor
# ---------------------------------------------------------------------------


def _check_binary_version(exe_path: str, args: list[str], timeout: float = 15.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [exe_path, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        first_line = next((ln.strip() for ln in (proc.stdout + "\n" + proc.stderr).splitlines() if ln.strip()), "")
        if proc.returncode != 0:
            return False, f"exit {proc.returncode}: {first_line}"
        return True, first_line
    except Exception as exc:
        return False, str(exc)


def _collect_disk_headroom(*, threshold_gib: float = 20.0) -> dict:
    """Report free GiB on ROOT and RGB_MOCAP_DATA with warnings when below threshold_gib."""
    data_root_path = Path(os.environ.get("RGB_MOCAP_DATA", ROOT)).expanduser().resolve()
    root_resolved = ROOT.resolve()
    root_disk = shutil.disk_usage(root_resolved)
    data_probe = data_root_path if data_root_path.exists() else next(
        (parent for parent in data_root_path.parents if parent.exists()),
        root_resolved,
    )
    data_disk = shutil.disk_usage(data_probe)
    root_free_gib = round(root_disk.free / GIB, 2)
    root_total_gib = round(root_disk.total / GIB, 2)
    data_free_gib = round(data_disk.free / GIB, 2)
    data_total_gib = round(data_disk.total / GIB, 2)
    warnings: list[str] = []
    if root_free_gib < threshold_gib:
        warnings.append(
            f"Low disk headroom on repo root ({root_resolved}): {root_free_gib:.2f} GiB free (< {threshold_gib:.0f} GiB)"
        )
    if data_free_gib < threshold_gib and data_probe != root_resolved:
        warnings.append(
            f"Low disk headroom on RGB_MOCAP_DATA ({data_root_path}): {data_free_gib:.2f} GiB free (< {threshold_gib:.0f} GiB)"
        )
    return {
        "threshold_gib": threshold_gib,
        "root": {
            "path": str(root_resolved),
            "free_gib": root_free_gib,
            "total_gib": root_total_gib,
            "low": root_free_gib < threshold_gib,
        },
        "data_root": {
            "path": str(data_root_path),
            "probe_path": str(data_probe),
            "free_gib": data_free_gib,
            "total_gib": data_total_gib,
            "low": data_free_gib < threshold_gib,
        },
        "warnings": warnings,
    }


def _detect_remote_gui() -> dict:
    """Detect installed remote desktop / web kiosk binaries and optional GPU render diagnostics."""
    bins = {
        "kasmvnc": shutil.which("kasmvnc") or shutil.which("kasmvncserver") or shutil.which("Xvnc"),
        "selkies": shutil.which("selkies"),
        "selkies-gstreamer": shutil.which("selkies-gstreamer"),
        "openbox": shutil.which("openbox"),
        "Xtigervnc": shutil.which("Xtigervnc"),
        "websockify": shutil.which("websockify"),
    }
    try:
        from tools.web_kiosk_config import diagnose_gpu_rendering
    except ImportError:
        gpu_rendering: dict = {"available": False, "note": "diagnose_gpu_rendering unavailable"}
    except Exception as exc:
        gpu_rendering = {"available": False, "error": str(exc)}
    else:
        try:
            diag = diagnose_gpu_rendering()
            gpu_rendering = diag if isinstance(diag, dict) else {"available": True, "result": diag}
        except Exception as exc:
            gpu_rendering = {"available": False, "error": str(exc)}
    return {
        "tools": {name: bool(path) for name, path in bins.items()},
        "paths": bins,
        "gpu_rendering": gpu_rendering,
    }


def cmd_doctor(args: argparse.Namespace) -> int:
    report: dict = {}
    core_failures: list[str] = []

    # 1. OS, WSL2, Memory, Disk, Display
    wsl_info = _detect_wsl2()
    disk = shutil.disk_usage(ROOT)
    ram_total_gib = None
    ram_avail_gib = None
    try:
        import psutil

        vm = psutil.virtual_memory()
        ram_total_gib = round(vm.total / GIB, 2)
        ram_avail_gib = round(vm.available / GIB, 2)
    except Exception:
        try:
            meminfo = {}
            for ln in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    meminfo[k.strip()] = int(v.strip().split()[0]) * 1024
            if "MemTotal" in meminfo:
                ram_total_gib = round(meminfo["MemTotal"] / GIB, 2)
            if "MemAvailable" in meminfo:
                ram_avail_gib = round(meminfo["MemAvailable"] / GIB, 2)
        except Exception:
            pass

    report["system"] = {
        "os": _read_os_pretty_name(),
        "platform": platform.platform(),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "executable": sys.executable,
        "root": str(ROOT),
        "ram_total_gib": ram_total_gib,
        "ram_available_gib": ram_avail_gib,
        "disk_free_gib": round(disk.free / GIB, 2),
        "disk_total_gib": round(disk.total / GIB, 2),
        "wsl2": wsl_info,
        "display": {
            "DISPLAY": os.environ.get("DISPLAY"),
            "WAYLAND_DISPLAY": os.environ.get("WAYLAND_DISPLAY"),
            "QT_QPA_PLATFORM": os.environ.get("QT_QPA_PLATFORM"),
            "xvfb_run": shutil.which("xvfb-run"),
        },
    }

    # 2. Shared runtime activation in-process
    try:
        shared_info = _activate_shared()
        report["shared_runtime_inproc"] = {"ok": True, **shared_info}
    except Exception as exc:
        report["shared_runtime_inproc"] = {"ok": False, "error": str(exc)}
        core_failures.append(f"shared runtime activate(): {exc}")

    # 3. GPU & VRAM via torch.cuda
    cuda_report: dict = {"ok": False, "cuda_available": False}
    try:
        import torch

        cuda_report["torch_version"] = str(torch.__version__)
        cuda_report["cuda_runtime"] = str(torch.version.cuda)
        cuda_report["cudnn_version"] = torch.backends.cudnn.version() if torch.backends.cudnn.is_available() else None
        cuda_report["cuda_available"] = bool(torch.cuda.is_available())
        if cuda_report["cuda_available"]:
            cuda_report["device_count"] = int(torch.cuda.device_count())
            cuda_report["gpu_name"] = torch.cuda.get_device_name(0)
            cuda_report["compute_capability"] = list(torch.cuda.get_device_capability(0))
            free_b, total_b = torch.cuda.mem_get_info(0)
            cuda_report["vram_free_gib"] = round(free_b / GIB, 2)
            cuda_report["vram_total_gib"] = round(total_b / GIB, 2)
            x = torch.arange(4096, device="cuda", dtype=torch.float32).reshape(64, 64)
            matmul_val = float((x @ x.T).sum().item())
            torch.cuda.synchronize()
            del x
            torch.cuda.empty_cache()
            cuda_report["cuda_matmul_verified"] = matmul_val > 0
            cuda_report["ok"] = bool(cuda_report["cuda_matmul_verified"])
            if not cuda_report["ok"]:
                core_failures.append("CUDA tensor matmul verification returned unexpected result")
        else:
            core_failures.append("torch.cuda.is_available() is False")
    except Exception as exc:
        cuda_report["error"] = str(exc)
        core_failures.append(f"torch.cuda check failed: {exc}")
    report["gpu"] = cuda_report

    # 4. FFmpeg / FFprobe via mocap.video.executable
    video_report: dict = {}
    for tool_name in ("ffmpeg", "ffprobe"):
        try:
            from mocap.video import executable as video_executable

            resolved = video_executable(tool_name)
            ok, ver = _check_binary_version(resolved, ["-version"])
            video_report[tool_name] = {"ok": ok, "path": resolved, "version": ver}
            if not ok:
                core_failures.append(f"{tool_name} failed: {ver}")
        except Exception as exc:
            video_report[tool_name] = {"ok": False, "error": str(exc)}
            core_failures.append(f"{tool_name} missing: {exc}")
    report["video_tools"] = video_report

    # 5. Headless Blender via mocap.retarget.runtime
    try:
        from mocap.retarget.runtime import blender as resolve_blender

        blender_bin = str(resolve_blender())
        ok, ver = _check_binary_version(blender_bin, ["--background", "--factory-startup", "--version"], timeout=25.0)
        report["blender"] = {"ok": ok, "path": blender_bin, "version": ver}
        if not ok:
            core_failures.append(f"headless blender failed: {ver}")
    except Exception as exc:
        report["blender"] = {"ok": False, "error": str(exc)}
        core_failures.append(f"blender missing: {exc}")

    # 6. Native C++ _motion_correction solver via mocap.correction.backend
    try:
        from mocap.correction import backend as correction_backend

        mc_mod = correction_backend()
        anat_ver = getattr(mc_mod, "rgb_mocap_anatomical_version", None)
        has_fn = callable(getattr(mc_mod, "correct_motion", None))
        mc_ok = (anat_ver == 1) and has_fn
        report["motion_correction"] = {
            "ok": mc_ok,
            "module_path": getattr(mc_mod, "__file__", None),
            "anatomical_version": anat_ver,
            "has_correct_motion": has_fn,
        }
        if not mc_ok:
            core_failures.append(
                f"_motion_correction incompatible (anatomical_version={anat_ver}, has_correct_motion={has_fn})"
            )
    except Exception as exc:
        report["motion_correction"] = {"ok": False, "error": str(exc)}
        core_failures.append(f"_motion_correction failed to load: {exc}")

    # 6b. PySide6 Qt6 XCB platform plugin shared-library check (Linux GUI readiness)
    if os.name != "nt":
        qxcb_path = ROOT / "runtime_gui/PySide6/Qt/plugins/platforms/libqxcb.so"
        qt_lib_dir = ROOT / "runtime_gui/PySide6/Qt/lib"
        if qxcb_path.is_file():
            missing_xcb: list[str] = []
            dlopen_err: str | None = None
            check_env = dict(os.environ)
            ld_items = [p for p in check_env.get("LD_LIBRARY_PATH", "").split(":") if p]
            if qt_lib_dir.is_dir() and str(qt_lib_dir) not in ld_items:
                ld_items.insert(0, str(qt_lib_dir))
            check_env["LD_LIBRARY_PATH"] = ":".join(ld_items)
            ldd_bin = shutil.which("ldd")
            if ldd_bin:
                try:
                    ldd_proc = subprocess.run(
                        [ldd_bin, str(qxcb_path)],
                        env=check_env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=10.0,
                    )
                    for ln in ldd_proc.stdout.splitlines():
                        if "not found" in ln:
                            missing_xcb.append(ln.strip())
                except Exception as exc:
                    dlopen_err = str(exc)
            if not missing_xcb:
                try:
                    dl_proc = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-c",
                            "import ctypes, sys; ctypes.CDLL(sys.argv[1])",
                            str(qxcb_path),
                        ],
                        env=check_env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=10.0,
                    )
                    if dl_proc.returncode != 0:
                        dlopen_err = (dl_proc.stderr.strip() or dl_proc.stdout.strip()).splitlines()[-1]
                except Exception as exc:
                    dlopen_err = str(exc)
            xcb_ok = (len(missing_xcb) == 0) and (dlopen_err is None)
            report["qt_xcb"] = {
                "ok": xcb_ok,
                "path": str(qxcb_path),
                "missing_libs": missing_xcb,
                **({"error": dlopen_err} if dlopen_err else {}),
            }
        else:
            report["qt_xcb"] = {"ok": False, "path": str(qxcb_path), "missing_libs": [], "error": "libqxcb.so not found"}

    # 7. Subprocess activate() check across all 6 core profiles
    profiles_report: dict = {}
    try:
        from mocap.runtime_registry import PROFILES

        for prof_key in ("shared", "gui", "flow", "hand", "htd", "exmr"):
            spec = PROFILES[prof_key]
            base_spec = PROFILES[spec["base"]] if spec["base"] else spec
            py_bin = _resolve_profile_python(base_spec["folder"])
            if not py_bin.is_file():
                profiles_report[prof_key] = {"ok": False, "python": str(py_bin), "error": "Interpreter binary missing"}
                core_failures.append(f"profile '{prof_key}' interpreter missing: {py_bin}")
                continue
            try:
                proc = subprocess.run(
                    [str(py_bin), "-I", "-X", "utf8", str(ROOT / "worker_boot.py"), "--runtime-check", prof_key],
                    cwd=str(ROOT),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30.0,
                )
                if proc.returncode == 0:
                    payload = json.loads(proc.stdout.strip().splitlines()[-1])
                    profiles_report[prof_key] = {
                        "ok": True,
                        "python": payload.get("python", str(py_bin)),
                        "packages": payload.get("packages", {}),
                    }
                else:
                    err_msg = (proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}").splitlines()[-1]
                    profiles_report[prof_key] = {"ok": False, "python": str(py_bin), "error": err_msg}
                    core_failures.append(f"profile '{prof_key}' activate() failed: {err_msg}")
            except Exception as exc:
                profiles_report[prof_key] = {"ok": False, "python": str(py_bin), "error": str(exc)}
                core_failures.append(f"profile '{prof_key}' check error: {exc}")
    except Exception as exc:
        profiles_report["_error"] = str(exc)
        core_failures.append(f"runtime_registry load error: {exc}")
    report["profiles"] = profiles_report

    # 8. .setup/git-runtime-state.json & SETUP_RECEIPT.json & optional runtimes
    setup_report: dict = {}
    pending_sync = (ROOT / ".setup/git-sync.pending").exists()
    setup_report["git_sync_pending"] = pending_sync
    if pending_sync:
        core_failures.append(".setup/git-sync.pending is present (incomplete install/update)")

    state_path = ROOT / ".setup/git-runtime-state.json"
    if state_path.is_file():
        try:
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
            hash_checks = {}
            all_match = True
            for key, rel_file in (
                ("lock_sha256", "installer/runtime-lock.json"),
                ("registry_sha256", "mocap/runtime_registry.py"),
                ("support_sha256", "installer/git-support-lock.json"),
                ("assets_sha256", "installer/external-assets.json"),
            ):
                actual_sha = hashlib.sha256((ROOT / rel_file).read_bytes()).hexdigest()
                matched = state_data.get(key) == actual_sha
                hash_checks[key] = matched
                all_match &= matched
            setup_report["git_runtime_state"] = {
                "ok": all_match,
                "path": str(state_path),
                "hashes_match": hash_checks,
            }
            if not all_match:
                core_failures.append(".setup/git-runtime-state.json SHA-256 mismatch with source files")
        except Exception as exc:
            setup_report["git_runtime_state"] = {"ok": False, "path": str(state_path), "error": str(exc)}
            core_failures.append(f".setup/git-runtime-state.json invalid: {exc}")
    else:
        setup_report["git_runtime_state"] = {"ok": False, "path": str(state_path), "error": "File not found"}
        core_failures.append(".setup/git-runtime-state.json missing (run ./scripts/setup/install_linux.sh)")

    receipt_path = ROOT / "SETUP_RECEIPT.json"
    if receipt_path.is_file():
        try:
            rcpt = json.loads(receipt_path.read_text(encoding="utf-8"))
            expected_groups = {"shared", "gui", "flow", "hand", "htd", "exmr"}
            have_runtimes = set(rcpt.get("runtimes", {}).keys())
            have_group_ids = set(rcpt.get("group_ids", {}).keys())
            rcpt_ok = (
                rcpt.get("schema") == 1
                and expected_groups.issubset(have_runtimes)
                and expected_groups.issubset(have_group_ids)
            )
            setup_report["setup_receipt"] = {
                "ok": rcpt_ok,
                "path": str(receipt_path),
                "version": rcpt.get("version"),
                "runtimes": sorted(have_runtimes),
            }
            if not rcpt_ok:
                core_failures.append("SETUP_RECEIPT.json missing required runtime groups")
        except Exception as exc:
            setup_report["setup_receipt"] = {"ok": False, "path": str(receipt_path), "error": str(exc)}
            core_failures.append(f"SETUP_RECEIPT.json invalid: {exc}")
    else:
        setup_report["setup_receipt"] = {"ok": False, "path": str(receipt_path), "error": "File not found"}
        core_failures.append("SETUP_RECEIPT.json missing (run ./scripts/setup/install_linux.sh)")

    optional_receipts = {
        "camera_alignment": ROOT / ".setup/camera-alignment.json",
        "sam31": ROOT / "runtime_sam31/runtime.json",
        "gemx": ROOT / ".setup/gemx-runtime.json",
        "prompthmr": ROOT / ".setup/prompthmr-runtime.json",
        "prompthmr_camera": ROOT / ".setup/prompthmr-camera-runtime.json",
        "mamma": ROOT / ".setup/mamma-runtime.json",
        "sambody4d": ROOT / ".setup/sambody4d-runtime.json",
        "gnm": ROOT / ".setup/gnm-runtime.json",
    }
    setup_report["optional_runtimes"] = {
        name: (p.is_file() or (name == "camera_alignment" and (ROOT / ".setup/pear-alignment.json").is_file()))
        for name, p in optional_receipts.items()
    }
    report["setup"] = setup_report

    try:
        from mocap.sambody4d_runtime import status as sambody4d_status

        report["sambody4d"] = sambody4d_status(ROOT)
    except Exception as exc:
        report["sambody4d"] = {"installed": False, "error": str(exc)}

    try:
        from mocap.gnm_runtime import status as gnm_status

        report["gnm"] = gnm_status(ROOT)
    except Exception as exc:
        report["gnm"] = {"installed": False, "error": str(exc)}

    # 9. Model weights readiness summary
    models_summary: dict = {}
    try:
        from mocap.models import BY_KEY, MODELS_LIST, ready

        ready_keys = {m.key for m in MODELS_LIST if ready(m)}
        by_group = {}
        for grp in ("exmr", "flowhmr", "gvhmr", "sam31", "gemx", "prompthmr", "mamma"):
            req_keys, opt_keys = _group_spec(grp)
            req_ready = sorted(req_keys & ready_keys)
            req_missing = sorted(req_keys - ready_keys)
            req_missing_auto = [k for k in req_missing if _access_kind(BY_KEY[k])[1]]
            req_missing_gated = [k for k in req_missing if not _access_kind(BY_KEY[k])[1]]
            by_group[grp] = {
                "required_ready": len(req_ready),
                "required_total": len(req_keys),
                "optional_ready": len(opt_keys & ready_keys),
                "optional_total": len(opt_keys),
                "ready": len(req_missing) == 0,
                "missing_auto": req_missing_auto,
                "missing_gated": req_missing_gated,
            }
        models_summary = {
            "models_dir": str((Path(os.environ.get("RGB_MOCAP_DATA", ROOT)).resolve()) / "models"),
            "total_registered": len(MODELS_LIST),
            "total_ready": len(ready_keys),
            "total_missing": len(MODELS_LIST) - len(ready_keys),
            "groups": by_group,
        }
    except Exception as exc:
        models_summary = {"error": str(exc)}
    report["models"] = models_summary
    report["disk"] = _collect_disk_headroom()
    report["remote_gui"] = _detect_remote_gui()

    overall_ok = len(core_failures) == 0
    report["ok"] = overall_ok
    report["failures"] = core_failures

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if overall_ok else 1

    def tag(ok: bool) -> str:
        return "[OK]  " if ok else "[FAIL]"

    sys_info = report["system"]
    wsl = sys_info["wsl2"]
    print("=== RGB MoCap Linux System Doctor ===")
    print(f"[INFO] OS / Kernel : {sys_info['os']} ({sys_info['kernel']}, {sys_info['arch']})")
    if wsl["is_wsl2"]:
        print(
            f"[INFO] WSL2        : detected (/dev/dxg={wsl['dev_dxg']}, "
            f"/usr/lib/wsl/lib in LD_LIBRARY_PATH={wsl['wsl_lib_in_ld_path']}, WSLg={wsl['wslg_available']})"
        )
    print(
        f"[INFO] Resources   : RAM {sys_info['ram_available_gib']}/{sys_info['ram_total_gib']} GiB avail | "
        f"Disk {sys_info['disk_free_gib']}/{sys_info['disk_total_gib']} GiB free"
    )
    disk_info = report["disk"]
    disk_lvl = "[WARN]" if disk_info["warnings"] else "[INFO]"
    print(
        f"{disk_lvl} Disk Space  : ROOT={disk_info['root']['free_gib']:.2f} GiB free ({disk_info['root']['path']}) | "
        f"DATA={disk_info['data_root']['free_gib']:.2f} GiB free ({disk_info['data_root']['path']})"
    )
    for w in disk_info["warnings"]:
        print(f"[WARN] Disk Warning: {w}")
    disp = sys_info["display"]
    print(
        f"[INFO] Display     : DISPLAY={disp['DISPLAY'] or '-'} | WAYLAND={disp['WAYLAND_DISPLAY'] or '-'} | "
        f"xvfb-run={'yes' if disp['xvfb_run'] else 'no'}"
    )
    rgui = report["remote_gui"]
    rgui_tools = ", ".join(
        f"{name}={'yes' if present else 'no'}"
        for name, present in rgui["tools"].items()
    )
    print(f"[INFO] Remote GUI  : {rgui_tools}")
    gpu_ren = rgui.get("gpu_rendering") or {}
    if gpu_ren.get("available") is False and gpu_ren.get("note"):
        print(f"[INFO] GPU Render  : {gpu_ren['note']}")
    elif gpu_ren.get("error"):
        print(f"[WARN] GPU Render  : {gpu_ren['error']}")
    elif gpu_ren:
        print(f"[INFO] GPU Render  : {json.dumps(gpu_ren, ensure_ascii=False)}")

    print("\n--- Core Runtimes & Native Components ---")
    gpu = report["gpu"]
    if gpu.get("ok"):
        cc = ".".join(map(str, gpu["compute_capability"]))
        print(
            f"{tag(True)} GPU / CUDA  : {gpu['gpu_name']} (CC {cc}, "
            f"{gpu['vram_free_gib']}/{gpu['vram_total_gib']} GiB free, "
            f"torch {gpu['torch_version']}, CUDA {gpu['cuda_runtime']}, matmul verified)"
        )
    else:
        print(f"{tag(False)} GPU / CUDA  : {gpu.get('error', 'CUDA unavailable')}")

    for tool_name in ("ffmpeg", "ffprobe"):
        vt = report["video_tools"][tool_name]
        if vt.get("ok"):
            print(f"{tag(True)} {tool_name:<11} : {vt['path']} ({vt['version']})")
        else:
            print(f"{tag(False)} {tool_name:<11} : {vt.get('error') or vt.get('version')}")

    bl = report["blender"]
    if bl.get("ok"):
        print(f"{tag(True)} blender     : {bl['path']} ({bl['version']})")
    else:
        print(f"{tag(False)} blender     : {bl.get('error') or bl.get('version')}")

    mc = report["motion_correction"]
    if mc.get("ok"):
        print(f"{tag(True)} C++ solver  : {mc['module_path']} (anatomical v{mc['anatomical_version']})")
    else:
        print(f"{tag(False)} C++ solver  : {mc.get('error', 'invalid module')}")

    if "qt_xcb" in report:
        qx = report["qt_xcb"]
        if qx.get("ok"):
            print(f"{tag(True)} Qt6 xcb     : {qx['path']} (all XCB shared libs & dlopen verified)")
        else:
            detail = ", ".join(qx.get("missing_libs") or []) or qx.get("error", "unavailable")
            print(
                f"[WARN] Qt6 xcb     : {detail} "
                "(for Desktop/Xvfb GUI install: apt-get install -y libxcb-icccm4 libxcb-keysyms1 libxcb-cursor0 libxkbcommon-x11-0)"
            )

    print("\n--- Isolated Worker Profile Checks (worker_boot.py --runtime-check) ---")
    for prof_key in ("shared", "gui", "flow", "hand", "htd", "exmr"):
        pr = report["profiles"].get(prof_key, {})
        if pr.get("ok"):
            pkgs = ", ".join(f"{k}=={v}" for k, v in pr.get("packages", {}).items())
            print(f"{tag(True)} {prof_key:<11} : {pkgs}")
        else:
            print(f"{tag(False)} {prof_key:<11} : {pr.get('error', 'unavailable')}")

    print("\n--- Setup & Lock Receipts ---")
    grs = report["setup"]["git_runtime_state"]
    rcp = report["setup"]["setup_receipt"]
    print(f"{tag(grs.get('ok', False))} git-runtime-state.json : {'verified' if grs.get('ok') else grs.get('error', 'hash mismatch')}")
    print(f"{tag(rcp.get('ok', False))} SETUP_RECEIPT.json     : {'verified (v' + str(rcp.get('version')) + ')' if rcp.get('ok') else rcp.get('error', 'invalid')}")
    opt_ready = [k for k, v in report["setup"]["optional_runtimes"].items() if v]
    print(f"[INFO] Optional runtimes ready: {', '.join(opt_ready) if opt_ready else 'none'}")

    print("\n--- Model Weights Readiness ---")
    ms = report["models"]
    if "groups" in ms:
        print(f"[INFO] Total registered weights ready: {ms['total_ready']}/{ms['total_registered']} ({ms['models_dir']})")
        for grp in ("exmr", "flowhmr", "gvhmr", "sam31", "gemx", "prompthmr", "mamma"):
            gs = ms["groups"][grp]
            status_lbl = "[OK]  " if gs["ready"] else "[WARN]"
            detail = f"{gs['required_ready']}/{gs['required_total']} required ready"
            if gs["optional_total"]:
                detail += f" (+{gs['optional_ready']}/{gs['optional_total']} optional)"
            if gs["missing_gated"]:
                detail += f" | gated missing: {', '.join(gs['missing_gated'])}"
            print(f"{status_lbl} {grp:<11} : {detail}")
    else:
        print(f"[WARN] Could not inspect models: {ms.get('error')}")

    sb = report.get("sambody4d")
    if isinstance(sb, dict):
        ck = sb.get("checkpoints") or {}
        pub_r = len(ck.get("public_ready", []))
        pub_t = pub_r + len(ck.get("public_missing", []))
        gat_r = len(ck.get("gated_ready", []))
        gat_t = gat_r + len(ck.get("gated_missing", []))
        sb_lbl = "[OK]  " if (sb.get("installed") and ck.get("core_ready")) else ("[INFO]" if sb.get("installed") else "[WARN]")
        rt_desc = "installed (CUDA verified)" if (sb.get("installed") and sb.get("cuda_verified")) else ("installed" if sb.get("installed") else "not installed")
        extra = ""
        if ck.get("gated_missing"):
            extra = f" | gated missing: {', '.join(ck['gated_missing'])}"
        print(f"{sb_lbl} {'sambody4d':<11} : runtime {rt_desc}; public {pub_r}/{pub_t}, gated {gat_r}/{gat_t}{extra}")

    gnm = report.get("gnm")
    if isinstance(gnm, dict):
        ck = gnm.get("checkpoints") or {}
        req_r = len(ck.get("required_ready_keys", []))
        req_t = req_r + len(ck.get("required_missing", []))
        opt_r = len(ck.get("optional_ready", []))
        opt_t = opt_r + len(ck.get("optional_missing", []))
        gnm_lbl = "[OK]  " if (gnm.get("installed") and ck.get("required_ready")) else ("[INFO]" if gnm.get("installed") else "[WARN]")
        jax_tag = f" (JAX: {gnm['jax_backend']})" if gnm.get("jax_backend") else ""
        rt_desc = f"installed{jax_tag}" if gnm.get("installed") else "not installed"
        extra = f" | missing: {', '.join(ck['required_missing'])}" if ck.get("required_missing") else ""
        print(f"{gnm_lbl} {'gnm':<11} : runtime {rt_desc}; required {req_r}/{req_t}, optional {opt_r}/{opt_t}{extra}")

    print("\n--- Summary ---")
    if overall_ok:
        print("Result: PASS (all core Linux runtimes, CUDA, FFmpeg, Blender, and native C++ solver verified).")
        return 0
    print(f"Result: FAIL ({len(core_failures)} core check(s) failed):")
    for item in core_failures:
        print(f"  - {item}")
    return 1


# ---------------------------------------------------------------------------
# Subcommand: models (list | download | import)
# ---------------------------------------------------------------------------


def _normalize_group(raw: str) -> str:
    key = raw.strip().lower()
    if key not in MODEL_GROUP_ALIASES:
        valid = ", ".join(sorted(MODEL_GROUP_ALIASES))
        raise ValueError(f"Unknown model group '{raw}'. Choose from: {valid}")
    return MODEL_GROUP_ALIASES[key]


def cmd_models_list(args: argparse.Namespace) -> int:
    _activate_shared(allow_uninstalled=True)
    from mocap.models import MODELS_LIST, manual_download_page, ready
    from mocap.paths import MODEL_FILES, MODELS

    grp = _normalize_group(args.group) if args.group else "all"
    req_keys, opt_keys = _group_spec(grp)
    wanted = req_keys | opt_keys if grp != "all" else {m.key for m in MODELS_LIST}

    rows = []
    for m in MODELS_LIST:
        if m.key not in wanted:
            continue
        access_label, is_auto = _access_kind(m)
        is_ready = ready(m)
        requirement = "required" if m.key in req_keys else "optional"
        if grp == "flowhmr" and m.key == "flow_vggt":
            requirement = "optional (moving-cam)"
        rows.append(
            {
                "key": m.key,
                "name": m.name,
                "requirement": requirement,
                "access": access_label,
                "auto_download": is_auto,
                "ready": is_ready,
                "in_place": m.key in MODEL_FILES,
                "minimum_bytes": m.minimum_bytes,
                "path": str(m.path),
                "download_page": manual_download_page(m.key),
            }
        )

    if args.json:
        print(json.dumps({"group": grp, "models": rows}, indent=2, ensure_ascii=False))
        return 0

    title = f"Model Registry ({grp})" if grp != "all" else "Model Registry (all)"
    print(f"=== {title} ===")
    print(f"{'KEY':<28} {'STATUS':<16} {'REQ':<21} {'SOURCE':<24} {'MIN SIZE':>10}  LOCATION")
    print("-" * 128)
    for r, m in zip(rows, (m for m in MODELS_LIST if m.key in wanted)):
        status_str = ("READY (in place)" if r["in_place"] else "READY") if r["ready"] else "MISSING"
        size_str = (
            f"{m.minimum_bytes / GIB:.2f} GiB"
            if m.minimum_bytes >= 0.5 * GIB
            else f"{m.minimum_bytes / MIB:.1f} MiB"
            if m.minimum_bytes >= MIB
            else f"{m.minimum_bytes} B"
        )
        location = str(m.path) if (r["in_place"] or MODELS != ROOT / "models") else f"models/{m.relative}"
        print(
            f"{r['key']:<28} {status_str:<16} {r['requirement']:<21} "
            f"{r['access']:<24} {size_str:>10}  {location}"
        )
    ready_cnt = sum(1 for r in rows if r["ready"])
    gated_missing = [r["key"] for r in rows if not r["ready"] and not r["auto_download"]]
    print("-" * 128)
    print(f"Summary: {ready_cnt}/{len(rows)} ready.")
    if gated_missing:
        print(
            "Gated/manual models still missing (obtain from upstream & import via "
            "`./scripts/run/rgbmocap-cli.sh models import <key> <file>`):"
        )
        for k in gated_missing:
            print(f"  - {k:<24} -> {manual_download_page(k)}")
    return 0


def cmd_models_download(args: argparse.Namespace) -> int:
    _activate_shared()
    from mocap.models import BY_KEY, download, manual_download_page, ready

    if not args.keys and not args.for_group:
        print(
            "Error: specify one or more model keys or `--for {exmr,gvhmr,flow,sam31,gemx,prompthmr,mamma,all}`.",
            file=sys.stderr,
        )
        return 2

    target_keys: list[str] = []
    gated_skipped: list[str] = []

    if args.for_group:
        for raw_g in args.for_group:
            for part in raw_g.split(","):
                if not part.strip():
                    continue
                grp = _normalize_group(part)
                for m in _models_for_download_group(grp, core_only=args.core_only):
                    _, is_auto = _access_kind(m)
                    if is_auto:
                        if m.key not in target_keys:
                            target_keys.append(m.key)
                    elif not ready(m) and m.key not in gated_skipped:
                        gated_skipped.append(m.key)

    for key in args.keys:
        if key not in BY_KEY:
            print(f"Error: unknown model key '{key}'. Run `./scripts/run/rgbmocap-cli.sh models list` to view valid keys.", file=sys.stderr)
            return 2
        m = BY_KEY[key]
        _, is_auto = _access_kind(m)
        if not is_auto:
            print(
                f"Error: '{key}' ({m.name}) requires manual license acceptance / download.\n"
                f"  1. Download from: {manual_download_page(key)}\n"
                f"  2. Import via:    ./scripts/run/rgbmocap-cli.sh models import {key} /path/to/{m.path.name}",
                file=sys.stderr,
            )
            return 2
        if key not in target_keys:
            target_keys.append(key)

    failures = 0
    for idx, key in enumerate(target_keys, 1):
        m = BY_KEY[key]
        if ready(m):
            print(f"[{idx}/{len(target_keys)}] {key} ({m.name}): already READY -> {m.path}")
            continue
        print(f"[{idx}/{len(target_keys)}] Downloading {key} ({m.name})...")
        last_print = 0.0

        def _on_progress(_kind: str, **info) -> None:
            nonlocal last_print
            now = time.monotonic()
            cur = info.get("current", 0) or 0
            tot = info.get("total", 0) or 0
            msg = info.get("message", "")
            if tot > 0:
                if now - last_print < 1.0 and cur < tot:
                    return
                last_print = now
                pct = 100.0 * cur / tot
                print(f"  {msg}: {cur / MIB:.1f} / {tot / MIB:.1f} MiB ({pct:.1f}%)", flush=True)
            elif msg and now - last_print >= 1.0:
                last_print = now
                print(f"  {msg}", flush=True)

        try:
            dest = download(key, progress=_on_progress)
            print(f"  [OK] Saved & verified -> {dest}")
        except Exception as exc:
            failures += 1
            print(f"  [FAIL] {key}: {exc}", file=sys.stderr)

    if gated_skipped:
        print("\nNote: the following gated models require manual download and import:")
        for k in gated_skipped:
            m = BY_KEY[k]
            print(f"  - {k:<20} ({m.path.name}): {manual_download_page(k)}")
            print(f"    Import command: ./scripts/run/rgbmocap-cli.sh models import {k} /path/to/{m.path.name}")

    return 1 if failures else 0


def cmd_models_import(args: argparse.Namespace) -> int:
    _activate_shared()
    from mocap.models import BY_KEY, import_model_file, ready
    from mocap.storage import atomic_json, hard_link, sha256

    key = args.key.strip()
    if key not in BY_KEY:
        print(f"Error: unknown model key '{key}'. Run `./scripts/run/rgbmocap-cli.sh models list` to see all keys.", file=sys.stderr)
        return 2

    src = Path(args.path).expanduser().resolve()
    if not src.is_file():
        print(f"Error: file not found: {src}", file=sys.stderr)
        return 2

    model = BY_KEY[key]
    print(f"Importing '{key}' ({model.name}) from {src} ...")

    temp_dir_ctx = None
    import_src = src
    try:
        # import_model_file enforces exact filename match (SMPLX_NEUTRAL.npz / SMPL_NEUTRAL.pkl) for body models
        expected_name = Path(model.relative).name
        if key in {"smplx", "smpl"} and src.name.lower() != expected_name.lower():
            if args.in_place:
                print(
                    f"Error: in-place import for '{key}' requires exact filename '{expected_name}' (got '{src.name}').",
                    file=sys.stderr,
                )
                return 2
            temp_dir_ctx = tempfile.TemporaryDirectory(prefix="rgbmocap-import-")
            staged = Path(temp_dir_ctx.name) / expected_name
            try:
                hard_link(src, staged)
            except OSError:
                shutil.copy2(src, staged)
            import_src = staged

        dest = import_model_file(key, import_src, in_place=args.in_place)

        # Ensure .receipt.json with stat + sha256 exists for smplx/smpl as well (without altering dest's mtime)
        if key in {"smplx", "smpl"} and dest.is_file():
            receipt_path = model.receipt
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            st = dest.stat()
            atomic_json(
                receipt_path,
                {
                    "source": str(src),
                    "sha256": sha256(dest),
                    "stat": [st.st_size, st.st_mtime_ns],
                    "manual_import": True,
                },
            )
    except Exception as exc:
        print(f"Error importing '{key}': {exc}", file=sys.stderr)
        return 1
    finally:
        if temp_dir_ctx is not None:
            temp_dir_ctx.cleanup()

    if not ready(model):
        print(f"Error: '{key}' failed post-import readiness verification at {dest}", file=sys.stderr)
        return 1

    receipt_info = model.receipt
    print(f"[OK] '{key}' is READY -> {dest}")
    if receipt_info.is_file():
        print(f"     Receipt verified -> {receipt_info}")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: run (Full Headless Pipeline)
# ---------------------------------------------------------------------------


def _build_worker_env(*, resource_mode: str, moving_camera: bool) -> dict[str, str]:
    from mocap.resource_safety import load as load_resource_safety

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["RGB_MOCAP_MANAGED"] = "1"
    env["RGB_MOCAP_DATA"] = os.environ.get("RGB_MOCAP_DATA", str(ROOT))

    if resource_mode in ("low_vram", "low_memory"):
        env["RGB_MOCAP_COMPUTE_MODE"] = "low_memory"
        env["RGB_MOCAP_RESOURCE_SAFETY"] = "1"
    elif resource_mode == "throughput":
        env["RGB_MOCAP_COMPUTE_MODE"] = "auto"
        env["RGB_MOCAP_RESOURCE_SAFETY"] = "0"
    else:
        env["RGB_MOCAP_COMPUTE_MODE"] = "auto"
        env["RGB_MOCAP_RESOURCE_SAFETY"] = "1" if load_resource_safety() else "0"

    env["RGB_MOCAP_FLOW_INTERVAL"] = "0" if moving_camera else "-1"
    env["RGB_MOCAP_FLOW_FAST_SAM"] = "1"
    env["RGB_MOCAP_FLOW_BATCH4"] = "1"
    env["RGB_MOCAP_FLOW_GPU_CROP"] = "1"
    env["RGB_MOCAP_FLOW_HAND_STRIDE4"] = "1"
    env["RGB_MOCAP_FLOW_HAMER"] = "0"
    env["RGB_MOCAP_EXMR_OPTIONS"] = json.dumps(
        {"static_camera": not moving_camera, "smoothing": "global"}
    )
    return env


def _run_worker_stage(stage: str, stage_args: list[str], env: dict[str, str]) -> None:
    """Spawn a worker via mocap.paths.worker_command, stream @@MOCAP@@ events, and raise RuntimeError on failure."""
    from mocap.paths import worker_command

    cmd = worker_command(stage, *stage_args)
    print(f"\n>>> Stage [{stage}] starting...", flush=True)

    stderr_tail: deque[str] = deque(maxlen=40)
    worker_error: str | None = None
    blocked_models: list[str] | None = None
    last_progress_time = 0.0
    last_progress_msg = ""
    is_tty = sys.stdout.isatty()
    inline_active = False

    stage_env = dict(env)
    if os.name != "nt" and stage in ("gemx_reconstruct", "gemx_correct"):
        from mocap.gemx_runtime import posix_library_path
        ld_path = posix_library_path(stage_env.get("LD_LIBRARY_PATH", ""))
        if ld_path:
            stage_env["LD_LIBRARY_PATH"] = ld_path

    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        env=stage_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="backslashreplace",
        bufsize=1,
        start_new_session=(os.name != "nt"),
    )

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        for raw_err in proc.stderr:
            line = raw_err.rstrip("\r\n")
            if line:
                stderr_tail.append(line)
                print(f"  [{stage}:stderr] {line}", file=sys.stderr, flush=True)

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    def _clear_inline() -> None:
        nonlocal inline_active
        if inline_active:
            print("", flush=True)
            inline_active = False

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            if not line.startswith(MOCAP_PREFIX):
                _clear_inline()
                print(f"  [{stage}] {line}", flush=True)
                continue

            try:
                event = json.loads(line[len(MOCAP_PREFIX) :])
            except ValueError:
                _clear_inline()
                print(f"  [{stage}] {line}", flush=True)
                continue

            if not isinstance(event, dict):
                continue
            ev_type = event.get("type", "")

            if ev_type == "progress":
                msg = str(event.get("message") or event.get("phase") or "Working...")
                cur = event.get("current", 0) or 0
                tot = event.get("total", 0) or 0
                now = time.monotonic()
                if tot and tot > 0:
                    pct = 100.0 * float(cur) / float(tot)
                    formatted = f"  [{stage}] {msg} ({cur}/{tot}, {pct:.1f}%)"
                else:
                    formatted = f"  [{stage}] {msg}"

                if is_tty:
                    print("\r" + formatted[:118].ljust(118), end="", flush=True)
                    inline_active = True
                elif msg != last_progress_msg or (now - last_progress_time >= 1.5) or (tot and cur >= tot):
                    print(formatted, flush=True)
                    last_progress_time = now
                    last_progress_msg = msg

            elif ev_type in ("info", "resource_mode"):
                _clear_inline()
                print(f"  [{stage}] {event.get('message', '')}", flush=True)

            elif ev_type == "compute_plan":
                _clear_inline()
                print(
                    f"  [{stage}] Compute plan: mode={event.get('mode')}, threads={event.get('threads')}, "
                    f"frames={event.get('frames')}, free_vram={event.get('free_vram_gib')} GiB, "
                    f"avail_ram={event.get('available_ram_gib')} GiB",
                    flush=True,
                )

            elif ev_type == "batch_item_start":
                _clear_inline()
                print(
                    f"  [{stage}] Phase '{event.get('phase')}' -> {event.get('stage')} "
                    f"(actor/take {event.get('index')}/{event.get('count')})",
                    flush=True,
                )

            elif ev_type == "complete":
                _clear_inline()
                if not event.get("batch_inner"):
                    elapsed = float(event.get("elapsed", 0.0) or 0.0)
                    cached_note = " (cached)" if event.get("cached") else ""
                    out_note = f" -> {event['output']}" if event.get("output") else ""
                    print(f"<<< Stage [{stage}] complete in {elapsed:.2f}s{cached_note}{out_note}", flush=True)

            elif ev_type in ("failed", "blocked"):
                _clear_inline()
                worker_error = str(event.get("message") or "Worker reported failure.")
                if event.get("models"):
                    blocked_models = list(event["models"])
                print(f"  [{stage}:ERROR] {worker_error}", file=sys.stderr, flush=True)

        proc.wait()
        err_thread.join(timeout=5.0)
        _clear_inline()
    except KeyboardInterrupt:
        _clear_inline()
        if proc.poll() is None:
            try:
                if os.name != "nt":
                    import signal

                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()
                proc.wait()
        raise

    if proc.returncode != 0 or worker_error is not None:
        code = proc.returncode if proc.returncode != 0 else 1
        detail = worker_error or ("\n".join(list(stderr_tail)[-10:]) if stderr_tail else f"Worker exited with code {code}")
        if blocked_models:
            detail += f" (missing models: {', '.join(blocked_models)})"
        err = RuntimeError(f"Stage '{stage}' failed (exit {code}): {detail}")
        err.exit_code = code  # type: ignore[attr-defined]
        raise err


def _resolve_blend_bundle_target(requested_blend: Path) -> Path:
    """Resolve a .blend target matching mocap.blend_support.Bundle's new-bundle-folder contract."""
    target = requested_blend.expanduser().resolve()
    if target.suffix.lower() != ".blend":
        raise ValueError(f"--export-blend target must end with '.blend': {target}")
    # Bundle requires target.parent to NOT exist yet while target.parent.parent is an existing dir.
    if not target.parent.exists():
        target.parent.parent.mkdir(parents=True, exist_ok=True)
        return target
    # If target.parent already exists (e.g. /tmp/out.blend), create a collision-free sibling bundle dir (/tmp/out/out.blend)
    folder = target.with_suffix("")
    number = 2
    while folder.exists():
        folder = target.parent / f"{target.stem}_{number}"
        number += 1
    return folder / target.name


def cmd_sambody4d_selftest(args: argparse.Namespace) -> int:
    import shutil
    import numpy as np
    from mocap.sambody4d_pipeline import run_sambody4d
    from mocap.sambody4d_runtime import (
        command as sb_command,
        ready_checkpoints,
        status as sambody4d_status,
    )
    from mocap.sambody4d_schema import read_ply_header, validate_manifest

    ckpt_override = getattr(args, "ckpt_root", None)
    st = sambody4d_status(ROOT, ckpt_root=ckpt_override)
    eng_state = st.get("engine_state") or {}
    checks: list[dict[str, object]] = []

    def add_check(name: str, state: str, detail: str) -> None:
        checks.append({"name": name, "status": state, "detail": detail})

    add_check(
        "runtime_installed",
        "PASS" if st.get("installed") and st.get("cuda_verified") else "FAIL",
        f"installed={st.get('installed')} cuda={st.get('cuda_verified')} gpu={st.get('gpu_name') or '-'}",
    )

    pin_msg = f"commit={eng_state.get('commit')} pinned={eng_state.get('pinned')} dirty={eng_state.get('dirty')}"
    if eng_state.get("matches_pin"):
        add_check("upstream_pin", "PASS", pin_msg)
    else:
        add_check("upstream_pin", "WARN", f"Commit mismatch ({pin_msg})")

    ck_root = (st.get("checkpoints") or {}).get("ckpt_root")
    ck = ready_checkpoints(ck_root, root=ROOT, include_occlusion=False)
    add_check(
        "core_checkpoints",
        "PASS" if ck.get("core_ready") else "FAIL",
        "all core checkpoints present" if ck.get("core_ready") else f"missing: {', '.join(ck.get('required_missing', []))}",
    )

    # Layer 1: Python API contract check (no weights loaded)
    if st.get("installed") and st.get("engine_exists"):
        try:
            cmd = sb_command([ROOT / "mocap" / "sambody4d_contract.py", "--engine", st["engine"]], root=ROOT)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120.0)
            lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
            contract = json.loads(lines[-1]) if lines else {"ok": False, "checks": []}
            for item in contract.get("checks", []):
                add_check(
                    f"contract.{item['name']}",
                    "PASS" if item.get("ok") else "FAIL",
                    str(item.get("detail", "")),
                )
            if not contract.get("checks"):
                add_check("contract", "FAIL", proc.stderr[-400:] or f"exit={proc.returncode}")
        except Exception as exc:
            add_check("contract", "FAIL", str(exc))
    else:
        add_check("contract", "FAIL", "runtime or engine missing")

    # Layer 2: Real GPU short-clip end-to-end check
    video_arg = getattr(args, "video", None) or os.environ.get("SAMBODY4D_SELFTEST_VIDEO")
    selftest_dir: Path | None = None
    if not video_arg:
        add_check("e2e_inference", "SKIP", "no --video or SAMBODY4D_SELFTEST_VIDEO provided")
    elif any(c["status"] == "FAIL" for c in checks):
        add_check("e2e_inference", "SKIP", "skipped because Layer 1 failed")
    else:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        selftest_dir = ROOT / "cache" / "sambody4d-selftest" / stamp
        seconds = float(getattr(args, "seconds", 1.0) or 1.0)
        batch_size = int(getattr(args, "batch_size", 16) or 16)
        keep = bool(getattr(args, "keep", False))
        try:
            summary = run_sambody4d(
                video_arg,
                output_dir=selftest_dir,
                start=0.0,
                end=seconds,
                batch_size=batch_size,
                occlusion_recovery=False,
                ckpt_root=ckpt_override,
                root=ROOT,
            )
            manifest_path = Path(summary["manifest"])
            m_errors = validate_manifest(manifest_path)
            add_check(
                "e2e_manifest",
                "PASS" if not m_errors else "FAIL",
                "manifest v1 valid" if not m_errors else "; ".join(m_errors),
            )
            tracks = summary.get("tracks") or []
            add_check(
                "e2e_tracks",
                "PASS" if len(tracks) >= 1 else "FAIL",
                f"{len(tracks)} track(s)",
            )
            mesh_root = Path(summary["mesh_root"])
            ply_files = sorted(mesh_root.rglob("*.ply")) if mesh_root.is_dir() else []
            vcounts = {read_ply_header(p)["vertex_count"] for p in ply_files}
            add_check(
                "e2e_meshes",
                "PASS" if len(ply_files) > 0 and len(vcounts) == 1 else "FAIL",
                f"ply_count={len(ply_files)} vertex_counts={sorted(vcounts)}",
            )

            total_rows = 0
            nan_ok = True
            nan_detail = []
            for tr in tracks:
                npz_path = selftest_dir / tr["params_file"]
                with np.load(npz_path, allow_pickle=False) as npz:
                    rows = int(len(npz["frame_index"]))
                    total_rows += rows
                    for key in ("pred_joint_coords", "pred_keypoints_3d"):
                        if key not in npz:
                            nan_ok = False
                            nan_detail.append(f"{tr['params_file']}: missing {key}")
                        elif not np.isfinite(npz[key]).all():
                            nan_ok = False
                            nan_detail.append(f"{tr['params_file']}: non-finite {key}")
            add_check(
                "e2e_params_rows",
                "PASS" if total_rows == len(ply_files) and total_rows > 0 else "FAIL",
                f"npz_rows={total_rows} ply_count={len(ply_files)}",
            )
            add_check(
                "e2e_params_finite",
                "PASS" if nan_ok else "FAIL",
                "all pred_joint_coords/pred_keypoints_3d finite" if nan_ok else "; ".join(nan_detail),
            )
            overlays = [Path(p) for p in summary.get("overlay_videos", []) if Path(p).is_file() and Path(p).stat().st_size > 0]
            add_check(
                "e2e_overlay_video",
                "PASS" if len(overlays) >= 1 else "FAIL",
                f"{len(overlays)} overlay video(s)",
            )
        except Exception as exc:
            add_check("e2e_inference", "FAIL", str(exc))
        finally:
            if selftest_dir is not None and not keep and selftest_dir.exists():
                shutil.rmtree(selftest_dir, ignore_errors=True)

    failed = any(c["status"] == "FAIL" for c in checks)
    payload = {
        "ok": not failed,
        "output_dir": str(selftest_dir) if (selftest_dir and getattr(args, "keep", False)) else None,
        "checks": checks,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print("=== SAM-Body4D Self-Test ===")
        for c in checks:
            print(f"  [{c['status']:<4}] {c['name']:<38} {c['detail']}")
        if payload["output_dir"]:
            print(f"  Kept selftest output: {payload['output_dir']}")
    return 1 if failed else 0


def _print_sambody4d_smpl_export(exp: dict) -> None:
    print("\n=== SAM-Body4D MHR->SMPL Export Complete ===")
    print(f"  Export Dir     : {exp['export_dir']}")
    print(f"  Manifest       : {exp['manifest']}")
    print(f"  Skeleton       : {exp['skeleton']} (has_fingers={exp['has_fingers']}, fps={exp['fps']})")
    for tr in exp.get("tracks", []):
        parts = [f"npz={Path(tr['npz_file']).name}"]
        if tr.get("bvh_file"):
            parts.append(f"bvh={Path(tr['bvh_file']).name}")
        if tr.get("fbx_file"):
            parts.append(f"fbx={Path(tr['fbx_file']).name}")
        print(
            f"  Track {tr['track_id']:<3}      : {tr['frames']} frames "
            f"(obs={tr['observed_frames']}, gaps={tr['gap_frames']}, PVE={tr['pve_mm']:.1f}mm) | {', '.join(parts)}"
        )
    print(f"  Export Elapsed : {exp['elapsed_sec']}s")


def cmd_sambody4d(args: argparse.Namespace) -> int:
    if getattr(args, "selftest", False):
        return cmd_sambody4d_selftest(args)

    from_dir = getattr(args, "from_dir", None)
    to_project = getattr(args, "to_project", None)
    overwrite = bool(getattr(args, "overwrite", False))
    tracks_arg = getattr(args, "track", None)

    if to_project and from_dir:
        from tools.sambody4d_to_project import convert_sambody4d_to_project

        track_id = tracks_arg[0] if tracks_arg else None
        result = convert_sambody4d_to_project(
            from_dir,
            to_project,
            track_id=track_id,
            video_path=getattr(args, "video", None),
            fps=None,
            overwrite=overwrite,
        )
        if getattr(args, "json", False):
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print("\n=== SAM-Body4D Converted to RGB MoCap Project ===")
            print(f"  Source Dir     : {from_dir}")
            print(f"  Output Project : {to_project}")
            if isinstance(result, dict):
                for key, val in result.items():
                    print(f"  {key:<14} : {val}")
        return 0

    if to_project and not getattr(args, "video", None):
        print("Error: --to-project requires --from-dir <DIR> or --video <FILE>.", file=sys.stderr)
        return 2

    from mocap.sambody4d_mhr2smpl import export_sambody4d_smpl, mhr2smpl_ready
    from mocap.sambody4d_pipeline import run_sambody4d
    from mocap.sambody4d_runtime import format_missing_gated_instructions, status as sambody4d_status

    want_bvh = bool(getattr(args, "export_bvh", False))
    want_fbx = bool(getattr(args, "export_fbx", False))
    want_smpl = bool(getattr(args, "export_smpl", False)) or want_bvh or want_fbx

    if from_dir:
        exp = export_sambody4d_smpl(
            from_dir,
            export_dir=getattr(args, "export_dir", None),
            write_bvh_file=want_bvh,
            write_fbx_file=want_fbx,
            tracks=tracks_arg,
            ckpt_root=getattr(args, "ckpt_root", None),
            root=ROOT,
        )
        if getattr(args, "json", False):
            print(json.dumps(exp, indent=2, ensure_ascii=False))
        else:
            _print_sambody4d_smpl_export(exp)
        return 0

    if getattr(args, "status", False) or not getattr(args, "video", None):
        st = sambody4d_status(ROOT, ckpt_root=getattr(args, "ckpt_root", None))
        m2s = mhr2smpl_ready(ckpt_root=(st.get("checkpoints") or {}).get("ckpt_root"), root=ROOT)
        st["mhr2smpl"] = m2s
        if getattr(args, "json", False):
            print(json.dumps(st, indent=2, ensure_ascii=False))
            return 0 if st.get("installed") else 1
        ck = st.get("checkpoints") or {}
        es = st.get("engine_state") or {}
        print("=== SAM-Body4D Status ===")
        print(f"  Runtime Installed : {'yes' if st.get('installed') else 'no'}")
        print(f"  Python            : {st.get('python')}")
        print(f"  Engine            : {st.get('engine')} (exists={st.get('engine_exists')})")
        print(
            f"  Upstream Commit   : {es.get('commit') or '-'} "
            f"(matches_pin={es.get('matches_pin')}, dirty={es.get('dirty')})"
        )
        print(f"  CUDA Verified     : {st.get('cuda_verified')} ({st.get('gpu_name') or '-'})")
        print(f"  Checkpoint Root   : {ck.get('ckpt_root')}")
        print(f"  Public Checkpoints: {len(ck.get('public_ready', []))}/{len(ck.get('public_ready', [])) + len(ck.get('public_missing', []))}")
        print(f"  Gated Checkpoints : {len(ck.get('gated_ready', []))}/{len(ck.get('gated_ready', [])) + len(ck.get('gated_missing', []))}")
        print(
            f"  MHR2SMPL Converter: {'ready' if m2s.get('ready') else 'not ready'} "
            f"(weights={m2s.get('weights_ready')}, smpl_model={bool(m2s.get('smpl_model'))})"
        )
        if st.get("error"):
            print(f"  Note              : {st['error']}")
        if ck.get("gated_missing"):
            print()
            print(format_missing_gated_instructions(ck["ckpt_root"], ck["gated_missing"]))
        return 0 if st.get("installed") else 1

    summary = run_sambody4d(
        args.video,
        output_dir=getattr(args, "output_dir", None) or getattr(args, "project", None),
        start=float(getattr(args, "start", 0.0) or 0.0),
        end=getattr(args, "end", None),
        batch_size=int(getattr(args, "batch_size", 16) or 16),
        occlusion_recovery=bool(getattr(args, "occlusion_recovery", False)),
        ckpt_root=getattr(args, "ckpt_root", None),
        export_blend=getattr(args, "export_blend", None),
        root=ROOT,
    )
    print("\n=== SAM-Body4D 4D Reconstruction Complete ===")
    print(f"  Output Dir     : {summary['output_dir']}")
    print(f"  Manifest       : {summary['manifest']}")
    print(f"  Meshes (.ply)  : {summary['mesh_count']} ({summary['mesh_root']})")
    print(f"  Tracks (npz)   : {len(summary.get('tracks', []))} ({summary['params_root']})")
    for vid in summary.get("overlay_videos", []):
        print(f"  Overlay Video  : {vid}")
    if summary.get("blend_path"):
        print(f"  Blender Scene  : {summary['blend_path']}")
    print(f"  Total Elapsed  : {summary['elapsed_sec']}s")

    if want_smpl:
        exp = export_sambody4d_smpl(
            summary["output_dir"],
            export_dir=getattr(args, "export_dir", None),
            write_bvh_file=want_bvh,
            write_fbx_file=want_fbx,
            tracks=tracks_arg,
            ckpt_root=getattr(args, "ckpt_root", None),
            root=ROOT,
        )
        _print_sambody4d_smpl_export(exp)

    if to_project:
        from tools.sambody4d_to_project import convert_sambody4d_to_project

        track_id = tracks_arg[0] if tracks_arg else None
        result = convert_sambody4d_to_project(
            summary["output_dir"],
            to_project,
            track_id=track_id,
            video_path=args.video,
            fps=None,
            overwrite=overwrite,
        )
        if getattr(args, "json", False):
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print("\n=== SAM-Body4D Converted to RGB MoCap Project ===")
            print(f"  Source Dir     : {summary['output_dir']}")
            print(f"  Output Project : {to_project}")
    return 0


def cmd_gnm_head(args: argparse.Namespace) -> int:
    from mocap.gnm_runtime import status as gnm_status

    if getattr(args, "status", False):
        st = gnm_status(root=ROOT, ckpt_root=getattr(args, "ckpt_root", None))
        if getattr(args, "json", False):
            print(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            ck = st.get("checkpoints") or {}
            req_r = len(ck.get("required_ready_keys", []))
            req_t = req_r + len(ck.get("required_missing", []))
            opt_r = len(ck.get("optional_ready", []))
            opt_t = opt_r + len(ck.get("optional_missing", []))
            print("\n=== Google GNM Head Status ===")
            print(f"  Installed      : {'yes' if st.get('installed') else 'no'}")
            print(f"  Python         : {st.get('python')}")
            print(f"  Engine         : {st.get('engine')}")
            print(f"  JAX Backend    : {st.get('jax_backend') or 'n/a'}")
            print(f"  Checkpoints    : required {req_r}/{req_t}, optional {opt_r}/{opt_t} ({ck.get('ckpt_root')})")
            if ck.get("required_missing"):
                print(f"  Missing Req    : {', '.join(ck['required_missing'])}")
            if st.get("error"):
                print(f"  Note           : {st['error']}")
        return 0 if (st.get("installed") and (st.get("checkpoints") or {}).get("required_ready")) else 1

    if not getattr(args, "video", None) and not getattr(args, "project", None):
        print("Error: Provide --status, --video <FILE>, or --project <DIR>.", file=sys.stderr)
        return 2

    from mocap.gnm_face_pipeline import run_gnm_head

    summary = run_gnm_head(
        getattr(args, "video", None),
        project=getattr(args, "project", None),
        to_project=getattr(args, "to_project", None),
        persons=getattr(args, "person", None),
        output_dir=getattr(args, "output_dir", None),
        mode=args.mode,
        landmark_preset=args.landmark_preset,
        accelerator=args.accelerator,
        fit_steps=args.fit_steps,
        start=args.start,
        end=args.end,
        ckpt_root=getattr(args, "ckpt_root", None),
        export_livelink_csv=getattr(args, "export_livelink_csv", None),
        export_openxr_json=getattr(args, "export_openxr_json", None),
        export_blend=getattr(args, "export_blend", None),
        overwrite=bool(getattr(args, "overwrite", False)),
        root=ROOT,
    )
    if getattr(args, "json", False):
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print("\n=== Google GNM Head Complete ===")
        print(f"  Output Dir     : {summary['output_dir']}")
        print(f"  Face Archive   : {summary['gnm_face_npz']}")
        print(f"  Mode           : {summary['mode']} ({summary['landmark_preset']}, {summary['accelerator']})")
        print(f"  Frames / FPS   : {summary['frames']} @ {summary['fps']:.2f} fps")
        if summary.get("livelink_csv"):
            print(f"  Live Link CSV  : {summary['livelink_csv']}")
        if summary.get("openxr_json"):
            print(f"  OpenXR JSON    : {summary['openxr_json']}")
        if summary.get("blend_path"):
            print(f"  Blender Scene  : {summary['blend_path']}")
        if summary.get("bridge"):
            print(f"  Project Bridge : {summary['bridge']}")
        print(f"  Elapsed        : {summary['elapsed_sec']}s")
    return 0


def _should_use_upstream_cli(args: argparse.Namespace) -> bool:
    """Return True when `run` requests features implemented via the upstream cli_boot.py pipeline."""
    return bool(
        args.model == "gemx"
        or getattr(args, "body_model", "smplh") == "soma_x"
        or getattr(args, "camera_model", None) == "vggt_commercial"
        or getattr(args, "body_contact", False)
        or getattr(args, "hand_floor_guard", False)
        or getattr(args, "knee_pin", False)
        or getattr(args, "stay_in_place", False)
        or getattr(args, "finger_smoothing", False)
    )


def _append_correction_option_flags(cmd: list[str], args: argparse.Namespace) -> None:
    if getattr(args, "hand_lock", False):
        cmd.append("--hand-lock")
    if getattr(args, "body_contact", False):
        cmd.append("--body-contact")
    if getattr(args, "hand_floor_guard", False):
        cmd.append("--hand-floor-guard")
    if getattr(args, "knee_pin", False):
        cmd.append("--knee-pin")
    if getattr(args, "stay_in_place", False):
        cmd.append("--stay-in-place")
    if getattr(args, "finger_smoothing", False):
        cmd.append("--finger-smoothing")


def _build_upstream_run_commands(
    args: argparse.Namespace,
    *,
    video_path: Path,
    project_dir: Path | None = None,
) -> list[tuple[str, list[str]]]:
    """Build ordered (step_name, cli_boot_args) pairs for upstream reconstruct -> correct -> export."""
    motion_tool = (
        "flowhmr"
        if args.model in ("flow", "flowhmr")
        else ("prompthmr" if args.model in ("phmr", "prompthmr") else args.model)
    )
    body_model = getattr(args, "body_model", "smplh") or "smplh"
    camera_model = getattr(args, "camera_model", None)
    body_flags = ["--body-model", "soma_x"] if (motion_tool == "flowhmr" and body_model == "soma_x") else []
    compute_mode = "low_memory" if args.resource_mode in ("low_vram", "low_memory") else "auto"

    rec = ["reconstruct", str(video_path), "--model", motion_tool]
    if project_dir is not None:
        rec.extend(["--project", str(project_dir)])
    if args.start is not None:
        rec.extend(["--start", str(args.start)])
    if args.end is not None:
        rec.extend(["--end", str(args.end)])

    if motion_tool == "flowhmr":
        rec.extend(body_flags)
        if camera_model:
            rec.extend(["--camera-model", camera_model])
        rec.extend(["--camera", "moving" if args.moving_camera else "static"])
        if getattr(args, "no_hamer", False):
            rec.append("--no-hamer")
    elif motion_tool in ("exmr", "prompthmr"):
        rec.extend(["--camera", "moving" if args.moving_camera else "static"])
    elif motion_tool == "gvhmr":
        rec.extend(["--camera", "static"])
        if args.htd_refine:
            rec.append("--htd")
        if args.footmr:
            rec.append("--footmr")
        if args.handflow:
            rec.append("--handflow")
    elif motion_tool == "gemx":
        rec.extend(["--gemx-smoothing", str(getattr(args, "gemx_smoothing", "off") or "off")])

    if motion_tool == "prompthmr":
        if args.people is not None:
            rec.extend(["--people", str(args.people)])
        if args.no_interaction:
            rec.append("--no-interaction")

    rec.extend(["--compute", compute_mode])

    has_extra_correction = any(
        bool(getattr(args, flag, False))
        for flag in ("body_contact", "hand_floor_guard", "knee_pin", "stay_in_place", "finger_smoothing")
    )
    if args.correct_contacts:
        rec.append("--no-correction")
    elif has_extra_correction:
        rec.append("--correction")
        _append_correction_option_flags(rec, args)
    else:
        rec.append("--no-correction")
    rec.append("--json")

    steps: list[tuple[str, list[str]]] = [("reconstruct", rec)]

    target_project = str(project_dir) if project_dir is not None else "{PROJECT}"
    if args.correct_contacts:
        cor = [
            "correct",
            target_project,
            "--model",
            motion_tool,
            *body_flags,
            "--preset",
            str(args.correction_preset),
            "--mode",
            str(args.correction_mode),
            "--foot-lock",
            "--compute",
            compute_mode,
        ]
        if args.floor is None:
            cor.append("--auto-floor")
        else:
            cor.extend(["--floor", str(args.floor)])
        _append_correction_option_flags(cor, args)
        cor.append("--json")
        steps.append(("correct", cor))

    if args.export_fbx is not None:
        fbx_target = Path(args.export_fbx).expanduser().resolve()
        fbx_cmd = ["export", target_project, "--model", motion_tool, *body_flags, "--format", "fbx", "--output", str(fbx_target)]
        if args.force:
            fbx_cmd.append("--overwrite")
        fbx_cmd.append("--json")
        steps.append(("export_fbx", fbx_cmd))

    if args.export_bvh is not None:
        bvh_target = Path(args.export_bvh).expanduser().resolve()
        bvh_profile = "biped" if args.bvh_preset in ("max_biped", "biped") else "generic"
        bvh_cmd = [
            "export",
            target_project,
            "--model",
            motion_tool,
            *body_flags,
            "--format",
            "bvh",
            "--bvh-profile",
            bvh_profile,
            "--output",
            str(bvh_target),
        ]
        if args.force:
            bvh_cmd.append("--overwrite")
        bvh_cmd.append("--json")
        steps.append(("export_bvh", bvh_cmd))

    if args.export_blend is not None:
        blend_target = Path(args.export_blend).expanduser().resolve()
        blend_cmd = [
            "export",
            target_project,
            "--model",
            motion_tool,
            *body_flags,
            "--format",
            "blend",
            "--output",
            str(blend_target),
            "--json",
        ]
        steps.append(("export_blend", blend_cmd))

    return steps


def _run_via_upstream_cli(args: argparse.Namespace) -> int:
    video_path = Path(args.video).expanduser().resolve()
    project_arg = Path(args.project).expanduser().resolve() if args.project else None
    py_bin = ROOT / "runtime/bin/python"
    runner = str(py_bin) if py_bin.is_file() else sys.executable
    steps = _build_upstream_run_commands(args, video_path=video_path, project_dir=project_arg)
    resolved_project = str(project_arg) if project_arg is not None else None
    started = time.monotonic()

    for step_name, step_args in steps:
        actual_args = [
            resolved_project if (tok == "{PROJECT}" and resolved_project) else tok
            for tok in step_args
        ]
        if "{PROJECT}" in actual_args:
            print(f"Error: upstream step '{step_name}' missing project directory from reconstruct.", file=sys.stderr)
            return 1
        print(f"\n>>> Upstream CLI [{step_name}] cli_boot.py {' '.join(actual_args)}", flush=True)
        proc = subprocess.run(
            [runner, "-I", "-X", "utf8", str(ROOT / "cli_boot.py"), *actual_args],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        stdout_text = proc.stdout or ""
        payload: dict | None = None
        for line in reversed(stdout_text.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = json.loads(s)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    payload = parsed
                    break
        if proc.returncode != 0:
            if stdout_text.strip():
                print(stdout_text.strip(), file=sys.stderr)
            return int(proc.returncode or 1)
        if step_name == "reconstruct" and payload is not None:
            resolved_project = payload.get("workspace") or payload.get("project") or resolved_project
        if payload is not None:
            print(f"<<< Upstream CLI [{step_name}] ok: {json.dumps(payload, ensure_ascii=False)}", flush=True)

    elapsed = time.monotonic() - started
    print(f"\n=== Upstream Headless Pipeline Complete ({elapsed:.2f}s) ===")
    if resolved_project:
        print(f"  Project Dir    : {resolved_project}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    if args.model == "sambody4d":
        return cmd_sambody4d(args)
    _activate_shared()
    from mocap.exmr_options import options as validate_exmr_options
    from mocap.models import BY_KEY, manual_download_page, missing
    from mocap.motion_tools import has_handflow, result_kind, result_options, selected_export
    from mocap.queue_groups import remove_request, write_request
    from mocap.storage import atomic_json
    from mocap.video import prepare as prepare_video

    video_path = Path(args.video).expanduser().resolve()
    if not video_path.is_file():
        print(f"Error: input video not found: {video_path}", file=sys.stderr)
        return 2

    for flag_name, out_val, ext in (
        ("--export-blend", args.export_blend, ".blend"),
        ("--export-fbx", args.export_fbx, ".fbx"),
        ("--export-bvh", args.export_bvh, ".bvh"),
    ):
        if out_val is not None and Path(out_val).suffix.lower() != ext:
            print(f"Error: {flag_name} destination must end with '{ext}': {out_val}", file=sys.stderr)
            return 2

    if _should_use_upstream_cli(args):
        return _run_via_upstream_cli(args)

    motion_tool = (
        "flowhmr"
        if args.model in ("flow", "flowhmr")
        else ("prompthmr" if args.model in ("phmr", "prompthmr") else args.model)
    )
    use_htd = bool(args.htd_refine and motion_tool == "gvhmr")
    use_footmr = bool(args.footmr and motion_tool == "gvhmr")
    use_handflow = bool(args.handflow and motion_tool == "gvhmr")
    result = result_kind(
        htd=use_htd,
        footmr=use_footmr,
        correction=bool(args.correct_contacts),
        handflow=use_handflow,
    )

    # Pre-check required model weights before encoding video or spawning GPU workers
    check_stages: list[str] = [] if motion_tool == "prompthmr" else ["track"]
    if motion_tool == "exmr":
        check_stages.extend(["exmr_preprocess", "exmr_features", "exmr", "export"])
        if args.correct_contacts:
            check_stages.append("correct")
    elif motion_tool == "flowhmr":
        if args.moving_camera:
            check_stages.append("flow_camera")
        check_stages.extend(["flow_features", "flowhmr", "flow_export"])
    elif motion_tool == "prompthmr":
        check_stages.append("prompthmr_assets")
        if args.moving_camera:
            check_stages.append("prompthmr_camera_assets")
        check_stages.append("export")
        if args.correct_contacts:
            check_stages.append("correct")
    elif motion_tool == "gvhmr":
        check_stages.extend(["features", "gvhmr", "export"])
        if use_htd:
            check_stages.extend(["pva", "refine"])
        if use_footmr:
            check_stages.append("footmr")
        if use_handflow:
            check_stages.append("handflow")
        if args.correct_contacts:
            check_stages.append("correct")
        if args.moving_camera:
            print(
                "[INFO] GVHMR inherently estimates motion in gravity-view camera coordinates; proceeding with GVHMR pipeline.",
                flush=True,
            )

    missing_keys: list[str] = []
    for st in check_stages:
        for m in missing(st, tool=motion_tool):
            if m.key not in missing_keys:
                missing_keys.append(m.key)

    if missing_keys:
        cli_group = "flow" if motion_tool == "flowhmr" else motion_tool
        print(f"Error: {len(missing_keys)} required model weight(s) missing for '{motion_tool}':", file=sys.stderr)
        has_auto = False
        for k in missing_keys:
            m = BY_KEY[k]
            access_lbl, is_auto = _access_kind(m)
            has_auto |= is_auto
            print(f"  - {k:<22} [{access_lbl}] ({m.name})", file=sys.stderr)
            if not is_auto:
                print(f"      Download: {manual_download_page(k)}", file=sys.stderr)
                print(f"      Import  : ./scripts/run/rgbmocap-cli.sh models import {k} /path/to/{m.path.name}", file=sys.stderr)
        if has_auto:
            print(f"\nDownload public weights with: ./scripts/run/rgbmocap-cli.sh models download --for {cli_group}", file=sys.stderr)
        return 3

    started_all = time.monotonic()
    try:
        worker_env = _build_worker_env(resource_mode=args.resource_mode, moving_camera=bool(args.moving_camera))
        if motion_tool == "prompthmr":
            from mocap.video import probe

            info = probe(video_path)
            end_sec = float(args.end) if args.end is not None else float(info["duration"])
            root_dir = (
                Path(args.project).expanduser().resolve()
                if args.project
                else (ROOT / "projects" / f"{video_path.stem}_prompthmr").resolve()
            )
            root_dir.mkdir(parents=True, exist_ok=True)
            req_path = root_dir / f".cli-prompthmr-{uuid.uuid4().hex}.json"
            req_obj = {
                "version": 1,
                "root": str(root_dir),
                "video": str(video_path),
                "start": float(args.start),
                "end": end_sec,
                "options": {
                    "people": int(args.people),
                    "interaction": not bool(args.no_interaction),
                    "camera": "moving" if args.moving_camera else "static",
                },
                "correction": {
                    "auto_floor": args.floor is None,
                    "floor": float(args.floor or 0.0),
                    "preset": args.correction_preset,
                    "pelvis_offset": 0.0,
                    "mode": args.correction_mode,
                    "foot_lock": True,
                    "hand_lock": bool(args.hand_lock),
                },
                "correction_enabled": bool(args.correct_contacts),
            }
            atomic_json(req_path, req_obj)
            try:
                for phmr_stage in (
                    "prompthmr_prepare",
                    "prompthmr_track",
                    "prompthmr_pose",
                    "prompthmr_world",
                    "prompthmr_publish",
                ):
                    _run_worker_stage(phmr_stage, ["--request", str(req_path)], worker_env)
            finally:
                req_path.unlink(missing_ok=True)
            root_state = json.loads((root_dir / "project.json").read_text(encoding="utf-8"))
            active_rel = root_state.get("models", {}).get("prompthmr", {}).get("active")
            if not active_rel:
                raise RuntimeError(f"PromptHMR did not publish an active actor project in {root_dir}")
            project_dir = (root_dir / active_rel).resolve()
        else:
            # 1. Prepare workspace & 30fps working clip via mocap.video.prepare
            project_arg = Path(args.project).expanduser().resolve() if args.project else None
            print(
                f">>> Stage [prepare] preparing 30 fps working video from {video_path} "
                f"(model={motion_tool}, start={args.start}s, end={args.end if args.end is not None else 'EOF'})...",
                flush=True,
            )
            project_dir = prepare_video(
                video_path,
                start=float(args.start),
                end=float(args.end) if args.end is not None else None,
                motion_tool=motion_tool,
                project=project_arg,
            ).resolve()

            manifest_path = project_dir / "project.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if motion_tool == "flowhmr":
                manifest["flow_options"] = {
                    **manifest.get("flow_options", {}),
                    "camera_interval": 0 if args.moving_camera else -1,
                    "fast_sam": True,
                    "sam_batch4": True,
                    "sam_gpu_crop": True,
                    "sam_hand_stride4": True,
                    "hamer": False,
                }
            elif motion_tool == "exmr":
                manifest["exmr_options"] = validate_exmr_options(
                    {"static_camera": not bool(args.moving_camera), "smoothing": "global"}
                )
            manifest["pipeline"] = {
                "model": motion_tool,
                "result": result,
                "htd_refine": result_options(result)[0],
                "footmr": result_options(result)[1],
                "handflow": has_handflow(result),
            }
            if result.startswith("corrected_"):
                manifest["correction"] = {
                    "auto_floor": args.floor is None,
                    "floor": float(args.floor or 0.0),
                    "preset": args.correction_preset,
                    "pelvis_offset": 0.0,
                    "mode": args.correction_mode,
                    "foot_lock": True,
                    "hand_lock": bool(args.hand_lock),
                }
            atomic_json(manifest_path, manifest)
            print(
                f"<<< Stage [prepare] ready: {project_dir} ({manifest['frames']} frames @ {manifest['fps']} fps, "
                f"{manifest['width']}x{manifest['height']})",
                flush=True,
            )

            force_flag = ["--force"] if args.force else []

            # 2. Actor tracking
            _run_worker_stage("track", ["--project", str(project_dir), *force_flag], worker_env)

            # 3. FlowHMR camera stage (static fast-path or VGGT-Omega moving camera)
            if motion_tool == "flowhmr":
                _run_worker_stage("flow_camera", ["--project", str(project_dir), *force_flag], worker_env)

            # 4. Connected batch inference stage (exmr_batch / flow_batch / gvhmr_batch)
            batch_stage = {
                "exmr": "exmr_batch",
                "flowhmr": "flow_batch",
                "gvhmr": "gvhmr_batch",
            }[motion_tool]
            batch_items = json.dumps(
                [{"project": str(project_dir), "result": result, "force": bool(args.force)}]
            )
            batch_req = write_request(
                batch_stage,
                [
                    "--batch-root",
                    str(project_dir),
                    "--batch-phase",
                    "all",
                    "--batch-items",
                    batch_items,
                ],
            )
            try:
                _run_worker_stage(
                    batch_stage,
                    ["--request", str(batch_req), "--project", str(project_dir), "--result", result],
                    worker_env,
                )
            finally:
                remove_request(batch_req)

            # 5. Optional GVHMR refinement stages
            if motion_tool == "gvhmr":
                if use_htd:
                    _run_worker_stage("pva", ["--project", str(project_dir), *force_flag], worker_env)
                    _run_worker_stage("refine", ["--project", str(project_dir), *force_flag], worker_env)
                if use_footmr:
                    _run_worker_stage("footmr", ["--project", str(project_dir), "--result", result, *force_flag], worker_env)
                if use_handflow:
                    _run_worker_stage("handflow", ["--project", str(project_dir), "--result", result, *force_flag], worker_env)

            # 6. Optional contact correction
            if args.correct_contacts:
                _run_worker_stage("correct", ["--project", str(project_dir), "--result", result, *force_flag], worker_env)

            # 7. Target rig / mesh / BVH preparation (flow_export vs export)
            export_stage = "flow_export" if motion_tool == "flowhmr" else "export"
            _run_worker_stage(export_stage, ["--project", str(project_dir), "--result", result, *force_flag], worker_env)

        committed_source = selected_export(project_dir, result)
        if committed_source is None or not committed_source.is_file():
            raise RuntimeError(
                f"Committed export rig unavailable for result '{result}' in {project_dir}"
            )

        exported_files: list[tuple[str, Path]] = [("Project BVH", project_dir / "motion.bvh")]

        # 8. Derived exports: FBX, BVH, Blender bundle
        if args.export_fbx is not None:
            fbx_target = Path(args.export_fbx).expanduser().resolve()
            fbx_target.parent.mkdir(parents=True, exist_ok=True)
            req_path = project_dir / f".cli-fbx-export-{uuid.uuid4().hex}.json"
            partial_fbx = fbx_target.with_name(f".{fbx_target.name}.rgbmocap-{req_path.stem}.partial")
            atomic_json(
                req_path,
                [
                    {
                        "project": str(project_dir),
                        "kind": result,
                        "source": str(committed_source),
                        "target": str(fbx_target),
                        "rig_name": "SourceAnimation",
                        "prepend_tpose": False,
                        "export_face": False,
                        "face_format": "txt",
                        "bvh_profile": "generic",
                        "place_at_origin": False,
                        "symmetric_rest": False,
                        "origin_group": str(project_dir),
                    }
                ],
            )
            try:
                _run_worker_stage("save_fbx", ["--project", str(project_dir), "--output", str(req_path)], worker_env)
            finally:
                req_path.unlink(missing_ok=True)
                if partial_fbx.is_file():
                    partial_fbx.unlink(missing_ok=True)
            exported_files.append(("FBX", fbx_target))

        if args.export_bvh is not None:
            bvh_target = Path(args.export_bvh).expanduser().resolve()
            bvh_target.parent.mkdir(parents=True, exist_ok=True)
            bvh_profile = "biped" if args.bvh_preset in ("max_biped", "biped") else "generic"
            req_path = project_dir / f".cli-bvh-export-{uuid.uuid4().hex}.json"
            partial_bvh = bvh_target.with_name(f".{bvh_target.name}.rgbmocap-{req_path.stem}.partial")
            atomic_json(
                req_path,
                [
                    {
                        "project": str(project_dir),
                        "kind": result,
                        "source": str(committed_source),
                        "target": str(bvh_target),
                        "rig_name": "SourceAnimation",
                        "prepend_tpose": False,
                        "export_face": False,
                        "face_format": "txt",
                        "bvh_profile": bvh_profile,
                        "place_at_origin": False,
                        "symmetric_rest": False,
                        "origin_group": str(project_dir),
                    }
                ],
            )
            try:
                _run_worker_stage("copy_bvh", ["--project", str(project_dir), "--output", str(req_path)], worker_env)
            finally:
                req_path.unlink(missing_ok=True)
                partial_bvh.unlink(missing_ok=True)
            exported_files.append((f"BVH ({bvh_profile})", bvh_target))

        if args.export_blend is not None:
            from mocap.blend_support import cleanup as cleanup_blend_staging
            from mocap.blend_support import partial as blend_partial_dir

            blend_target = _resolve_blend_bundle_target(Path(args.export_blend))
            req_path = project_dir / f".cli-blend-export-{uuid.uuid4().hex}.json"
            staging_dir = blend_partial_dir(blend_target.parent, req_path)
            atomic_json(
                req_path,
                [
                    {
                        "project": str(project_dir),
                        "kind": result,
                        "source": str(committed_source),
                        "target": str(blend_target),
                        "rig_name": "SourceAnimation",
                        "prepend_tpose": False,
                        "export_face": False,
                        "face_format": "txt",
                        "bvh_profile": "generic",
                        "animate_camera": True,
                        "background_refine": False,
                        "camera_translation_scale": 1.0,
                    }
                ],
            )
            try:
                _run_worker_stage("save_blend", ["--project", str(project_dir), "--output", str(req_path)], worker_env)
            finally:
                req_path.unlink(missing_ok=True)
                try:
                    cleanup_blend_staging(staging_dir, req_path)
                except Exception:
                    pass
            exported_files.append(("Blender Bundle", blend_target))

        total_elapsed = time.monotonic() - started_all
        print("\n=== Headless Pipeline Complete ===")
        print(f"  Model / Result : {motion_tool} ({result})")
        print(f"  Project Dir    : {project_dir}")
        for label, out_p in exported_files:
            print(f"  {label:<14} : {out_p}")
        print(f"  Total Elapsed  : {total_elapsed:.2f}s")
        return 0

    except KeyboardInterrupt:
        print("\nCancelled by user (SIGINT). Completed stages remain cached in project folder.", file=sys.stderr)
        return 130
    except RuntimeError as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        return int(getattr(exc, "exit_code", 1) or 1)
    except Exception as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    epilog = (
        "Unified upstream CLI subcommands (routed directly to cli_boot.py):\n"
        f"  {', '.join(UPSTREAM_SUBCOMMANDS)}\n"
        "  upstream <args...>    Explicit passthrough to cli_boot.py\n"
    )
    parser = argparse.ArgumentParser(
        prog="scripts/run/rgbmocap-cli.sh",
        description="RGB MoCap Headless Linux CLI: diagnostics, model weights, and end-to-end 3D motion capture.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="Inspect GPU/CUDA, FFmpeg, headless Blender, C++ solver, runtimes, and models.")
    p_doc.add_argument("--json", action="store_true", help="Emit machine-readable JSON diagnostics.")
    p_doc.set_defaults(func=cmd_doctor)

    # models
    p_models = sub.add_parser("models", help="List, auto-download, or import gated model weights with receipt validation.")
    models_sub = p_models.add_subparsers(dest="models_command", required=True)

    p_mlist = models_sub.add_parser("list", help="List registered model weights and their readiness.")
    p_mlist.add_argument(
        "--group",
        help="Filter by pipeline group (exmr, flow, gvhmr, sam31, gemx, prompthmr, mamma, all).",
    )
    p_mlist.add_argument("--json", action="store_true", help="Emit JSON model inventory.")
    p_mlist.set_defaults(func=cmd_models_list)

    p_mdown = models_sub.add_parser("download", help="Download public model weights and write .receipt.json.")
    p_mdown.add_argument("keys", nargs="*", help="Specific model key(s) to download (e.g. exmr yolo exmr_sapiens).")
    p_mdown.add_argument(
        "--for",
        dest="for_group",
        action="append",
        metavar="GROUP",
        help="Download all public weights for group (exmr, gvhmr, flow, sam31, gemx, prompthmr, mamma, all).",
    )
    p_mdown.add_argument(
        "--core-only",
        action="store_true",
        help="With --for, skip optional add-on weights (e.g. skip HTD/FootMR/HandFlow for gvhmr).",
    )
    p_mdown.set_defaults(func=cmd_models_download)

    p_mimp = models_sub.add_parser(
        "import",
        help="Validate and import a manually downloaded / gated model file (e.g. SMPLX_NEUTRAL.npz).",
    )
    p_mimp.add_argument("key", help="Model registry key (e.g. smplx, smplh, mano_right, flow_sam, flow_vggt, smpl).")
    p_mimp.add_argument("path", help="Path to the local downloaded file.")
    p_mimp.add_argument(
        "--in-place",
        action="store_true",
        help="Keep the validated file at its current path and record it in config/local.json instead of copying.",
    )
    p_mimp.set_defaults(func=cmd_models_import)

    # run
    p_run = sub.add_parser("run", help="Run full headless 3D mocap reconstruction, contact correction, and exports.")
    p_run.add_argument("--video", required=True, help="Input video file path.")
    p_run.add_argument(
        "--model",
        choices=["exmr", "gvhmr", "flow", "flowhmr", "gemx", "prompthmr", "phmr", "sambody4d"],
        default="exmr",
        help="Motion reconstruction model (default: exmr; 'flow' -> 'flowhmr', 'phmr' -> 'prompthmr', 'gemx' -> GEM-X, 'sambody4d' -> SAM-Body4D).",
    )
    p_run.add_argument(
        "--body-model",
        choices=["smplh", "soma_x"],
        default="smplh",
        help="(FlowHMR) Body backend: smplh (default) or experimental soma_x.",
    )
    p_run.add_argument(
        "--camera-model",
        choices=["vggt_omega", "vggt_commercial"],
        default=None,
        help="(FlowHMR) Moving-camera estimator: vggt_omega or vggt_commercial.",
    )
    p_run.add_argument(
        "--gemx-smoothing",
        choices=["off", "weak", "normal", "strong"],
        default="off",
        help="(GEM-X) Optional body motion smoothing preset (default: off).",
    )
    p_run.add_argument("--no-hamer", action="store_true", help="(FlowHMR) Disable HaMeR finger refinement.")
    p_run.add_argument("--start", type=float, default=0.0, help="Trim start time in seconds (default: 0.0).")
    p_run.add_argument("--end", type=float, default=None, help="Trim end time in seconds (default: end of video).")
    p_run.add_argument("--project", default=None, help="Workspace/project directory (default: projects/<auto>).")
    p_run.add_argument(
        "--moving-camera",
        action="store_true",
        help="Enable moving-camera estimation (SimpleVO for ExMR, VGGT-Omega/VGGT-Commercial for FlowHMR, DroidCalib/Metric3D for PromptHMR).",
    )
    p_run.add_argument(
        "--people",
        type=int,
        default=2,
        help="(PromptHMR only) Maximum people to track: 0 (automatic) or 1-8 (default: 2).",
    )
    p_run.add_argument(
        "--no-interaction",
        action="store_true",
        help="(PromptHMR only) Disable multi-person interaction modeling.",
    )
    p_run.add_argument(
        "--resource-mode",
        choices=["auto", "low_vram", "throughput", "low_memory"],
        default="auto",
        help="GPU/RAM resource policy: auto (default), low_vram (CPU offload/low memory), or throughput (uncapped VRAM).",
    )
    p_run.add_argument(
        "--correct-contacts",
        action="store_true",
        help="Run physical foot/hand contact correction using the native _motion_correction C++ solver.",
    )
    p_run.add_argument(
        "--correction-preset",
        choices=["weak", "normal", "strong"],
        default="normal",
        help="Contact lock preset when --correct-contacts is enabled (default: normal).",
    )
    p_run.add_argument(
        "--correction-mode",
        choices=["flat", "multi_level"],
        default="flat",
        help="Ground mode when --correct-contacts is enabled (default: flat).",
    )
    p_run.add_argument("--hand-lock", action="store_true", help="Also lock supporting hand contacts during correction.")
    p_run.add_argument("--body-contact", action="store_true", help="Enable Body Contact correction in flat-ground mode (routes via cli_boot.py).")
    p_run.add_argument("--hand-floor-guard", action="store_true", help="Enable Hand Floor Guard with --body-contact (routes via cli_boot.py).")
    p_run.add_argument("--knee-pin", action="store_true", help="Enable experimental Knee Pin with --body-contact (routes via cli_boot.py).")
    p_run.add_argument("--stay-in-place", action="store_true", help="Enable experimental Stay in Place root correction (routes via cli_boot.py).")
    p_run.add_argument("--finger-smoothing", action="store_true", help="Enable SMPL-X finger smoothing on corrected ExMR/MAMMA/GVHMR+HandFlow (routes via cli_boot.py).")
    p_run.add_argument("--floor", type=float, default=None, help="Manual world Y floor height in meters (default: auto).")
    p_run.add_argument("--htd-refine", action="store_true", help="(GVHMR only) Enable PVA-Net + HTD temporal refinement.")
    p_run.add_argument("--footmr", action="store_true", help="(GVHMR only) Enable FootMR ankle refinement.")
    p_run.add_argument("--handflow", action="store_true", help="(GVHMR only) Enable HandFlow finger tracking.")
    p_run.add_argument(
        "--export-blend",
        default=None,
        metavar="OUT.blend",
        help="Export portable Blender 4.5 scene bundle (.blend + synchronized video + camera).",
    )
    p_run.add_argument("--export-fbx", default=None, metavar="OUT.fbx", help="Export Humanoid52 skeleton animation as FBX.")
    p_run.add_argument("--export-bvh", default=None, metavar="OUT.bvh", help="Export skeleton animation as BVH.")
    p_run.add_argument(
        "--bvh-preset",
        choices=["blender", "max_biped", "generic", "biped"],
        default="blender",
        help="BVH joint naming/rotation profile: blender (generic anatomical) or max_biped (3ds Max Character Studio).",
    )
    p_run.add_argument("--force", action="store_true", help="Recompute stages even when valid cached outputs exist.")
    p_run.set_defaults(func=cmd_run)

    # sambody4d
    p_sb = sub.add_parser("sambody4d", help="Run SAM-Body4D 4D human mesh recovery or inspect its runtime/checkpoints.")
    p_sb.add_argument("--video", default=None, help="Input video file path.")
    p_sb.add_argument("--start", type=float, default=0.0, help="Trim start time in seconds (default: 0.0).")
    p_sb.add_argument("--end", type=float, default=None, help="Trim end time in seconds (default: end of video).")
    p_sb.add_argument("--output-dir", default=None, help="Output directory (default: projects/sambody4d_<stem>_<ts>).")
    p_sb.add_argument("--batch-size", type=int, default=16, help="SAM 3D Body batch size (default: 16 for 24 GB VRAM).")
    p_sb.add_argument(
        "--occlusion-recovery",
        action="store_true",
        help="Enable Diffusion-VAS + Depth-Anything V2 occlusion recovery (slower, higher VRAM).",
    )
    p_sb.add_argument("--ckpt-root", default=None, help="Override SAM-Body4D checkpoint root directory.")
    p_sb.add_argument("--export-blend", default=None, metavar="OUT.blend", help="Export animated .ply sequence to headless Blender .blend.")
    p_sb.add_argument("--from-dir", default=None, metavar="DIR", help="Post-process an existing SAM-Body4D output directory without re-running inference.")
    p_sb.add_argument("--to-project", default=None, metavar="DIR", help="Convert SAM-Body4D output into an RGB MoCap project directory.")
    p_sb.add_argument("--overwrite", action="store_true", help="With --to-project, overwrite an existing output project directory.")
    p_sb.add_argument("--export-smpl", action="store_true", help="Convert MHR meshes to standard SMPL22 .npz via mhr2smpl.")
    p_sb.add_argument("--export-bvh", action="store_true", help="Convert MHR meshes to SMPL22 .npz + .bvh via mhr2smpl.")
    p_sb.add_argument("--export-fbx", action="store_true", help="Convert MHR meshes to SMPL22 .npz + binary .fbx via mhr2smpl.")
    p_sb.add_argument("--export-dir", default=None, metavar="DIR", help="Destination directory for SMPL/BVH/FBX exports (default: <output_dir>/smpl_export).")
    p_sb.add_argument("--track", type=int, action="append", default=None, help="Optional track_id filter for SMPL/BVH/FBX export (repeatable).")
    p_sb.add_argument("--status", action="store_true", help="Show SAM-Body4D runtime & checkpoint readiness and exit.")
    p_sb.add_argument("--selftest", action="store_true", help="Run SAM-Body4D API contract check and (with --video) end-to-end smoke test.")
    p_sb.add_argument("--seconds", type=float, default=1.0, help="With --selftest --video, trim duration in seconds (default: 1.0).")
    p_sb.add_argument("--keep", action="store_true", help="With --selftest, keep temporary cache output directory.")
    p_sb.add_argument("--json", action="store_true", help="With --status, --selftest, or --to-project, emit JSON.")
    p_sb.set_defaults(func=cmd_sambody4d)

    # gnm-head
    p_gnm = sub.add_parser("gnm-head", help="Run Google GNM Head facial tracking or inspect its runtime/checkpoints.")
    p_gnm.add_argument("--status", action="store_true", help="Show GNM Head runtime and checkpoint readiness and exit.")
    p_gnm.add_argument("--video", default=None, help="Input video file path.")
    p_gnm.add_argument("--project", default=None, help="Existing RGB MoCap project directory to read tracks from and bridge into.")
    p_gnm.add_argument("--to-project", default=None, metavar="DIR", help="Bridge GNM Head output into the target RGB MoCap project directory.")
    p_gnm.add_argument("--person", type=int, action="append", default=None, help="Optional person ID filter when reading a project (repeatable).")
    p_gnm.add_argument("--mode", choices=("fast", "fit"), default="fast", help="Inference mode: fast (GMR + OpenXR) or fit (JAX Fit).")
    p_gnm.add_argument(
        "--landmark-preset",
        choices=("edge_xxs", "vit_large"),
        default="edge_xxs",
        help="Landmark detector preset: edge_xxs (default) or vit_large (requires optional glr_head_large).",
    )
    p_gnm.add_argument("--accelerator", choices=("cpu", "gpu"), default="cpu", help="Accelerator preference (default: cpu).")
    p_gnm.add_argument("--fit-steps", type=int, default=400, help="Optimization steps for --mode fit (default: 400).")
    p_gnm.add_argument("--start", type=float, default=0.0, help="Trim start time in seconds (default: 0.0).")
    p_gnm.add_argument("--end", type=float, default=None, help="Trim end time in seconds (default: end of video).")
    p_gnm.add_argument("--output-dir", default=None, help="Output directory (default: <project>/gnm_out or projects/gnm_<stem>_<ts>).")
    p_gnm.add_argument("--ckpt-root", default=None, help="Override GNM Head checkpoint root directory.")
    p_gnm.add_argument("--export-livelink-csv", default=None, metavar="OUT.csv", help="Export Unreal Live Link CSV with full head/eye rotations.")
    p_gnm.add_argument("--export-openxr-json", default=None, metavar="OUT.json", help="Export raw OpenXR-68 expression JSON.")
    p_gnm.add_argument("--export-blend", default=None, metavar="OUT.blend", help="Export animated GNM Head mesh sequence as Blender .blend.")
    p_gnm.add_argument("--overwrite", action="store_true", help="Overwrite existing gnm_face.npz output.")
    p_gnm.add_argument("--json", action="store_true", help="Emit JSON summary.")
    p_gnm.set_defaults(func=cmd_gnm_head)

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    upstream_args = _resolve_upstream_passthrough(raw_argv)
    if upstream_args is not None:
        _exec_upstream_cli(upstream_args)
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    try:
        return int(args.func(args))
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return int(getattr(exc, "exit_code", 1) or 1)


if __name__ == "__main__":
    raise SystemExit(main())
