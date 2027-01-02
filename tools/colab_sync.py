#!/usr/bin/env python3
"""Zero-small-files Google Drive cache & weight sync manager for RGB MoCap (Colab / Linux).

All persisted artifacts stored in Drive are single archive files:
  - <drive-root>/cache/rt_<module>_<hash8>.tar.zst (or .tar.gz fallback)
  - <drive-root>/weights/weights_<pack>.tar         (uncompressed PAX tar: fast + preserves mtime_ns)
  - <drive-root>/outputs/                           (exported .fbx/.bvh/.blend or packed project .tar)

Runs with plain system Python 3.10+ (stdlib only) so it can bootstrap before any runtime exists.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BLENDER_VERSION = "4.5.16"

# Algorithm -> runtime modules needed (in dependency order)
ALGO_RUNTIME_MODULES: dict[str, tuple[str, ...]] = {
    "all": ("shared", "flow", "exmr", "gvhmr_addons", "gui"),
    "shared": ("shared",),
    "base": ("shared",),
    "flow": ("shared", "flow"),
    "flowhmr": ("shared", "flow"),
    "flow_soma": ("shared", "flow"),
    "soma_x": ("shared", "flow"),
    "exmr": ("shared", "exmr"),
    "gvhmr": ("shared", "gvhmr_addons"),
    "gvhmr-core": ("shared",),
    "gui": ("shared", "gui"),
    "sam31": ("shared", "exmr", "sam31"),
    "mose3": ("shared", "exmr", "mose3"),
    "gemx": ("shared", "exmr", "gemx"),
    "prompthmr": ("shared", "prompthmr"),
    "phmr": ("shared", "prompthmr"),
    "mamma": ("shared", "mamma"),
    "vidihand2": ("shared", "flow", "vidihand2"),
    "sambody4d": ("sambody4d",),
    "gnm": ("gnm",),
    "gnm_head": ("gnm",),
}

# Algorithm -> weight packs needed (non-overlapping single PAX .tar files)
ALGO_WEIGHT_PACKS: dict[str, tuple[str, ...]] = {
    "all": ("common", "sam3d_body", "hamer", "flow", "exmr", "gvhmr"),
    "shared": ("common",),
    "base": ("common",),
    "flow": ("common", "sam3d_body", "flow"),
    "flowhmr": ("common", "sam3d_body", "flow"),
    "flow_soma": ("common", "sam3d_body", "flow_soma"),
    "soma_x": ("common", "sam3d_body", "flow_soma"),
    "exmr": ("common", "sam3d_body", "hamer", "exmr"),
    "gvhmr": ("common", "hamer", "gvhmr"),
    "gvhmr-core": ("common", "gvhmr"),
    "gui": (),
    "sam31": ("sam31",),
    "mose3": ("mose3",),
    "gemx": ("gemx",),
    "prompthmr": ("prompthmr",),
    "phmr": ("prompthmr",),
    "mamma": ("mamma",),
    "vidihand2": ("vidihand2",),
    "sambody4d": ("sambody4d",),
    "gnm": ("gnm",),
    "gnm_head": ("gnm",),
}

# Weight pack -> mocap.models keys (resolved dynamically via mocap.models.BY_KEY)
WEIGHT_PACK_KEYS: dict[str, tuple[str, ...]] = {
    "common": ("yolo", "person_reid"),
    "sam3d_body": ("flow_sam", "flow_sam_config", "flow_mhr"),
    "hamer": ("hand_hamer", "hand_config", "hand_mean", "hand_detector", "mano_right"),
    "flow": ("flowhmr", "flow_config", "flow_metadata", "smplh", "flow_vggt"),
    "flow_soma": (
        "flowhmr",
        "flow_config",
        "flow_metadata",
        "flow_vggt",
        "gemx_soma_neutral",
        "gemx_soma_rig",
    ),
    "vggt_commercial": ("flow_vggt_commercial",),
    "exmr": ("exmr", "exmr_config", "exmr_sapiens", "smplx"),
    "gvhmr": (
        "gvhmr",
        "hmr2",
        "vitpose",
        "smplx",
        "footmr",
        "vitpose_wholebody",
        "handflow",
        "handflow_stats",
        "pva",
    ),
    "sam31": ("sam31_people",),
    "mose3": ("mose3", "mose3_config"),
    "gemx": (
        "gemx_pose",
        "gemx_observations",
        "gemx_motion",
        "gemx_stats",
        "gemx_soma_neutral",
        "gemx_soma_rig",
        "gemx_soma_transforms",
        "gemx_soma_correctives",
        "gemx_detector",
    ),
    "prompthmr": (
        "smplx",
        "phmr_checkpoint",
        "phmr_config",
        "phmr_video",
        "phmr_video_config",
        "phmr_keypoint_rcnn_5ad38f",
        "phmr_sam2_hiera_tiny",
        "phmr_J_regressor_h36m",
        "phmr_smpl_mean_params",
        "phmr_smplx2smpl_joints",
        "phmr_smplx2smpl",
        "phmr_camcalib_sa_biased_l2",
        "phmr_vitpose_h_coco_25",
        "phmr_droidcalib",
        "phmr_metric3d",
    ),
    "mamma": (
        "mamma",
        "mamma_vertices",
        "mamma_body",
        "mamma_sam2",
        "mamma_yolo",
        "mamma_clip",
        "mamma_body_male",
        "mamma_body_female",
        "pear_geocalib",
    ),
    "vidihand2": ("vidihand2_vdm", "vidihand2_projector"),
}

# SAM-Body4D relative paths under <models>/sambody4d/
SAMBODY4D_CORE_REL = (
    "moge-2-vitl-normal",
    "sam3",
    "sam-3d-body-dinov3",
    "mhr2smpl",
)
SAMBODY4D_OCCLUSION_REL = (
    "depth_anything_v2_vitl.pth",
    "diffusion-vas-amodal-segmentation",
    "diffusion-vas-content-completion",
)

# Google GNM Head relative paths under <models>/gnm/ (kept outside WEIGHT_PACK_KEYS)
GNM_CORE_REL = (
    "v4_0/gnm_head.npz",
    "glr_head_small",
    "gmr_head",
    "openxr_mapper",
)
GNM_OPTIONAL_REL = (
    "glr_head_large",
)


def parse_algos(raw: list[str] | None) -> list[str]:
    if not raw:
        return ["flow"]
    out: list[str] = []
    for item in raw:
        for tok in item.split(","):
            t = tok.strip().lower()
            if not t:
                continue
            if t not in ALGO_RUNTIME_MODULES:
                valid = ", ".join(sorted(ALGO_RUNTIME_MODULES))
                raise ValueError(f"Unsupported algo '{t}'. Valid choices: {valid}")
            if t not in out:
                out.append(t)
    return out or ["flow"]


def needed_runtime_modules(algos: list[str], *, with_blender: bool = False) -> list[str]:
    ordered: list[str] = []
    for a in algos:
        for mod in ALGO_RUNTIME_MODULES[a]:
            if mod not in ordered:
                ordered.append(mod)
    if with_blender and "blender" not in ordered:
        ordered.append("blender")
    return ordered


def needed_weight_packs(
    algos: list[str],
    *,
    with_hamer: bool = False,
    with_vggt_commercial: bool = False,
) -> list[str]:
    ordered: list[str] = []
    for a in algos:
        for pack in ALGO_WEIGHT_PACKS[a]:
            if pack not in ordered:
                ordered.append(pack)
    if with_hamer and "hamer" not in ordered:
        ordered.append("hamer")
    if with_vggt_commercial and "vggt_commercial" not in ordered:
        ordered.append("vggt_commercial")
    return ordered


def _sha256_bytes(chunks: list[bytes]) -> str:
    h = hashlib.sha256()
    for c in chunks:
        h.update(c)
    return h.hexdigest()


def _file_bytes(path: Path) -> bytes:
    return path.read_bytes() if path.is_file() else b""


def _lock_group_bytes(group_key: str) -> bytes:
    lock_path = ROOT / "installer/runtime-lock.json"
    if not lock_path.is_file():
        return b""
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    for grp in lock.get("groups", []):
        if grp.get("key") == group_key:
            return json.dumps(grp, sort_keys=True).encode("utf-8")
    return b""


def module_hash(module: str) -> str:
    """Compute short 8-char content hash so unchanged deps hit cache across git pulls."""
    if module == "blender":
        return BLENDER_VERSION
    parts: list[bytes] = [f"v1:{module}".encode("utf-8")]
    if module == "shared":
        parts.append(_lock_group_bytes("shared"))
        parts.append(_file_bytes(ROOT / "mocap/runtime_registry.py"))
        parts.append(_file_bytes(ROOT / "installer/external-assets.json"))
        kmc = ROOT / "third_party/KimodoMotionCorrection"
        if kmc.is_dir():
            for rel in ("CMakeLists.txt",):
                parts.append(_file_bytes(kmc / rel))
            src_dir = kmc / "src"
            if src_dir.is_dir():
                for p in sorted(src_dir.rglob("*")):
                    if p.is_file():
                        parts.append(p.relative_to(kmc).as_posix().encode("utf-8"))
                        parts.append(p.read_bytes())
    elif module == "flow":
        parts.append(_lock_group_bytes("flow"))
    elif module == "exmr":
        parts.append(_lock_group_bytes("exmr"))
    elif module == "gui":
        parts.append(_lock_group_bytes("gui"))
    elif module == "gvhmr_addons":
        parts.append(_lock_group_bytes("hand"))
        parts.append(_lock_group_bytes("htd"))
    elif module == "sam31":
        parts.append(_file_bytes(ROOT / "tools/setup_sam31.py"))
    elif module == "mose3":
        parts.append(_file_bytes(ROOT / "tools/setup_mose3.py"))
    elif module == "gemx":
        parts.append(_file_bytes(ROOT / "tools/setup_gemx.py"))
        parts.append(_file_bytes(ROOT / "installer/gemx-runtime-lock.json"))
        parts.append(_file_bytes(ROOT / "mocap/gemx_runtime.py"))
    elif module == "prompthmr":
        parts.append(_file_bytes(ROOT / "tools/setup_prompthmr.py"))
        parts.append(_file_bytes(ROOT / "installer/prompthmr-runtime-lock.json"))
        parts.append(_file_bytes(ROOT / "mocap/prompthmr_runtime.py"))
    elif module == "mamma":
        parts.append(_file_bytes(ROOT / "tools/setup_mamma.py"))
        parts.append(_file_bytes(ROOT / "installer/mamma-runtime-lock.json"))
        parts.append(_file_bytes(ROOT / "mocap/mamma_runtime.py"))
    elif module == "vidihand2":
        parts.append(_file_bytes(ROOT / "tools/setup_vidihand2.py"))
        parts.append(_file_bytes(ROOT / "mocap/first_person/runtime.py"))
    elif module == "sambody4d":
        parts.append(_file_bytes(ROOT / "tools/setup_sambody4d.py"))
        parts.append(_file_bytes(ROOT / "mocap/sambody4d_runtime.py"))
    elif module == "gnm":
        parts.append(_file_bytes(ROOT / "tools/setup_gnm.py"))
        parts.append(_file_bytes(ROOT / "mocap/gnm_runtime.py"))
    else:
        raise ValueError(f"Unknown runtime module: {module}")
    return _sha256_bytes(parts)[:8]


def _external_asset_paths() -> list[str]:
    cfg = ROOT / "installer/external-assets.json"
    if not cfg.is_file():
        return []
    data = json.loads(cfg.read_text(encoding="utf-8"))
    return [entry["path"] for entry in data.get("files", []) if (ROOT / entry["path"]).is_file()]


def module_paths(module: str) -> list[str]:
    """Relative paths inside ROOT belonging to a cached runtime module."""
    if module == "shared":
        cands = [
            "runtime",
            "third_party/KimodoMotionCorrection/bin",
            ".setup/bootstrap-git",
            *_external_asset_paths(),
        ]
    elif module == "flow":
        cands = ["runtime_flow", "runtime_camera_alignment", ".setup/camera-alignment.json"]
    elif module == "exmr":
        cands = ["runtime_exmr"]
    elif module == "gui":
        cands = ["runtime_gui"]
    elif module == "gvhmr_addons":
        cands = ["runtime_hand", "runtime_htd"]
    elif module == "sam31":
        cands = ["runtime_sam31", ".setup/sam31-runtime.json", ".setup/sam31"]
    elif module == "mose3":
        cands = ["third_party/MoSE3"]
    elif module == "gemx":
        cands = ["runtime_gemx", ".setup/gemx-runtime.json"]
    elif module == "prompthmr":
        cands = ["runtime_prompthmr", ".setup/prompthmr-runtime.json", ".setup/prompthmr-camera-runtime.json"]
    elif module == "mamma":
        cands = ["runtime_mamma", ".setup/mamma-runtime.json"]
    elif module == "vidihand2":
        cands = [".setup/vidihand2-source"]
    elif module == "sambody4d":
        cands = ["runtime_sambody4d", "third_party/sam-body4d", ".setup/sambody4d", ".setup/sambody4d-runtime.json"]
    elif module == "gnm":
        cands = ["runtime_gnm", "third_party/google-gnm", ".setup/gnm-runtime.json"]
    elif module == "blender":
        cands = ["runtime_character"]
    else:
        raise ValueError(f"Unknown runtime module: {module}")
    return [rel for rel in cands if (ROOT / rel).exists()]


def module_present_locally(module: str) -> bool:
    if module == "shared":
        return (ROOT / "runtime/bin/python").exists() and any(
            (ROOT / "third_party/KimodoMotionCorrection/bin").glob("_motion_correction*.so")
        )
    if module == "flow":
        return (ROOT / "runtime_flow").is_dir()
    if module == "exmr":
        return (ROOT / "runtime_exmr/bin/python").exists()
    if module == "gui":
        return (ROOT / "runtime_gui").is_dir()
    if module == "gvhmr_addons":
        return (ROOT / "runtime_hand").is_dir() and (ROOT / "runtime_htd").is_dir()
    if module == "sam31":
        return (ROOT / "runtime_sam31").is_dir()
    if module == "mose3":
        return (ROOT / "third_party/MoSE3/mose3/models/mose3.py").is_file()
    if module == "gemx":
        return (ROOT / "runtime_gemx").is_dir() and (ROOT / ".setup/gemx-runtime.json").is_file()
    if module == "prompthmr":
        return (ROOT / "runtime_prompthmr").is_dir() and (ROOT / ".setup/prompthmr-runtime.json").is_file()
    if module == "mamma":
        return (ROOT / "runtime_mamma").is_dir() and (ROOT / ".setup/mamma-runtime.json").is_file()
    if module == "vidihand2":
        src_root = ROOT / ".setup/vidihand2-source"
        return src_root.is_dir() and any(p.is_dir() for p in src_root.iterdir())
    if module == "sambody4d":
        return (ROOT / "runtime_sambody4d/bin/python").exists() and (ROOT / "third_party/sam-body4d").is_dir()
    if module == "gnm":
        return (ROOT / "runtime_gnm/bin/python").exists() and (ROOT / "third_party/google-gnm").is_dir()
    if module == "blender":
        return (ROOT / "runtime_character/blender").is_file()
    return False


def has_zstd() -> bool:
    return shutil.which("zstd") is not None


def runtime_archive_candidates(cache_dir: Path, module: str) -> list[Path]:
    tag = module_hash(module)
    stem = f"rt_{module}_{tag}"
    return [cache_dir / f"{stem}.tar.zst", cache_dir / f"{stem}.tar.gz"]


def find_runtime_archive(cache_dir: Path, module: str) -> Path | None:
    for cand in runtime_archive_candidates(cache_dir, module):
        if cand.is_file():
            return cand
    return None


def target_runtime_archive(cache_dir: Path, module: str) -> Path:
    cands = runtime_archive_candidates(cache_dir, module)
    return cands[0] if has_zstd() else cands[1]


def _run(cmd: list[str], *, cwd: Path | None = None) -> None:
    subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=True)


def _find_uv() -> Path | None:
    for cand in (
        shutil.which("uv"),
        str(Path.home() / ".local/bin/uv"),
        "/root/.local/bin/uv",
        str(ROOT / ".setup/bootstrap-git/uv"),
    ):
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return Path(cand)
    return None


def repair_venv_symlinks(venv_dir: Path) -> None:
    """Re-point venv Python symlinks & pyvenv.cfg to the current machine's uv-managed CPython."""
    cfg_path = venv_dir / "pyvenv.cfg"
    if not cfg_path.is_file():
        return
    lines = cfg_path.read_text(encoding="utf-8", errors="replace").splitlines()
    py_ver = None
    for line in lines:
        if line.strip().startswith("version_info"):
            _, _, val = line.partition("=")
            py_ver = val.strip().split()[0]
            break
    if not py_ver:
        return

    # If bin/python already resolves to an existing executable, nothing to fix
    py_link = venv_dir / "bin/python"
    try:
        if py_link.exists() and os.access(py_link.resolve(), os.X_OK):
            return
    except OSError:
        pass

    uv = _find_uv()
    if uv is None:
        print(f"[colab_sync] Warning: cannot repair {venv_dir.name} symlinks (uv not found).", flush=True)
        return

    res = subprocess.run([str(uv), "python", "find", py_ver], capture_output=True, text=True)
    if res.returncode != 0:
        print(f"[colab_sync] Installing managed CPython {py_ver} via uv for restored {venv_dir.name}...", flush=True)
        _run([str(uv), "python", "install", py_ver])
        res = subprocess.run([str(uv), "python", "find", py_ver], capture_output=True, text=True, check=True)

    real_py = Path(res.stdout.strip().splitlines()[-1]).resolve()
    real_home = real_py.parent
    major_minor = ".".join(py_ver.split(".")[:2])

    new_lines = []
    replaced_home = False
    for line in lines:
        if line.strip().startswith("home"):
            new_lines.append(f"home = {real_home}")
            replaced_home = True
        else:
            new_lines.append(line)
    if not replaced_home:
        new_lines.insert(0, f"home = {real_home}")
    cfg_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    bin_dir = venv_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("python", "python3", f"python{major_minor}"):
        link = bin_dir / name
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(real_py)
    print(f"[colab_sync] Repaired {venv_dir.name}/bin/python -> {real_py}", flush=True)


