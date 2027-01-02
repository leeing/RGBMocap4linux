#!/usr/bin/env python3
"""Headless batch watch-folder queue runner for RGB MoCap Linux.

Watches an inbox directory (default ``<data_root>/uploads/inbox``) for settled
video files, runs reconstruction via ``scripts/run/rgbmocap-cli.sh`` (or a custom
``--runner-cmd`` template without ``shell=True``), retries once automatically
with ``--resource-mode low_vram`` on CUDA OOM failures, persists queue state
atomically for the File Bridge UI, and optionally emits webhook notifications
and an explicit ``--on-idle-cmd`` hook.

Uses only the Python 3.10+ standard library.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"})
RESOURCE_MODES = ("auto", "low_vram", "throughput", "low_memory")
LOW_MEMORY_MODES = frozenset({"low_vram", "low_memory"})
CORRECTION_PRESETS = ("weak", "normal", "strong")
WEBHOOK_FORMATS = ("generic", "discord", "slack", "feishu")
OOM_RE = re.compile(
    r"CUDA out of memory|OutOfMemoryError|CUBLAS_STATUS_ALLOC_FAILED|cuDNN error",
    re.IGNORECASE,
)
OUTPUT_TAIL_LIMIT = 4096
WEBHOOK_TIMEOUT_SECONDS = 10.0
MAX_JOBS_HISTORY = 500
_PLACEHOLDER_RE = re.compile(r"\{(video|out_dir|stem|fbx|bvh|blend|resource_mode|model)\}")


def default_data_root() -> Path:
    """Return ``$RGB_MOCAP_DATA`` if set and non-empty, else repository root."""
    env_root = os.environ.get("RGB_MOCAP_DATA", "").strip()
    if env_root:
        return Path(env_root)
    return ROOT


def is_oom_error(output: str) -> bool:
    """Return True if combined subprocess output contains a CUDA OOM marker."""
    return bool(OOM_RE.search(output))


def validate_webhook_url(url: str | None) -> str | None:
    """Allow only ``http://`` or ``https://`` webhook URLs without control chars."""
    if url is None:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Invalid --webhook-url: contains control characters.")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("Invalid --webhook-url: only http:// and https:// URLs are allowed.")
    return cleaned


def parse_runner_template(raw_cmd: str) -> list[str]:
    """Parse ``--runner-cmd`` as a JSON argv array or ``shlex.split`` string."""
    stripped = raw_cmd.strip()
    if not stripped:
        raise ValueError("--runner-cmd must not be empty.")
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in --runner-cmd: {exc}") from exc
        if not isinstance(parsed, list) or not parsed or not all(
            isinstance(item, str) for item in parsed
        ):
            raise ValueError("--runner-cmd JSON must be a non-empty list of strings.")
        return list(parsed)
    try:
        tokens = shlex.split(stripped)
    except ValueError as exc:
        raise ValueError(f"Invalid shell quoting in --runner-cmd: {exc}") from exc
    if not tokens:
        raise ValueError("--runner-cmd must not be empty.")
    return tokens


def render_runner_cmd(template: list[str], values: dict[str, str]) -> list[str]:
    """Substitute known ``{key}`` placeholders per argv token without shell evaluation."""
    return [
        _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], token)
        for token in template
    ]


def build_default_cli_cmd(
    cli_bin: str,
    *,
    video: Path,
    model: str,
    resource_mode: str,
    moving_camera: bool,
    correct_contacts: bool,
    correction_preset: str,
    export_fbx: bool,
    export_bvh: bool,
    export_blend: bool,
    fbx_path: Path,
    bvh_path: Path,
    blend_path: Path,
) -> list[str]:
    """Build argv for ``scripts/run/rgbmocap-cli.sh run ...``."""
    cmd = [
        cli_bin,
        "run",
        "--video",
        str(video),
        "--model",
        model,
        "--resource-mode",
        resource_mode,
    ]
    if moving_camera:
        cmd.append("--moving-camera")
    if correct_contacts:
        cmd.extend(["--correct-contacts", "--correction-preset", correction_preset])
    if export_fbx:
        cmd.extend(["--export-fbx", str(fbx_path)])
    if export_bvh:
        cmd.extend(["--export-bvh", str(bvh_path)])
    if export_blend:
        cmd.extend(["--export-blend", str(blend_path)])
    return cmd


