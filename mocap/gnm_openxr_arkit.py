"""OpenXR-68 to ARKit-52 conversion, LiteRT expression mapper, eye-look math, and Live Link CSV."""
from __future__ import annotations

from collections.abc import Sequence
import csv
import json
import math
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np

from .face_data import CHANNELS
from .face_export import LIVE_LINK_CHANNELS, LIVE_LINK_HEADER, LIVE_LINK_ROTATIONS, live_link_timecode

OPENXR_68_CHANNELS: tuple[str, ...] = (
    "brow_lowerer_l",
    "brow_lowerer_r",
    "cheek_puff_l",
    "cheek_puff_r",
    "cheek_raiser_l",
    "cheek_raiser_r",
    "cheek_suck_l",
    "cheek_suck_r",
    "chin_raiser_b",
    "chin_raiser_t",
    "dimpler_l",
    "dimpler_r",
    "eyes_closed_l",
    "eyes_closed_r",
    "eyes_look_down_l",
    "eyes_look_down_r",
    "eyes_look_left_l",
    "eyes_look_left_r",
    "eyes_look_right_l",
    "eyes_look_right_r",
    "eyes_look_up_l",
    "eyes_look_up_r",
    "inner_brow_raiser_l",
    "inner_brow_raiser_r",
    "jaw_drop",
    "jaw_sideways_left",
    "jaw_sideways_right",
    "jaw_thrust",
    "lid_tightener_l",
    "lid_tightener_r",
    "lip_corner_depressor_l",
    "lip_corner_depressor_r",
    "lip_corner_puller_l",
    "lip_corner_puller_r",
    "lip_funneler_lb",
    "lip_funneler_lt",
    "lip_funneler_rb",
    "lip_funneler_rt",
    "lip_pressor_l",
    "lip_pressor_r",
    "lip_pucker_l",
    "lip_pucker_r",
    "lip_stretcher_l",
    "lip_stretcher_r",
    "lip_suck_lb",
    "lip_suck_lt",
    "lip_suck_rb",
    "lip_suck_rt",
    "lip_tightener_l",
    "lip_tightener_r",
    "lips_toward",
    "lower_lip_depressor_l",
    "lower_lip_depressor_r",
    "mouth_left",
    "mouth_right",
    "nose_wrinkler_l",
    "nose_wrinkler_r",
    "outer_brow_raiser_l",
    "outer_brow_raiser_r",
    "upper_lid_raiser_l",
    "upper_lid_raiser_r",
    "upper_lip_raiser_l",
    "upper_lip_raiser_r",
    "tongue_out",
    "tongue_left",
    "tongue_right",
    "tongue_up",
    "tongue_down",
)

_EYE_EXPRESSION_NAMES: tuple[str, ...] = (
    "eyes_closed_l",
    "eyes_closed_r",
    "eyes_look_down_l",
    "eyes_look_down_r",
    "eyes_look_left_l",
    "eyes_look_left_r",
    "eyes_look_right_l",
    "eyes_look_right_r",
    "eyes_look_up_l",
    "eyes_look_up_r",
)

