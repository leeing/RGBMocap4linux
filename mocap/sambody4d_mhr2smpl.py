"""MHR-to-SMPL post-processing converter and .npz / .bvh / .fbx exporter for SAM-Body4D.

Uses MinimalMultiViewNet weights from yangtiming/Fast-SAM-3D-Body (MIT License)
and barycentric MHR->SMPL mapping from facebookresearch/MHR (Apache-2.0 License).
Runs directly inside the base RGB MoCap runtime (torch, numpy, scipy, smplx).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
from typing import Any
import urllib.request

import numpy as np
from scipy.spatial.transform import Rotation

from .bone_overlay import reference_frame
from .export import JOINT_NAMES, PARENTS, write_bvh
from .fbx_writer import write as write_fbx
from .paths import ROOT
from .sambody4d_runtime import checkpoint_root, common_repo_root, data_root
from .sambody4d_schema import read_ply_mesh, validate_manifest

FAST_SAM3DB_REPO = "yangtiming/Fast-SAM-3D-Body"
FAST_SAM3DB_COMMIT = "d72aa36913a1673ace029d345f437561a85ec9e2"
MHR_REPO = "facebookresearch/MHR"
MHR_COMMIT = "137525d1f27011afe65e475b9b3071518d43f954"

SMPL_EXPORT_SCHEMA = "rgbmocap.sambody4d.smpl"
SMPL_EXPORT_VERSION = 1

_GO_DIM = 6
_POSE_DIM = 63
_BETAS_DIM = 10
_OUTPUT_DIM = _GO_DIM + _POSE_DIM + _BETAS_DIM  # 79

_MODEL_URL = (
    f"https://raw.githubusercontent.com/{FAST_SAM3DB_REPO}/{FAST_SAM3DB_COMMIT}/"
    "mhr2smpl/experiments/multiview_n30000_e500/best_model.pth"
)
_SAMPLE_IDX_URL = (
    f"https://raw.githubusercontent.com/{FAST_SAM3DB_REPO}/{FAST_SAM3DB_COMMIT}/"
    "mhr2smpl/experiments/multiview_n30000_e500/sample_idx.npy"
)
_MHR_MAPPING_URL = (
    f"https://raw.githubusercontent.com/{MHR_REPO}/{MHR_COMMIT}/"
    "tools/mhr_smpl_conversion/assets/mhr2smpl_mapping.npz"
)
_MHR_FACE_MASK_URL = (
    f"https://raw.githubusercontent.com/{MHR_REPO}/{MHR_COMMIT}/"
    "tools/mhr_smpl_conversion/assets/mhr_face_mask.ply"
)


def mhr2smpl_dir(ckpt_root: str | Path | None = None, *, root: Path = ROOT) -> Path:
    return checkpoint_root(root=root, ckpt_root=ckpt_root) / "mhr2smpl"


def find_smpl_model(root: Path = ROOT) -> Path | None:
    """Locate registered SMPL_NEUTRAL.pkl across data_root, root, and main worktree."""
    candidates: list[Path] = [
        data_root(root) / "models" / "body_models" / "smpl" / "SMPL_NEUTRAL.pkl",
        Path(root).resolve() / "models" / "body_models" / "smpl" / "SMPL_NEUTRAL.pkl",
    ]
    main_root = common_repo_root(root)
    if main_root is not None:
        candidates.append(main_root / "models" / "body_models" / "smpl" / "SMPL_NEUTRAL.pkl")
    for cand in candidates:
        if cand.is_file() and cand.stat().st_size > 0:
            return cand.resolve()
    return None


def mhr2smpl_ready(ckpt_root: str | Path | None = None, *, root: Path = ROOT) -> dict[str, Any]:
    base = mhr2smpl_dir(ckpt_root=ckpt_root, root=root)
    files = {
        "model": base / "best_model.pth",
        "sample_idx": base / "sample_idx.npy",
        "mapping": base / "mhr2smpl_mapping.npz",
    }
    missing = [name for name, p in files.items() if not (p.is_file() and p.stat().st_size > 0)]
    smpl_model = find_smpl_model(root=root)
    return {
        "dir": str(base),
        "files": {k: str(v) for k, v in files.items()},
        "missing": missing,
        "weights_ready": len(missing) == 0,
        "smpl_model": str(smpl_model) if smpl_model else None,
        "ready": len(missing) == 0 and smpl_model is not None,
    }


def _download_atomic(url: str, dest: Path, *, timeout: float = 120.0) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.part")
    tmp.unlink(missing_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "RGBMoCap-SAMBody4D/2"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as fh:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
        if not tmp.is_file() or tmp.stat().st_size <= 0:
            raise RuntimeError(f"Downloaded empty file from {url}")
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def ensure_mhr2smpl_assets(ckpt_root: str | Path | None = None, *, root: Path = ROOT) -> dict[str, Path]:
    """Download/build pinned MHR->SMPL converter weights and barycentric mapping."""
    base = mhr2smpl_dir(ckpt_root=ckpt_root, root=root)
    base.mkdir(parents=True, exist_ok=True)
    model_path = base / "best_model.pth"
    sample_idx_path = base / "sample_idx.npy"
    mapping_path = base / "mhr2smpl_mapping.npz"

    if not (model_path.is_file() and model_path.stat().st_size > 0):
        print(f"[mhr2smpl] Downloading best_model.pth ({FAST_SAM3DB_REPO}@{FAST_SAM3DB_COMMIT[:10]})...", flush=True)
        _download_atomic(_MODEL_URL, model_path)

    if not (sample_idx_path.is_file() and sample_idx_path.stat().st_size > 0):
        print(f"[mhr2smpl] Downloading sample_idx.npy ({FAST_SAM3DB_REPO}@{FAST_SAM3DB_COMMIT[:10]})...", flush=True)
        _download_atomic(_SAMPLE_IDX_URL, sample_idx_path)

    idx = np.load(sample_idx_path, allow_pickle=False)
    if idx.shape != (1500,) or int(idx.min()) < 0 or int(idx.max()) >= 6890:
        raise ValueError(f"Invalid sample_idx.npy at {sample_idx_path}: shape={idx.shape}")

    need_mapping = True
    if mapping_path.is_file() and mapping_path.stat().st_size > 0:
        try:
            with np.load(mapping_path, allow_pickle=False) as m:
                if (
                    "mhr_vert_ids" in m
                    and "baryc_coords" in m
                    and m["mhr_vert_ids"].shape == (6890, 3)
                    and m["baryc_coords"].shape == (6890, 3)
                ):
                    need_mapping = False
        except Exception:
            need_mapping = True

    if need_mapping:
        print(f"[mhr2smpl] Building mhr2smpl_mapping.npz ({MHR_REPO}@{MHR_COMMIT[:10]})...", flush=True)
        raw_map_tmp = base / ".mhr2smpl_mapping_raw.npz"
        face_mask_tmp = base / ".mhr_face_mask.ply"
        out_tmp = base / ".mhr2smpl_mapping.tmp.npz"
        try:
            _download_atomic(_MHR_MAPPING_URL, raw_map_tmp)
            _download_atomic(_MHR_FACE_MASK_URL, face_mask_tmp)
            with np.load(raw_map_tmp, allow_pickle=False) as raw_m:
                triangle_ids = np.asarray(raw_m["triangle_ids"], dtype=np.int64)
                baryc_coords = np.asarray(raw_m["baryc_coords"], dtype=np.float32)
            mesh = read_ply_mesh(face_mask_tmp, load_faces=True)
            faces = mesh["faces"]
            if faces is None or faces.ndim != 2 or faces.shape[1] != 3:
                raise ValueError("Failed to read triangle faces from mhr_face_mask.ply")
            mhr_vert_ids = faces[triangle_ids].astype(np.int64)
            if mhr_vert_ids.shape != (6890, 3) or int(mhr_vert_ids.max()) >= 18439:
                raise ValueError(f"Unexpected expanded mhr_vert_ids shape/range: {mhr_vert_ids.shape}")
            with open(out_tmp, "wb") as fh:
                np.savez(
                    fh,
                    triangle_ids=triangle_ids,
                    baryc_coords=baryc_coords,
                    mhr_vert_ids=mhr_vert_ids,
                )
            os.replace(out_tmp, mapping_path)
        finally:
            raw_map_tmp.unlink(missing_ok=True)
            face_mask_tmp.unlink(missing_ok=True)
            out_tmp.unlink(missing_ok=True)

    return {
        "model": model_path,
        "sample_idx": sample_idx_path,
        "mapping": mapping_path,
    }


# ---------------------------------------------------------------------------
# MinimalMultiViewNet (from yangtiming/Fast-SAM-3D-Body, MIT License)
# ---------------------------------------------------------------------------


def _build_mhr2smpl_model(model_path: Path, device: Any):
    import torch
    import torch.nn as nn
    import torch.nn.functional as F

    class MinimalMultiViewNet(nn.Module):
        def __init__(self, input_dim: int = 4500, hidden_dim: int = 512, feat_dim: int = 256, output_dim: int = _OUTPUT_DIM):
            super().__init__()
            self.encoder = nn.Sequential(
                nn.Linear(input_dim, hidden_dim),
                nn.ReLU(),
                nn.Linear(hidden_dim, feat_dim),
                nn.ReLU(),
            )
            self.confidence = nn.Linear(feat_dim, 1)
            self.decoder = nn.Linear(feat_dim, output_dim)

        def forward_single_view(self, x: torch.Tensor) -> torch.Tensor:
            return self.decoder(self.encoder(x))

    def rot6d_to_aa(r6d: torch.Tensor) -> torch.Tensor:
        v1 = r6d[..., :3]
        v2 = r6d[..., 3:6]
        a1 = F.normalize(v1, dim=-1)
        a2 = F.normalize(v2 - (a1 * v2).sum(-1, keepdim=True) * a1, dim=-1)
        a3 = torch.cross(a1, a2, dim=-1)
        mat = torch.stack([a1, a2, a3], dim=-1)
        trace = mat[:, 0, 0] + mat[:, 1, 1] + mat[:, 2, 2]
        cos_angle = ((trace - 1.0) / 2.0).clamp(-1.0 + 1e-7, 1.0 - 1e-7)
        angle = torch.acos(cos_angle)
        rx = mat[:, 2, 1] - mat[:, 1, 2]
        ry = mat[:, 0, 2] - mat[:, 2, 0]
        rz = mat[:, 1, 0] - mat[:, 0, 1]
        skew = torch.stack([rx, ry, rz], dim=-1)
        safe_sin = torch.sin(angle).clamp(min=1e-7)
        aa = skew / (2.0 * safe_sin.unsqueeze(-1)) * angle.unsqueeze(-1)
        small = (angle < 1e-4).unsqueeze(-1)
        return torch.where(small, skew / 2.0, aa)

    model = MinimalMultiViewNet().to(device)
    state = torch.load(model_path, map_location=device, weights_only=True)
    model.load_state_dict(state)
    model.eval()
    return model, rot6d_to_aa


# ---------------------------------------------------------------------------
# Pure numpy kinematics & timeline gap filling
# ---------------------------------------------------------------------------


def kabsch_align_smpl(
    verts_canonical: np.ndarray,
    verts_target: np.ndarray,
    rest_pelvis: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Solve exact SO(3) global_orient and transl aligning canonical SMPL vertices (go=0) to target.

    In SMPL, v(go, bp, betas, transl) = (v(0, bp, betas, 0) - j0) @ R_go.T + j0 + transl,
    where j0 is the T-pose pelvis position rest_joints[0].
    """
    v0 = np.asarray(verts_canonical, dtype=np.float64)
    vt = np.asarray(verts_target, dtype=np.float64)
    j0 = np.asarray(rest_pelvis, dtype=np.float64)
    n = len(v0)
    go_out = np.empty((n, 3), dtype=np.float32)
    transl_out = np.empty((n, 3), dtype=np.float32)
    pve_sum = 0.0

    for i in range(n):
        c0 = v0[i].mean(axis=0)
        ct = vt[i].mean(axis=0)
        sc = v0[i] - c0
        dc = vt[i] - ct
        u, _, vt_svd = np.linalg.svd(sc.T @ dc)
        rot = vt_svd.T @ u.T
        if np.linalg.det(rot) < 0.0:
            vt_svd[-1, :] *= -1.0
            rot = vt_svd.T @ u.T
        go_out[i] = Rotation.from_matrix(rot).as_rotvec().astype(np.float32)
        transl_out[i] = (ct - ((c0 - j0) @ rot.T + j0)).astype(np.float32)
        aligned = sc @ rot.T + ct
        pve_sum += float(np.linalg.norm(aligned - vt[i], axis=-1).mean())

    pve_mm = (pve_sum / max(n, 1)) * 1000.0
    return go_out, transl_out, pve_mm