def _compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _summarize_jobs(jobs: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"pending": 0, "running": 0, "completed": 0, "failed": 0}
    for job in jobs:
        status = str(job.get("status", ""))
        if status in counts:
            counts[status] += 1
    return counts


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    raw = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _load_state(state_file: Path) -> tuple[list[dict[str, Any]], bool]:
    """Load persisted jobs and reset stale ``running`` entries to ``pending``."""
    if not state_file.is_file():
        return [], False
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        sys.stderr.write(
            f"[watch-queue] Warning: failed to read state file {state_file}: {exc}; starting fresh.\n"
        )
        sys.stderr.flush()
        return [], False
    if not isinstance(raw, dict):
        return [], False
    raw_jobs = raw.get("jobs", [])
    if not isinstance(raw_jobs, list):
        return [], False
    jobs: list[dict[str, Any]] = []
    recovered = False
    for item in raw_jobs:
        if not isinstance(item, dict):
            continue
        job = dict(item)
        if job.get("status") == "running":
            job["status"] = "pending"
            job["error"] = "Recovered from interrupted run"
            recovered = True
        jobs.append(job)
    return jobs, recovered


def _format_webhook_message(event: str, payload: dict[str, Any]) -> str:
    job = payload.get("job")
    if event == "job_completed" and isinstance(job, dict):
        retry_note = " (retried with low_vram)" if job.get("retried_low_vram") else ""
        return (
            f"[RGB MoCap] Job completed: {job.get('rel_path', '?')} "
            f"(model={job.get('model', '?')}, resource_mode={job.get('resource_mode', '?')})"
            f"{retry_note}"
        )
    if event == "job_failed" and isinstance(job, dict):
        err = job.get("error") or f"exit code {job.get('returncode')}"
        return (
            f"[RGB MoCap] Job failed: {job.get('rel_path', '?')} "
            f"(model={job.get('model', '?')}): {err}"
        )
    summary = payload.get("summary") or {}
    return (
        f"[RGB MoCap] Watch queue idle "
        f"(completed={summary.get('completed', 0)}, failed={summary.get('failed', 0)}, "
        f"pending={summary.get('pending', 0)})"
    )