def _extract_archive(archive: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = archive.name
    if name.endswith(".tar.zst"):
        if not has_zstd():
            raise RuntimeError(f"Archive {name} requires `zstd`. Install with: apt-get install -y zstd")
        _run(["tar", "-I", "zstd -T0", "-xf", str(archive), "-C", str(dest_dir)])
    elif name.endswith(".tar.gz") or name.endswith(".tgz"):
        _run(["tar", "-xzf", str(archive), "-C", str(dest_dir)])
    else:
        _run(["tar", "-xf", str(archive), "-C", str(dest_dir)])


def _create_compressed_archive(archive: Path, base_dir: Path, rel_paths: list[str]) -> None:
    archive.parent.mkdir(parents=True, exist_ok=True)
    tmp = archive.with_name(archive.name + ".partial")
    try:
        if archive.name.endswith(".tar.zst"):
            cmd = ["tar", "--format=pax", "-I", "zstd -T0 -3", "-cf", str(tmp), "-C", str(base_dir), *rel_paths]
        else:
            cmd = ["tar", "--format=pax", "-czf", str(tmp), "-C", str(base_dir), *rel_paths]
        _run(cmd)
        os.replace(tmp, archive)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _create_pax_tar(archive: Path, base_dir: Path, rel_paths: list[str]) -> None:
    """Create uncompressed PAX tar (fast streaming I/O + preserves nanosecond mtime_ns)."""
    archive.parent.mkdir(parents=True, exist_ok=True)
    tmp = archive.with_name(archive.name + ".partial")
    try:
        _run(["tar", "--format=pax", "-cf", str(tmp), "-C", str(base_dir), *rel_paths])
        os.replace(tmp, archive)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _models_dir(data_root: Path) -> Path:
    return data_root.resolve() / "models"


def _weight_pack_rel_paths(pack: str, models_dir: Path, *, include_occlusion: bool = False) -> tuple[list[str], list[str]]:
    """Return (existing_rel_paths, missing_labels) relative to models_dir."""
    existing: list[str] = []
    missing: list[str] = []

    if pack == "sambody4d":
        sb_root = models_dir / "sambody4d"
        targets = list(SAMBODY4D_CORE_REL)
        if include_occlusion:
            targets.extend(SAMBODY4D_OCCLUSION_REL)
        for rel in targets:
            full = sb_root / rel
            if full.exists():
                existing.append(f"sambody4d/{rel}")
            else:
                missing.append(f"sambody4d/{rel}")
        return existing, missing

    if pack == "gnm":
        gnm_root = models_dir / "gnm"
        for rel in GNM_CORE_REL:
            full = gnm_root / rel
            if full.exists():
                existing.append(f"gnm/{rel}")
            else:
                missing.append(f"gnm/{rel}")
        for rel in GNM_OPTIONAL_REL:
            full = gnm_root / rel
            if full.exists():
                existing.append(f"gnm/{rel}")
        return existing, missing

    os.environ["RGB_MOCAP_DATA"] = str(models_dir.parent)
    from mocap.models import BY_KEY

    seen: set[str] = set()
    for key in WEIGHT_PACK_KEYS[pack]:
        model = BY_KEY[key]
        weight_path = models_dir / model.relative
        if not weight_path.is_file():
            missing.append(f"{key} ({model.relative})")
            continue
        for p in (
            weight_path,
            weight_path.with_suffix(weight_path.suffix + ".receipt.json"),
            weight_path.parent / "LICENSE.txt",
        ):
            if p.is_file():
                rel = p.relative_to(models_dir).as_posix()
                if rel not in seen:
                    seen.add(rel)
                    existing.append(rel)
    return existing, missing


def cmd_plan(args: argparse.Namespace) -> int:
    algos = parse_algos(args.algo)
    drive_root = Path(args.drive_root).expanduser().resolve()
    cache_dir = drive_root / "cache"
    weights_dir = drive_root / "weights"

    rt_mods = needed_runtime_modules(algos, with_blender=args.with_blender)
    wt_packs = needed_weight_packs(
        algos,
        with_hamer=args.with_hamer,
        with_vggt_commercial=args.with_vggt_commercial,
    )

    rt_rows = []
    for mod in rt_mods:
        found = find_runtime_archive(cache_dir, mod)
        rt_rows.append(
            {
                "module": mod,
                "hash": module_hash(mod),
                "cache_hit": found is not None,
                "archive": str(found or target_runtime_archive(cache_dir, mod)),
                "local_present": module_present_locally(mod),
            }
        )

    wt_rows = []
    for pack in wt_packs:
        arch = weights_dir / f"weights_{pack}.tar"
        wt_rows.append(
            {
                "pack": pack,
                "archive": str(arch),
                "available_on_drive": arch.is_file(),
                "size_mb": round(arch.stat().st_size / (1024 * 1024), 1) if arch.is_file() else 0.0,
            }
        )

    payload = {
        "algos": algos,
        "drive_root": str(drive_root),
        "runtime_modules": rt_rows,
        "weight_packs": wt_rows,
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(f"=== Sync Plan (algos: {', '.join(algos)}) ===")
    print(f"Drive root: {drive_root}")
    print("\n[Runtime cache archives (single file per module)]")
    for r in rt_rows:
        st = "HIT" if r["cache_hit"] else "MISS"
        print(f"  - {r['module']:<14} [{st}]  {Path(r['archive']).name}  (local={'yes' if r['local_present'] else 'no'})")
    print("\n[Weight archives (uncompressed PAX .tar)]")
    for w in wt_rows:
        st = f"READY ({w['size_mb']} MB)" if w["available_on_drive"] else "MISSING"
        print(f"  - {w['pack']:<14} [{st}]  {Path(w['archive']).name}")
    return 0


def cmd_pack_runtime(args: argparse.Namespace) -> int:
    algos = parse_algos(args.algo)
    drive_root = Path(args.drive_root).expanduser().resolve()
    cache_dir = drive_root / "cache"
    mods = needed_runtime_modules(algos, with_blender=args.with_blender)

    packed = 0
    for mod in mods:
        existing = find_runtime_archive(cache_dir, mod)
        if existing and not args.force:
            print(f"[colab_sync] Cache already exists for '{mod}': {existing.name} (use --force to overwrite)", flush=True)
            continue
        if not module_present_locally(mod):
            print(f"[colab_sync] Skipping '{mod}': not installed locally.", flush=True)
            continue
        rel_paths = module_paths(mod)
        if not rel_paths:
            print(f"[colab_sync] Skipping '{mod}': no files found.", flush=True)
            continue
        dest = target_runtime_archive(cache_dir, mod)
        print(f"[colab_sync] Packing '{mod}' -> {dest} ...", flush=True)
        _create_compressed_archive(dest, ROOT, rel_paths)
        size_mb = dest.stat().st_size / (1024 * 1024)
        print(f"[colab_sync] Packed '{mod}' ({size_mb:.1f} MB): {dest.name}", flush=True)
        # Clean older stale hashes for this module if requested
        if args.prune_old:
            for old in cache_dir.glob(f"rt_{mod}_*.tar.*"):
                if old.resolve() != dest.resolve():
                    old.unlink(missing_ok=True)
                    print(f"[colab_sync] Pruned stale cache: {old.name}", flush=True)
        packed += 1
    print(f"[colab_sync] pack-runtime done ({packed} archive(s) written).")
    return 0


def _repair_module_venvs(module: str) -> None:
    if module == "shared":
        repair_venv_symlinks(ROOT / "runtime")
    elif module == "exmr":
        repair_venv_symlinks(ROOT / "runtime_exmr")
    elif module == "sambody4d":
        repair_venv_symlinks(ROOT / "runtime_sambody4d")
    elif module == "gnm":
        repair_venv_symlinks(ROOT / "runtime_gnm")
    elif module in ("gemx", "prompthmr", "mamma"):
        parent = ROOT / f"runtime_{module}"
        if not parent.is_dir():
            return
        if (parent / "pyvenv.cfg").is_file():
            repair_venv_symlinks(parent)
        for child in sorted(parent.iterdir()):
            if child.is_dir() and (child / "pyvenv.cfg").is_file():
                repair_venv_symlinks(child)


def cmd_restore_runtime(args: argparse.Namespace) -> int:
    algos = parse_algos(args.algo)
    drive_root = Path(args.drive_root).expanduser().resolve()
    cache_dir = drive_root / "cache"
    mods = needed_runtime_modules(algos, with_blender=args.with_blender)

    missing: list[str] = []
    for mod in mods:
        if not args.force and module_present_locally(mod):
            print(f"[colab_sync] Runtime '{mod}' already present locally; skipping extract.", flush=True)
            continue
        archive = find_runtime_archive(cache_dir, mod)
        if not archive:
            print(f"[colab_sync] Cache MISS for '{mod}' (expected {target_runtime_archive(cache_dir, mod).name}).", flush=True)
            missing.append(mod)
            continue
        print(f"[colab_sync] Restoring '{mod}' from {archive.name} ...", flush=True)
        _extract_archive(archive, ROOT)
        _repair_module_venvs(mod)
        print(f"[colab_sync] Restored '{mod}'.", flush=True)

    if missing:
        print(f"[colab_sync] Missing cached module(s): {', '.join(missing)}", flush=True)
        return 2 if args.strict else 0
    return 0


def cmd_pack_weights(args: argparse.Namespace) -> int:
    algos = parse_algos(args.algo)
    drive_root = Path(args.drive_root).expanduser().resolve()
    weights_dir = drive_root / "weights"
    data_root = Path(args.data_root).expanduser().resolve()
    models_dir = _models_dir(data_root)
    packs = needed_weight_packs(
        algos,
        with_hamer=args.with_hamer,
        with_vggt_commercial=args.with_vggt_commercial,
    )

    written = 0
    for pack in packs:
        dest = weights_dir / f"weights_{pack}.tar"
        if dest.is_file() and not args.force:
            print(f"[colab_sync] Weight pack already exists: {dest.name} (use --force to rebuild)", flush=True)
            continue
        rels, missing = _weight_pack_rel_paths(pack, models_dir, include_occlusion=args.include_occlusion)
        if not rels:
            print(f"[colab_sync] Skipping pack '{pack}': no local weights found under {models_dir}.", flush=True)
            continue
        if missing:
            print(f"[colab_sync] Note for '{pack}': omitting missing files: {', '.join(missing)}", flush=True)
        print(f"[colab_sync] Packing weights '{pack}' ({len(rels)} entries) -> {dest} ...", flush=True)
        _create_pax_tar(dest, models_dir, rels)
        size_mb = dest.stat().st_size / (1024 * 1024)
        print(f"[colab_sync] Packed '{pack}' ({size_mb:.1f} MB): {dest.name}", flush=True)
        written += 1
    print(f"[colab_sync] pack-weights done ({written} archive(s) written).")
    return 0


def _repair_local_receipts(
    algos: list[str],
    data_root: Path,
    *,
    with_hamer: bool = False,
    with_vggt_commercial: bool = False,
) -> tuple[list[str], list[str]]:
    """Verify synced weights; if a local file exists without valid receipt, register it in-place (zero copy)."""
    os.environ["RGB_MOCAP_DATA"] = str(data_root.resolve())
    # Reload mocap.paths/models against target data_root via subprocess if already imported, or direct import
    packs = [
        p
        for p in needed_weight_packs(
            algos,
            with_hamer=with_hamer,
            with_vggt_commercial=with_vggt_commercial,
        )
        if p not in ("sambody4d", "gnm")
    ]
    keys: list[str] = []
    for p in packs:
        for k in WEIGHT_PACK_KEYS[p]:
            if k not in keys:
                keys.append(k)
    if not keys:
        return [], []

    py_bin = ROOT / "runtime/bin/python"
    runner = str(py_bin) if py_bin.is_file() else sys.executable
    code = """
import json, sys
sys.path.insert(0, sys.argv[1])
from mocap.models import BY_KEY, import_model_file, ready
from mocap.storage import atomic_json, sha256

keys = json.loads(sys.argv[2])
ready_keys, missing_keys, repaired = [], [], []
for k in keys:
    m = BY_KEY[k]
    if ready(m):
        ready_keys.append(k)
        continue
    if m.path.is_file() and m.path.stat().st_size >= m.minimum_bytes:
        try:
            dest = import_model_file(k, m.path, in_place=True)
            if k in {"smplx", "smpl"} and dest.is_file():
                st = dest.stat()
                m.receipt.parent.mkdir(parents=True, exist_ok=True)
                atomic_json(m.receipt, {
                    "source": str(dest),
                    "sha256": sha256(dest),
                    "stat": [st.st_size, st.st_mtime_ns],
                    "manual_import": True,
                })
            if ready(m):
                ready_keys.append(k)
                repaired.append(k)
                continue
        except Exception as exc:
            print(f"[colab_sync] Receipt repair warning ({k}): {exc}", file=sys.stderr)
    missing_keys.append(k)
print(json.dumps({"ready": ready_keys, "missing": missing_keys, "repaired": repaired}))
"""
    env = dict(os.environ)
    env["RGB_MOCAP_DATA"] = str(data_root.resolve())
    res = subprocess.run([runner, "-I", "-X", "utf8", "-c", code, str(ROOT), json.dumps(keys)], env=env, capture_output=True, text=True)
    if res.stderr.strip():
        print(res.stderr.strip(), file=sys.stderr, flush=True)
    if res.returncode != 0:
        print(f"[colab_sync] Warning: receipt verification exited {res.returncode}", file=sys.stderr)
        return [], keys
    out = json.loads(res.stdout.strip().splitlines()[-1])
    if out.get("repaired"):
        print(f"[colab_sync] Repaired in-place receipts for: {', '.join(out['repaired'])}", flush=True)
    return out.get("ready", []), out.get("missing", [])


def cmd_sync_weights(args: argparse.Namespace) -> int:
    algos = parse_algos(args.algo)
    drive_root = Path(args.drive_root).expanduser().resolve()
    weights_dir = drive_root / "weights"
    data_root = Path(args.data_root).expanduser().resolve()
    models_dir = _models_dir(data_root)
    models_dir.mkdir(parents=True, exist_ok=True)
    packs = needed_weight_packs(
        algos,
        with_hamer=args.with_hamer,
        with_vggt_commercial=args.with_vggt_commercial,
    )

    missing_archives: list[str] = []
    for pack in packs:
        arch = weights_dir / f"weights_{pack}.tar"
        if not arch.is_file():
            print(f"[colab_sync] Weight archive not found on Drive: {arch}", flush=True)
            missing_archives.append(pack)
            continue
        marker = models_dir / f".synced_{pack}.json"
        st = arch.stat()
        sig = {"archive": arch.name, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
        if not args.force and marker.is_file():
            try:
                if json.loads(marker.read_text(encoding="utf-8")) == sig:
                    print(f"[colab_sync] Weight pack '{pack}' already synced on local disk.", flush=True)
                    continue
            except Exception:
                pass
        print(f"[colab_sync] Syncing '{pack}' from {arch.name} -> {models_dir} ...", flush=True)
        _extract_archive(arch, models_dir)
        marker.write_text(json.dumps(sig, indent=2) + "\n", encoding="utf-8")

    ready_keys, missing_keys = _repair_local_receipts(
        algos,
        data_root,
        with_hamer=args.with_hamer,
        with_vggt_commercial=args.with_vggt_commercial,
    )
    if ready_keys or missing_keys:
        print(f"[colab_sync] Local models READY: {len(ready_keys)}/{len(ready_keys) + len(missing_keys)}", flush=True)
        if missing_keys:
            print(f"[colab_sync] Still MISSING: {', '.join(missing_keys)}", flush=True)
    if missing_archives:
        tip_extra = " --with-vggt-commercial" if args.with_vggt_commercial else ""
        print(
            f"[colab_sync] Tip: missing weight tar(s) on Drive ({', '.join(missing_archives)}). "
            "Pack them once from a machine with weights via:\n"
            f"  python3 tools/colab_sync.py pack-weights --algo {','.join(algos)}{tip_extra} --drive-root {drive_root}",
            flush=True,
        )
    return 0


def cmd_sync_output(args: argparse.Namespace) -> int:
    src = Path(args.src).expanduser().resolve()
    drive_root = Path(args.drive_root).expanduser().resolve()
    out_dir = drive_root / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        print(f"[colab_sync] Error: output path does not exist: {src}", file=sys.stderr)
        return 2
    if src.is_file():
        dest = out_dir / (args.name or src.name)
        tmp = dest.with_name(dest.name + ".partial")
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
        print(f"[colab_sync] Copied output file -> {dest}", flush=True)
    else:
        # Pack directories as a single .tar so Drive never accumulates small files
        tar_name = args.name or f"{src.name}.tar"
        if not tar_name.endswith(".tar"):
            tar_name += ".tar"
        dest = out_dir / tar_name
        _create_pax_tar(dest, src.parent, [src.name])
        print(f"[colab_sync] Packed output directory -> {dest} (single file, no small files on Drive)", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--algo",
            action="append",
            default=None,
            help=(
                "Algorithm(s): flow, flow_soma (soma_x), exmr, gvhmr, gvhmr-core, sam31, "
                "mose3, gemx, prompthmr (phmr), mamma, vidihand2, sambody4d, gnm (gnm_head), "
                "gui, all (comma-separated or repeatable)."
            ),
        )
        sp.add_argument("--drive-root", required=True, help="Google Drive root folder (e.g. /content/drive/MyDrive/RGBMocap).")
        sp.add_argument("--with-blender", action="store_true", help="Include Blender 4.5 runtime archive (needed for .blend export / retarget).")
        sp.add_argument("--with-hamer", action="store_true", help="Include optional HaMeR weight pack (e.g. FlowHMR finger refinement).")
        sp.add_argument(
            "--with-vggt-commercial",
            action="store_true",
            help="Include optional FlowHMR VGGT-Commercial weight pack.",
        )

    p_plan = sub.add_parser("plan", help="Show exact single-file cache & weight sync plan.")
    add_common(p_plan)
    p_plan.add_argument("--json", action="store_true", help="Emit JSON plan.")
    p_plan.set_defaults(func=cmd_plan)

    p_pr = sub.add_parser("pack-runtime", help="Pack local runtime module(s) into single .tar.zst cache archives on Drive.")
    add_common(p_pr)
    p_pr.add_argument("--force", action="store_true", help="Overwrite existing matching cache archive.")
    p_pr.add_argument("--prune-old", action="store_true", help="Delete older stale-hash archives for the same module.")
    p_pr.set_defaults(func=cmd_pack_runtime)

    p_rr = sub.add_parser("restore-runtime", help="Restore cached runtime module(s) from Drive to local SSD and repair Python symlinks.")
    add_common(p_rr)
    p_rr.add_argument("--force", action="store_true", help="Re-extract even if runtime directory already exists locally.")
    p_rr.add_argument("--strict", action="store_true", help="Exit non-zero (2) if any requested cache archive is missing.")
    p_rr.set_defaults(func=cmd_restore_runtime)

    p_pw = sub.add_parser("pack-weights", help="Pack local weights into single uncompressed PAX .tar files on Drive (preserves mtime_ns).")
    add_common(p_pw)
    p_pw.add_argument("--data-root", default=os.environ.get("RGB_MOCAP_DATA", str(ROOT)), help="Local data root containing models/ (default: $RGB_MOCAP_DATA or repo root).")
    p_pw.add_argument("--include-occlusion", action="store_true", help="(sambody4d) Include optional Diffusion-VAS & Depth-Anything V2 weights.")
    p_pw.add_argument("--force", action="store_true", help="Overwrite existing weight .tar archive on Drive.")
    p_pw.set_defaults(func=cmd_pack_weights)

    p_sw = sub.add_parser("sync-weights", help="Unpack selected algorithm weights from Drive PAX .tar to local SSD and verify receipts.")
    add_common(p_sw)
    p_sw.add_argument("--data-root", default=os.environ.get("RGB_MOCAP_DATA", str(ROOT)), help="Destination local SSD data root (models/ will be placed inside).")
    p_sw.add_argument("--force", action="store_true", help="Re-extract even if local sync marker matches.")
    p_sw.set_defaults(func=cmd_sync_weights)

    p_so = sub.add_parser("sync-output", help="Copy exported file (or pack project folder as single .tar) back to Drive outputs/.")
    p_so.add_argument("src", help="Local output file (.fbx/.bvh/.blend) or directory to send to Drive.")
    p_so.add_argument("--drive-root", required=True, help="Google Drive root folder.")
    p_so.add_argument("--name", default=None, help="Optional output filename on Drive.")
    p_so.set_defaults(func=cmd_sync_output)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
