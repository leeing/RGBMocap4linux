"""Isolated-runtime Gradio launcher wrapper for SAM-Body4D."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

_SELF_DIR = str(Path(__file__).resolve().parent)
sys.path[:] = [p for p in sys.path if p != _SELF_DIR]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Launch SAM-Body4D Gradio UI with an external config file.")
    ap.add_argument("--engine", required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7860)
    args = ap.parse_args(argv)

    engine = Path(args.engine).resolve()
    for path_str in (
        str(engine),
        str(engine / "models" / "sam_3d_body"),
        str(engine / "models" / "diffusion_vas"),
    ):
        if path_str not in sys.path:
            sys.path.append(path_str)
    os.chdir(str(engine))

    import app

    app.init_runtime(str(Path(args.config).resolve()))
    app.demo.launch(server_name=args.host, server_port=int(args.port))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
