#!/usr/bin/env python3
"""Google GNM Head inference runner executed inside runtime_gnm (Python 3.12)."""
from __future__ import annotations

import argparse
from collections.abc import Callable
import dataclasses
import gc
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
from uuid import uuid4

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mocap.face_data import CHANNELS as ARKIT_CHANNELS
from mocap.gnm_openxr_arkit import (
    LiteRTOpenXRMapper,
    OPENXR_68_CHANNELS,
    apply_eye_look_from_rotations,
    openxr68_to_arkit52,
    rotations_to_livelink_euler,
)

EmitFn = Callable[..., None]


def _default_emit(kind: str, **payload: Any) -> None:
    print("@@MOCAP@@" + json.dumps({"type": kind, **payload}), flush=True)


def _noop_emit(_kind: str, **_payload: Any) -> None:
    pass


def _close_model(model: Any) -> None:
    if model is None:
        return
    closer = getattr(model, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:
            pass
    backend = getattr(model, "backend", None)
    b_closer = getattr(backend, "close", None)
    if callable(b_closer):
        try:
            b_closer()
        except Exception:
            pass


def _crop_head_patch(
    image_rgb: np.ndarray,
    box: np.ndarray,
    cv2: Any,
) -> tuple[np.ndarray | None, tuple[int, int, int, int] | None]:
    """Compute head ROI crop matching mocap.face_capture.crop proportions."""
    x1, y1, x2, y2 = (float(v) for v in box)
    if not all(np.isfinite((x1, y1, x2, y2))):
        return None, None
    height = y2 - y1
    width = x2 - x1
    if height <= 1.0 or width <= 1.0:
        return None, None
    side = round(max(64.0, 0.44 * height, min(0.9 * width, 0.59 * height)))
    left, top = np.rint(np.array(((x1 + x2) / 2.0, y1 + 0.132 * height)) - side / 2.0).astype(int)
    h, w = image_rgb.shape[:2]
    a, b, c, d = max(0, int(left)), max(0, int(top)), min(w, int(left) + side), min(h, int(top) + side)
    if c <= a or d <= b:
        return None, None
    patch = cv2.copyMakeBorder(
        image_rgb[b:d, a:c],
        b - int(top),
        int(top) + side - d,
        a - int(left),
        int(left) + side - c,
        cv2.BORDER_REPLICATE,
    )
    return patch, (int(left), int(top), side, side)


def _decode_video_rgb(video_path: Path) -> tuple[list[np.ndarray], float]:
    import cv2

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"Could not open video: {video_path}")
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        if not np.isfinite(fps) or fps <= 0.0:
            fps = 30.0
        frames: list[np.ndarray] = []
        while True:
            ok, bgr = cap.read()
            if not ok:
                break
            frames.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
    finally:
        cap.release()
    if not frames:
        raise ValueError(f"Video contains no decodable frames: {video_path}")
    return frames, fps


def _load_tflite_models(
    ckpt_dir: Path,
    landmark_preset: str,
    accelerator: str,
    num_threads: int,
    emit: EmitFn,
) -> tuple[Any, Any, str]:
    from gnm.prediction.predictors import gmr, landmarks
    from gnm.prediction.predictors.backends import tflite as tflite_backend

    glr_subdir = "glr_head_large" if landmark_preset == "vit_large" else "glr_head_small"
    glr_dir = ckpt_dir / glr_subdir
    gmr_dir = ckpt_dir / "gmr_head"
    if not (glr_dir / "model.tflite").is_file():
        raise FileNotFoundError(f"GLR checkpoint missing: {glr_dir / 'model.tflite'}")
    if not (gmr_dir / "model.tflite").is_file():
        raise FileNotFoundError(f"GMR checkpoint missing: {gmr_dir / 'model.tflite'}")

    def _attempt(accel: str) -> tuple[Any, Any]:
        opts = tflite_backend.TFLiteOptions(accelerator=accel, num_threads=max(1, int(num_threads)))
        lm = landmarks.LandmarkModel.from_custom_dir(glr_dir, backend_options=opts)
        try:
            gm = gmr.GMRModel.from_custom_dir(
                gmr_dir,
                signature="inference_with_camera_to_image",
                backend_options=opts,
            )
        except Exception:
            _close_model(lm)
            raise
        return lm, gm

    chosen = str(accelerator).lower()
    if chosen == "gpu":
        try:
            lm, gm = _attempt("gpu")
            return lm, gm, "gpu"
        except RuntimeError as exc:
            emit("info", message=f"GNM TFLite GPU initialization failed ({exc}); falling back to CPU.")
            print(f"[WARN] GNM TFLite GPU failed ({exc}); retrying on CPU.", file=sys.stderr, flush=True)
    lm, gm = _attempt("cpu")
    return lm, gm, "cpu"


