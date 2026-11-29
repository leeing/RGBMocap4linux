"""Contract check for the upstream SAM-Body4D checkout (no weight loading)."""
from __future__ import annotations

import argparse
import inspect
import json
import os
from pathlib import Path
import sys

_SELF_DIR = str(Path(__file__).resolve().parent)
sys.path[:] = [p for p in sys.path if p != _SELF_DIR]
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.append(_REPO_ROOT)

from mocap.sambody4d_schema import PARAM_KEYS

EXPECTED_SAVE_SIGNATURE = ["outputs", "faces", "save_dir", "focal_dir", "image_path", "id_current"]


def run_checks(engine: Path) -> dict:
    engine = Path(engine).resolve()
    checks: list[dict] = []

    for path_str in (
        str(engine),
        str(engine / "models" / "sam_3d_body"),
        str(engine / "models" / "diffusion_vas"),
    ):
        if path_str not in sys.path:
            sys.path.append(path_str)
    if engine.is_dir():
        os.chdir(str(engine))

    oa = None
    try:
        import scripts.offline_app as oa  # type: ignore

        missing_syms = [
            sym
            for sym in ("OfflineApp", "read_frame_at", "save_mesh_results")
            if not hasattr(oa, sym)
        ]
        if missing_syms:
            checks.append(
                {
                    "name": "offline_app_imports",
                    "ok": False,
                    "detail": f"Missing symbols on scripts.offline_app: {', '.join(missing_syms)}",
                }
            )
        else:
            checks.append(
                {
                    "name": "offline_app_imports",
                    "ok": True,
                    "detail": "OfflineApp, read_frame_at, save_mesh_results present",
                }
            )
    except Exception as exc:
        checks.append({"name": "offline_app_imports", "ok": False, "detail": repr(exc)})

    if oa is not None and hasattr(oa, "OfflineApp"):
        cls = oa.OfflineApp
        missing_methods = [
            m for m in ("on_mask_generation", "on_4d_generation") if not callable(getattr(cls, m, None))
        ]
        checks.append(
            {
                "name": "offline_app_methods",
                "ok": len(missing_methods) == 0,
                "detail": (
                    "on_mask_generation & on_4d_generation callable"
                    if not missing_methods
                    else f"Missing methods: {', '.join(missing_methods)}"
                ),
            }
        )
    else:
        checks.append({"name": "offline_app_methods", "ok": False, "detail": "OfflineApp unavailable"})

    if oa is not None and hasattr(oa, "save_mesh_results"):
        try:
            params = list(inspect.signature(oa.save_mesh_results).parameters.keys())
            ok = params == EXPECTED_SAVE_SIGNATURE
            checks.append(
                {
                    "name": "save_mesh_results_signature",
                    "ok": ok,
                    "detail": f"params={params}" if ok else f"got {params}, expected {EXPECTED_SAVE_SIGNATURE}",
                }
            )
        except Exception as exc:
            checks.append({"name": "save_mesh_results_signature", "ok": False, "detail": repr(exc)})
    else:
        checks.append({"name": "save_mesh_results_signature", "ok": False, "detail": "save_mesh_results missing"})

    if oa is not None and hasattr(oa, "OfflineApp") and hasattr(oa.OfflineApp, "on_4d_generation"):
        try:
            src = inspect.getsource(oa.OfflineApp.on_4d_generation)
            ok = "save_mesh_results(" in src
            checks.append(
                {
                    "name": "on_4d_generation_calls_save_mesh_results",
                    "ok": ok,
                    "detail": "save_mesh_results( call found" if ok else "save_mesh_results( not found in source",
                }
            )
        except Exception as exc:
            checks.append(
                {"name": "on_4d_generation_calls_save_mesh_results", "ok": False, "detail": repr(exc)}
            )
    else:
        checks.append(
            {
                "name": "on_4d_generation_calls_save_mesh_results",
                "ok": False,
                "detail": "OfflineApp.on_4d_generation unavailable",
            }
        )

    estimator_path = engine / "models" / "sam_3d_body" / "sam_3d_body" / "sam_3d_body_estimator.py"
    if estimator_path.is_file():
        est_text = estimator_path.read_text(encoding="utf-8")
        missing_keys = [
            key
            for key in PARAM_KEYS
            if f'"{key}":' not in est_text and f"'{key}':" not in est_text
        ]
        checks.append(
            {
                "name": "estimator_param_keys",
                "ok": len(missing_keys) == 0,
                "detail": (
                    f"All {len(PARAM_KEYS)} PARAM_KEYS found"
                    if not missing_keys
                    else f"Missing keys in sam_3d_body_estimator.py: {', '.join(missing_keys)}"
                ),
            }
        )
    else:
        checks.append(
            {
                "name": "estimator_param_keys",
                "ok": False,
                "detail": f"File not found: {estimator_path}",
            }
        )

    app_path = engine / "app.py"
    if app_path.is_file():
        app_text = app_path.read_text(encoding="utf-8")
        has_init = "def init_runtime(config_path" in app_text
        has_launch = "demo.launch" in app_text
        checks.append(
            {
                "name": "gradio_app_hooks",
                "ok": has_init and has_launch,
                "detail": (
                    "init_runtime(config_path...) and demo.launch found"
                    if (has_init and has_launch)
                    else f"init_runtime={has_init}, demo.launch={has_launch}"
                ),
            }
        )
    else:
        checks.append({"name": "gradio_app_hooks", "ok": False, "detail": f"File not found: {app_path}"})

    try:
        import torch

        if not torch.cuda.is_available():
            checks.append({"name": "cuda_smoke", "ok": False, "detail": "torch.cuda.is_available() is False"})
        else:
            x = torch.randn((64, 64), device="cuda", dtype=torch.float32)
            _ = float((x @ x.T).sum().item())
            torch.cuda.synchronize()
            del x
            torch.cuda.empty_cache()
            checks.append(
                {
                    "name": "cuda_smoke",
                    "ok": True,
                    "detail": f"{torch.cuda.get_device_name(0)}",
                }
            )
    except Exception as exc:
        checks.append({"name": "cuda_smoke", "ok": False, "detail": repr(exc)})

    return {"ok": all(c["ok"] for c in checks), "checks": checks}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify SAM-Body4D upstream Python API contract.")
    ap.add_argument("--engine", required=True)
    args = ap.parse_args(argv)
    report = run_checks(Path(args.engine))
    print(json.dumps(report), flush=True)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