# Exact mapping from Apple ARKit-52 channel names (mocap.face_data.CHANNELS)
# to one or more OpenXR XR_ANDROID_face_tracking blendshapes (averaged when >1).
ARKIT52_FROM_OPENXR68: dict[str, tuple[str, ...]] = {
    "browDownLeft": ("brow_lowerer_l",),
    "browDownRight": ("brow_lowerer_r",),
    "browInnerUp": ("inner_brow_raiser_l", "inner_brow_raiser_r"),
    "browOuterUpLeft": ("outer_brow_raiser_l",),
    "browOuterUpRight": ("outer_brow_raiser_r",),
    "cheekPuff": ("cheek_puff_l", "cheek_puff_r"),
    "cheekSquintLeft": ("cheek_raiser_l",),
    "cheekSquintRight": ("cheek_raiser_r",),
    "eyeBlinkLeft": ("eyes_closed_l",),
    "eyeBlinkRight": ("eyes_closed_r",),
    "eyeLookDownLeft": ("eyes_look_down_l",),
    "eyeLookDownRight": ("eyes_look_down_r",),
    "eyeLookInLeft": ("eyes_look_right_l",),
    "eyeLookInRight": ("eyes_look_left_r",),
    "eyeLookOutLeft": ("eyes_look_left_l",),
    "eyeLookOutRight": ("eyes_look_right_r",),
    "eyeLookUpLeft": ("eyes_look_up_l",),
    "eyeLookUpRight": ("eyes_look_up_r",),
    "eyeSquintLeft": ("lid_tightener_l",),
    "eyeSquintRight": ("lid_tightener_r",),
    "eyeWideLeft": ("upper_lid_raiser_l",),
    "eyeWideRight": ("upper_lid_raiser_r",),
    "jawForward": ("jaw_thrust",),
    "jawLeft": ("jaw_sideways_left",),
    "jawOpen": ("jaw_drop",),
    "jawRight": ("jaw_sideways_right",),
    "mouthClose": ("lips_toward",),
    "mouthDimpleLeft": ("dimpler_l",),
    "mouthDimpleRight": ("dimpler_r",),
    "mouthFrownLeft": ("lip_corner_depressor_l",),
    "mouthFrownRight": ("lip_corner_depressor_r",),
    "mouthFunnel": ("lip_funneler_lb", "lip_funneler_lt", "lip_funneler_rb", "lip_funneler_rt"),
    "mouthLeft": ("mouth_left",),
    "mouthLowerDownLeft": ("lower_lip_depressor_l",),
    "mouthLowerDownRight": ("lower_lip_depressor_r",),
    "mouthPressLeft": ("lip_pressor_l",),
    "mouthPressRight": ("lip_pressor_r",),
    "mouthPucker": ("lip_pucker_l", "lip_pucker_r"),
    "mouthRight": ("mouth_right",),
    "mouthRollLower": ("lip_suck_lb", "lip_suck_rb"),
    "mouthRollUpper": ("lip_suck_lt", "lip_suck_rt"),
    "mouthShrugLower": ("chin_raiser_b",),
    "mouthShrugUpper": ("chin_raiser_t",),
    "mouthSmileLeft": ("lip_corner_puller_l",),
    "mouthSmileRight": ("lip_corner_puller_r",),
    "mouthStretchLeft": ("lip_stretcher_l",),
    "mouthStretchRight": ("lip_stretcher_r",),
    "mouthUpperUpLeft": ("upper_lip_raiser_l",),
    "mouthUpperUpRight": ("upper_lip_raiser_r",),
    "noseSneerLeft": ("nose_wrinkler_l",),
    "noseSneerRight": ("nose_wrinkler_r",),
    "tongueOut": ("tongue_out",),
}


def _resolve_mapper_paths(path: str | Path) -> tuple[Path, Path]:
    target = Path(path).expanduser().resolve()
    if target.is_dir():
        model_path = target / "model.tflite"
        meta_path = target / "metadata.json"
    else:
        model_path = target
        meta_path = target.parent / "metadata.json"
    if not model_path.is_file():
        raise FileNotFoundError(f"OpenXR mapper model not found: {model_path}")
    if not meta_path.is_file():
        raise FileNotFoundError(f"OpenXR mapper metadata not found: {meta_path}")
    return model_path, meta_path


