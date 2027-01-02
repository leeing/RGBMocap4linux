"""GUI controls and readiness helpers for Google GNM Head face tracking.

Pure-Python helpers are safe to import without PySide6 installed; Qt imports
remain lazy inside widget methods.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .gnm_runtime import status as gnm_status
from .local_choices import saved as saved_choice
from .paths import ROOT

FACE_BACKENDS: tuple[tuple[str, str], ...] = (
    ("mediapipe", "MediaPipe (Fast, CPU)"),
    ("gnm_fast", "GNM Head — Fast (GMR + OpenXR)"),
    ("gnm_fit", "GNM Head — Quality (JAX Fit)"),
)
FACE_BACKEND_KEY = "face_backend"
_VALID_BACKENDS: frozenset[str] = frozenset(key for key, _ in FACE_BACKENDS)


def normalize_face_backend(value: Any) -> str:
    if isinstance(value, str) and value in _VALID_BACKENDS:
        return value
    return "mediapipe"


def gnm_face_readiness_summary(
    mode: str = "fast",
    root: Path = ROOT,
    ckpt_root: str | Path | None = None,
) -> dict[str, Any]:
    """Return runtime/checkpoint readiness summary for GNM Head face tracking."""
    st = gnm_status(root=root, ckpt_root=ckpt_root)
    installed = bool(st.get("installed"))
    jax_backend = st.get("jax_backend")
    ckpts = st.get("checkpoints") or {}
    checkpoints_ready = bool(ckpts.get("required_ready"))
    missing = list(ckpts.get("required_missing") or [])
    ready = installed and checkpoints_ready

    if ready:
        backend_label = jax_backend or "cpu"
        mode_label = "Quality (JAX Fit)" if mode == "fit" else "Fast (GMR + OpenXR)"
        text = f"GNM Head ready ({mode_label}, JAX: {backend_label})."
        tooltip = (
            f"Google GNM Head runtime installed at {st.get('python')}\n"
            f"Checkpoints: {ckpts.get('ckpt_root')}\n"
            f"JAX backend: {backend_label}"
        )
    elif not installed:
        text = "GNM Head runtime not installed. Run ./scripts/setup/setup_gnm.sh"
        tooltip = (
            "Install the isolated Google GNM Head Python 3.12 runtime and checkpoints:\n"
            "  ./scripts/setup/setup_gnm.sh"
        )
    else:
        missing_str = ", ".join(missing) if missing else "required checkpoints"
        text = f"GNM Head checkpoints missing ({missing_str}). Run ./scripts/setup/setup_gnm.sh --checkpoints-only"
        tooltip = (
            f"Missing checkpoints in {ckpts.get('ckpt_root')}:\n  {missing_str}\n\n"
            "Download with:\n  ./scripts/setup/setup_gnm.sh --checkpoints-only"
        )

    return {
        "ready": ready,
        "installed": installed,
        "checkpoints_ready": checkpoints_ready,
        "jax_backend": jax_backend,
        "text": text,
        "tooltip": tooltip,
    }


class GNMFaceWorkspace:
    """Mixin adding Face Engine selection and GNM job dispatch to MainWindow."""

    def build_gnm_face_controls(self, parent_layout: Any) -> None:
        from PySide6.QtCore import QSignalBlocker
        from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel

        from .workspace_ui import WrappedLabel

        row = QHBoxLayout()
        row.addWidget(QLabel("Face Engine"))
        self.face_backend = QComboBox()
        for key, label in FACE_BACKENDS:
            self.face_backend.addItem(label, key)
        saved_backend = normalize_face_backend(saved_choice(FACE_BACKEND_KEY))
        idx = self.face_backend.findData(saved_backend)
        with QSignalBlocker(self.face_backend):
            self.face_backend.setCurrentIndex(idx if idx >= 0 else 0)
        self.face_backend.currentIndexChanged.connect(self.face_backend_changed)
        row.addWidget(self.face_backend, 1)
        parent_layout.addLayout(row)

        self.gnm_face_notice = WrappedLabel("")
        self.gnm_face_notice.setObjectName("muted")
        self.gnm_face_notice.setWordWrap(True)
        parent_layout.addWidget(self.gnm_face_notice)
        self.sync_gnm_face_controls()

    def selected_face_backend(self) -> str:
        combo = getattr(self, "face_backend", None)
        if combo is None:
            return "mediapipe"
        return normalize_face_backend(combo.currentData())

    def face_backend_changed(self, *_: Any) -> None:
        from .resource_safety import update as update_local_settings

        backend = self.selected_face_backend()
        try:
            update_local_settings({FACE_BACKEND_KEY: backend})
        except (OSError, ValueError):
            pass
        self.sync_gnm_face_controls()
        track_box = getattr(self, "track_face", None)
        if track_box is not None and track_box.isChecked() and not getattr(self, "busy", False):
            self.track_face_toggled(True)

    def sync_gnm_face_controls(self) -> None:
        backend = self.selected_face_backend()
        is_gnm = backend.startswith("gnm_")

        for attr in ("face_sensitive", "face_jaw"):
            widget = getattr(self, attr, None)
            if widget is not None:
                widget.setVisible(not is_gnm)

        steady = getattr(self, "face_steady_blinks", None)
        if steady is not None:
            steady.setVisible(True)

        notice = getattr(self, "gnm_face_notice", None)
        if notice is not None:
            if is_gnm:
                mode = "fit" if backend == "gnm_fit" else "fast"
                summary = gnm_face_readiness_summary(mode=mode, root=ROOT)
                notice.setText(summary["text"])
                notice.setToolTip(summary["tooltip"])
                notice.setVisible(True)
            else:
                notice.setText("")
                notice.setToolTip("")
                notice.setVisible(False)

    def gnm_face_job(self) -> tuple[str, list[str]] | None:
        backend = self.selected_face_backend()
        if not backend.startswith("gnm_"):
            return None
        mode = "fit" if backend == "gnm_fit" else "fast"
        summary = gnm_face_readiness_summary(mode=mode, root=ROOT)
        if not summary["ready"]:
            raise ValueError(
                f"{summary['text']} (run './scripts/setup/setup_gnm.sh' to install the GNM Head runtime and checkpoints)."
            )
        root = self.face_project()
        if root is None:
            return None
        arguments = ["--project", str(root), "--mode", mode]
        if self.model_choice.currentData() == "flowhmr":
            arguments += ["--body-model", self.flow_body.currentData()]
        if self.people_state is not None:
            selected = self.checked_people()
            if not selected:
                return None
            for person in selected:
                arguments += ["--person", str(person["id"])]
        arguments += ["--face-options", json.dumps(self.selected_face_options())]
        return "gnm_face_track", arguments
