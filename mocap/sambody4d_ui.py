"""Pure-Python readiness helpers and optional Qt workspace controls for SAM-Body4D."""
from __future__ import annotations

from pathlib import Path
import time
from typing import Any
from uuid import uuid4

from .paths import HOME, PROJECTS, ROOT
from .storage import atomic_json

DEFAULTS: dict[str, Any] = {
    "batch_size": 16,
    "occlusion_recovery": False,
    "track_id": 0,
    "export_blend": False,
    "export_sidecars": False,
}

_MHR2SMPL_FILENAMES: dict[str, str] = {
    "model": "best_model.pth",
    "sample_idx": "sample_idx.npy",
    "mapping": "mhr2smpl_mapping.npz",
}


def _parse_clamped_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(maximum, parsed))


def sambody4d_options_dict(value: Any = None) -> dict[str, Any]:
    """Normalize and clamp SAM-Body4D GUI settings."""
    if not isinstance(value, dict):
        return dict(DEFAULTS)
    return {
        "batch_size": _parse_clamped_int(
            value.get("batch_size"),
            default=int(DEFAULTS["batch_size"]),
            minimum=1,
            maximum=64,
        ),
        "occlusion_recovery": bool(value.get("occlusion_recovery", DEFAULTS["occlusion_recovery"])),
        "track_id": _parse_clamped_int(
            value.get("track_id"),
            default=int(DEFAULTS["track_id"]),
            minimum=0,
            maximum=16,
        ),
        "export_blend": bool(value.get("export_blend", DEFAULTS["export_blend"])),
        "export_sidecars": bool(value.get("export_sidecars", DEFAULTS["export_sidecars"])),
    }


def _check_mhr2smpl_fallback(ckpt_root: Path, root: Path) -> dict[str, Any]:
    """Pure-stdlib check matching mocap.sambody4d_mhr2smpl.mhr2smpl_ready."""
    from .sambody4d_runtime import common_repo_root, data_root

    base = ckpt_root / "mhr2smpl"
    files = {key: base / filename for key, filename in _MHR2SMPL_FILENAMES.items()}
    missing = [key for key, path in files.items() if not (path.is_file() and path.stat().st_size > 0)]

    smpl_candidates = [
        data_root(root) / "models" / "body_models" / "smpl" / "SMPL_NEUTRAL.pkl",
        Path(root).resolve() / "models" / "body_models" / "smpl" / "SMPL_NEUTRAL.pkl",
    ]
    main_root = common_repo_root(root)
    if main_root is not None:
        smpl_candidates.append(main_root / "models" / "body_models" / "smpl" / "SMPL_NEUTRAL.pkl")

    smpl_model: Path | None = None
    for candidate in smpl_candidates:
        if candidate.is_file() and candidate.stat().st_size > 0:
            smpl_model = candidate.resolve()
            break

    return {
        "dir": str(base),
        "files": {key: str(path) for key, path in files.items()},
        "missing": missing,
        "weights_ready": len(missing) == 0,
        "smpl_model": str(smpl_model) if smpl_model else None,
        "ready": len(missing) == 0 and smpl_model is not None,
    }


def _check_mhr2smpl(ckpt_root: Path, root: Path) -> dict[str, Any]:
    try:
        from .sambody4d_mhr2smpl import mhr2smpl_ready
    except ImportError:
        return _check_mhr2smpl_fallback(ckpt_root, root)
    return mhr2smpl_ready(ckpt_root=ckpt_root, root=root)