class LiteRTOpenXRMapper:
    """Slim LiteRT wrapper mapping 383-D GNM Head PCA expressions to 68 OpenXR blendshapes."""

    def __init__(self, model_dir_or_path: str | Path, *, num_threads: int | None = None) -> None:
        model_path, meta_path = _resolve_mapper_paths(model_dir_or_path)
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        input_dim = int(meta.get("input_dimension", -1))
        output_dim = int(meta.get("output_dimension", -1))
        if input_dim != 383 or output_dim != 68:
            raise ValueError(
                f"Unexpected OpenXR mapper metadata dimensions: input={input_dim}, output={output_dim} "
                "(expected 383 -> 68)."
            )
        out_names = meta.get("output_expression_names")
        if out_names is not None:
            if not isinstance(out_names, list) or len(out_names) != output_dim:
                raise ValueError("Invalid output_expression_names in OpenXR mapper metadata.")
            self.output_expression_names: tuple[str, ...] = tuple(str(n) for n in out_names)
        else:
            self.output_expression_names = OPENXR_68_CHANNELS

        self.input_dimension = input_dim
        self.output_dimension = output_dim
        self.model_path = model_path
        self.metadata = meta
        self._backend_kind = ""
        self._model: Any = None
        self._input_index = 0
        self._output_index = 0
        self._dynamic_batch = False
        self._init_backend(model_path, num_threads=num_threads)

    def _init_backend(self, model_path: Path, *, num_threads: int | None) -> None:
        errors: list[str] = []

        # 1. Preferred: ai_edge_litert.interpreter.Interpreter
        try:
            from ai_edge_litert.interpreter import Interpreter  # type: ignore[import-not-found]

            kwargs: dict[str, Any] = {"model_path": str(model_path)}
            if num_threads is not None:
                kwargs["num_threads"] = int(num_threads)
            interp = Interpreter(**kwargs)
            self._configure_interpreter(interp, "ai_edge_litert.interpreter")
            return
        except Exception as exc:
            errors.append(f"ai_edge_litert.interpreter: {exc}")

        # 2. Fallback: ai_edge_litert.compiled_model.CompiledModel
        try:
            from ai_edge_litert.compiled_model import CompiledModel  # type: ignore[import-not-found]

            compiled = CompiledModel.from_file(str(model_path))
            self._model = compiled
            self._backend_kind = "ai_edge_litert.compiled_model"
            return
        except Exception as exc:
            errors.append(f"ai_edge_litert.compiled_model: {exc}")

        # 3. Optional fallback: tensorflow.lite.Interpreter
        try:
            import tensorflow as tf  # type: ignore[import-not-found]

            kwargs = {"model_path": str(model_path)}
            if num_threads is not None:
                kwargs["num_threads"] = int(num_threads)
            interp = tf.lite.Interpreter(**kwargs)
            self._configure_interpreter(interp, "tensorflow.lite")
            return
        except Exception as exc:
            errors.append(f"tensorflow.lite: {exc}")

        raise RuntimeError(
            "Unable to load OpenXR LiteRT mapper using ai_edge_litert or tensorflow: "
            + "; ".join(errors)
        )

    def _configure_interpreter(self, interp: Any, backend_kind: str) -> None:
        in_details = interp.get_input_details()
        out_details = interp.get_output_details()
        if len(in_details) != 1 or len(out_details) != 1:
            raise ValueError(
                f"Expected 1 input and 1 output tensor, got {len(in_details)} and {len(out_details)}."
            )
        in_shape = tuple(int(d) for d in in_details[0]["shape"])
        out_shape = tuple(int(d) for d in out_details[0]["shape"])
        in_sig = tuple(int(d) for d in in_details[0].get("shape_signature", in_shape))
        if len(in_shape) != 2 or in_shape[1] != self.input_dimension:
            raise ValueError(f"Expected mapper input (*, {self.input_dimension}), got {in_shape}.")
        if len(out_shape) != 2 or out_shape[1] != self.output_dimension:
            raise ValueError(f"Expected mapper output (*, {self.output_dimension}), got {out_shape}.")
        self._input_index = int(in_details[0]["index"])
        self._output_index = int(out_details[0]["index"])
        self._dynamic_batch = len(in_sig) == 2 and in_sig[0] == -1
        interp.allocate_tensors()
        self._model = interp
        self._backend_kind = backend_kind

    def _run_compiled_batch(self, flat: np.ndarray) -> np.ndarray:
        cm = self._model
        in_bufs = cm.create_input_buffers(0)
        out_bufs = cm.create_output_buffers(0)
        rows = []
        for i in range(flat.shape[0]):
            sample = np.ascontiguousarray(flat[i : i + 1], dtype=np.float32)
            in_bufs[0].write(sample)
            cm.run_by_index(0, in_bufs, out_bufs)
            raw = out_bufs[0].read(self.output_dimension, np.float32)
            rows.append(np.asarray(raw, dtype=np.float32).reshape(self.output_dimension))
        return np.stack(rows, axis=0)

    def __call__(self, expression: np.ndarray) -> np.ndarray:
        arr = np.asarray(expression, dtype=np.float32)
        if arr.ndim < 1 or arr.shape[-1] != self.input_dimension:
            raise ValueError(
                f"Expected expression shape (*batch, {self.input_dimension}), got {arr.shape}."
            )
        batch_shape = arr.shape[:-1]
        flat = np.ascontiguousarray(arr.reshape(-1, self.input_dimension), dtype=np.float32)
        if flat.shape[0] == 0:
            return np.zeros((*batch_shape, self.output_dimension), dtype=np.float32)

        if self._backend_kind == "ai_edge_litert.compiled_model":
            out = self._run_compiled_batch(flat)
        else:
            interp = self._model
            if self._dynamic_batch:
                interp.resize_tensor_input(self._input_index, [flat.shape[0], self.input_dimension])
                interp.allocate_tensors()
                interp.set_tensor(self._input_index, flat)
                interp.invoke()
                out = np.asarray(interp.get_tensor(self._output_index), dtype=np.float32).copy()
            else:
                rows = []
                for i in range(flat.shape[0]):
                    interp.set_tensor(self._input_index, flat[i : i + 1])
                    interp.invoke()
                    rows.append(
                        np.asarray(interp.get_tensor(self._output_index), dtype=np.float32)
                        .reshape(self.output_dimension)
                        .copy()
                    )
                out = np.stack(rows, axis=0)

        return out.reshape(*batch_shape, self.output_dimension).astype(np.float32, copy=False)

    def close(self) -> None:
        if self._model is not None and hasattr(self._model, "close"):
            try:
                self._model.close()
            except Exception:
                pass
        self._model = None

    def __enter__(self) -> LiteRTOpenXRMapper:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _rotvec_to_euler_xyz(rotation: np.ndarray, batch_shape: tuple[int, ...], name: str) -> np.ndarray:
    from scipy.spatial.transform import Rotation

    arr = np.asarray(rotation, dtype=np.float64)
    expected = (*batch_shape, 3)
    if arr.shape != expected:
        raise ValueError(f"{name} must have shape {expected}, got {arr.shape}.")
    if arr.size == 0:
        return np.zeros(expected, dtype=np.float64)
    return Rotation.from_rotvec(arr.reshape(-1, 3)).as_euler("xyz").reshape(expected)