def _rect_from_xyxy(xyxy: np.ndarray | tuple[float, float, float, float]) -> Any:
    from gnm.prediction.predictors.core import rectangle

    x1, y1, x2, y2 = (float(v) for v in xyxy)
    w = max(1.0, x2 - x1)
    h = max(1.0, y2 - y1)
    return rectangle.Rectangle(
        top_left=np.array([x1, y1], dtype=np.float32),
        size=np.array([w, h], dtype=np.float32),
    )


def _refine_box_from_crop(
    landmark_model: Any,
    frame_rgb: np.ndarray,
    body_box: np.ndarray,
    cv2: Any,
) -> tuple[np.ndarray, np.ndarray | None]:
    patch, placement = _crop_head_patch(frame_rgb, body_box, cv2)
    if patch is None or placement is None:
        return np.array([np.nan, np.nan, np.nan, np.nan], dtype=np.float32), None
    left, top, side, _ = placement
    fallback = np.array([left, top, left + side, top + side], dtype=np.float32)
    try:
        pred = landmark_model.predict_from_image(patch)
        pts = np.asarray(pred.image_coordinates[0], dtype=np.float32)
        if pts.ndim == 2 and pts.shape[1] == 2 and np.isfinite(pts).all():
            pts_full = pts + np.array([left, top], dtype=np.float32)
            x1, y1 = pts_full.min(axis=0)
            x2, y2 = pts_full.max(axis=0)
            if (x2 - x1) >= 8.0 and (y2 - y1) >= 8.0:
                h_img, w_img = frame_rgb.shape[:2]
                rx1 = float(np.clip(x1, 0.0, w_img - 1.0))
                ry1 = float(np.clip(y1, 0.0, h_img - 1.0))
                rx2 = float(np.clip(x2, rx1 + 1.0, float(w_img)))
                ry2 = float(np.clip(y2, ry1 + 1.0, float(h_img)))
                return np.array([rx1, ry1, rx2, ry2], dtype=np.float32), pts_full
    except Exception:
        pass
    h_img, w_img = frame_rgb.shape[:2]
    fx1 = float(np.clip(fallback[0], 0.0, w_img - 1.0))
    fy1 = float(np.clip(fallback[1], 0.0, h_img - 1.0))
    fx2 = float(np.clip(fallback[2], fx1 + 1.0, float(w_img)))
    fy2 = float(np.clip(fallback[3], fy1 + 1.0, float(h_img)))
    return np.array([fx1, fy1, fx2, fy2], dtype=np.float32), None


def _build_fitter_stages(fit_steps: int) -> tuple[Any, ...]:
    from gnm.prediction.fitter import sampling as sampling_module
    from gnm.prediction.fitter.scenarios import presets

    stages = presets.video_preset()
    if fit_steps <= 0:
        return stages
    updated = []
    for stage in stages:
        sampler = stage.sampler
        if isinstance(sampler, sampling_module.ChunkSampler):
            sampler = dataclasses.replace(sampler, steps_per_chunk=int(fit_steps))
        updated.append(
            dataclasses.replace(
                stage,
                num_steps=int(fit_steps),
                learning_rate=presets.warmup_cosine_schedule(int(fit_steps)),
                sampler=sampler,
            )
        )
    return tuple(updated)


def _run_postprocessors(
    openxr68: np.ndarray,
    valid: np.ndarray,
) -> np.ndarray:
    """Apply GNM stateful OpenXR animation postprocessors frame-by-frame per person."""
    from gnm.shape.conversion.openxr.pca_to_openxr.postprocessing import (
        animation_signal_postprocessor as asp,
    )

    out = openxr68.copy()
    num_people, num_frames, _ = out.shape
    for p_idx in range(num_people):
        smoother = asp.SelectiveSmoothingPostprocessor()
        tongue = asp.TonguePostprocessor()
        wink = asp.EyeWinkPostprocessor()
        for f_idx in range(num_frames):
            if not valid[p_idx, f_idx]:
                continue
            vec = np.asarray(out[p_idx, f_idx], dtype=np.float32).copy()
            vec = smoother.postprocess(vec)
            vec = tongue.postprocess(vec)
            vec = wink.postprocess(vec)
            out[p_idx, f_idx] = np.clip(np.asarray(vec, dtype=np.float32), 0.0, 1.0)
    return out