def sambody4d_readiness_summary(
    *,
    occlusion_recovery: bool = False,
    root: Path = ROOT,
    ckpt_root: str | Path | None = None,
) -> dict[str, Any]:
    """Summarize isolated SAM-Body4D runtime, checkpoint, converter, and SMPL readiness."""
    from . import sambody4d_runtime

    runtime_info = sambody4d_runtime.status(root=root, ckpt_root=ckpt_root)
    runtime_installed = bool(runtime_info.get("installed"))

    raw_ckpt = ckpt_root if ckpt_root is not None else runtime_info.get("checkpoints", {}).get("ckpt_root")
    resolved_ckpt = sambody4d_runtime.checkpoint_root(root=root, ckpt_root=raw_ckpt)
    ckpts = sambody4d_runtime.ready_checkpoints(
        resolved_ckpt,
        root=root,
        include_occlusion=bool(occlusion_recovery),
    )
    checkpoints_ready = bool(ckpts.get("required_ready"))

    conv = _check_mhr2smpl(resolved_ckpt, root)
    mhr2smpl_ok = bool(conv.get("weights_ready"))
    smpl_model_ok = bool(conv.get("smpl_model"))

    missing: list[str] = []
    if not runtime_installed:
        missing.append("Isolated SAM-Body4D runtime is not installed. Run: ./scripts/setup/setup_sambody4d.sh")

    required_missing = list(ckpts.get("required_missing", []))
    gated_missing = [key for key in ckpts.get("gated_missing", []) if key in required_missing]
    public_missing = [key for key in required_missing if key not in gated_missing]
    ckpt_text = str(resolved_ckpt)

    if gated_missing:
        missing.append(
            f"Gated Meta checkpoints missing ({', '.join(gated_missing)}): request Hugging Face access "
            "for facebook/sam3 and facebook/sam-3d-body-dinov3, run "
            "'./runtime_sambody4d/bin/hf auth login' (or set HF_TOKEN), then run "
            f"'./scripts/setup/setup_sambody4d.sh --checkpoints-only --ckpt-root {ckpt_text}'."
        )
    if public_missing:
        missing.append(
            f"Public checkpoints missing ({', '.join(public_missing)}): run "
            f"'./scripts/setup/setup_sambody4d.sh --checkpoints-only --ckpt-root {ckpt_text}'."
        )
    if not mhr2smpl_ok:
        conv_missing = ", ".join(conv.get("missing", [])) or "best_model.pth, sample_idx.npy, mhr2smpl_mapping.npz"
        missing.append(
            f"MHR2SMPL converter weights missing ({conv_missing}): run './scripts/setup/setup_sambody4d.sh --mhr2smpl-only'."
        )
    if not smpl_model_ok:
        missing.append(
            "SMPL_NEUTRAL.pkl missing: run './scripts/run/rgbmocap-cli.sh models import smpl /path/to/SMPL_NEUTRAL.pkl'."
        )

    ready = runtime_installed and checkpoints_ready and mhr2smpl_ok and smpl_model_ok
    if ready:
        occ_note = (
            "Occlusion Recovery checkpoints ready."
            if ckpts.get("occlusion_ready")
            else "Occlusion Recovery checkpoints optional/not installed."
        )
        title = "SAM-Body4D ready"
        detail = f"Isolated runtime, required checkpoints, MHR2SMPL converter, and SMPL_NEUTRAL.pkl are ready. {occ_note}"
        tooltip_lines = [
            f"Checkpoint root: {ckpt_text}",
            f"Runtime Python: {runtime_info.get('python', '')}",
            occ_note,
        ]
    else:
        noun = "item" if len(missing) == 1 else "items"
        title = f"SAM-Body4D setup incomplete ({len(missing)} {noun} missing)"
        detail = " ".join(missing)
        tooltip_lines = [*missing, f"Checkpoint root: {ckpt_text}"]
        runtime_err = runtime_info.get("error")
        if runtime_err and not runtime_installed:
            tooltip_lines.append(f"Runtime detail: {runtime_err}")

    return {
        "ready": ready,
        "title": title,
        "detail": detail,
        "tooltip": "\n".join(tooltip_lines),
        "runtime_installed": runtime_installed,
        "checkpoints_ready": checkpoints_ready,
        "mhr2smpl_ready": mhr2smpl_ok,
        "smpl_model_ready": smpl_model_ok,
        "missing": missing,
    }