def apply_eye_look_from_rotations(
    openxr68: np.ndarray,
    left_eye_rotation: np.ndarray,
    right_eye_rotation: np.ndarray,
    *,
    openxr_names: Sequence[str] = OPENXR_68_CHANNELS,
    up_angle_max_deg: float = 25.0,
    down_angle_max_deg: float = 25.0,
    in_angle_max_deg: float = 30.0,
    out_angle_max_deg: float = 35.0,
    eye_close_cutoff: float = 0.5,
) -> np.ndarray:
    """Fill OpenXR eyes_look_* parameters and damp eyes_closed_* using GNM eye rotations."""
    names = list(openxr_names)
    missing = [name for name in _EYE_EXPRESSION_NAMES if name not in names]
    if missing:
        raise ValueError(f"openxr_names is missing eye expressions: {missing}.")
    if not 0.0 <= eye_close_cutoff < 1.0:
        raise ValueError(f"eye_close_cutoff must be in [0.0, 1.0), got {eye_close_cutoff!r}.")

    params = np.asarray(openxr68, dtype=np.float64)
    if params.ndim < 1 or params.shape[-1] != len(names):
        raise ValueError(
            f"openxr68 must have shape (*batch, {len(names)}), got {params.shape}."
        )
    batch_shape = params.shape[:-1]
    result = params.copy()
    idx = {name: names.index(name) for name in _EYE_EXPRESSION_NAMES}

    left_euler = _rotvec_to_euler_xyz(left_eye_rotation, batch_shape, "left_eye_rotation")
    right_euler = _rotvec_to_euler_xyz(right_eye_rotation, batch_shape, "right_eye_rotation")
    lx, ly = left_euler[..., 0], left_euler[..., 1]
    rx, ry = right_euler[..., 0], right_euler[..., 1]

    up_scale = 1.0 / math.radians(up_angle_max_deg)
    down_scale = 1.0 / math.radians(down_angle_max_deg)
    in_scale = 1.0 / math.radians(in_angle_max_deg)
    out_scale = 1.0 / math.radians(out_angle_max_deg)

    damp_l = np.maximum(
        1.0 - np.maximum(result[..., idx["eyes_closed_l"]] - eye_close_cutoff, 0.0) / (1.0 - eye_close_cutoff),
        0.0,
    )
    result[..., idx["eyes_look_down_l"]] = np.clip(lx * down_scale * damp_l, 0.0, 1.0)
    result[..., idx["eyes_look_up_l"]] = np.clip(-lx * up_scale * damp_l, 0.0, 1.0)
    result[..., idx["eyes_look_left_l"]] = np.clip(ly * out_scale * damp_l, 0.0, 1.0)
    result[..., idx["eyes_look_right_l"]] = np.clip(-ly * in_scale * damp_l, 0.0, 1.0)
    result[..., idx["eyes_closed_l"]] = np.maximum(
        result[..., idx["eyes_closed_l"]] - eye_close_cutoff * result[..., idx["eyes_look_down_l"]],
        0.0,
    )

    damp_r = np.maximum(
        1.0 - np.maximum(result[..., idx["eyes_closed_r"]] - eye_close_cutoff, 0.0) / (1.0 - eye_close_cutoff),
        0.0,
    )
    result[..., idx["eyes_look_down_r"]] = np.clip(rx * down_scale * damp_r, 0.0, 1.0)
    result[..., idx["eyes_look_up_r"]] = np.clip(-rx * up_scale * damp_r, 0.0, 1.0)
    result[..., idx["eyes_look_left_r"]] = np.clip(ry * in_scale * damp_r, 0.0, 1.0)
    result[..., idx["eyes_look_right_r"]] = np.clip(-ry * out_scale * damp_r, 0.0, 1.0)
    result[..., idx["eyes_closed_r"]] = np.maximum(
        result[..., idx["eyes_closed_r"]] - eye_close_cutoff * result[..., idx["eyes_look_down_r"]],
        0.0,
    )
    return result.astype(np.float32)


