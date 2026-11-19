#!/usr/bin/env python3
"""Setup isolated Python 3.12 CUDA runtime and checkpoints for SAM-Body4D."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mocap.platform_paths import runtime_python
from mocap.sambody4d_runtime import (
    CHECKPOINTS,
    DEFAULT_BATCH_SIZE,
    PROFILE_VERSION,
    UPSTREAM_REPO,
    checkpoint_root,
    engine_dir,
    format_missing_gated_instructions,
    ready_checkpoints,
    receipt_path,
    runtime_dir,
    write_body4d_config,
)

TORCH_INDEX_URL = "https://download.pytorch.org/whl/cu128"
TORCH_PACKAGES = ["torch==2.7.1", "torchvision==0.22.1", "torchaudio==2.7.1"]
DETECTRON2_SPEC = "git+https://github.com/facebookresearch/detectron2.git@a1ce2f9"


def _base_env() -> dict[str, str]:
    env = dict(os.environ)
    extra_paths = [
        str(Path.home() / ".local/bin"),
        "/root/.local/bin",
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
    env.setdefault("HF_HUB_ENABLE_HF_TRANSFER", "1")
    return env


def _run(cmd: list[str], *, env: dict[str, str], cwd: Path | None = None, desc: str = "") -> None:
    if desc:
        print(f"\n==> {desc}")
    print("+", " ".join(cmd), flush=True)
    proc = subprocess.run(cmd, env=env, cwd=str(cwd) if cwd else None)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed (exit {proc.returncode}): {' '.join(cmd)}")


def _find_uv(env: dict[str, str]) -> str:
    uv = shutil.which("uv", path=env.get("PATH"))
    if not uv:
        raise RuntimeError(
            "uv not found in PATH. Install uv first (https://docs.astral.sh/uv/) or run ./install_linux.sh."
        )
    return uv


def _ensure_engine(env: dict[str, str]) -> Path:
    eng = engine_dir(ROOT)
    if (eng / "scripts" / "offline_app.py").is_file() and (eng / "pyproject.toml").is_file():
        print(f"[SKIP] Upstream SAM-Body4D checkout already present at {eng}")
        return eng
    eng.parent.mkdir(parents=True, exist_ok=True)
    if eng.exists():
        shutil.rmtree(eng)
    _run(
        ["git", "clone", "--depth", "1", UPSTREAM_REPO, str(eng)],
        env=env,
        desc=f"Cloning {UPSTREAM_REPO} into {eng}",
    )
    return eng


def _ensure_venv(uv: str, env: dict[str, str], *, reinstall: bool = False) -> Path:
    rt = runtime_dir(ROOT)
    py = runtime_python(rt)
    if reinstall and rt.exists():
        print(f"[INFO] Removing existing runtime {rt} (--reinstall)")
        shutil.rmtree(rt)
    if not py.is_file():
        _run(
            [uv, "venv", "--python", "3.12", "--seed", str(rt)],
            env=env,
            desc=f"Creating isolated Python 3.12 venv at {rt}",
        )
    else:
        print(f"[SKIP] Python venv already exists at {rt}")
    return runtime_python(rt)


def _install_packages(uv: str, py: Path, eng: Path, env: dict[str, str]) -> None:
    pip_base = [uv, "pip", "install", "--python", str(py)]

    _run(
        [*pip_base, "--index-url", TORCH_INDEX_URL, *TORCH_PACKAGES],
        env=env,
        desc="Installing PyTorch 2.7.1 + cu128",
    )

    _run(
        [*pip_base, "setuptools>=68", "wheel", "ninja", "cython", "huggingface_hub>=0.26", "hf_transfer", "trimesh"],
        env=env,
        desc="Installing build helpers & Hugging Face transfer tools",
    )

    # Detect GPU compute capability for detectron2 CUDA extension build
    build_env = dict(env)
    try:
        cc_out = subprocess.check_output(
            [str(py), "-c", "import torch; c=torch.cuda.get_device_capability(0) if torch.cuda.is_available() else None; print(f'{c[0]}.{c[1]}' if c else '')"],
            env=env,
            text=True,
        ).strip()
        if cc_out:
            build_env.setdefault("TORCH_CUDA_ARCH_LIST", cc_out)
    except Exception:
        pass
    build_env.setdefault("FORCE_CUDA", "1")

    _run(
        [*pip_base, "--no-build-isolation", "--no-deps", DETECTRON2_SPEC],
        env=build_env,
        desc="Building & installing Detectron2 (a1ce2f9)",
    )

    _run(
        [*pip_base, "--no-build-isolation", "-e", str(eng / "models" / "sam3")],
        env=build_env,
        desc="Installing bundled SAM 3 package",
    )

    _run(
        [*pip_base, "--no-build-isolation", "-e", str(eng)],
        env=build_env,
        desc="Installing SAM-Body4D dependencies (incl. MoGe, diffusers, gradio)",
    )


_VERIFY_SNIPPET = r"""
import importlib
import importlib.metadata as md
import json
import os
import sys
from pathlib import Path

