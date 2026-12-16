"""Windows background host for AI Agent Quotas.

The host is the only process that talks to ``ai_quotas`` (and therefore the
network or local provider credentials).  It watches for Delta and Zed
processes (or an explicit --process list), keeps a single instance per session,
refreshes quotas automatically and on request, and writes a small sanitized
display snapshot for the Explorer DeskBand.

Explorer itself never runs Python or performs network requests.
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
HOST_DIR = Path(__file__).resolve().parent
for _path in (str(REPO_ROOT), str(HOST_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import ai_quotas  # noqa: E402
import win_runtime  # noqa: E402
from quota_snapshot import (  # noqa: E402
    MAX_NOTICE_LEN,
    SNAPSHOT_FILENAME,
    SnapshotStore,
    build_groups,
    clean_text,
    compose_snapshot,
    lowest_percent,
    resolve_data_dir,
    summarize_groups,
)

# Unified with win_runtime.ProcessWatcher's default and CLI help.
DEFAULT_PROCESS_NAMES = win_runtime.DEFAULT_PROCESS_NAMES
MIN_REFRESH_SECONDS = 60
MAX_REFRESH_SECONDS = 86400
DEBOUNCE_SECONDS = 1.5
PROCESS_POLL_SECONDS = 0.5
MAIN_LOOP_WAIT_MS = 250
LOG_MAX_BYTES = 256 * 1024
LOG_FILENAME = "host.log"


def safe_text(value: object, limit: int = 160) -> str:
    """Redacted, control-free, bounded text safe for logs and status lines."""
    return clean_text(value, limit)


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if stream is None or reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def configure_logging(data_dir: Path, *, console: bool = False) -> logging.Logger:
    logger = logging.getLogger("ai_quotas_win")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    log_path = data_dir / LOG_FILENAME
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        if log_path.exists() and log_path.stat().st_size > LOG_MAX_BYTES:
            backup = log_path.with_name(LOG_FILENAME + ".1")
            try:
                if backup.exists():
                    backup.unlink()
                os.replace(log_path, backup)
            except OSError:
                pass
        file_handler = logging.FileHandler(log_path, encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError:
        pass
    if console and sys.stderr is not None:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    return logger


def _null_logger() -> logging.Logger:
    logger = logging.getLogger("ai_quotas_win.null")
    logger.propagate = False
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    return logger


def resolve_refresh_seconds(interval_override: int | None = None) -> int:
    """Resolve the automatic refresh interval, clamped to a safe range."""
    default = float(ai_quotas.DEFAULT_REFRESH_SECONDS)
    value: float
    if interval_override is not None:
        try:
            value = float(interval_override)
        except (TypeError, ValueError):
            value = default
    else:
        try:
            value = float(ai_quotas.load_config().get("refresh_seconds", default))
        except (TypeError, ValueError, AttributeError):
            value = default
    if not math.isfinite(value):
        value = default
    return int(max(MIN_REFRESH_SECONDS, min(MAX_REFRESH_SECONDS, value)))


class QuotaHost:
    """Presence/debounce state machine plus a single serialized refresh worker."""

    def __init__(
        self,
        *,
        store: SnapshotStore,
        collector: Callable[[], Any],
        interval: float,
        debounce: float = DEBOUNCE_SECONDS,
        stale_after_seconds: int | None = None,
        logger: logging.Logger | None = None,
        clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._collector = collector
        self._interval = max(0.0, float(interval))
        self._debounce = max(0.0, float(debounce))
        self._clock = clock
        self._mono = mono_clock
        self._log = logger or _null_logger()
        if stale_after_seconds is None:
            computed = int(self._interval * 2 + 60)
            self._stale_after = max(120, min(86400, computed))
        else:
            self._stale_after = max(1, min(86400, int(stale_after_seconds)))

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._worker: threading.Thread | None = None
        self._stopping = False
        self._visible = False
        self._stop_deadline: float | None = None

        self._groups: list[dict[str, Any]] = []
        self._updated_ms = 0
        self._updated_text = ""
        self._attempt_ms = 0
        self._stale = False
        self._lowest_percent: int | None = None
        self._has_errors = False
        self._notice = ""

        self._pending = False
        self._pending_reason = ""
        self._refreshing = False
        self._next_due: float | None = None

    @property
    def is_visible(self) -> bool:
        with self._lock:
            return self._visible

    def _compose_locked(self) -> dict[str, Any]:
        return compose_snapshot(
            visible=self._visible,
            groups=self._groups,
            updated_ms=self._updated_ms,
            updated_text=self._updated_text,
            attempt_ms=self._attempt_ms,
            stale=self._stale,
            stale_after_seconds=self._stale_after,
            lowest_percent=self._lowest_percent,
            has_errors=self._has_errors,
            notice=self._notice,
        )

    def _write_locked(self) -> dict[str, Any] | None:
        snapshot = self._compose_locked()
        try:
            self._store.write(snapshot)
            return snapshot
        except Exception as exc:
            self._log.warning("snapshot write failed: %s", safe_text(exc, 120))
            return None

    def initialize(self) -> None:
        """Start hidden so a stale file from a crashed host cannot linger."""
        with self._lock:
            self._visible = False
            self._stop_deadline = None
            self._pending = False
            self._pending_reason = ""
            self._next_due = None
            self._groups = []
            self._updated_ms = 0
            self._updated_text = ""
            self._attempt_ms = 0
            self._stale = False
            self._notice = ""
            self._lowest_percent = None
            self._has_errors = False
            self._write_locked()

    def _request_refresh_locked(self, reason: str) -> bool:
        if self._stopping or not self._visible:
            return False
        self._pending = True
        if not self._pending_reason:
            self._pending_reason = reason
        self._cond.notify_all()
        return True

    def request_refresh(self, reason: str = "manual") -> bool:
        """Queue one refresh; ignored while hidden or stopping."""
        with self._cond:
            return self._request_refresh_locked(reason)

    def update_presence(
        self,
        running: bool,
        pids: Sequence[int] = (),
        now_mono: float | None = None,
    ) -> None:
        """Apply a watched-process presence observation with 1.5 s exit debounce."""
        if now_mono is None:
            now_mono = self._mono()
        pid_list = list(pids or ())
        with self._cond:
            if self._stopping:
                return
            if running:
                self._stop_deadline = None
                if not self._visible:
                    self._visible = True
                    self._write_locked()
                    self._log.info(
                        "Watched process detected (%d process(es)); showing quotas",
                        len(pid_list),
                    )
                    self._request_refresh_locked("presence")
                return
            if not self._visible:
                self._stop_deadline = None
                return
            if self._stop_deadline is None:
                self._stop_deadline = now_mono + self._debounce
                self._log.info(
                    "Watched processes not running; waiting %.1fs before hiding",
                    self._debounce,
                )
                return
            if now_mono >= self._stop_deadline:
                self._stop_deadline = None
                self._visible = False
                self._pending = False
                self._pending_reason = ""
                self._next_due = None
                self._write_locked()
                self._log.info("Watched processes not running; hiding quotas")
                self._cond.notify_all()

    def maybe_auto_refresh(self, now_mono: float | None = None) -> bool:
        if now_mono is None:
            now_mono = self._mono()
        with self._cond:
            if (
                self._stopping
                or not self._visible
                or self._pending
                or self._refreshing
            ):
                return False
            if self._next_due is None or now_mono >= self._next_due:
                return self._request_refresh_locked("auto")
            return False

    def start_worker(self) -> None:
        with self._cond:
            if self._worker is not None or self._stopping:
                return
            worker = threading.Thread(
                target=self._worker_loop, name="ai-quotas-refresh", daemon=True
            )
            self._worker = worker
            worker.start()

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._stopping and not (self._pending and self._visible):
                    if self._pending and not self._visible:
                        self._pending = False
                        self._pending_reason = ""
                    self._cond.wait()
                if self._stopping:
                    return
                self._pending = False
                reason = self._pending_reason or "refresh"
                self._pending_reason = ""
            self._perform_refresh(reason)

    def _perform_refresh(self, reason: str = "manual") -> None:
        """Collect once and write a snapshot.  Safe to call directly in tests."""
        with self._lock:
            if self._stopping or not self._visible:
                self._pending = False
                self._pending_reason = ""
                return
            self._pending = False
            self._pending_reason = ""
            self._refreshing = True

        groups: Any = None
        failure: str | None = None
        try:
            groups = self._collector()
        except Exception as exc:
            failure = safe_text(exc, 120) or type(exc).__name__

        now_epoch = float(self._clock())
        now_ms = max(0, int(now_epoch * 1000))
        built_groups: list[dict[str, Any]] | None = None
        summary_lowest: int | None = None
        summary_errors = False
        if failure is None:
            try:
                group_list = list(groups or [])
                now_utc = dt.datetime.fromtimestamp(now_epoch, dt.timezone.utc)
                summary_lowest, summary_errors = summarize_groups(group_list)
                built_groups = build_groups(group_list, now_utc)
            except Exception as exc:
                failure = safe_text(exc, 120) or type(exc).__name__
        try:
            updated_text = dt.datetime.fromtimestamp(now_epoch).strftime("%H:%M:%S")
        except (OSError, OverflowError, ValueError):
            updated_text = ""

        with self._lock:
            self._refreshing = False
            if failure is None and built_groups is not None:
                self._groups = built_groups
                self._updated_ms = now_ms
                self._updated_text = updated_text
                self._attempt_ms = now_ms
                self._stale = False
                self._lowest_percent = summary_lowest
                self._has_errors = summary_errors
                self._notice = ""
                snapshot = self._write_locked()
                low = lowest_percent(snapshot) if snapshot is not None else None
                low_text = "none" if low is None else f"{low}%"
                self._log.info(
                    "refresh ok (%s): lowest=%s state=%s",
                    safe_text(reason, 32),
                    low_text,
                    "visible" if self._visible else "hidden",
                )
            else:
                self._attempt_ms = now_ms
                self._stale = True
                self._notice = clean_text(
                    f"Refresh failed: {failure or 'unknown error'}", MAX_NOTICE_LEN
                )
                self._write_locked()
                self._log.warning(
                    "refresh failed (%s): %s",
                    safe_text(reason, 32),
                    safe_text(failure or "unknown error", 140),
                )
            self._next_due = self._mono() + self._interval
            self._cond.notify_all()

    def shutdown(self) -> None:
        """Hide immediately, wake the worker, then give an in-flight refresh a moment."""
        with self._cond:
            if self._stopping:
                return
            self._stopping = True
            self._visible = False
            self._pending = False
            self._pending_reason = ""
            self._stop_deadline = None
            self._next_due = None
            self._write_locked()
            self._cond.notify_all()
            worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=3.0)
        with self._lock:
            self._write_locked()


def format_status(data_dir: Path, host_running: bool) -> str:
    """Format a safe, read-only status summary (never calls ai_quotas)."""
    lines = [
        f"Host: {'running' if host_running else 'not running'}",
        f"Data dir: {safe_text(data_dir, 260)}",
        f"Snapshot: {safe_text(data_dir / SNAPSHOT_FILENAME, 280)}",
    ]
    snapshot = SnapshotStore(data_dir).read()
    if snapshot is None:
        lines.append("Snapshot state: missing or unreadable")
        return "\n".join(lines)
    low = lowest_percent(snapshot)
    updated = snapshot.get("updated_text")
    if not isinstance(updated, str) or not updated:
        updated = "never"
    lines.append(f"Visible: {'yes' if snapshot.get('visible') else 'no'}")
    lines.append(f"Lowest: {'none' if low is None else str(low) + '%'}")
    lines.append(f"Stale: {'yes' if snapshot.get('stale') else 'no'}")
    lines.append(f"Updated: {clean_text(updated, 32)}")
    groups = snapshot.get("groups")
    lines.append(f"Groups: {len(groups) if isinstance(groups, list) else 0}")
    notice = clean_text(snapshot.get("notice", ""), 160)
    if notice:
        lines.append(f"Notice: {notice}")
    return "\n".join(lines)


def run_host(
    *,
    data_dir: Path,
    interval: int,
    process_names: Sequence[str] = DEFAULT_PROCESS_NAMES,
    watch: bool = True,
    console: bool = False,
) -> int:
    logger = configure_logging(data_dir, console=console)
    try:
        mutex = win_runtime.SingleInstanceMutex()
    except OSError as exc:
        logger.error("host mutex failed: %s", safe_text(exc, 120))
        return 1
    if not mutex.acquired:
        logger.info("another AI Agent Quotas host is already running; exiting")
        mutex.close()
        return 0

    signals: win_runtime.HostSignals | None = None
    host: QuotaHost | None = None
    exit_code = 0
    try:
        signals = win_runtime.HostSignals()
        watcher = win_runtime.ProcessWatcher(process_names)
        store = SnapshotStore(data_dir)
        host = QuotaHost(
            store=store,
            collector=ai_quotas.collect_all,
            interval=interval,
            debounce=DEBOUNCE_SECONDS,
            logger=logger,
        )
        host.initialize()
        host.start_worker()
        logger.info(
            "host started (interval=%ss, watch=%s, processes=%s, data_dir=%s)",
            interval,
            "on" if watch else "off",
            safe_text(",".join(watcher.names), 80),
            safe_text(str(data_dir), 200),
        )

        first = True
        next_poll = 0.0
        last_wall = time.time()
        while True:
            now_mono = time.monotonic()
            now_wall = time.time()
            jumped = (not first) and (now_wall - last_wall > 5.0)
            last_wall = now_wall
            if jumped:
                next_poll = 0.0
            if first or jumped or now_mono >= next_poll:
                if watch:
                    pids = watcher.running_pids()
                    running = bool(pids)
                else:
                    pids = []
                    running = True
                host.update_presence(running, pids, now_mono)
                if jumped and running:
                    host.request_refresh("resume")
                next_poll = now_mono + PROCESS_POLL_SECONDS
                first = False
            host.maybe_auto_refresh(now_mono)

            signal = signals.wait(MAIN_LOOP_WAIT_MS)
            if signal == "stop":
                break
            if signal == "refresh":
                host.request_refresh("deskband")
    except KeyboardInterrupt:
        logger.info("host interrupted")
    except Exception as exc:
        logger.error("host loop failed: %s", safe_text(exc, 140))
        exit_code = 1
    finally:
        if host is not None:
            host.shutdown()
        if signals is not None:
            signals.close()
        mutex.close()
        logger.info("host stopped")
    return exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AI Agent Quotas Windows host and DeskBand display-data writer"
    )
    subcommands = parser.add_subparsers(dest="command")

    host_parser = subcommands.add_parser(
        "host", help="run the single-instance watcher and refresher"
    )
    host_parser.add_argument(
        "--data-dir",
        default=None,
        help="override %%LOCALAPPDATA%%\\ai-agent-quotas (must match the DeskBand)",
    )
    host_parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help="automatic refresh interval in seconds (min 60; default config or 300)",
    )
    host_parser.add_argument(
        "--process",
        action="append",
        dest="processes",
        metavar="IMAGE",
        help="process image to watch (repeatable; replaces default delta-app.exe + zed.exe)",
    )
    host_parser.add_argument(
        "--no-watch",
        action="store_true",
        help="always keep quotas visible without watching Delta or Zed",
    )
    host_parser.add_argument(
        "--console",
        action="store_true",
        help="also write logs to stderr for foreground troubleshooting",
    )

    status_parser = subcommands.add_parser(
        "status", help="print host and snapshot status without collecting"
    )
    status_parser.add_argument("--data-dir", default=None)

    subcommands.add_parser("refresh", help="ask the running host to refresh now")
    subcommands.add_parser("stop", help="ask the running host to stop")
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = build_parser()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args:
        raw_args = ["host"]
    args = parser.parse_args(raw_args)

    if args.command == "host":
        data_dir = resolve_data_dir(args.data_dir)
        interval = resolve_refresh_seconds(args.interval)
        names = tuple(args.processes) if args.processes else DEFAULT_PROCESS_NAMES
        return run_host(
            data_dir=data_dir,
            interval=interval,
            process_names=names,
            watch=not args.no_watch,
            console=args.console,
        )
    if args.command == "status":
        data_dir = resolve_data_dir(args.data_dir)
        print(format_status(data_dir, win_runtime.is_host_running()))
        return 0
    if args.command == "refresh":
        ok = win_runtime.signal_refresh()
        print("refresh requested" if ok else "host is not running")
        return 0 if ok else 1
    if args.command == "stop":
        ok = win_runtime.signal_stop()
        print("stop requested" if ok else "host is not running")
        return 0 if ok else 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
