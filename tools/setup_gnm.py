#!/usr/bin/env python3
"""Setup isolated Python 3.12 slim LiteRT/JAX runtime and checkpoints for Google GNM Head."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mocap.gnm_runtime import (
    CHECKPOINTS,
    CheckpointSpec,
    PROFILE_VERSION,
    UPSTREAM_COMMIT,
    UPSTREAM_REPO,
    checkpoint_root,
    engine_dir,
    engine_state,
    ready_checkpoints,
    receipt_path,
    runtime_dir,
)
from mocap.platform_paths import runtime_python

SLIM_PACKAGES: tuple[str, ...] = (
    "ai-edge-litert",
    "optax>=0.2.4",
    "chex",
    "einops",
    "absl-py",
    "etils",
    "immutabledict",
    "jaxtyping",
    "numpy>=2.0,<2.6",
    "scipy",
    "opencv-python-headless",
    "pillow",
    "tqdm",
    "typeguard==2.13.3",
    "typing_extensions",
    "huggingface-hub",
)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Setup isolated Python 3.12 Google GNM Head runtime (slim LiteRT/JAX) and checkpoints."
    )
    ap.add_argument("--checkpoints-only", action="store_true", help="Skip venv/package install; only download/verify checkpoints.")
    ap.add_argument("--skip-checkpoints", action="store_true", help="Only build runtime & verify imports; skip checkpoint downloads.")
    ap.add_argument("--with-glr-large", action="store_true", help="Also download optional glr_head_large checkpoint (~1.5 GiB).")
    ap.add_argument("--ckpt-root", default=None, help="Checkpoint directory (default: <RGB_MOCAP_DATA>/models/gnm).")
    ap.add_argument("--cuda-jax", action="store_true", help="Install jax[cuda12] explicitly.")
    ap.add_argument("--cpu-only", action="store_true", help="Force CPU-only JAX even if an NVIDIA GPU is detected.")
    ap.add_argument("--with-tensorflow", action="store_true", help="Also install optional tensorflow (~1.98 GiB).")
    ap.add_argument("--with-mitsuba", action="store_true", help="Also install optional drjit and mitsuba.")
    ap.add_argument("--yes", action="store_true", help="Non-interactive confirmation flag.")
    ap.add_argument("--force", action="store_true", help="Reinstall venv/re-download checkpoints even if already present.")
    ap.add_argument("--json", action="store_true", help="Emit JSON summary to stdout.")
    return ap


def _base_env() -> dict[str, str]:
    env = dict(os.environ)
    extra_paths = [
        str(Path.home() / ".local/bin"),
        "/usr/local/cuda/bin",
        "/usr/lib/wsl/lib",
    ]
    cur_path = [p for p in env.get("PATH", "").split(":") if p]
    for p in reversed(extra_paths):
        if Path(p).is_dir() and p not in cur_path:
            cur_path.insert(0, p)
    env["PATH"] = ":".join(cur_path)
    if Path("/usr/local/cuda").is_dir():
        env.setdefault("CUDA_HOME", "/usr/local/cuda")
    if Path("/dev/dxg").exists() and Path("/usr/lib/wsl/lib").is_dir():
        ld_parts = [p for p in env.get("LD_LIBRARY_PATH", "").split(":") if p]
        if "/usr/lib/wsl/lib" not in ld_parts:
            env["LD_LIBRARY_PATH"] = ":".join(["/usr/lib/wsl/lib", *ld_parts])
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def _log(msg: str, *, quiet: bool = False) -> None:
    if not quiet:
        print(msg, flush=True)


def _run(cmd: list[str], *, env: dict[str, str], cwd: Path | None = None, desc: str = "", quiet: bool = False) -> None:
    if desc:
        _log(f"\n==> {desc}", quiet=quiet)
    _log("+ " + " ".join(cmd), quiet=quiet)
    proc = subprocess.run(cmd, env=env, cwd=str(cwd) if cwd else None, stdout=(sys.stderr if quiet else None))
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed (exit {proc.returncode}): {' '.join(cmd)}")


def _find_uv(env: dict[str, str]) -> str | None:
    return shutil.which("uv", path=env.get("PATH"))


def _detect_nvidia_gpu(env: dict[str, str]) -> str | None:
    smi = shutil.which("nvidia-smi", path=env.get("PATH"))
    if not smi:
        return None
    try:
        proc = subprocess.run(
            [smi, "--query-gpu=name", "--format=csv,noheader"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        if proc.returncode == 0:
            names = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
            return names[0] if names else None
    except Exception:
        pass
    return None


def _ensure_engine(env: dict[str, str], *, quiet: bool = False) -> Path:
    eng = engine_dir(ROOT)
    if (eng / "gnm" / "prediction").is_dir() and (eng / "pyproject.toml").is_file():
        st = engine_state(eng, root=ROOT)
        _log(f"[SKIP] Upstream google/GNM checkout already present at {eng}", quiet=quiet)
        if not st["matches_pin"]:
            print(
                f"[WARN] Upstream checkout commit {st['commit']} differs from pinned {UPSTREAM_COMMIT}.",
                file=sys.stderr,
            )
        return eng
    eng.parent.mkdir(parents=True, exist_ok=True)
    if eng.exists():
        shutil.rmtree(eng)
    _run(
        ["git", "clone", "--filter=blob:none", "--no-checkout", UPSTREAM_REPO, str(eng)],
        env=env,
        desc=f"Cloning {UPSTREAM_REPO} into {eng}",
        quiet=quiet,
    )
    _run(
        ["git", "-C", str(eng), "checkout", "--detach", UPSTREAM_COMMIT],
        env=env,
        desc=f"Checking out pinned commit {UPSTREAM_COMMIT[:12]}",
        quiet=quiet,
    )
    return eng


def _ensure_venv(uv: str | None, env: dict[str, str], *, force: bool = False, quiet: bool = False) -> Path:
    rt = runtime_dir(ROOT)
    py = runtime_python(rt)
    if force and rt.exists():
        _log(f"[INFO] Removing existing runtime {rt} (--force)", quiet=quiet)
        shutil.rmtree(rt)
    if not py.is_file():
        if uv:
            _run(
                [uv, "venv", "--python", "3.12", "--seed", str(rt)],
                env=env,
                desc=f"Creating isolated Python 3.12 venv at {rt} (uv)",
                quiet=quiet,
            )
        else:
            py312 = shutil.which("python3.12", path=env.get("PATH"))
            if not py312:
                raise RuntimeError(
                    "Neither 'uv' nor 'python3.12' was found in PATH. Install uv or Python 3.12 first."
                )
            _run(
                [py312, "-m", "venv", str(rt)],
                env=env,
                desc=f"Creating isolated Python 3.12 venv at {rt} (python3.12 -m venv)",
                quiet=quiet,
            )
    else:
        _log(f"[SKIP] Python venv already exists at {rt}", quiet=quiet)
    return runtime_python(rt)


def _install_packages(
    uv: str | None,
    py: Path,
    eng: Path,
    env: dict[str, str],
    *,
    use_cuda_jax: bool,
    with_tensorflow: bool,
    with_mitsuba: bool,
    quiet: bool = False,
) -> None:
    if uv:
        pip_cmd = [uv, "pip", "install", "--python", str(py)]
    else:
        pip_cmd = [str(py), "-m", "pip", "install"]

    packages = list(SLIM_PACKAGES)
    packages.append("jax[cuda12]" if use_cuda_jax else "jax")
    if with_tensorflow:
        packages.append("tensorflow")
    if with_mitsuba:
        packages.extend(["drjit", "mitsuba"])

    _run(
        [*pip_cmd, *packages],
        env=env,
        desc=f"Installing slim GNM dependencies (jax={'cuda12' if use_cuda_jax else 'cpu'})",
        quiet=quiet,
    )
    _run(
        [*pip_cmd, "--no-deps", "-e", str(eng)],
        env=env,
        desc=f"Installing google-gnm from {eng} (--no-deps)",
        quiet=quiet,
    )


_VERIFY_SNIPPET = r"""
import importlib
import importlib.metadata as md
import json
import sys