engine = Path(sys.argv[1]).resolve()
for _p in (str(engine), str(engine / "models" / "sam_3d_body"), str(engine / "models" / "diffusion_vas")):
    if _p not in sys.path:
        sys.path.append(_p)

import torch
cuda_ok = bool(torch.cuda.is_available())
gpu_name = torch.cuda.get_device_name(0) if cuda_ok else None
cc = list(torch.cuda.get_device_capability(0)) if cuda_ok else None
if cuda_ok:
    x = torch.randn((128, 128), device="cuda", dtype=torch.float32)
    y = float((x @ x.T).sum().item())
    torch.cuda.synchronize()
    del x
    torch.cuda.empty_cache()

required_modules = [
    "torch",
    "torchvision",
    "detectron2",
    "sam3",
    "sam_3d_body",
    "diffusers",
    "transformers",
    "moge",
    "gradio",
    "cv2",
    "omegaconf",
    "pyrender",
    "trimesh",
    "huggingface_hub",
]
imported = {}
for mod_name in required_modules:
    m = importlib.import_module(mod_name)
    imported[mod_name] = getattr(m, "__version__", "ok")

pkgs = {}
for dist_name in ("torch", "torchvision", "torchaudio", "detectron2", "diffusers", "transformers", "gradio", "omegaconf", "huggingface-hub", "moge"):
    try:
        pkgs[dist_name] = md.version(dist_name)
    except Exception:
        pass

print(json.dumps({
    "python_version": sys.version.split()[0],
    "cuda_verified": cuda_ok,
    "gpu_name": gpu_name,
    "compute_capability": cc,
    "imported": imported,
    "packages": pkgs,
}))
"""


def _verify_runtime(py: Path, eng: Path, env: dict[str, str]) -> dict:
    print("\n==> Verifying SAM-Body4D runtime imports & CUDA")
    proc = subprocess.run(
        [str(py), "-X", "utf8", "-B", "-c", _VERIFY_SNIPPET, str(eng)],
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"SAM-Body4D runtime verification failed (exit {proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout[-1500:]}\nSTDERR:\n{proc.stderr[-1500:]}"
        )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    info = json.loads(lines[-1])
    print(
        f"[OK] Python {info['python_version']} | CUDA={info['cuda_verified']} "
        f"| GPU={info.get('gpu_name')} | CC={info.get('compute_capability')}"
    )
    print(f"[OK] Verified imports: {', '.join(sorted(info['imported'].keys()))}")
    return info


def _search_local_gated_candidates(ckpt_root: Path) -> int:
    """Read-only scan of common local folders for pre-existing gated checkpoints."""
    search_roots = [
        Path("/root/RGBMocap4linux/models"),
        Path("/root/.cache/huggingface/hub"),
        Path("/mnt/d"),
    ]
    targets = {
        "sam3.pt": ckpt_root / "sam3/sam3.pt",
        "mhr_model.pt": ckpt_root / "sam-3d-body-dinov3/assets/mhr_model.pt",
    }
    copied = 0
    for fname, dest in targets.items():
        if dest.is_file() and dest.stat().st_size > 0:
            continue
        for root_dir in search_roots:
            if not root_dir.is_dir():
                continue
            try:
                proc = subprocess.run(
                    ["find", str(root_dir), "-maxdepth", "5", "-type", "f", "-name", fname],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                )
                matches = [Path(ln.strip()) for ln in proc.stdout.splitlines() if ln.strip()]
                valid = [m for m in matches if m.is_file() and m.stat().st_size > 1024 * 1024]
                if valid:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(valid[0], dest)
                    print(f"[COPY] Found local {fname} at {valid[0]} -> {dest}")
                    copied += 1
                    break
            except Exception:
                continue
    return copied


_DOWNLOAD_SNIPPET = r"""
import json
import os
import sys
import urllib.request
from pathlib import Path
from huggingface_hub import hf_hub_download, snapshot_download
from huggingface_hub.utils import GatedRepoError, HfHubHTTPError, RepositoryNotFoundError

