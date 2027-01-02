"""Optional isolated SAM-Body4D runtime and checkpoint status helpers."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
from typing import Any

from .paths import ROOT
from .platform_paths import runtime_python

UPSTREAM_REPO = "https://github.com/gaomingqi/sam-body4d.git"
UPSTREAM_COMMIT = "21af1020979ef32ddf6be3597ef59a68bad2f1bf"
PROFILE_VERSION = 1
DEFAULT_BATCH_SIZE = 16


@dataclass(frozen=True)
class CheckpointSpec:
    key: str
    name: str
    rel_path: str
    gated: bool
    is_dir: bool = False
    occlusion_only: bool = False
    repo_id: str | None = None
    filename: str | None = None
    url: str | None = None


CHECKPOINTS: tuple[CheckpointSpec, ...] = (
    CheckpointSpec(
        key="depth_anything_v2",
        name="Depth Anything V2 (ViT-L)",
        rel_path="depth_anything_v2_vitl.pth",
        gated=False,
        is_dir=False,
        occlusion_only=True,
        url="https://huggingface.co/depth-anything/Depth-Anything-V2-Large/resolve/main/depth_anything_v2_vitl.pth?download=true",
    ),
    CheckpointSpec(
        key="moge2",
        name="MoGe-2 ViT-L Normal",
        rel_path="moge-2-vitl-normal/model.pt",
        gated=False,
        is_dir=False,
        occlusion_only=False,
        repo_id="Ruicheng/moge-2-vitl-normal",
        filename="model.pt",
    ),
    CheckpointSpec(
        key="diffusion_vas_mask",
        name="Diffusion-VAS Amodal Segmentation",
        rel_path="diffusion-vas-amodal-segmentation",
        gated=False,
        is_dir=True,
        occlusion_only=True,
        repo_id="kaihuac/diffusion-vas-amodal-segmentation",
    ),
    CheckpointSpec(
        key="diffusion_vas_rgb",
        name="Diffusion-VAS Content Completion",
        rel_path="diffusion-vas-content-completion",
        gated=False,
        is_dir=True,
        occlusion_only=True,
        repo_id="kaihuac/diffusion-vas-content-completion",
    ),
    CheckpointSpec(
        key="sam3",
        name="SAM 3 (sam3.pt)",
        rel_path="sam3/sam3.pt",
        gated=True,
        is_dir=False,
        occlusion_only=False,
        repo_id="facebook/sam3",
        filename="sam3.pt",
    ),
    CheckpointSpec(
        key="sam3d_body_ckpt",
        name="SAM 3D Body DINOv3 (model.ckpt)",
        rel_path="sam-3d-body-dinov3/model.ckpt",
        gated=True,
        is_dir=False,
        occlusion_only=False,
        repo_id="facebook/sam-3d-body-dinov3",
        filename="model.ckpt",
    ),
    CheckpointSpec(
        key="sam3d_body_config",
        name="SAM 3D Body DINOv3 (model_config.yaml)",
        rel_path="sam-3d-body-dinov3/model_config.yaml",
        gated=True,
        is_dir=False,
        occlusion_only=False,
        repo_id="facebook/sam-3d-body-dinov3",
        filename="model_config.yaml",
    ),
    CheckpointSpec(
        key="sam3d_body_mhr",
        name="SAM 3D Body DINOv3 (assets/mhr_model.pt)",
        rel_path="sam-3d-body-dinov3/assets/mhr_model.pt",
        gated=True,
        is_dir=False,
        occlusion_only=False,
        repo_id="facebook/sam-3d-body-dinov3",
        filename="assets/mhr_model.pt",
    ),
)


def data_root(root: Path = ROOT) -> Path:
    env = os.environ.get("RGB_MOCAP_DATA")
    if env:
        return Path(env).expanduser().resolve()
    return Path(root).resolve()


def checkpoint_root(root: Path = ROOT, ckpt_root: str | Path | None = None) -> Path:
    if ckpt_root is not None:
        return Path(ckpt_root).expanduser().resolve()
    env = os.environ.get("SAMBODY4D_CKPT_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    return data_root(root) / "models" / "sambody4d"


def engine_dir(root: Path = ROOT) -> Path:
    return Path(root).resolve() / "third_party" / "sam-body4d"


def runtime_dir(root: Path = ROOT) -> Path:
    return Path(root).resolve() / "runtime_sambody4d"


def receipt_path(root: Path = ROOT) -> Path:
    return Path(root).resolve() / ".setup" / "sambody4d-runtime.json"


def gradio_config_path(root: Path = ROOT) -> Path:
    return Path(root).resolve() / ".setup" / "sambody4d" / "gradio-body4d.yaml"


def common_repo_root(root: Path = ROOT) -> Path | None:
    """Return parent of git common dir (the main worktree root when running in a worktree)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(Path(root).resolve()), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if proc.returncode == 0:
            raw = proc.stdout.strip()
            if raw:
                return Path(raw).resolve().parent
    except Exception:
        pass
    return None