required = [
    "ai_edge_litert",
    "jax",
    "gnm.shape.gnm_numpy",
    "gnm.prediction.predictors.gmr",
    "gnm.prediction.predictors.landmarks",
]
imported = {}
for mod_name in required:
    mod = importlib.import_module(mod_name)
    imported[mod_name] = getattr(mod, "__version__", "ok")

import jax
raw_backend = str(jax.default_backend()).lower()
jax_backend = "cuda" if raw_backend in ("gpu", "cuda") else "cpu"
gpu_name = None
if jax_backend == "cuda":
    try:
        devs = jax.devices("gpu")
        if devs:
            gpu_name = str(getattr(devs[0], "device_kind", "") or devs[0])
    except Exception:
        gpu_name = None

pkgs = {}
for dist in (
    "ai-edge-litert",
    "jax",
    "optax",
    "chex",
    "einops",
    "numpy",
    "scipy",
    "opencv-python-headless",
    "pillow",
    "huggingface-hub",
    "typeguard",
    "tensorflow",
    "mitsuba",
    "drjit",
    "google-gnm",
):
    try:
        pkgs[dist] = md.version(dist)
    except Exception:
        pass

print(json.dumps({
    "python_version": sys.version.split()[0],
    "jax_backend": jax_backend,
    "gpu_name": gpu_name,
    "imported": imported,
    "packages": pkgs,
}))
"""


def _verify_runtime(py: Path, env: dict[str, str], *, quiet: bool = False) -> dict[str, Any]:
    _log("\n==> Verifying GNM Head runtime imports & JAX backend", quiet=quiet)
    proc = subprocess.run(
        [str(py), "-X", "utf8", "-B", "-c", _VERIFY_SNIPPET],
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"GNM Head runtime verification failed (exit {proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout[-1500:]}\nSTDERR:\n{proc.stderr[-1500:]}"
        )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    info = json.loads(lines[-1])
    _log(
        f"[OK] Python {info['python_version']} | JAX backend={info['jax_backend']} "
        f"| GPU={info.get('gpu_name')}",
        quiet=quiet,
    )
    return info


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download_one(spec: CheckpointSpec, ckpt_dir: Path, *, force: bool = False, quiet: bool = False) -> str:
    dest = ckpt_dir / spec.rel_path
    if not force and dest.is_file() and dest.stat().st_size == spec.size:
        actual = _sha256_file(dest)
        if actual == spec.sha256:
            _log(f"[SKIP] {spec.name} (verified {dest})", quiet=quiet)
            return "skip"
        _log(f"[WARN] {spec.name} SHA-256 mismatch ({actual[:12]} != {spec.sha256[:12]}); re-downloading", quiet=quiet)

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    tmp.unlink(missing_ok=True)
    _log(f"[DL]   {spec.name} ({spec.size / (1024 * 1024):.2f} MiB) -> {dest}", quiet=quiet)
    req = Request(spec.url, headers={"User-Agent": "RGBMocap4linux-GNM-Setup/1.0"})
    digest = hashlib.sha256()
    received = 0
    try:
        with urlopen(req, timeout=120) as resp, tmp.open("wb") as out:
            while True:
                chunk = resp.read(4 * 1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                received += len(chunk)
        if received != spec.size:
            raise RuntimeError(f"{spec.key}: expected {spec.size} bytes, got {received} bytes")
        actual = digest.hexdigest()
        if actual != spec.sha256:
            raise RuntimeError(f"{spec.key}: SHA-256 mismatch ({actual} != {spec.sha256})")
        os.replace(tmp, dest)
        _log(f"[OK]   {spec.name}", quiet=quiet)
        return "downloaded"
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _download_checkpoints(
    ckpt_dir: Path,
    *,
    with_glr_large: bool = False,
    force: bool = False,
    quiet: bool = False,
) -> tuple[dict[str, str], dict[str, Any]]:
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    results: dict[str, str] = {}
    for spec in CHECKPOINTS:
        if spec.optional and not with_glr_large:
            continue
        results[spec.key] = _download_one(spec, ckpt_dir, force=force, quiet=quiet)
    summary = ready_checkpoints(ckpt_dir, root=ROOT, include_optional=with_glr_large)
    return results, summary


def _write_receipt(
    py: Path,
    eng: Path,
    ckpt_dir: Path,
    verify_info: dict[str, Any],
    *,
    with_tensorflow: bool,
    with_mitsuba: bool,
    quiet: bool = False,
) -> Path:
    rcpt = receipt_path(ROOT)
    rcpt.parent.mkdir(parents=True, exist_ok=True)
    eng_st = engine_state(eng, root=ROOT)
    data = {
        "version": PROFILE_VERSION,
        "python": os.path.abspath(py),
        "python_version": verify_info.get("python_version"),
        "engine": str(eng.resolve()),
        "commit": eng_st.get("commit"),
        "ckpt_root": str(ckpt_dir.resolve()),
        "jax_backend": verify_info.get("jax_backend", "cpu"),
        "gpu_name": verify_info.get("gpu_name"),
        "packages": verify_info.get("packages", {}),
        "with_tensorflow": bool(with_tensorflow),
        "with_mitsuba": bool(with_mitsuba),
        "installed_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp = rcpt.with_name(rcpt.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, rcpt)
    _log(f"[OK] Wrote runtime receipt: {rcpt}", quiet=quiet)
    return rcpt


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.cuda_jax and args.cpu_only:
        ap.error("--cuda-jax and --cpu-only are mutually exclusive.")

    env = _base_env()
    quiet = bool(args.json)
    ckpt_dir = checkpoint_root(root=ROOT, ckpt_root=args.ckpt_root)

    if args.checkpoints_only:
        dl_results, ckpts = _download_checkpoints(
            ckpt_dir,
            with_glr_large=args.with_glr_large,
            force=args.force,
            quiet=quiet,
        )
        payload = {
            "ok": bool(ckpts["required_ready"]),
            "mode": "checkpoints_only",
            "ckpt_root": str(ckpt_dir),
            "downloads": dl_results,
            "checkpoints": ckpts,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            _log(f"\n[OK] GNM checkpoints ready at {ckpt_dir} (required_ready={ckpts['required_ready']})")
        return 0 if ckpts["required_ready"] else 1

    eng = _ensure_engine(env, quiet=quiet)
    uv = _find_uv(env)
    py = _ensure_venv(uv, env, force=args.force, quiet=quiet)

    detected_gpu = None if args.cpu_only else _detect_nvidia_gpu(env)
    use_cuda_jax = bool(args.cuda_jax or (detected_gpu and not args.cpu_only))
    _install_packages(
        uv,
        py,
        eng,
        env,
        use_cuda_jax=use_cuda_jax,
        with_tensorflow=args.with_tensorflow,
        with_mitsuba=args.with_mitsuba,
        quiet=quiet,
    )
    verify_info = _verify_runtime(py, env, quiet=quiet)
    if not verify_info.get("gpu_name") and detected_gpu and verify_info.get("jax_backend") == "cuda":
        verify_info["gpu_name"] = detected_gpu

    rcpt = _write_receipt(
        py,
        eng,
        ckpt_dir,
        verify_info,
        with_tensorflow=args.with_tensorflow,
        with_mitsuba=args.with_mitsuba,
        quiet=quiet,
    )

    dl_results: dict[str, str] = {}
    ckpts: dict[str, Any]
    if not args.skip_checkpoints:
        dl_results, ckpts = _download_checkpoints(
            ckpt_dir,
            with_glr_large=args.with_glr_large,
            force=args.force,
            quiet=quiet,
        )
    else:
        ckpts = ready_checkpoints(ckpt_dir, root=ROOT, include_optional=args.with_glr_large)

    payload = {
        "ok": True,
        "receipt": str(rcpt),
        "python": str(py),
        "engine": str(eng),
        "ckpt_root": str(ckpt_dir),
        "jax_backend": verify_info.get("jax_backend"),
        "gpu_name": verify_info.get("gpu_name"),
        "packages": verify_info.get("packages", {}),
        "downloads": dl_results,
        "checkpoints": ckpts,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        _log(
            f"\n[OK] GNM Head runtime ready ({verify_info.get('jax_backend')}) "
            f"| checkpoints required_ready={ckpts['required_ready']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
