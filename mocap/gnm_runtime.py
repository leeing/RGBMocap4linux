"""Optional isolated Google GNM Head runtime and checkpoint status helpers."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
from typing import Any

from .paths import ROOT
from .platform_paths import runtime_python

UPSTREAM_REPO = "https://github.com/google/GNM.git"
UPSTREAM_COMMIT = "aa3c1150a8b0ab75304cd8784a840accb5a47f0c"
PROFILE_VERSION = 1
HF_URL_TEMPLATE = "https://huggingface.co/{repo_id}/resolve/main/{remote_path}"


@dataclass(frozen=True)
class CheckpointSpec:
    key: str
    name: str
    repo_id: str
    remote_path: str
    rel_path: str
    size: int
    sha256: str
    optional: bool = False

    @property
    def url(self) -> str:
        return HF_URL_TEMPLATE.format(repo_id=self.repo_id, remote_path=self.remote_path)


CHECKPOINTS: tuple[CheckpointSpec, ...] = (
    CheckpointSpec(
        key="gnm_head",
        name="GNM Head v4.0 (gnm_head.npz)",
        repo_id="google/gnm-v4",
        remote_path="v4_0/gnm_head.npz",
        rel_path="v4_0/gnm_head.npz",
        size=53838789,
        sha256="89bfb586614cf9baf7afbbe552877d6e96ea9d1877117fb8d01ebca0b0a2fc44",
        optional=False,
    ),
    CheckpointSpec(
        key="glr_head_small_model",
        name="GLR Head Small (model.tflite)",
        repo_id="google/glr-v4",
        remote_path="v4_0/tflite/glr_head_small/model.tflite",
        rel_path="glr_head_small/model.tflite",
        size=33359088,
        sha256="3bc19356b095dd4973e9781c771eb0838787f7dc5c3e1544b56c7670d01cb174",
        optional=False,
    ),
    CheckpointSpec(
        key="glr_head_small_meta",
        name="GLR Head Small (metadata.json)",
        repo_id="google/glr-v4",
        remote_path="v4_0/tflite/glr_head_small/metadata.json",
        rel_path="glr_head_small/metadata.json",
        size=74506,
        sha256="6e3426d4e9d84eeef0fc6fd29b00ed01ce7ea57d7da85e729a00c16bf41102b2",
        optional=False,
    ),
    CheckpointSpec(
        key="gmr_head_model",
        name="GMR Head (model.tflite)",
        repo_id="google/gmr-v4",
        remote_path="v4_0/tflite/gmr_head/model.tflite",
        rel_path="gmr_head/model.tflite",
        size=1872660656,
        sha256="6ad55f8ce0404940b7ac1da758ec7a663f7b433de20f6d3146c41506ddf7e877",
        optional=False,
    ),
    CheckpointSpec(
        key="gmr_head_meta",
        name="GMR Head (metadata.json)",
        repo_id="google/gmr-v4",
        remote_path="v4_0/tflite/gmr_head/metadata.json",
        rel_path="gmr_head/metadata.json",
        size=1615,
        sha256="2f5a27643cbf29a6d534668f2228aa8b86e2d701e61c9c78d19225025dad15e8",
        optional=False,
    ),
    CheckpointSpec(
        key="openxr_mapper_model",
        name="OpenXR Expression Mapper (model.tflite)",
        repo_id="google/gnm-expression-mapper-v4",
        remote_path="v4_0/tflite/gnm_head_pca_to_openxr/model.tflite",
        rel_path="openxr_mapper/model.tflite",
        size=2707332,
        sha256="3ad858ea7c74dc6f01af3a76f442717d99de555d19616254a2271d0b5df97ea1",
        optional=False,
    ),
    CheckpointSpec(
        key="openxr_mapper_meta",
        name="OpenXR Expression Mapper (metadata.json)",
        repo_id="google/gnm-expression-mapper-v4",
        remote_path="v4_0/tflite/gnm_head_pca_to_openxr/metadata.json",
        rel_path="openxr_mapper/metadata.json",
        size=12159,
        sha256="d331bceff88edda9d328d1fc5cb475f98cbacd958048ee989dd0df0cfb95f367",
        optional=False,
    ),
    CheckpointSpec(
        key="glr_head_large_model",
        name="GLR Head Large (model.tflite)",
        repo_id="google/glr-v4",
        remote_path="v4_0/tflite/glr_head_large/model.tflite",
        rel_path="glr_head_large/model.tflite",
        size=1587717808,
        sha256="78a9d416fa61f290d0c1a22be8a60626e0b6ce4befab048b8f8ba0e5039459cc",
        optional=True,
    ),
    CheckpointSpec(
        key="glr_head_large_meta",
        name="GLR Head Large (metadata.json)",
        repo_id="google/glr-v4",
        remote_path="v4_0/tflite/glr_head_large/metadata.json",
        rel_path="glr_head_large/metadata.json",
        size=74506,
        sha256="6e3426d4e9d84eeef0fc6fd29b00ed01ce7ea57d7da85e729a00c16bf41102b2",
        optional=True,
    ),
)

CHECKPOINTS_BY_KEY: dict[str, CheckpointSpec] = {spec.key: spec for spec in CHECKPOINTS}


def data_root(root: Path = ROOT) -> Path:
    env = os.environ.get("RGB_MOCAP_DATA")
    if env:
        return Path(env).expanduser().resolve()
    return Path(root).resolve()


def checkpoint_root(root: Path = ROOT, ckpt_root: str | Path | None = None) -> Path:
    if ckpt_root is not None:
        return Path(ckpt_root).expanduser().resolve()
    for var in ("GNM_CACHE_DIR", "GNM_CKPT_ROOT"):
        env = os.environ.get(var)
        if env:
            return Path(env).expanduser().resolve()
    return data_root(root) / "models" / "gnm"


def engine_dir(root: Path = ROOT) -> Path:
    return Path(root).resolve() / "third_party" / "google-gnm"


def runtime_dir(root: Path = ROOT) -> Path:
    return Path(root).resolve() / "runtime_gnm"


def receipt_path(root: Path = ROOT) -> Path:
    return Path(root).resolve() / ".setup" / "gnm-runtime.json"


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


def _file_ready(path: Path, expected_size: int) -> bool:
    try:
        return path.is_file() and path.stat().st_size >= expected_size
    except OSError:
        return False


def ready_checkpoints(
    ckpt_root: str | Path | None = None,
    *,
    root: Path = ROOT,
    include_optional: bool = False,
) -> dict[str, Any]:
    base = checkpoint_root(root=root, ckpt_root=ckpt_root)
    items: list[dict[str, Any]] = []
    required_ready_keys: list[str] = []
    required_missing: list[str] = []
    optional_ready: list[str] = []
    optional_missing: list[str] = []

    for spec in CHECKPOINTS:
        target = base / spec.rel_path
        is_ready = _file_ready(target, spec.size)
        items.append(
            {
                "key": spec.key,
                "name": spec.name,
                "repo_id": spec.repo_id,
                "remote_path": spec.remote_path,
                "rel_path": spec.rel_path,
                "path": str(target),
                "size": spec.size,
                "sha256": spec.sha256,
                "optional": spec.optional,
                "ready": is_ready,
            }
        )
        if spec.optional:
            (optional_ready if is_ready else optional_missing).append(spec.key)
        else:
            (required_ready_keys if is_ready else required_missing).append(spec.key)

    effective_missing = list(required_missing)
    if include_optional:
        effective_missing.extend(optional_missing)

    return {
        "ckpt_root": str(base),
        "required_ready": len(effective_missing) == 0,
        "required_ready_keys": required_ready_keys,
        "required_missing": effective_missing,
        "optional_ready": optional_ready,
        "optional_missing": optional_missing,
        "all_ready": len(required_missing) == 0 and len(optional_missing) == 0,
        "items": items,
    }


def configuration(root: Path = ROOT) -> dict[str, Any]:
    path = receipt_path(root)
    if not path.is_file():
        raise RuntimeError("GNM Head runtime is not installed. Run './scripts/setup/setup_gnm.sh' first.")
    if path.stat().st_size > 2 * 1024 ** 2:
        raise ValueError("Invalid GNM Head runtime receipt.")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("version") != PROFILE_VERSION:
        raise RuntimeError("GNM Head runtime receipt is out of date. Re-run './scripts/setup/setup_gnm.sh'.")
    for key in ("python", "engine"):
        val = cfg.get(key)
        if not isinstance(val, str) or not Path(val).is_absolute() or not Path(val).exists():
            raise RuntimeError(
                f"Configured GNM Head {key} path is missing ({val}). Re-run './scripts/setup/setup_gnm.sh'."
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
        "engine_exists": (eng / "gnm" / "prediction").is_dir(),
        "jax_backend": None,
        "gpu_name": None,
        "packages": {},
        "commit": None,
        "with_tensorflow": False,
        "with_mitsuba": False,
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
            info["engine_exists"] = (Path(cfg["engine"]) / "gnm" / "prediction").is_dir()
            info["jax_backend"] = cfg.get("jax_backend")
            info["gpu_name"] = cfg.get("gpu_name")
            info["packages"] = cfg.get("packages", {})
            info["commit"] = cfg.get("commit")
            info["with_tensorflow"] = bool(cfg.get("with_tensorflow"))
            info["with_mitsuba"] = bool(cfg.get("with_mitsuba"))
            if resolved_ckpt is None and cfg.get("ckpt_root"):
                resolved_ckpt = cfg["ckpt_root"]
        except Exception as exc:
            info["error"] = str(exc)
    else:
        info["error"] = "GNM Head runtime is not installed (run ./scripts/setup/setup_gnm.sh)"

    info["engine_state"] = engine_state(Path(info["engine"]), root=root)
    info["checkpoints"] = ready_checkpoints(resolved_ckpt, root=root, include_optional=False)
    return info


def command(args: list[str | Path] | tuple[str | Path, ...], *, root: Path = ROOT) -> list[str]:
    cfg = configuration(root)
    return [cfg["python"], "-X", "utf8", "-B", "-u", *(str(a) for a in args)]


def face_worker_command(args: list[str | Path] | tuple[str | Path, ...], *, root: Path = ROOT) -> list[str]:
    cfg = configuration(root)
    boot = Path(root).resolve() / "gnm_worker_boot.py"
    return [cfg["python"], "-X", "utf8", "-B", "-u", str(boot), *(str(a) for a in args)]