def build_webhook_payload(
    webhook_format: str,
    event: str,
    *,
    summary: dict[str, int],
    job: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build webhook JSON payload for ``generic``, ``discord``, ``slack``, or ``feishu``."""
    base: dict[str, Any] = {
        "event": event,
        "timestamp": time.time(),
        "summary": dict(summary),
    }
    if job is not None:
        base["job"] = {
            "id": job.get("id"),
            "rel_path": job.get("rel_path"),
            "status": job.get("status"),
            "model": job.get("model"),
            "resource_mode": job.get("resource_mode"),
            "retried_low_vram": bool(job.get("retried_low_vram")),
            "attempts": job.get("attempts", 0),
            "returncode": job.get("returncode"),
            "out_dir": job.get("out_dir"),
            "error": job.get("error"),
        }
    message = _format_webhook_message(event, base)
    base["message"] = message

    if webhook_format == "discord":
        return {"content": message}
    if webhook_format == "slack":
        return {"text": message}
    if webhook_format == "feishu":
        return {"msg_type": "text", "content": {"text": message}}
    return base


def send_webhook(
    url: str | None,
    webhook_format: str,
    event: str,
    *,
    summary: dict[str, int],
    job: dict[str, Any] | None = None,
) -> bool:
    """Send a JSON webhook POST; log a non-fatal warning on failure."""
    if not url:
        return False
    payload = build_webhook_payload(webhook_format, event, summary=summary, job=job)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=WEBHOOK_TIMEOUT_SECONDS) as resp:
            resp.read(1024)
        return True
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        sys.stderr.write(f"[watch-queue] Warning: webhook POST ({event}) failed: {exc}\n")
        sys.stderr.flush()
        return False


def _is_ignored_path(rel_path: Path) -> bool:
    for part in rel_path.parts:
        if part.startswith(".") or part.lower().startswith(".partial."):
            return True
    return rel_path.suffix.lower() not in VIDEO_EXTS


class WatchQueueRunner:
    """Stateful batch watch-folder processor."""

    def __init__(self, args: argparse.Namespace) -> None:
        data_root = Path(args.data_root).expanduser().resolve(strict=False)
        self.data_root = data_root
        self.inbox = (
            Path(args.inbox).expanduser().resolve(strict=False)
            if args.inbox
            else data_root / "uploads" / "inbox"
        )
        self.out_dir = (
            Path(args.out_dir).expanduser().resolve(strict=False)
            if args.out_dir
            else data_root / "exports" / "batch"
        )
        self.state_file = (
            Path(args.state_file).expanduser().resolve(strict=False)
            if args.state_file
            else data_root / "cache" / "watch_queue_state.json"
        )
        self.cli_bin = args.cli_bin or str(ROOT / "scripts" / "run" / "rgbmocap-cli.sh")
        self.model = args.model
        self.moving_camera = bool(args.moving_camera)
        self.correct_contacts = bool(args.correct_contacts)
        self.correction_preset = args.correction_preset
        self.export_fbx = bool(args.export_fbx)
        self.export_bvh = bool(args.export_bvh)
        self.export_blend = bool(args.export_blend)
        self.resource_mode = args.resource_mode
        self.runner_template = (
            parse_runner_template(args.runner_cmd) if args.runner_cmd else None
        )
        self.settle_seconds = float(args.settle_seconds)
        self.hash_dedup = bool(args.hash_dedup)
        self.reprocess = bool(args.reprocess)
        self.poll_interval = float(args.poll_interval)
        self.idle_exit_seconds = (
            float(args.idle_exit_seconds) if args.idle_exit_seconds is not None else None
        )
        self.webhook_url = validate_webhook_url(args.webhook_url)
        self.webhook_format = args.webhook_format
        self.on_idle_argv = (
            parse_runner_template(args.on_idle_cmd) if args.on_idle_cmd else None
        )
        self.job_timeout = float(args.job_timeout) if args.job_timeout is not None else None
        self.dry_run = bool(args.dry_run)

        self.inbox.mkdir(parents=True, exist_ok=True)
        self.out_dir.mkdir(parents=True, exist_ok=True)

        self.jobs, recovered = _load_state(self.state_file)
        self._jobs_by_fp: dict[str, dict[str, Any]] = {}
        self._completed_hashes: set[str] = set()
        self._reprocess_seen_fps: set[str] = set()
        for job in self.jobs:
            fp = job.get("fingerprint")
            if isinstance(fp, str) and fp:
                self._jobs_by_fp[fp] = job
            if job.get("status") == "completed" and isinstance(job.get("sha256"), str):
                self._completed_hashes.add(job["sha256"])

        self._seen_stats: dict[str, tuple[int, int, float]] = {}
        self._stop_event = threading.Event()
        self._status = "starting"
        self._jobs_run_in_cycle = 0
        self._jobs_completed_in_cycle = 0
        self._last_activity_mono = time.monotonic()

        if recovered or not self.state_file.exists():
            self._persist_state()

    def request_stop(self) -> None:
        self._stop_event.set()

    def _persist_state(self) -> None:
        if len(self.jobs) > MAX_JOBS_HISTORY:
            # Preserve all active/pending jobs while trimming oldest finished entries.
            active = [j for j in self.jobs if j.get("status") in ("pending", "running")]
            finished = [j for j in self.jobs if j.get("status") not in ("pending", "running")]
            keep_finished = max(0, MAX_JOBS_HISTORY - len(active))
            self.jobs = finished[-keep_finished:] + active if keep_finished else active
            self._jobs_by_fp = {
                str(j["fingerprint"]): j
                for j in self.jobs
                if isinstance(j.get("fingerprint"), str)
            }
        payload = {
            "version": 1,
            "updated_at": time.time(),
            "pid": os.getpid(),
            "status": self._status,
            "inbox": str(self.inbox),
            "out_dir": str(self.out_dir),
            "model": self.model,
            "resource_mode": self.resource_mode,
            "summary": _summarize_jobs(self.jobs),
            "jobs": self.jobs,
        }
        _atomic_write_json(self.state_file, payload)

    def _scan_settled_candidates(self, *, once_mode: bool) -> list[tuple[Path, str, os.stat_result]]:
        candidates: list[tuple[Path, str, os.stat_result]] = []
        now_mono = time.monotonic()
        current_rels: set[str] = set()
        inbox_resolved = self.inbox.resolve(strict=False)

        for dirpath, dirnames, filenames in os.walk(self.inbox, followlinks=False):
            dp = Path(dirpath)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not d.startswith(".")
                and not d.lower().startswith(".partial.")
                and not (dp / d).is_symlink()
            )
            for fname in sorted(filenames):
                full = dp / fname
                try:
                    rel = full.relative_to(self.inbox)
                except ValueError:
                    continue
                if _is_ignored_path(rel):
                    continue
                if full.is_symlink():
                    continue
                try:
                    resolved = full.resolve(strict=True)
                    if not resolved.is_relative_to(inbox_resolved):
                        continue
                    st = resolved.stat()
                except OSError:
                    continue
                if not os.path.isfile(resolved):
                    continue
                rel_posix = rel.as_posix()
                current_rels.add(rel_posix)
                candidates.append((resolved, rel_posix, st))

        # Forget entries removed from disk.
        for missing in list(self._seen_stats):
            if missing not in current_rels:
                del self._seen_stats[missing]

        if self.settle_seconds <= 0:
            return candidates

        settled: list[tuple[Path, str, os.stat_result]] = []
        unsettled: list[tuple[Path, str, tuple[int, int]]] = []
        for resolved, rel_posix, st in candidates:
            sig = (int(st.st_size), int(st.st_mtime_ns))
            prev = self._seen_stats.get(rel_posix)
            if prev is None or prev[:2] != sig:
                self._seen_stats[rel_posix] = (sig[0], sig[1], now_mono)
                unsettled.append((resolved, rel_posix, sig))
            elif (now_mono - prev[2]) >= self.settle_seconds:
                settled.append((resolved, rel_posix, st))
            else:
                unsettled.append((resolved, rel_posix, sig))

        if once_mode and unsettled and not self._stop_event.is_set():
            self._stop_event.wait(self.settle_seconds)
            if self._stop_event.is_set():
                return settled
            recheck_mono = time.monotonic()
            for resolved, rel_posix, sig in unsettled:
                try:
                    st2 = resolved.stat()
                except OSError:
                    continue
                sig2 = (int(st2.st_size), int(st2.st_mtime_ns))
                if sig2 == sig:
                    self._seen_stats[rel_posix] = (sig2[0], sig2[1], recheck_mono)
                    settled.append((resolved, rel_posix, st2))
                else:
                    self._seen_stats[rel_posix] = (sig2[0], sig2[1], recheck_mono)

        settled.sort(key=lambda item: item[1])
        return settled

    def _enqueue_candidates(self, candidates: list[tuple[Path, str, os.stat_result]]) -> int:
        added = 0
        changed = False
        for resolved, rel_posix, st in candidates:
            fp = f"{rel_posix}|{int(st.st_size)}|{int(st.st_mtime_ns)}"
            if self.reprocess and fp in self._reprocess_seen_fps:
                continue

            existing = self._jobs_by_fp.get(fp)
            if existing is not None:
                if existing.get("status") == "completed" and not self.reprocess:
                    continue
                if existing.get("status") in ("pending", "running"):
                    continue
                if existing.get("status") == "failed" and not self.reprocess:
                    continue

            file_hash: str | None = None
            if self.hash_dedup:
                try:
                    file_hash = _compute_sha256(resolved)
                except OSError:
                    continue
                if not self.reprocess and file_hash in self._completed_hashes:
                    continue

            rel_obj = Path(rel_posix)
            job_out_dir = self.out_dir / rel_obj.with_suffix("")
            stem = rel_obj.stem
            if existing is not None and not self.reprocess:
                job = existing
                job["status"] = "pending"
            else:
                job = {
                    "id": secrets.token_hex(8),
                    "fingerprint": fp,
                    "rel_path": rel_posix,
                    "video": str(resolved),
                    "size": int(st.st_size),
                    "mtime_ns": int(st.st_mtime_ns),
                    "sha256": file_hash,
                    "status": "pending",
                    "model": self.model,
                    "resource_mode": self.resource_mode,
                    "retried_low_vram": False,
                    "attempts": 0,
                    "out_dir": str(job_out_dir),
                    "outputs": {
                        "fbx": str(job_out_dir / f"{stem}.fbx"),
                        "bvh": str(job_out_dir / f"{stem}.bvh"),
                        "blend": str(job_out_dir / f"{stem}.blend"),
                    },
                    "returncode": None,
                    "error": None,
                    "stdout_tail": "",
                    "stderr_tail": "",
                    "queued_at": time.time(),
                    "started_at": None,
                    "finished_at": None,
                }
                self.jobs.append(job)
                self._jobs_by_fp[fp] = job
            if self.reprocess:
                self._reprocess_seen_fps.add(fp)
            added += 1
            changed = True

        if changed:
            self._persist_state()
        return added

    def _build_command(self, job: dict[str, Any], resource_mode: str) -> list[str]:
        video = Path(job["video"])
        job_out_dir = Path(job["out_dir"])
        outputs = job["outputs"]
        fbx_path = Path(outputs["fbx"])
        bvh_path = Path(outputs["bvh"])
        blend_path = Path(outputs["blend"])
        if self.runner_template is not None:
            values = {
                "video": str(video),
                "out_dir": str(job_out_dir),
                "stem": video.stem,
                "fbx": str(fbx_path),
                "bvh": str(bvh_path),
                "blend": str(blend_path),
                "resource_mode": resource_mode,
                "model": str(job.get("model") or self.model),
            }
            return render_runner_cmd(self.runner_template, values)
        return build_default_cli_cmd(
            self.cli_bin,
            video=video,
            model=str(job.get("model") or self.model),
            resource_mode=resource_mode,
            moving_camera=self.moving_camera,
            correct_contacts=self.correct_contacts,
            correction_preset=self.correction_preset,
            export_fbx=self.export_fbx,
            export_bvh=self.export_bvh,
            export_blend=self.export_blend,
            fbx_path=fbx_path,
            bvh_path=bvh_path,
            blend_path=blend_path,
        )

    def _run_subprocess(self, cmd: list[str]) -> tuple[int | None, str, str, str | None]:
        if self.dry_run:
            sys.stderr.write(f"[watch-queue] DRY-RUN: {cmd}\n")
            sys.stderr.flush()
            return 0, "[dry-run]", "", None
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                shell=False,
                timeout=self.job_timeout,
                errors="replace",
            )
            return int(proc.returncode), proc.stdout or "", proc.stderr or "", None
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return None, out, err, f"Timed out after {self.job_timeout}s"
        except OSError as exc:
            return None, "", str(exc), f"Failed to execute runner: {exc}"

    def _process_job(self, job: dict[str, Any]) -> bool:
        video_path = Path(job["video"])
        if not video_path.is_file():
            job["status"] = "failed"
            job["error"] = f"Video file missing: {video_path}"
            job["finished_at"] = time.time()
            self._persist_state()
            send_webhook(
                self.webhook_url,
                self.webhook_format,
                "job_failed",
                summary=_summarize_jobs(self.jobs),
                job=job,
            )
            self._jobs_run_in_cycle += 1
            return False

        Path(job["out_dir"]).mkdir(parents=True, exist_ok=True)
        initial_mode = self.resource_mode
        job["status"] = "running"
        job["model"] = self.model
        job["resource_mode"] = initial_mode
        job["retried_low_vram"] = False
        job["attempts"] = 1
        job["error"] = None
        job["started_at"] = time.time()
        job["finished_at"] = None
        self._status = "running"
        self._persist_state()

        cmd = self._build_command(job, initial_mode)
        rc, out, err, exec_err = self._run_subprocess(cmd)

        combined = f"{out}\n{err}"
        if (
            rc != 0
            and exec_err is None
            and initial_mode not in LOW_MEMORY_MODES
            and is_oom_error(combined)
            and not self._stop_event.is_set()
        ):
            sys.stderr.write(
                f"[watch-queue] CUDA OOM detected for {job['rel_path']}; retrying once with low_vram.\n"
            )
            sys.stderr.flush()
            job["retried_low_vram"] = True
            job["attempts"] = 2
            job["resource_mode"] = "low_vram"
            job["stdout_tail"] = out[-OUTPUT_TAIL_LIMIT:]
            job["stderr_tail"] = err[-OUTPUT_TAIL_LIMIT:]
            self._persist_state()

            retry_cmd = self._build_command(job, "low_vram")
            rc, out, err, exec_err = self._run_subprocess(retry_cmd)

        job["returncode"] = rc
        job["stdout_tail"] = out[-OUTPUT_TAIL_LIMIT:]
        job["stderr_tail"] = err[-OUTPUT_TAIL_LIMIT:]
        job["finished_at"] = time.time()
        self._last_activity_mono = time.monotonic()
        self._jobs_run_in_cycle += 1

        if rc == 0 and exec_err is None:
            job["status"] = "completed"
            job["error"] = None
            if isinstance(job.get("sha256"), str) and job["sha256"]:
                self._completed_hashes.add(job["sha256"])
            self._jobs_completed_in_cycle += 1
            self._persist_state()
            send_webhook(
                self.webhook_url,
                self.webhook_format,
                "job_completed",
                summary=_summarize_jobs(self.jobs),
                job=job,
            )
            return True

        job["status"] = "failed"
        job["error"] = exec_err or f"Runner exited with status {rc}"
        self._persist_state()
        send_webhook(
            self.webhook_url,
            self.webhook_format,
            "job_failed",
            summary=_summarize_jobs(self.jobs),
            job=job,
        )
        return False

    def _run_on_idle_hook(self) -> None:
        if not self.on_idle_argv:
            return
        sys.stderr.write(f"[watch-queue] Running --on-idle-cmd: {self.on_idle_argv}\n")
        sys.stderr.flush()
        try:
            proc = subprocess.run(
                self.on_idle_argv,
                capture_output=True,
                text=True,
                check=False,
                shell=False,
                errors="replace",
            )
            if proc.returncode != 0:
                sys.stderr.write(
                    f"[watch-queue] Warning: --on-idle-cmd exited with {proc.returncode}: "
                    f"{(proc.stderr or '')[-512:]}\n"
                )
                sys.stderr.flush()
        except OSError as exc:
            sys.stderr.write(f"[watch-queue] Warning: --on-idle-cmd failed: {exc}\n")
            sys.stderr.flush()

    def _handle_idle_transition(self) -> None:
        if self._jobs_run_in_cycle <= 0:
            return
        completed_count = self._jobs_completed_in_cycle
        self._jobs_run_in_cycle = 0
        self._jobs_completed_in_cycle = 0
        self._status = "idle"
        self._persist_state()
        send_webhook(
            self.webhook_url,
            self.webhook_format,
            "batch_idle",
            summary=_summarize_jobs(self.jobs),
        )
        if completed_count >= 1:
            self._run_on_idle_hook()

    def run_once(self) -> int:
        """Scan settled files once, execute all pending jobs, and return exit code."""
        self._status = "scanning"
        self._persist_state()
        candidates = self._scan_settled_candidates(once_mode=True)
        self._enqueue_candidates(candidates)

        pending = [j for j in self.jobs if j.get("status") == "pending"]
        failures = 0
        for job in pending:
            if self._stop_event.is_set():
                break
            if not self._process_job(job):
                failures += 1

        self._handle_idle_transition()
        self._status = "stopped" if self._stop_event.is_set() else "idle"
        self._persist_state()
        return 1 if failures > 0 else 0

    def run_forever(self) -> int:
        """Continuously watch inbox until signaled or ``--idle-exit-seconds`` expires."""
        self._status = "watching"
        self._persist_state()
        self._last_activity_mono = time.monotonic()

        while not self._stop_event.is_set():
            candidates = self._scan_settled_candidates(once_mode=False)
            self._enqueue_candidates(candidates)

            pending = [j for j in self.jobs if j.get("status") == "pending"]
            if pending:
                for job in pending:
                    if self._stop_event.is_set():
                        break
                    self._process_job(job)
                if not self._stop_event.is_set():
                    self._handle_idle_transition()
                continue

            if self._status != "idle":
                self._status = "idle"
                self._persist_state()

            if (
                self.idle_exit_seconds is not None
                and (time.monotonic() - self._last_activity_mono) >= self.idle_exit_seconds
            ):
                sys.stderr.write(
                    f"[watch-queue] Idle timeout ({self.idle_exit_seconds}s) reached; exiting.\n"
                )
                sys.stderr.flush()
                break

            self._stop_event.wait(self.poll_interval)

        self._status = "stopped"
        self._persist_state()
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Batch watch-folder queue runner for RGB MoCap Linux."
    )
    parser.add_argument(
        "--data-root",
        default=str(default_data_root()),
        help="Data root containing uploads/inbox, exports/batch, and cache/ "
        "(default: $RGB_MOCAP_DATA or repo root).",
    )
    parser.add_argument(
        "--inbox",
        default=None,
        help="Watch inbox directory (default: <data-root>/uploads/inbox).",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Batch export directory (default: <data-root>/exports/batch).",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help="Atomic queue state JSON path (default: <data-root>/cache/watch_queue_state.json).",
    )
    parser.add_argument(
        "--cli-bin",
        default=None,
        help="Path to scripts/run/rgbmocap-cli.sh (default: <repo>/scripts/run/rgbmocap-cli.sh).",
    )
    parser.add_argument(
        "--model",
        default="flowhmr",
        help="Reconstruction model passed to CLI (default: flowhmr).",
    )
    parser.add_argument(
        "--moving-camera",
        action="store_true",
        help="Pass --moving-camera to scripts/run/rgbmocap-cli.sh.",
    )
    parser.add_argument(
        "--correct-contacts",
        action="store_true",
        help="Pass --correct-contacts to scripts/run/rgbmocap-cli.sh.",
    )
    parser.add_argument(
        "--correction-preset",
        choices=CORRECTION_PRESETS,
        default="normal",
        help="Preset passed with --correct-contacts (default: normal).",
    )
    parser.add_argument(
        "--export-fbx",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Export FBX output (default: enabled; use --no-export-fbx to disable).",
    )
    parser.add_argument(
        "--export-bvh",
        action="store_true",
        help="Export BVH output.",
    )
    parser.add_argument(
        "--export-blend",
        action="store_true",
        help="Export Blender .blend output.",
    )
    parser.add_argument(
        "--resource-mode",
        choices=RESOURCE_MODES,
        default="auto",
        help="Initial GPU/RAM resource mode (default: auto).",
    )
    parser.add_argument(
        "--runner-cmd",
        default=None,
        help="Custom command template (JSON array or shlex string; no shell=True). "
        "Supports {video}, {out_dir}, {stem}, {fbx}, {bvh}, {blend}, {resource_mode}, {model}.",
    )
    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=2.0,
        help="Required stability window before queuing a file (default: 2.0; 0 allowed).",
    )
    parser.add_argument(
        "--hash-dedup",
        action="store_true",
        help="Also deduplicate completed files by SHA-256 content digest.",
    )
    parser.add_argument(
        "--reprocess",
        action="store_true",
        help="Re-run videos even if already marked completed in state.",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=5.0,
        help="Polling interval in seconds for daemon mode (default: 5.0).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process all settled files once and exit (0 if no failures, else 1).",
    )
    parser.add_argument(
        "--idle-exit-seconds",
        type=float,
        default=None,
        help="Optional auto-exit after N continuous idle seconds.",
    )
    parser.add_argument(
        "--webhook-url",
        default=os.environ.get("WATCH_WEBHOOK_URL") or None,
        help="Optional HTTP/HTTPS webhook URL (default: $WATCH_WEBHOOK_URL).",
    )
    parser.add_argument(
        "--webhook-format",
        choices=WEBHOOK_FORMATS,
        default=os.environ.get("WATCH_WEBHOOK_FORMAT") or "generic",
        help="Webhook payload format (default: generic or $WATCH_WEBHOOK_FORMAT).",
    )
    parser.add_argument(
        "--on-idle-cmd",
        default=None,
        help="Optional command (parsed with shlex.split, no shell=True) executed after >=1 "
        "completed job when queue returns to idle.",
    )
    parser.add_argument(
        "--job-timeout",
        type=float,
        default=None,
        help="Optional per-job timeout in seconds.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print commands without executing subprocesses.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.settle_seconds < 0:
        parser.error("--settle-seconds must be >= 0.")
    if args.poll_interval <= 0:
        parser.error("--poll-interval must be > 0.")
    if args.idle_exit_seconds is not None and args.idle_exit_seconds < 0:
        parser.error("--idle-exit-seconds must be >= 0.")
    if args.job_timeout is not None and args.job_timeout <= 0:
        parser.error("--job-timeout must be > 0.")

    try:
        runner = WatchQueueRunner(args)
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1

    def _handle_stop(_signum: int, _frame: Any) -> None:
        runner.request_stop()

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    sys.stderr.write(
        f"[watch-queue] Watching {runner.inbox} -> {runner.out_dir} "
        f"(state={runner.state_file}, model={runner.model}, resource_mode={runner.resource_mode})\n"
    )
    sys.stderr.flush()

    if args.once:
        return runner.run_once()
    return runner.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