class SAMBody4DWorkspace:
    """MainWindow mixin for isolated SAM-Body4D settings and launch."""

    def build_sambody4d_settings(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QCheckBox, QGroupBox, QLabel, QSpinBox, QVBoxLayout, QWidget

        from .tooltips import tooltip_text
        from .workspace_ui import WrappedLabel

        page = QWidget()
        page.setProperty("motion_tool", "sambody4d")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.setAlignment(Qt.AlignTop)

        group = QGroupBox("SAM-Body4D Settings")
        box = QVBoxLayout(group)
        box.setSpacing(7)
        layout.addWidget(group)

        batch_label = QLabel("Batch Size")
        self.sambody4d_batch_size = QSpinBox()
        self.sambody4d_batch_size.setRange(1, 64)
        self.sambody4d_batch_size.setValue(int(DEFAULTS["batch_size"]))
        self.sambody4d_batch_size.setToolTip(
            tooltip_text(
                "Inference batch size for SAM 3D Body. Default 16 fits an RTX 3090 (24 GB). "
                "Lower this if you hit out-of-memory errors."
            )
        )
        batch_label.setBuddy(self.sambody4d_batch_size)
        batch_label.setToolTip(self.sambody4d_batch_size.toolTip())
        self.sambody4d_batch_size.valueChanged.connect(self.sambody4d_settings_changed)
        box.addWidget(batch_label)
        box.addWidget(self.sambody4d_batch_size)

        self.sambody4d_occlusion = QCheckBox("Occlusion Recovery (Diffusion-VAS)")
        self.sambody4d_occlusion.setChecked(bool(DEFAULTS["occlusion_recovery"]))
        self.sambody4d_occlusion.setToolTip(
            tooltip_text(
                "Enable amodal mask completion and RGB inpainting for occluded frames. "
                "Requires the optional Depth Anything V2 and Diffusion-VAS checkpoints."
            )
        )
        self.sambody4d_occlusion.toggled.connect(self.sambody4d_settings_changed)
        box.addWidget(self.sambody4d_occlusion)

        track_label = QLabel("Track ID")
        self.sambody4d_track_id = QSpinBox()
        self.sambody4d_track_id.setRange(0, 16)
        self.sambody4d_track_id.setValue(int(DEFAULTS["track_id"]))
        self.sambody4d_track_id.setSpecialValueText("Auto (first track)")
        self.sambody4d_track_id.setToolTip(
            tooltip_text(
                "Select which SAM-Body4D track ID to import into the RGB MoCap project. "
                "0 automatically selects the first discovered track."
            )
        )
        track_label.setBuddy(self.sambody4d_track_id)
        track_label.setToolTip(self.sambody4d_track_id.toolTip())
        self.sambody4d_track_id.valueChanged.connect(self.sambody4d_settings_changed)
        box.addWidget(track_label)
        box.addWidget(self.sambody4d_track_id)

        self.sambody4d_export_blend = QCheckBox("Also export 4D PLY Blender (.blend)")
        self.sambody4d_export_blend.setChecked(bool(DEFAULTS["export_blend"]))
        self.sambody4d_export_blend.setToolTip(
            tooltip_text(
                "Export the raw 4D MHR PLY mesh sequence to sambody4d_raw/sambody4d_4d.blend "
                "using headless Blender."
            )
        )
        self.sambody4d_export_blend.toggled.connect(self.sambody4d_settings_changed)
        box.addWidget(self.sambody4d_export_blend)

        self.sambody4d_export_sidecars = QCheckBox("Also export SMPL BVH / FBX sidecars")
        self.sambody4d_export_sidecars.setChecked(bool(DEFAULTS["export_sidecars"]))
        self.sambody4d_export_sidecars.setToolTip(
            tooltip_text(
                "Write track_<id>.bvh and track_<id>.fbx alongside track_<id>_smpl.npz "
                "under sambody4d_raw/smpl_export/."
            )
        )
        self.sambody4d_export_sidecars.toggled.connect(self.sambody4d_settings_changed)
        box.addWidget(self.sambody4d_export_sidecars)

        self.sambody4d_notice = WrappedLabel()
        self.sambody4d_notice.setObjectName("muted")
        self.sambody4d_notice.setWordWrap(True)
        box.addWidget(self.sambody4d_notice)

        self.model_pages.addWidget(page)

    def sambody4d_options(self) -> dict[str, Any]:
        return sambody4d_options_dict(
            {
                "batch_size": self.sambody4d_batch_size.value(),
                "occlusion_recovery": self.sambody4d_occlusion.isChecked(),
                "track_id": self.sambody4d_track_id.value(),
                "export_blend": self.sambody4d_export_blend.isChecked(),
                "export_sidecars": self.sambody4d_export_sidecars.isChecked(),
            }
        )

    def restore_sambody4d_options(self, value: Any) -> None:
        normalized = sambody4d_options_dict(value)
        controls = (
            (self.sambody4d_batch_size, normalized["batch_size"]),
            (self.sambody4d_occlusion, normalized["occlusion_recovery"]),
            (self.sambody4d_track_id, normalized["track_id"]),
            (self.sambody4d_export_blend, normalized["export_blend"]),
            (self.sambody4d_export_sidecars, normalized["export_sidecars"]),
        )
        for widget, setting in controls:
            blocked = widget.blockSignals(True)
            try:
                if hasattr(widget, "setChecked"):
                    widget.setChecked(bool(setting))
                else:
                    widget.setValue(int(setting))
            finally:
                widget.blockSignals(blocked)

    def sambody4d_settings_changed(self, *_: Any) -> None:
        if hasattr(self, "readiness"):
            self.update_readiness()

    def sambody4d_readiness_text(self) -> tuple[str, bool, str]:
        occlusion = (
            bool(self.sambody4d_occlusion.isChecked())
            if hasattr(self, "sambody4d_occlusion")
            else False
        )
        summary = sambody4d_readiness_summary(occlusion_recovery=occlusion, root=ROOT)
        if summary["ready"]:
            return (summary["title"], False, summary["tooltip"])
        return (f"{summary['title']}\n{summary['detail']}", True, summary["tooltip"])

    def sync_sambody4d_controls(self) -> None:
        enabled = not bool(self.busy)
        for widget in (
            self.sambody4d_batch_size,
            self.sambody4d_occlusion,
            self.sambody4d_track_id,
            self.sambody4d_export_blend,
            self.sambody4d_export_sidecars,
        ):
            widget.setEnabled(enabled)

        if self.model_choice.currentData() != "sambody4d":
            return

        from .theme import set_appearance_style
        from .tooltips import tooltip_text

        text, is_warning, tip = self.sambody4d_readiness_text()
        self.sambody4d_notice.setText(text)
        self.sambody4d_notice.setToolTip(tooltip_text(tip))
        self.sambody4d_notice.setVisible(bool(text))
        set_appearance_style(
            self.sambody4d_notice,
            "color:#ffb45c; font-weight:600;" if is_warning else "",
        )
        if hasattr(self, "run_button"):
            self.run_button.setToolTip(
                tooltip_text(
                    "Run SAM-Body4D 4D mesh recovery in its isolated runtime, convert MHR meshes to SMPL, "
                    "and bridge the result into a GVHMR-compatible RGB MoCap workspace."
                )
            )
            self.run_button.setEnabled(not self.busy and not getattr(self, "contact_saving", False))

    def run_sambody4d_gui(self) -> None:
        if self.busy or getattr(self, "contact_saving", False):
            return
        from PySide6.QtWidgets import QMessageBox

        if self.video_path is None:
            self.choose_video()
            return
        if self.info is None or not self.video_readable:
            self.status.setText("Wait for the video preview to finish opening.")
            return

        opts = self.sambody4d_options()
        summary = sambody4d_readiness_summary(
            occlusion_recovery=opts["occlusion_recovery"],
            root=ROOT,
        )
        if not summary["ready"]:
            lines = [summary["title"], ""]
            lines.extend(f"- {item}" for item in summary["missing"])
            message = "\n".join(lines)
            self.status.setText(summary["title"])
            if hasattr(self, "log"):
                self.log.append(message)
            QMessageBox.warning(self, "SAM-Body4D Setup Required", message)
            return

        first_raw, end_raw = self.processing_range()
        duration = float(self.info.get("duration", 0.0) or 0.0)
        source_end = float(getattr(self, "source_end", duration) or duration)
        start_sec = 0.0 if first_raw is None or float(first_raw) <= 0.0 else float(first_raw)
        if end_raw is None or (source_end > 0.0 and float(end_raw) >= source_end - 1e-3):
            end_sec: float | None = None
        else:
            end_sec = float(end_raw)

        if end_sec is not None and end_sec <= start_sec:
            message = f"Invalid trim window: {start_sec:.3f}-{end_sec:.3f} s."
            self.status.setText(message)
            QMessageBox.warning(self, "SAM-Body4D", message)
            return

        video_path = Path(self.video_path).expanduser().resolve()
        ws_candidate = getattr(self, "workspace_root", None)
        if ws_candidate is not None and (not Path(ws_candidate).exists() or Path(ws_candidate).is_dir()):
            workspace_root = Path(ws_candidate).expanduser().resolve()
        else:
            stamp = time.strftime("%Y%m%d_%H%M%S")
            workspace_root = (PROJECTS / f"sambody4d_{video_path.stem}_{stamp}").resolve()
        raw_dir = workspace_root / "sambody4d_raw"

        request_payload = {
            "version": 1,
            "video": str(video_path),
            "root": str(workspace_root),
            "raw_dir": str(raw_dir),
            "start": start_sec,
            "end": end_sec,
            "batch_size": opts["batch_size"],
            "occlusion_recovery": opts["occlusion_recovery"],
            "track_id": opts["track_id"] if opts["track_id"] > 0 else None,
            "export_blend": opts["export_blend"],
            "export_bvh": opts["export_sidecars"],
            "export_fbx": opts["export_sidecars"],
            "ckpt_root": None,
            "overwrite": True,
        }
        req_dir = HOME / "cache" / "requests"
        req_dir.mkdir(parents=True, exist_ok=True)
        req_path = req_dir / f"sambody4d_{uuid4().hex}.json"
        atomic_json(req_path, request_payload)
        self._batch_request = req_path
        self.start_jobs([("sambody4d_reconstruct", ["--request", str(req_path)])])


def sambody4d_runtime_panel(dialog: Any) -> Any:
    """Build the Model Manager status panel for the isolated SAM-Body4D runtime."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

    from . import sambody4d_runtime
    from .theme import set_appearance_style
    from .tooltips import tooltip_text

    panel = QWidget()
    outer = QVBoxLayout(panel)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(6)

    top_row = QHBoxLayout()
    status_label = QLabel()
    status_label.setWordWrap(True)
    status_label.setTextFormat(Qt.PlainText)
    refresh_button = QPushButton("Refresh")
    refresh_button.setToolTip("Re-check SAM-Body4D runtime, checkpoint, MHR2SMPL, and SMPL_NEUTRAL.pkl status.")
    top_row.addWidget(status_label, 1)
    top_row.addWidget(refresh_button)
    outer.addLayout(top_row)

    counts_label = QLabel()
    counts_label.setWordWrap(True)
    counts_label.setTextFormat(Qt.PlainText)
    outer.addWidget(counts_label)

    commands_label = QLabel(
        "Setup commands (run from repository root):\n"
        "  ./scripts/setup/setup_sambody4d.sh\n"
        "  ./scripts/setup/setup_sambody4d.sh --checkpoints-only   (requires HF access for gated Meta models)\n"
        "  ./scripts/setup/setup_sambody4d.sh --mhr2smpl-only\n"
        "  ./scripts/run/rgbmocap-cli.sh models import smpl /path/to/SMPL_NEUTRAL.pkl"
    )
    commands_label.setObjectName("muted")
    commands_label.setWordWrap(True)
    commands_label.setTextFormat(Qt.PlainText)
    commands_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    outer.addWidget(commands_label)

    def refresh_panel() -> None:
        st = sambody4d_runtime.status(root=ROOT)
        summary = sambody4d_readiness_summary(occlusion_recovery=False, root=ROOT)
        items = list(st.get("checkpoints", {}).get("items", []))
        public_core = [it for it in items if not it.get("gated") and not it.get("occlusion_only")]
        public_occ = [it for it in items if not it.get("gated") and it.get("occlusion_only")]
        gated = [it for it in items if it.get("gated")]

        def _count(group: list[dict[str, Any]]) -> str:
            done = sum(1 for it in group if it.get("ready"))
            return f"{done}/{len(group)}"

        runtime_text = "Ready" if summary["runtime_installed"] else "Setup required"
        mhr_text = "Ready" if summary["mhr2smpl_ready"] else "Missing"
        smpl_text = "Ready" if summary["smpl_model_ready"] else "Missing"
        status_label.setText(f"SAM-Body4D runtime: {runtime_text} — {summary['title']}")
        status_label.setToolTip(tooltip_text(summary["tooltip"]))
        set_appearance_style(
            status_label,
            "" if summary["ready"] else "color:#ffb45c; font-weight:600;",
        )
        counts_label.setText(
            f"Public core: {_count(public_core)} · Public occlusion (optional): {_count(public_occ)} · "
            f"Gated Meta: {_count(gated)} · MHR2SMPL: {mhr_text} · SMPL_NEUTRAL.pkl: {smpl_text}"
        )

    def on_refresh() -> None:
        refresh_panel()
        refresh_cb = getattr(dialog, "refresh", None)
        if callable(refresh_cb):
            refresh_cb()

    refresh_button.clicked.connect(on_refresh)
    refresh_panel()
    return panel