payload = json.loads(sys.argv[1])
ckpt_root = Path(payload["ckpt_root"])
specs = payload["specs"]
token = payload.get("token") or os.environ.get("HF_TOKEN") or None
if not token:
    try:
        from huggingface_hub import get_token
        token = get_token()
    except Exception:
        token = None

results = {}
for spec in specs:
    key = spec["key"]
    out = ckpt_root / spec["rel_path"]
    if spec["is_dir"]:
        if out.is_dir() and ((out / ".complete").is_file() or (out / "model_index.json").is_file()):
            print(f"[SKIP] {spec['name']} ({out})", flush=True)
            results[key] = "skip"
            continue
        out.mkdir(parents=True, exist_ok=True)
        try:
            print(f"[DL]   {spec['name']} ({spec['repo_id']}) -> {out}", flush=True)
            snapshot_download(
                repo_id=spec["repo_id"],
                local_dir=str(out),
                token=token,
            )
            (out / ".complete").write_text("ok\n", encoding="utf-8")
            print(f"[OK]   {spec['name']}", flush=True)
            results[key] = "ok"
        except GatedRepoError:
            print(f"[GATED] {spec['name']} ({spec['repo_id']}) requires Hugging Face access approval + login", flush=True)
            results[key] = "gated"
        except Exception as exc:
            print(f"[WARN] {spec['name']}: {exc}", flush=True)
            results[key] = f"error: {exc}"
        continue

    if out.is_file() and out.stat().st_size > 0:
        print(f"[SKIP] {spec['name']} ({out})", flush=True)
        results[key] = "skip"
        continue

    out.parent.mkdir(parents=True, exist_ok=True)
    if spec.get("url"):
        tmp = out.with_suffix(out.suffix + ".part")
        if tmp.exists():
            tmp.unlink()
        try:
            print(f"[DL]   {spec['name']} -> {out}", flush=True)
            with urllib.request.urlopen(spec["url"]) as resp, open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
            if tmp.stat().st_size <= 0:
                raise RuntimeError("downloaded empty file")
            tmp.replace(out)
            print(f"[OK]   {spec['name']}", flush=True)
            results[key] = "ok"
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            print(f"[WARN] {spec['name']}: {exc}", flush=True)
            results[key] = f"error: {exc}"
    else:
        try:
            print(f"[DL]   {spec['name']} ({spec['repo_id']}:{spec['filename']}) -> {out}", flush=True)
            dl_path = Path(
                hf_hub_download(
                    repo_id=spec["repo_id"],
                    filename=spec["filename"],
                    local_dir=str(ckpt_root / Path(spec["rel_path"]).parts[0]),
                    token=token,
                )
            )
            if dl_path.resolve() != out.resolve() and dl_path.is_file():
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(dl_path.read_bytes())
            if not out.is_file() or out.stat().st_size <= 0:
                raise RuntimeError("downloaded file missing or empty")
            print(f"[OK]   {spec['name']}", flush=True)
            results[key] = "ok"
        except GatedRepoError:
            print(f"[GATED] {spec['name']} ({spec['repo_id']}) requires Hugging Face access approval + login", flush=True)
            results[key] = "gated"
        except (RepositoryNotFoundError, HfHubHTTPError) as exc:
            if spec.get("gated"):
                print(f"[GATED] {spec['name']} ({spec['repo_id']}): {exc}", flush=True)
                results[key] = "gated"
            else:
                print(f"[WARN] {spec['name']}: {exc}", flush=True)
                results[key] = f"error: {exc}"
        except Exception as exc:
            print(f"[WARN] {spec['name']}: {exc}", flush=True)
            results[key] = f"error: {exc}"