def openxr68_to_arkit52(
    openxr68: np.ndarray,
    *,
    openxr_names: Sequence[str] = OPENXR_68_CHANNELS,
) -> np.ndarray:
    """Convert (..., 68) OpenXR blendshapes to (..., 52) ARKit weights ordered by face_data.CHANNELS."""
    names = list(openxr_names)
    arr = np.asarray(openxr68, dtype=np.float32)
    if arr.ndim < 1 or arr.shape[-1] != len(names):
        raise ValueError(f"Expected openxr68 shape (*batch, {len(names)}), got {arr.shape}.")
    lookup = {name: i for i, name in enumerate(names)}
    out = np.empty((*arr.shape[:-1], len(CHANNELS)), dtype=np.float32)
    for dst_idx, arkit_name in enumerate(CHANNELS):
        sources = ARKIT52_FROM_OPENXR68[arkit_name]
        src_indices = [lookup[s] for s in sources]
        if len(src_indices) == 1:
            out[..., dst_idx] = arr[..., src_indices[0]]
        else:
            out[..., dst_idx] = np.mean(arr[..., src_indices], axis=-1)
    return np.clip(out, 0.0, 1.0).astype(np.float32, copy=False)


def rotations_to_livelink_euler(
    rotations: np.ndarray,
    joint_names: Sequence[str] = ("neck", "head", "left_eye", "right_eye"),
) -> np.ndarray:
    """Convert (..., J, 3) axis-angle radians to (..., 9) Live Link (Yaw, Pitch, Roll) radians."""
    from scipy.spatial.transform import Rotation

    arr = np.asarray(rotations, dtype=np.float64)
    if arr.ndim < 2 or arr.shape[-1] != 3:
        raise ValueError(f"Expected rotations shape (*batch, J, 3), got {arr.shape}.")
    batch_shape = arr.shape[:-2]
    num_joints = arr.shape[-2]
    names = list(joint_names)
    out = np.zeros((*batch_shape, len(LIVE_LINK_ROTATIONS)), dtype=np.float32)
    if arr.size == 0:
        return out

    targets = (
        ("head", 0),
        ("left_eye", 3),
        ("right_eye", 6),
    )
    for joint_name, offset in targets:
        if joint_name not in names:
            continue
        j_idx = names.index(joint_name)
        if j_idx >= num_joints:
            continue
        rv = arr[..., j_idx, :].reshape(-1, 3)
        euler_yxz = Rotation.from_rotvec(rv).as_euler("yxz")
        # yxz -> yaw=y, pitch=x, roll=z
        out[..., offset : offset + 3] = euler_yxz.reshape(*batch_shape, 3).astype(np.float32)
    return out