def fill_timeline_gaps(
    frame_indices: np.ndarray,
    arrays: dict[str, np.ndarray],
) -> tuple[np.ndarray, np.ndarray, dict[str, np.ndarray]]:
    """Expand sparse observed frames onto a dense [first..last] grid using last-observation hold."""
    fidx = np.asarray(frame_indices, dtype=np.int32)
    if fidx.ndim != 1 or len(fidx) == 0:
        raise ValueError("frame_indices must be a non-empty 1D array")
    if len(fidx) > 1 and not np.all(np.diff(fidx) > 0):
        raise ValueError("frame_indices must be strictly increasing")

    first = int(fidx[0])
    last = int(fidx[-1])
    span = last - first + 1
    dense_frames = np.arange(first, last + 1, dtype=np.int32)
    observed = np.zeros(span, dtype=bool)

    src_row_for_dense = np.empty(span, dtype=np.int32)
    obs_lookup = {int(f): i for i, f in enumerate(fidx.tolist())}
    last_src = 0
    for pos, frame_no in enumerate(dense_frames.tolist()):
        if frame_no in obs_lookup:
            last_src = obs_lookup[frame_no]
            observed[pos] = True
        src_row_for_dense[pos] = last_src

    filled = {key: np.asarray(val)[src_row_for_dense] for key, val in arrays.items()}
    return dense_frames, observed, filled