print("@@DOWNLOAD_RESULTS@@" + json.dumps(results))
"""


def _download_checkpoints(
    py: Path,
    ckpt_root: Path,
    env: dict[str, str],
    *,
    skip_occlusion: bool = False,
    hf_token: str | None = None,
) -> dict:
    ckpt_root.mkdir(parents=True, exist_ok=True)
    _search_local_gated_candidates(ckpt_root)

    specs = []
    for sp in CHECKPOINTS:
        if skip_occlusion and sp.occlusion_only:
            continue
        specs.append(
            {
                "key": sp.key,
                "name": sp.name,
                "rel_path": sp.rel_path,
                "gated": sp.gated,
                "is_dir": sp.is_dir,
                "repo_id": sp.repo_id,
                "filename": sp.filename,
                "url": sp.url,
            }
        )

    payload = json.dumps({"ckpt_root": str(ckpt_root), "specs": specs, "token": hf_token})
    print(f"\n==> Downloading SAM-Body4D checkpoints into {ckpt_root}")
    proc = subprocess.run(
        [str(py), "-X", "utf8", "-B", "-c", _DOWNLOAD_SNIPPET, payload],
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Checkpoint downloader exited with {proc.returncode}")
    return ready_checkpoints(ckpt_root, root=ROOT, include_occlusion=not skip_occlusion)


def _write_receipt(py: Path, eng: Path, ckpt_root: Path, verify_info: dict) -> Path:
    rcpt = receipt_path(ROOT)
    rcpt.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "version": PROFILE_VERSION,
        "python": os.path.abspath(py),
        "python_version": verify_info.get("python_version"),
        "engine": str(eng.resolve()),
        "ckpt_root": str(ckpt_root.resolve()),
        "cuda_verified": bool(verify_info.get("cuda_verified")),
        "gpu_name": verify_info.get("gpu_name"),
        "compute_capability": verify_info.get("compute_capability"),
        "packages": verify_info.get("packages", {}),
        "installed_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp = rcpt.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(rcpt)
    print(f"[OK] Wrote runtime receipt: {rcpt}")
    return rcpt


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Setup SAM-Body4D isolated Linux runtime and checkpoints.")
    ap.add_argument("--ckpt-root", default=None, help="Checkpoint directory (default: <RGB_MOCAP_DATA>/models/sambody4d)")
    ap.add_argument("--checkpoints-only", action="store_true", help="Skip venv/package install; only download checkpoints and update config.")
    ap.add_argument("--skip-checkpoints", action="store_true", help="Only build runtime & verify imports; skip checkpoint downloads.")
    ap.add_argument("--skip-occlusion-ckpts", action="store_true", help="Skip optional Diffusion-VAS & Depth-Anything V2 checkpoints.")
    ap.add_argument("--reinstall", action="store_true", help="Recreate runtime_sambody4d from scratch.")
    ap.add_argument("--hf-token", default=None, help="Optional Hugging Face token for gated checkpoints.")
    ap.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help=f"Default batch_size in body4d.yaml (default: {DEFAULT_BATCH_SIZE}).")
    args = ap.parse_args(argv)

    env = _base_env()
    eng = _ensure_engine(env)
    ckpt_dir = checkpoint_root(root=ROOT, ckpt_root=args.ckpt_root)

    if args.checkpoints_only:
        py = runtime_python(runtime_dir(ROOT))
        if not py.is_file():
            raise RuntimeError("runtime_sambody4d is not installed yet. Run ./setup_sambody4d.sh without --checkpoints-only first.")
        verify_info = _verify_runtime(py, eng, env)
    else:
        uv = _find_uv(env)
        py = _ensure_venv(uv, env, reinstall=args.reinstall)
        _install_packages(uv, py, eng, env)
        verify_info = _verify_runtime(py, eng, env)

    write_body4d_config(
        eng / "configs" / "body4d.yaml",
        ckpt_dir,
        eng / "outputs",
        batch_size=args.batch_size,
        occlusion_recovery=False,
    )
    print(f"[OK] Generated {eng / 'configs' / 'body4d.yaml'} (batch_size={args.batch_size}, completion.enable=false)")

    _write_receipt(py, eng, ckpt_dir, verify_info)

    if not args.skip_checkpoints:
        ckpts = _download_checkpoints(
            py,
            ckpt_dir,
            env,
            skip_occlusion=args.skip_occlusion_ckpts,
            hf_token=args.hf_token,
        )
        print("\n=== SAM-Body4D Checkpoint Summary ===")
        print(f"  Checkpoint Root : {ckpts['ckpt_root']}")
        print(f"  Public Ready    : {len(ckpts['public_ready'])}/{len(ckpts['public_ready']) + len(ckpts['public_missing'])}")
        print(f"  Gated Ready     : {len(ckpts['gated_ready'])}/{len(ckpts['gated_ready']) + len(ckpts['gated_missing'])}")
        if ckpts["public_missing"]:
            print(f"  [WARN] Missing public checkpoints: {', '.join(ckpts['public_missing'])}")
        if ckpts["gated_missing"]:
            print()
            print(format_missing_gated_instructions(ckpt_dir, ckpts["gated_missing"]))
        else:
            print("  [OK] All SAM-Body4D checkpoints (public + gated) are ready!")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