def write_gnm_livelink_csv(
    dest: str | Path,
    arkit52: np.ndarray,
    livelink_rotations: np.ndarray,
    valid: np.ndarray,
    fps: float,
    start_frame: int = 0,
) -> Path:
    """Atomically write a full 61-column Live Link Face CSV holding the last valid frame over gaps."""
    target = Path(dest)
    values = np.asarray(arkit52, dtype=np.float32)
    rots = np.asarray(livelink_rotations, dtype=np.float32)
    mask = np.asarray(valid, dtype=bool)
    if values.ndim != 2 or values.shape[1] != len(CHANNELS):
        raise ValueError(f"Expected arkit52 shape (T, {len(CHANNELS)}), got {values.shape}.")
    num_frames = values.shape[0]
    if rots.shape != (num_frames, len(LIVE_LINK_ROTATIONS)):
        raise ValueError(
            f"Expected livelink_rotations shape ({num_frames}, {len(LIVE_LINK_ROTATIONS)}), got {rots.shape}."
        )
    if mask.shape != (num_frames,):
        raise ValueError(f"Expected valid shape ({num_frames},), got {mask.shape}.")
    if fps <= 0:
        raise ValueError(f"fps must be positive, got {fps}.")

    ll_indices = [CHANNELS.index(name) for name in LIVE_LINK_CHANNELS]
    count = len(LIVE_LINK_CHANNELS) + len(LIVE_LINK_ROTATIONS)
    last_vals = np.zeros(len(LIVE_LINK_CHANNELS), dtype=np.float32)
    last_rots = np.zeros(len(LIVE_LINK_ROTATIONS), dtype=np.float32)

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid4().hex}.partial")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(LIVE_LINK_HEADER)
            for frame in range(num_frames):
                if mask[frame]:
                    last_vals = np.clip(values[frame, ll_indices], 0.0, 1.0)
                    last_rots = rots[frame]
                tc = live_link_timecode(start_frame + frame, float(fps))
                writer.writerow(
                    [
                        tc,
                        count,
                        *(f"{float(v):.7f}" for v in last_vals),
                        *(f"{float(r):.7f}" for r in last_rots),
                    ]
                )
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target