def compute_smpl22_fk(
    rest_joints: np.ndarray,
    root_positions: np.ndarray,
    local_rotvec: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Rigid 22-joint forward kinematics returning world 4x4 frames and [T, 22, 3] joint positions."""
    rest = np.asarray(rest_joints, dtype=np.float64)
    roots = np.asarray(root_positions, dtype=np.float64)
    rotvec = np.asarray(local_rotvec, dtype=np.float64)
    if rest.shape != (22, 3):
        raise ValueError(f"Expected rest_joints (22, 3), got {rest.shape}")
    n = len(rotvec)
    if rotvec.shape != (n, 22, 3) or roots.shape != (n, 3):
        raise ValueError("Invalid FK dimensions")

    local_mats = Rotation.from_rotvec(rotvec.reshape(-1, 3)).as_matrix().reshape(n, 22, 3, 3)
    world_mats = np.empty((n, 22, 3, 3), dtype=np.float64)
    world_pos = np.empty((n, 22, 3), dtype=np.float64)

    world_mats[:, 0] = local_mats[:, 0]
    world_pos[:, 0] = roots
    for j in range(1, 22):
        p = int(PARENTS[j])
        offset = rest[j] - rest[p]
        world_mats[:, j] = world_mats[:, p] @ local_mats[:, j]
        world_pos[:, j] = world_pos[:, p] + np.einsum("tij,j->ti", world_mats[:, p], offset)

    frames = np.zeros((n, 22, 4, 4), dtype=np.float64)
    frames[:, :, :3, :3] = world_mats
    frames[:, :, :3, 3] = world_pos
    frames[:, :, 3, 3] = 1.0
    return frames, world_pos


def build_smpl22_fbx_rig(rest_joints: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Construct orthonormal display/rest bone frames and local end-site tips for 22-joint FBX."""
    rest = np.asarray(rest_joints, dtype=np.float64)
    ends = np.zeros((22, 3), dtype=np.float64)
    for j in range(22):
        children = np.flatnonzero(PARENTS == j)
        if len(children) > 0:
            ends[j] = rest[children].mean(axis=0) - rest[j]
        else:
            name = JOINT_NAMES[j]
            if name == "Head":
                ends[j] = np.array([0.0, 0.12, 0.0])
            elif name in ("LeftToeBase", "RightToeBase"):
                ends[j] = np.array([0.0, 0.0, 0.08])
            else:
                p = int(PARENTS[j])
                seg = rest[j] - rest[p]
                norm = float(np.linalg.norm(seg))
                ends[j] = (seg / norm * 0.10) if norm > 1e-6 else np.array([0.0, 0.10, 0.0])
        if float(np.linalg.norm(ends[j])) < 1e-3:
            ends[j] = np.array([0.0, 0.10, 0.0])

    display = np.asarray([reference_frame(ends[j]) for j in range(22)], dtype=np.float64)
    tip_local = np.einsum("nji,nj->ni", display, ends)
    return display, tip_local


def export_track_files(
    *,
    export_dir: Path,
    track_id: int,
    fps: float,
    dense_frames: np.ndarray,
    observed: np.ndarray,
    global_orient: np.ndarray,
    body_pose: np.ndarray,
    betas_fixed: np.ndarray,
    betas_per_frame: np.ndarray,
    transl: np.ndarray,
    rest_joints: np.ndarray,
    pve_mm: float,
    write_bvh_file: bool = False,
    write_fbx_file: bool = False,
) -> dict[str, Any]:
    """Write standard SMPL .npz plus optional 22-joint .bvh and .fbx atomically."""
    export_dir = Path(export_dir)
    export_dir.mkdir(parents=True, exist_ok=True)
    n = len(dense_frames)

    local_rotvec = np.concatenate(
        [global_orient[:, None, :], body_pose.reshape(n, 21, 3)],
        axis=1,
    ).astype(np.float64)
    root_positions = transl.astype(np.float64) + rest_joints[0].astype(np.float64)[None, :]
    frames_4x4, joints_3d = compute_smpl22_fk(rest_joints, root_positions, local_rotvec)

    npz_path = export_dir / f"track_{track_id}_smpl.npz"
    npz_tmp = export_dir / f".track_{track_id}_smpl.tmp.npz"
    try:
        with open(npz_tmp, "wb") as fh:
            np.savez(
                fh,
                schema=np.array(SMPL_EXPORT_SCHEMA),
                schema_version=np.int32(SMPL_EXPORT_VERSION),
                track_id=np.int32(track_id),
                fps=np.float32(fps),
                frame_index=dense_frames.astype(np.int32),
                observed=observed.astype(bool),
                global_orient=global_orient.astype(np.float32),
                body_pose=body_pose.astype(np.float32),
                betas=betas_fixed.astype(np.float32),
                betas_per_frame=betas_per_frame.astype(np.float32),
                transl=transl.astype(np.float32),
                rest_joints=rest_joints.astype(np.float32),
                joints_3d=joints_3d.astype(np.float32),
                pve_mm=np.float32(pve_mm),
            )
        os.replace(npz_tmp, npz_path)
    except Exception:
        npz_tmp.unlink(missing_ok=True)
        raise

    bvh_path: Path | None = None
    if write_bvh_file:
        bvh_path = export_dir / f"track_{track_id}.bvh"
        bvh_tmp = export_dir / f".track_{track_id}.tmp.bvh"
        try:
            write_bvh(bvh_tmp, rest_joints.astype(np.float64), root_positions, local_rotvec, fps=float(fps))
            os.replace(bvh_tmp, bvh_path)
        except Exception:
            bvh_tmp.unlink(missing_ok=True)
            raise

    fbx_path: Path | None = None
    if write_fbx_file:
        fbx_path = export_dir / f"track_{track_id}.fbx"
        fbx_tmp = export_dir / f".track_{track_id}.tmp.fbx"
        fbx_tmp.unlink(missing_ok=True)
        try:
            display, tip_local = build_smpl22_fbx_rig(rest_joints)
            write_fbx(
                fbx_tmp,
                JOINT_NAMES,
                PARENTS,
                rest_joints.astype(np.float64),
                display,
                display,
                tip_local,
                frames_4x4,
                float(fps),
                rig_name=f"SAMBody4D_Track{track_id}",
                expected_bones=22,
            )
            os.replace(fbx_tmp, fbx_path)
        except Exception:
            fbx_tmp.unlink(missing_ok=True)
            raise

    return {
        "track_id": int(track_id),
        "frames": int(n),
        "observed_frames": int(observed.sum()),
        "gap_frames": int(n - int(observed.sum())),
        "first_frame": int(dense_frames[0]),
        "last_frame": int(dense_frames[-1]),
        "pve_mm": round(float(pve_mm), 2),
        "npz_file": str(npz_path),
        "bvh_file": str(bvh_path) if bvh_path else None,
        "fbx_file": str(fbx_path) if fbx_path else None,
    }


def export_sambody4d_smpl(
    output_dir: str | Path,
    *,
    export_dir: str | Path | None = None,
    write_bvh_file: bool = False,
    write_fbx_file: bool = False,
    tracks: list[int] | None = None,
    ckpt_root: str | Path | None = None,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Convert SAM-Body4D MHR meshes under output_dir into SMPL .npz (+ optional BVH/FBX)."""
    import smplx
    import torch

    started = time.monotonic()
    src_dir = Path(output_dir).expanduser().resolve()
    manifest_path = src_dir / "manifest.json"
    errors = validate_manifest(manifest_path)
    if errors:
        raise RuntimeError(f"Invalid SAM-Body4D manifest at {manifest_path}: {'; '.join(errors)}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    fps = float(manifest.get("fps", 30.0))
    mesh_root = src_dir / "mesh_4d_individual"
    if not mesh_root.is_dir():
        mesh_root = Path(manifest["files"]["mesh_root"])
    if not mesh_root.is_dir():
        raise FileNotFoundError(f"SAM-Body4D mesh_4d_individual directory not found: {mesh_root}")

    smpl_model_path = find_smpl_model(root=root)
    if smpl_model_path is None:
        raise FileNotFoundError(
            "SMPL_NEUTRAL.pkl not found under models/body_models/smpl/. "
            "Import key 'smpl' via './scripts/run/rgbmocap-cli.sh models import smpl /path/to/SMPL_NEUTRAL.pkl' first."
        )

    assets = ensure_mhr2smpl_assets(ckpt_root=ckpt_root, root=root)
    with np.load(assets["mapping"], allow_pickle=False) as m:
        mhr_vert_ids = m["mhr_vert_ids"].astype(np.int64)
        baryc_coords = m["baryc_coords"].astype(np.float32)
    sample_idx = np.load(assets["sample_idx"], allow_pickle=False).astype(np.int64)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    net, rot6d_to_aa = _build_mhr2smpl_model(assets["model"], device)
    smpl_layer = smplx.SMPL(model_path=str(smpl_model_path), gender="neutral").to(device)
    smpl_layer.eval()
    for p in smpl_layer.parameters():
        p.requires_grad_(False)

    out_export_dir = Path(export_dir).expanduser().resolve() if export_dir else (src_dir / "smpl_export")
    out_export_dir.mkdir(parents=True, exist_ok=True)

    wanted = set(int(t) for t in tracks) if tracks else None
    people = manifest.get("people", [])
    selected_people = [p for p in people if wanted is None or int(p["track_id"]) in wanted]
    if not selected_people:
        raise ValueError(f"No matching tracks found (requested={sorted(wanted) if wanted else 'all'})")

    exported_tracks: list[dict[str, Any]] = []
    batch_size = 64

    for person in selected_people:
        tid = int(person["track_id"])
        params_path = src_dir / person["params_file"]
        with np.load(params_path, allow_pickle=False) as pnpz:
            obs_frames = pnpz["frame_index"].astype(np.int32)
            obs_folders = pnpz["mesh_folder"].astype(np.int32)

        n_obs = len(obs_frames)
        if n_obs == 0:
            continue

        # Load per-frame PLY vertices (already in OpenGL Y-up camera space = mhr_w)
        smpl_v_all = np.empty((n_obs, 6890, 3), dtype=np.float32)
        feats_all = np.empty((n_obs, 4500), dtype=np.float32)
        for i in range(n_obs):
            f_no = int(obs_frames[i])
            folder_no = int(obs_folders[i])
            ply_path = mesh_root / str(folder_no) / f"{f_no:08d}.ply"
            if not ply_path.is_file():
                raise FileNotFoundError(
                    f"Missing PLY mesh for track {tid} frame {f_no} (folder {folder_no}): {ply_path}"
                )
            verts = read_ply_mesh(ply_path, load_faces=False)["vertices"]
            if verts.shape != (18439, 3):
                raise ValueError(f"Expected 18439 MHR vertices in {ply_path}, got {verts.shape}")
            smpl_v = (verts[mhr_vert_ids] * baryc_coords[:, :, None]).sum(axis=1)
            smpl_v_all[i] = smpl_v
            sub = smpl_v[sample_idx]
            sub_centered = sub - sub.mean(axis=0, keepdims=True)
            feats_all[i] = sub_centered.reshape(-1)

        # Feedforward MHR -> canonical SMPL body_pose & betas
        bp_list: list[np.ndarray] = []
        betas_list: list[np.ndarray] = []
        with torch.no_grad():
            for start in range(0, n_obs, batch_size):
                x = torch.from_numpy(feats_all[start : start + batch_size]).to(device)
                y = net.forward_single_view(x)
                bp = y[:, _GO_DIM : _GO_DIM + _POSE_DIM]
                bt = y[:, _GO_DIM + _POSE_DIM :]
                bp_list.append(bp.cpu().numpy())
                betas_list.append(bt.cpu().numpy())

        bp_obs = np.concatenate(bp_list, axis=0).astype(np.float32)
        betas_obs = np.concatenate(betas_list, axis=0).astype(np.float32)
        betas_fixed = np.median(betas_obs, axis=0).astype(np.float32)

        # Evaluate canonical SMPL vertices (global_orient=0) with fixed median shape,
        # then solve exact closed-form SO(3) global_orient & transl via Kabsch SVD.
        verts_canon_chunks: list[np.ndarray] = []
        with torch.no_grad():
            betas_t1 = torch.from_numpy(betas_fixed[None, :]).to(device)
            rest_out = smpl_layer(
                global_orient=torch.zeros((1, 3), device=device, dtype=torch.float32),
                body_pose=torch.zeros((1, 69), device=device, dtype=torch.float32),
                betas=betas_t1,
            )
            rest_joints = rest_out.joints[0, :22].cpu().numpy().astype(np.float32)

            for start in range(0, n_obs, batch_size):
                end = min(n_obs, start + batch_size)
                bs = end - start
                bp69 = np.zeros((bs, 69), dtype=np.float32)
                bp69[:, :63] = bp_obs[start:end]
                out = smpl_layer(
                    global_orient=torch.zeros((bs, 3), device=device, dtype=torch.float32),
                    body_pose=torch.from_numpy(bp69).to(device),
                    betas=betas_t1.expand(bs, -1),
                )
                verts_canon_chunks.append(out.vertices.cpu().numpy().astype(np.float32))

        verts_canon = np.concatenate(verts_canon_chunks, axis=0)
        go_obs, transl_obs, pve_mm = kabsch_align_smpl(verts_canon, smpl_v_all, rest_joints[0])

        dense_frames, observed, filled = fill_timeline_gaps(
            obs_frames,
            {
                "global_orient": go_obs,
                "body_pose": bp_obs,
                "betas_per_frame": betas_obs,
                "transl": transl_obs,
            },
        )
        track_summary = export_track_files(
            export_dir=out_export_dir,
            track_id=tid,
            fps=fps,
            dense_frames=dense_frames,
            observed=observed,
            global_orient=filled["global_orient"],
            body_pose=filled["body_pose"],
            betas_fixed=betas_fixed,
            betas_per_frame=filled["betas_per_frame"],
            transl=filled["transl"],
            rest_joints=rest_joints,
            pve_mm=pve_mm,
            write_bvh_file=write_bvh_file,
            write_fbx_file=write_fbx_file,
        )
        exported_tracks.append(track_summary)

    elapsed = round(time.monotonic() - started, 2)
    export_manifest = {
        "schema": SMPL_EXPORT_SCHEMA,
        "schema_version": SMPL_EXPORT_VERSION,
        "status": "complete",
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "source_dir": str(src_dir),
        "source_manifest": str(manifest_path),
        "export_dir": str(out_export_dir),
        "fps": fps,
        "skeleton": "SMPL22",
        "has_fingers": False,
        "coordinate_system": "Y-up meters (BVH in cm; FBX UnitScaleFactor=100)",
        "converter": {
            "fast_sam_3d_body_repo": FAST_SAM3DB_REPO,
            "fast_sam_3d_body_commit": FAST_SAM3DB_COMMIT,
            "mhr_repo": MHR_REPO,
            "mhr_commit": MHR_COMMIT,
            "device": str(device),
        },
        "tracks": exported_tracks,
        "elapsed_sec": elapsed,
    }
    manifest_out = out_export_dir / "smpl_export_manifest.json"
    tmp_m = manifest_out.with_name(f".{manifest_out.name}.tmp")
    tmp_m.write_text(json.dumps(export_manifest, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_m, manifest_out)
    export_manifest["manifest"] = str(manifest_out)
    return export_manifest