def engine_state(engine: Path | None = None, *, root: Path = ROOT) -> dict[str, Any]:
    eng = Path(engine).resolve() if engine is not None else engine_dir(root)
    commit: str | None = None
    dirty = False
    if eng.is_dir():
        try:
            rev = subprocess.run(
                ["git", "-C", str(eng), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            if rev.returncode == 0:
                commit = rev.stdout.strip() or None
            st = subprocess.run(
                ["git", "-C", str(eng), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            if st.returncode == 0:
                dirty = bool(st.stdout.strip())
        except Exception:
            commit = None
            dirty = False
    return {
        "commit": commit,
        "pinned": UPSTREAM_COMMIT,
        "matches_pin": commit == UPSTREAM_COMMIT,
        "dirty": dirty,
    }


def _file_ready(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _dir_ready(path: Path) -> bool:
    if not path.is_dir():
        return False
    if (path / ".complete").is_file():
        return True
    # Also accept manually placed Hugging Face diffuser directories with model_index.json
    return (path / "model_index.json").is_file()


def ready_checkpoints(
    ckpt_root: str | Path | None = None,
    *,
    root: Path = ROOT,
    include_occlusion: bool = True,
) -> dict[str, Any]:
    base = checkpoint_root(root=root, ckpt_root=ckpt_root)
    items: list[dict[str, Any]] = []
    public_ready: list[str] = []
    public_missing: list[str] = []
    gated_ready: list[str] = []
    gated_missing: list[str] = []
    core_missing: list[str] = []
    occlusion_missing: list[str] = []

    for spec in CHECKPOINTS:
        target = base / spec.rel_path
        is_ready = _dir_ready(target) if spec.is_dir else _file_ready(target)
        items.append(
            {
                "key": spec.key,
                "name": spec.name,
                "rel_path": spec.rel_path,
                "path": str(target),
                "gated": spec.gated,
                "occlusion_only": spec.occlusion_only,
                "repo_id": spec.repo_id,
                "ready": is_ready,
            }
        )
        if spec.gated:
            (gated_ready if is_ready else gated_missing).append(spec.key)
        else:
            (public_ready if is_ready else public_missing).append(spec.key)
        if not is_ready:
            if spec.occlusion_only:
                occlusion_missing.append(spec.key)
            else:
                core_missing.append(spec.key)

    required_missing = list(core_missing)
    if include_occlusion:
        required_missing.extend(occlusion_missing)

    return {
        "ckpt_root": str(base),
        "public_ready": public_ready,
        "public_missing": public_missing,
        "gated_ready": gated_ready,
        "gated_missing": gated_missing,
        "core_ready": len(core_missing) == 0,
        "occlusion_ready": len(occlusion_missing) == 0,
        "all_ready": len(core_missing) == 0 and len(occlusion_missing) == 0,
        "required_ready": len(required_missing) == 0,
        "required_missing": required_missing,
        "items": items,
    }


def format_missing_gated_instructions(ckpt_root: str | Path, missing_keys: list[str] | None = None) -> str:
    base = Path(ckpt_root)
    lines = [
        "SAM-Body4D requires gated Meta checkpoints on Hugging Face that are not yet present locally:",
        "  1. Request & accept access on Hugging Face:",
        "     - https://huggingface.co/facebook/sam3",
        "     - https://huggingface.co/facebook/sam-3d-body-dinov3",
        "  2. Authenticate once (or pass HF_TOKEN=<your_token>):",
        "     ./runtime_sambody4d/bin/hf auth login   # or: export HF_TOKEN=hf_...",
        "  3. Re-run checkpoint setup:",
        f"     ./scripts/setup/setup_sambody4d.sh --checkpoints-only --ckpt-root {base}",
        "  Or place the files manually under:",
        f"     {base}/sam3/sam3.pt",
        f"     {base}/sam-3d-body-dinov3/model.ckpt",
        f"     {base}/sam-3d-body-dinov3/model_config.yaml",
        f"     {base}/sam-3d-body-dinov3/assets/mhr_model.pt",
    ]
    if missing_keys:
        lines.insert(1, f"  Missing keys: {', '.join(missing_keys)}")
    return "\n".join(lines)


def configuration(root: Path = ROOT) -> dict[str, Any]:
    path = receipt_path(root)
    if not path.is_file():
        raise RuntimeError(
            "SAM-Body4D runtime is not installed. Run './scripts/setup/setup_sambody4d.sh' first. See docs/models/SAMBODY4D.md."
        )
    if path.stat().st_size > 2 * 1024 ** 2:
        raise ValueError("Invalid SAM-Body4D runtime receipt.")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("version") != PROFILE_VERSION:
        raise RuntimeError(
            "SAM-Body4D runtime receipt is out of date. Re-run './scripts/setup/setup_sambody4d.sh'."
        )
    for key in ("python", "engine"):
        val = cfg.get(key)
        if not isinstance(val, str) or not Path(val).is_absolute() or not Path(val).exists():
            raise RuntimeError(
                f"Configured SAM-Body4D {key} path is missing ({val}). Re-run './scripts/setup/setup_sambody4d.sh'."
            )
    return cfg


def status(root: Path = ROOT, ckpt_root: str | Path | None = None) -> dict[str, Any]:
    rcpt_file = receipt_path(root)
    eng = engine_dir(root)
    rt = runtime_dir(root)
    py = runtime_python(rt)
    info: dict[str, Any] = {
        "installed": False,
        "receipt_path": str(rcpt_file),
        "receipt_exists": rcpt_file.is_file(),
        "python": str(py),
        "python_exists": py.is_file(),
        "engine": str(eng),
        "engine_exists": (eng / "scripts" / "offline_app.py").is_file(),
        "cuda_verified": False,
        "gpu_name": None,
        "compute_capability": None,
        "packages": {},
        "error": None,
    }
    resolved_ckpt = ckpt_root
    if rcpt_file.is_file():
        try:
            cfg = configuration(root)
            info["installed"] = True
            info["python"] = cfg["python"]
            info["python_exists"] = Path(cfg["python"]).is_file()
            info["engine"] = cfg["engine"]
            info["engine_exists"] = (Path(cfg["engine"]) / "scripts" / "offline_app.py").is_file()
            info["cuda_verified"] = bool(cfg.get("cuda_verified"))
            info["gpu_name"] = cfg.get("gpu_name")
            info["compute_capability"] = cfg.get("compute_capability")
            info["packages"] = cfg.get("packages", {})
            if resolved_ckpt is None and cfg.get("ckpt_root"):
                resolved_ckpt = cfg["ckpt_root"]
        except Exception as exc:
            info["error"] = str(exc)
    else:
        info["error"] = "SAM-Body4D runtime is not installed (run ./scripts/setup/setup_sambody4d.sh)"

    info["engine_state"] = engine_state(Path(info["engine"]), root=root)
    info["checkpoints"] = ready_checkpoints(resolved_ckpt, root=root, include_occlusion=True)
    return info


def command(args: list[str | Path], *, root: Path = ROOT) -> list[str]:
    cfg = configuration(root)
    return [cfg["python"], "-X", "utf8", "-B", "-u", *(str(a) for a in args)]


def write_body4d_config(
    config_path: Path,
    ckpt_root: Path,
    output_dir: Path,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    occlusion_recovery: bool = False,
) -> Path:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    text = f"""# Auto-generated by RGB MoCap SAM-Body4D integration
paths:
  ckpt_root: "{ckpt_root.as_posix()}"

sam3:
  ckpt_path: ${{paths.ckpt_root}}/sam3/sam3.pt

sam_3d_body:
  ckpt_path: ${{paths.ckpt_root}}/sam-3d-body-dinov3/model.ckpt
  mhr_path: ${{paths.ckpt_root}}/sam-3d-body-dinov3/assets/mhr_model.pt
  fov_path: ${{paths.ckpt_root}}/moge-2-vitl-normal/model.pt
  batch_size: {int(batch_size)}
  detector_path: ""
  segmentor_path: ""

runtime:
  output_dir: "{output_dir.as_posix()}"

completion:
  enable: {"true" if occlusion_recovery else "false"}
  detection_resolution: [256, 512]
  completion_resolution: [512, 1024]
  model_path_mask: ${{paths.ckpt_root}}/diffusion-vas-amodal-segmentation
  model_path_rgb: ${{paths.ckpt_root}}/diffusion-vas-content-completion
  model_path_depth: ${{paths.ckpt_root}}/depth_anything_v2_vitl.pth
  depth_encoder: vitl
  max_occ_len: {min(25, max(1, int(batch_size)))}
"""
    config_path.write_text(text, encoding="utf-8")
    return config_path