def _atomic_savez(dest: Path, **arrays: Any) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.stem}.{uuid4().hex}.npz")
    try:
        np.savez_compressed(tmp, **arrays)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def _extract_person_boxes_standalone(
    frames: list[np.ndarray],
    landmark_model: Any,
    emit: EmitFn,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    from gnm.prediction.predictors.detectors import sliding_window_detector
    from gnm.prediction.predictors.trackers import landmark_tracker

    frames_arr = np.stack(frames, axis=0)
    # chunk_size=1 avoids static batch_size=1 failure in GNM issue #391.
    detector = sliding_window_detector.SlidingWindowDetector(model=landmark_model, chunk_size=1)
    tracker = landmark_tracker.LandmarkTracker(model=landmark_model, detector=detector, verbose=False)
    emit("info", message=f"Tracking face across {len(frames)} frame(s) with GNM SlidingWindowDetector...")
    tubes = tracker.track_in_video(frames_arr)
    if not tubes:
        raise ValueError("No face tracked in any video frame.")
    num_frames = len(frames)
    xyxy = np.full((1, num_frames, 4), np.nan, dtype=np.float32)
    mask = np.zeros((1, num_frames), dtype=bool)
    for f_idx, det_box in enumerate(tubes[0].boxes[:num_frames]):
        if det_box is not None:
            coords = np.asarray(det_box.xyxy, dtype=np.float32)
            if coords.shape == (4,) and np.isfinite(coords).all():
                xyxy[0, f_idx] = coords
                mask[0, f_idx] = True
    if not mask.any():
        raise ValueError("No face tracked in any video frame.")
    return np.array([1], dtype=np.int32), xyxy, mask


def _run_person_fast(
    frames: list[np.ndarray],
    person_xyxy: np.ndarray,
    person_mask: np.ndarray,
    landmark_model: Any,
    gmr_model: Any,
    num_joints: int,
    identity_dim: int,
    expr_dim: int,
    emit: EmitFn,
    label: str,
) -> dict[str, np.ndarray]:
    from gnm.prediction.predictors.core import camera

    num_frames = len(frames)
    h_img, w_img = frames[0].shape[:2]
    tracked_indices = [i for i in range(num_frames) if bool(person_mask[i])]
    identity = np.zeros((identity_dim,), dtype=np.float32)
    expression = np.zeros((num_frames, expr_dim), dtype=np.float32)
    rotations = np.zeros((num_frames, num_joints, 3), dtype=np.float32)
    translation = np.zeros((num_frames, 3), dtype=np.float32)
    landmarks_2d = np.full((num_frames, 729, 2), np.nan, dtype=np.float32)
    valid = np.zeros((num_frames,), dtype=bool)

    if not tracked_indices:
        return {
            "valid": valid,
            "identity": identity,
            "expression": expression,
            "rotations": rotations,
            "translation": translation,
            "landmarks_2d": landmarks_2d,
        }

    tracked_frames = [frames[i] for i in tracked_indices]
    rects = [_rect_from_xyxy(person_xyxy[i]) for i in tracked_indices]
    lm_rois = [landmark_model.roi_from_box(r) for r in rects]
    emit("info", message=f"Running GLR landmarks for {label} ({len(tracked_indices)}/{num_frames} frames)...")
    lm_pred = landmark_model.predict_from_rois(tracked_frames, lm_rois)
    lm_coords = np.asarray(lm_pred.image_coordinates, dtype=np.float32)
    n_lm = min(landmarks_2d.shape[1], lm_coords.shape[1])
    for slot, f_idx in enumerate(tracked_indices):
        landmarks_2d[f_idx, :n_lm] = lm_coords[slot, :n_lm]

    gmr_rois = [gmr_model.roi_from_box(r) for r in rects]
    intrinsics = camera.PinholeIntrinsics.from_image_sizes([(w_img, h_img)] * len(tracked_frames))
    emit("info", message=f"Running GMR mesh regression for {label}...")
    pred = gmr_model.predict_from_rois(
        tracked_frames,
        gmr_rois,
        camera_to_image=intrinsics.crop(gmr_rois),
    )
    pred_id = np.asarray(pred.identity, dtype=np.float32)
    pred_exp = np.asarray(pred.expression, dtype=np.float32)
    pred_rot = np.asarray(pred.rotations, dtype=np.float32)
    pred_tr = np.asarray(pred.translation, dtype=np.float32)

    identity[:] = pred_id.mean(axis=0)[:identity_dim]
    for slot, f_idx in enumerate(tracked_indices):
        expression[f_idx] = pred_exp[slot, :expr_dim]
        rotations[f_idx] = pred_rot[slot, :num_joints]
        translation[f_idx] = pred_tr[slot, :3]
        valid[f_idx] = True

    return {
        "valid": valid,
        "identity": identity,
        "expression": expression,
        "rotations": rotations,
        "translation": translation,
        "landmarks_2d": landmarks_2d,
    }


def _prepare_fit_observations(
    frames: list[np.ndarray],
    person_xyxy: np.ndarray,
    person_mask: np.ndarray,
    landmark_model: Any,
    gmr_model: Any,
    gnm_np: Any,
) -> tuple[Any, Any, np.ndarray]:
    from gnm.prediction.fitter import bounding_box
    from gnm.prediction.fitter import collection as collection_module
    from gnm.prediction.fitter import parameters as parameters_module
    from gnm.prediction.fitter.processors import box as box_processor
    from gnm.prediction.fitter.processors import gmr as gmr_processor
    from gnm.prediction.fitter.processors import image_io
    from gnm.prediction.fitter.processors import intrinsics
    from gnm.prediction.fitter.processors import landmark_weights
    from gnm.prediction.fitter.processors import landmarks as landmarks_processor
    from gnm.prediction.fitter.processors import pipeline as pipeline_module
    from gnm.prediction.fitter.processors import pnp_initializer
    from gnm.prediction.fitter.scenarios import collection_builder
    from gnm.prediction.fitter.scenarios import scenario

    num_frames = len(frames)
    boxes_4d = person_xyxy.reshape(1, num_frames, 1, 4).astype(np.float32)
    mask_3d = person_mask.reshape(1, num_frames, 1).astype(bool)
    conf_3d = np.where(mask_3d, 1.0, 0.0).astype(np.float32)
    bbox = bounding_box.BoundingBox.create(xyxy=boxes_4d, confidence=conf_3d, mask=mask_3d)

    builder = collection_builder.CollectionBuilder.from_scenario(
        scenario.Scenario.SINGLE_PERSON_VIDEO,
        gnm_np=gnm_np,
        image_processor=image_io.ImageProcessor.from_images(frames),
    )
    pre_pipeline = pipeline_module.ProcessorPipeline(
        processors=(
            builder.processors[0],
            box_processor.ConstantBoxProcessor.create(boxes=bbox),
            landmarks_processor.DenseLandmarksProcessor(model=landmark_model, refinement_steps=1),
            *builder.processors[1:],
            landmark_weights.OutOfFrameWeightsProcessor(),
            intrinsics.IntrinsicsFromImageSizeProcessor(),
            gmr_processor.GMRProcessor(model=gmr_model, gnm_np=gnm_np),
            pnp_initializer.GNMPnPInitializer(gnm_np=gnm_np),
        )
    )
    observations, init_params = pre_pipeline.process(
        collection_module.Collection(),
        parameters_module.FittingParameters(),
    )
    lm_2d = np.full((num_frames, 729, 2), np.nan, dtype=np.float32)
    if getattr(observations, "landmarks", None) is not None and hasattr(observations.landmarks, "coordinates"):
        coords = np.asarray(observations.landmarks.coordinates, dtype=np.float32)
        if coords.ndim >= 4:
            coords = coords[0, :, 0]
        n_lm = min(lm_2d.shape[1], coords.shape[1])
        lm_2d[: coords.shape[0], :n_lm] = coords[:, :n_lm]
    return observations, init_params, lm_2d


def run_inference(
    video: str | Path,
    *,
    ckpt_root: str | Path,
    output_dir: str | Path,
    mode: str = "fast",
    landmark_preset: str = "edge_xxs",
    accelerator: str = "cpu",
    num_threads: int = 4,
    fit_steps: int = 400,
    boxes_npz: str | Path | None = None,
    boxes_data: dict[str, np.ndarray] | None = None,
    emit: EmitFn | None = None,
    eval_vertices_out: str | Path | None = None,
) -> dict[str, Any]:
    """Run GNM Head prediction on a video (or pre-boxed multi-person tracks)."""
    import cv2
    from gnm.shape import gnm_numpy

    started = time.monotonic()
    log_emit = emit if emit is not None else _noop_emit
    video_path = Path(video).expanduser().resolve()
    ckpt_dir = Path(ckpt_root).expanduser().resolve()
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if mode not in ("fast", "fit"):
        raise ValueError(f"Unsupported GNM mode: {mode!r} (expected 'fast' or 'fit').")

    gnm_head_path = ckpt_dir / "v4_0" / "gnm_head.npz"
    if not gnm_head_path.is_file():
        raise FileNotFoundError(f"GNM Head checkpoint missing: {gnm_head_path}")

    log_emit("progress", current=0, total=4, message="Decoding video frames for GNM Head...")
    frames, fps = _decode_video_rgb(video_path)
    num_frames = len(frames)

    gnm_np = gnm_numpy.GNM.from_custom_file(gnm_head_path)
    joint_names = tuple(str(n) for n in gnm_np.joint_names)
    num_joints = len(joint_names)
    identity_dim = int(gnm_np.identity_dim)
    expr_dim = int(gnm_np.expression_dim)

    log_emit("progress", current=1, total=4, message=f"Loading GLR ({landmark_preset}) and GMR TFLite models...")
    landmark_model, gmr_model, active_accel = _load_tflite_models(
        ckpt_dir, landmark_preset, accelerator, num_threads, log_emit
    )

    try:
        if boxes_data is not None:
            person_ids = np.asarray(boxes_data["ids"], dtype=np.int32)
            raw_boxes = np.asarray(boxes_data["boxes"], dtype=np.float32)
            raw_obs = np.asarray(boxes_data["observed"], dtype=bool)
        elif boxes_npz is not None:
            with np.load(Path(boxes_npz), allow_pickle=False) as bz:
                person_ids = np.asarray(bz["ids"], dtype=np.int32)
                raw_boxes = np.asarray(bz["boxes"], dtype=np.float32)
                raw_obs = np.asarray(bz["observed"], dtype=bool)
        else:
            person_ids = None
            raw_boxes = None
            raw_obs = None

        if person_ids is not None and raw_boxes is not None and raw_obs is not None:
            num_people = len(person_ids)
            if raw_boxes.shape != (num_people, num_frames, 4) or raw_obs.shape != (num_people, num_frames):
                raise ValueError(
                    f"boxes shape {raw_boxes.shape} / observed {raw_obs.shape} do not match "
                    f"({num_people}, {num_frames})."
                )
            face_xyxy = np.full((num_people, num_frames, 4), np.nan, dtype=np.float32)
            face_mask = np.zeros((num_people, num_frames), dtype=bool)
            for p_idx in range(num_people):
                for f_idx in range(num_frames):
                    if not raw_obs[p_idx, f_idx]:
                        continue
                    box, _ = _refine_box_from_crop(landmark_model, frames[f_idx], raw_boxes[p_idx, f_idx], cv2)
                    if np.isfinite(box).all():
                        face_xyxy[p_idx, f_idx] = box
                        face_mask[p_idx, f_idx] = True
        else:
            person_ids, face_xyxy, face_mask = _extract_person_boxes_standalone(frames, landmark_model, log_emit)
            num_people = len(person_ids)

        if mode == "fit":
            log_emit("progress", current=2, total=4, message="Preparing GNM 2D landmarks and GMR warm-start...")
            prepared = []
            for p_idx in range(num_people):
                if not face_mask[p_idx].any():
                    prepared.append(None)
                    continue
                prepared.append(
                    _prepare_fit_observations(
                        frames,
                        face_xyxy[p_idx],
                        face_mask[p_idx],
                        landmark_model,
                        gmr_model,
                        gnm_np,
                    )
                )
        else:
            log_emit("progress", current=2, total=4, message="Running GNM GMR mesh regression...")
            fast_results = []
            for p_idx in range(num_people):
                fast_results.append(
                    _run_person_fast(
                        frames,
                        face_xyxy[p_idx],
                        face_mask[p_idx],
                        landmark_model,
                        gmr_model,
                        num_joints,
                        identity_dim,
                        expr_dim,
                        log_emit,
                        f"Person {int(person_ids[p_idx])}",
                    )
                )
    finally:
        # Release TFLite allocations before JAX fitter compilation/execution.
        _close_model(landmark_model)
        _close_model(gmr_model)
        del landmark_model, gmr_model
        gc.collect()

    identity_out = np.zeros((num_people, identity_dim), dtype=np.float32)
    expression_out = np.zeros((num_people, num_frames, expr_dim), dtype=np.float32)
    rotations_out = np.zeros((num_people, num_frames, num_joints, 3), dtype=np.float32)
    translation_out = np.zeros((num_people, num_frames, 3), dtype=np.float32)
    landmarks_out = np.full((num_people, num_frames, 729, 2), np.nan, dtype=np.float32)
    valid_out = np.zeros((num_people, num_frames), dtype=bool)

    if mode == "fit":
        from gnm.prediction.fitter import first_order_fitter
        from gnm.prediction.fitter import forward
        from gnm.prediction.fitter.losses import face_losses
        from gnm.shape import gnm_jax

        gnm_jnp = gnm_jax.GNM.from_gnm(gnm_np)
        stages = _build_fitter_stages(fit_steps)
        fitter = first_order_fitter.FirstOrderFitter(
            stages=stages,
            forward_fn=lambda parameters, collection: forward.landmark_fitting_forward(
                gnm_jnp=gnm_jnp,
                parameters=parameters,
                collection=collection,
            ),
            losses=face_losses.build_face_loss(gnm_np=gnm_np),
            verbose=False,
        )
        for p_idx, item in enumerate(prepared):
            if item is None:
                continue
            observations, init_params, lm_2d = item
            log_emit("info", message=f"Running JAX FirstOrderFitter for Person {int(person_ids[p_idx])}...")
            _, fitted = fitter.process(observations, init_params)
            f_id = np.asarray(fitted.gnm.identity.value, dtype=np.float32).reshape(-1, identity_dim)[0]
            f_exp = np.asarray(fitted.gnm.expression.value, dtype=np.float32).reshape(num_frames, expr_dim)
            f_rot = np.asarray(fitted.gnm.rotations.value, dtype=np.float32).reshape(num_frames, num_joints, 3)
            f_tr = np.asarray(fitted.gnm.translation.value, dtype=np.float32).reshape(num_frames, 3)
            identity_out[p_idx] = f_id
            expression_out[p_idx] = f_exp
            rotations_out[p_idx] = f_rot
            translation_out[p_idx] = f_tr
            landmarks_out[p_idx] = lm_2d
            valid_out[p_idx] = face_mask[p_idx]
    else:
        for p_idx, res in enumerate(fast_results):
            identity_out[p_idx] = res["identity"]
            expression_out[p_idx] = res["expression"]
            rotations_out[p_idx] = res["rotations"]
            translation_out[p_idx] = res["translation"]
            landmarks_out[p_idx] = res["landmarks_2d"]
            valid_out[p_idx] = res["valid"]

    log_emit("progress", current=3, total=4, message="Mapping OpenXR-68 expressions to ARKit-52...")
    mapper_dir = ckpt_dir / "openxr_mapper"
    with LiteRTOpenXRMapper(mapper_dir, num_threads=num_threads) as mapper:
        openxr_names = mapper.output_expression_names
        openxr_raw = mapper(expression_out)

    left_idx = joint_names.index("left_eye") if "left_eye" in joint_names else -1
    right_idx = joint_names.index("right_eye") if "right_eye" in joint_names else -1
    if left_idx >= 0 and right_idx >= 0:
        left_rot = rotations_out[..., left_idx, :]
        right_rot = rotations_out[..., right_idx, :]
    else:
        left_rot = np.zeros((num_people, num_frames, 3), dtype=np.float32)
        right_rot = np.zeros((num_people, num_frames, 3), dtype=np.float32)

    openxr_eye = apply_eye_look_from_rotations(
        openxr_raw,
        left_rot,
        right_rot,
        openxr_names=openxr_names,
    )
    openxr68 = _run_postprocessors(openxr_eye, valid_out)
    arkit52 = openxr68_to_arkit52(openxr68, openxr_names=openxr_names)
    livelink_rotations = rotations_to_livelink_euler(rotations_out, joint_names=joint_names)

    # Ensure invalid frames are clean zeros in expression/blendshape arrays.
    openxr68[~valid_out] = 0.0
    arkit52[~valid_out] = 0.0
    livelink_rotations[~valid_out] = 0.0

    gnm_face_npz = out_dir / "gnm_face.npz"
    _atomic_savez(
        gnm_face_npz,
        ids=person_ids.astype(np.int32),
        valid=valid_out.astype(bool),
        identity=identity_out.astype(np.float32),
        expression=expression_out.astype(np.float32),
        rotations=rotations_out.astype(np.float32),
        translation=translation_out.astype(np.float32),
        openxr68=openxr68.astype(np.float32),
        arkit52=arkit52.astype(np.float32),
        livelink_rotations=livelink_rotations.astype(np.float32),
        landmarks_2d=landmarks_out.astype(np.float32),
        fps=np.asarray(float(fps), dtype=np.float64),
        frames=np.asarray(int(num_frames), dtype=np.int32),
        mode=np.asarray(str(mode)),
        joint_names=np.asarray(list(joint_names), dtype=str),
        openxr_names=np.asarray(list(openxr_names if openxr_names else OPENXR_68_CHANNELS), dtype=str),
        arkit_names=np.asarray(list(ARKIT_CHANNELS), dtype=str),
    )

    vertices_out_path: str | None = None
    if eval_vertices_out is not None:
        v_dest = Path(eval_vertices_out).expanduser().resolve()
        verts_per_person = []
        for p_idx in range(num_people):
            id_b = np.broadcast_to(identity_out[p_idx : p_idx + 1], (num_frames, identity_dim))
            verts = gnm_np(
                identity=id_b,
                expression=expression_out[p_idx],
                rotations=rotations_out[p_idx],
                translation=translation_out[p_idx],
            )
            verts_per_person.append(np.asarray(verts, dtype=np.float32))
        vertices = np.stack(verts_per_person, axis=0)
        triangles = np.asarray(gnm_np.triangles, dtype=np.int32)
        uv_udim = getattr(gnm_np, "triangle_uvs_udim", None)
        save_kwargs: dict[str, Any] = {
            "ids": person_ids.astype(np.int32),
            "vertices": vertices,
            "triangles": triangles,
            "fps": np.asarray(float(fps), dtype=np.float64),
        }
        if uv_udim is not None:
            save_kwargs["triangle_uvs_udim"] = np.asarray(uv_udim, dtype=np.float32)
        _atomic_savez(v_dest, **save_kwargs)
        vertices_out_path = str(v_dest)

    elapsed = round(time.monotonic() - started, 2)
    log_emit("progress", current=4, total=4, message="GNM Head inference complete.")
    return {
        "ok": True,
        "gnm_face_npz": str(gnm_face_npz),
        "vertices_npz": vertices_out_path,
        "video": str(video_path),
        "mode": mode,
        "landmark_preset": landmark_preset,
        "accelerator": active_accel,
        "ids": [int(i) for i in person_ids.tolist()],
        "frames": int(num_frames),
        "fps": float(fps),
        "valid_counts": {str(int(pid)): int(valid_out[idx].sum()) for idx, pid in enumerate(person_ids.tolist())},
        "elapsed_sec": elapsed,
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Run Google GNM Head inference inside runtime_gnm.")
    ap.add_argument("--video", type=Path, required=True)
    ap.add_argument("--ckpt-root", type=Path, required=True)
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--mode", choices=("fast", "fit"), default="fast")
    ap.add_argument("--landmark-preset", choices=("edge_xxs", "vit_large"), default="edge_xxs")
    ap.add_argument("--accelerator", choices=("cpu", "gpu"), default="cpu")
    ap.add_argument("--num-threads", type=int, default=4)
    ap.add_argument("--fit-steps", type=int, default=400)
    ap.add_argument("--boxes-npz", type=Path, default=None)
    ap.add_argument("--emit-events", action="store_true")
    ap.add_argument("--eval-vertices-out", type=Path, default=None)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    emit_fn = _default_emit if args.emit_events else _noop_emit
    try:
        summary = run_inference(
            args.video,
            ckpt_root=args.ckpt_root,
            output_dir=args.output_dir,
            mode=args.mode,
            landmark_preset=args.landmark_preset,
            accelerator=args.accelerator,
            num_threads=args.num_threads,
            fit_steps=args.fit_steps,
            boxes_npz=args.boxes_npz,
            emit=emit_fn,
            eval_vertices_out=args.eval_vertices_out,
        )
    except Exception as exc:
        if args.emit_events:
            import traceback

            traceback.print_exc()
            _default_emit("failed", stage="gnm_face_track", message=str(exc))
        else:
            print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    if not args.emit_events:
        print(json.dumps(summary), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
