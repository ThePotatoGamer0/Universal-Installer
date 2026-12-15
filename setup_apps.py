import base64
import ctypes
import fnmatch
import hashlib
import html
import http.server
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import winreg
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Generic, Iterator, TypeVar

# Set this to your raw GitHub manifest URL once hosted, e.g.:
# "https://raw.githubusercontent.com/<username>/<repo>/main/apps.json"
MANIFEST_URL = "https://raw.githubusercontent.com/ThePotatoGamer0/Universal-Installer/refs/heads/main/apps.json"

# Optional: Set explicitly if setup_apps.py is hosted in a different location.
# If left empty, it automatically derives from MANIFEST_URL by replacing
# "/apps.json" with "/setup_apps.py".
SCRIPT_URL = "https://raw.githubusercontent.com/ThePotatoGamer0/Universal-Installer/refs/heads/main/setup_apps.py"

USER_AGENT = "PortableAppSetup/13.0"
MAX_PARALLEL_INSTALLS = 4

CONTEXT_MENU_SCOPES = {
    "files": (r"Software\Classes\*\shell", '"%1"'),
    "directories": (r"Software\Classes\Directory\shell", '"%1"'),
    "background": (r"Software\Classes\Directory\Background\shell", '"%V"'),
}

VALID_ARCHIVE_TYPES = {"zip", "7z", "file"}
STARTUP_SHORTCUT_NAME = "PortableAppsUpdater.lnk"

# Fixed 8-character status badges and animation frames
BADGE_OK = "[ DONE ]"    # 8 chars
BADGE_FAIL = "[ FAIL ]"  # 8 chars
BADGE_SKIP = "[ SKIP ]"  # 8 chars
BADGE_WAIT = "[ WAIT ]"  # 8 chars

SPINNER_FRAMES = [
    "[   ...]",  # 8 chars
    "[  ... ]",  # 8 chars
    "[ ...  ]",  # 8 chars
    "[...   ]",  # 8 chars
    "[ ...  ]",  # 8 chars
    "[  ... ]",  # 8 chars
]

# Shared resource locks for concurrent worker threads
_SEVEN_ZIP_LOCK = threading.Lock()
_PATH_LOCK = threading.Lock()
_LOG_LOCK = threading.Lock()
_CANCEL_EVENT = threading.Event()

T = TypeVar("T")


class AbortInstallation(Exception):
    """Raised when the user chooses to stop the setup process entirely."""


class ManifestValidationError(Exception):
    """Raised when apps.json has invalid structure or missing required fields."""


class OutcomeStatus(Enum):
    OK = "ok"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(frozen=True)
class StepOutcome(Generic[T]):
    status: OutcomeStatus
    value: T | None = None
    error: str | None = None

    @property
    def is_ok(self) -> bool:
        return self.status == OutcomeStatus.OK


@dataclass
class AppInstallReport:
    app_id: str
    app_name: str
    status: OutcomeStatus
    detail: str
    failed_step: str = ""
    next_step: str = ""


@dataclass
class UpdateCheckResult:
    candidates: list[dict] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)


def enable_windows_ansi() -> bool:
    """Enables VT100/ANSI escape processing on Windows consoles for multi-row TUI rendering."""
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        if handle in (0, -1):
            return False
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        if not (mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING):
            if not kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING):
                return False
        return True
    except Exception:
        return False


def get_effective_script_url() -> str:
    if SCRIPT_URL.strip():
        return SCRIPT_URL.strip()
    m_url = MANIFEST_URL.strip()
    if m_url.endswith("/apps.json"):
        return m_url[: -len("/apps.json")] + "/setup_apps.py"
    return ""


def has_console_window() -> bool:
    """Returns True if the current process has an attached Windows console window."""
    if os.name != "nt":
        return True
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        return bool(hwnd) and sys.stdout is not None
    except Exception:
        return sys.stdout is not None


def can_prompt_user() -> bool:
    """Returns True when stdin/stdout are attached to an interactive terminal.

    Avoids relying on GetConsoleWindow(), which can report no window under
    newer terminal hosts (e.g. Windows Terminal/ConPTY) even though prompts work.
    """
    if sys.stdin is None or sys.stdout is None:
        return False
    try:
        return bool(sys.stdin.isatty())
    except Exception:
        return False


def ensure_valid_stdio() -> None:
    """Prevents print/stdout crashes when running windowless under pythonw.exe."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def safe_input(prompt: str, default: str = "") -> str:
    """Reads user input safely; returns `default` if running non-interactively or on EOF."""
    if not can_prompt_user():
        return default
    try:
        return input(prompt)
    except EOFError:
        return default


def get_python_executables() -> tuple[Path, Path]:
    """
    Returns (console_python_exe, windowless_pythonw_exe).
    Falls back to sys.executable if a sibling binary is not present.
    """
    current_exe = Path(sys.executable).resolve()
    exe_dir = current_exe.parent
    name_lower = current_exe.name.lower()

    if name_lower == "pythonw.exe":
        py_console = exe_dir / "python.exe"
        return (py_console if py_console.exists() else current_exe), current_exe

    py_windowless = exe_dir / "pythonw.exe"
    return current_exe, (py_windowless if py_windowless.exists() else current_exe)


def compute_script_sha256(raw_bytes: bytes) -> str:
    """
    Computes a SHA-256 digest after normalizing CRLF/LF line endings so Windows
    checkouts and raw GitHub downloads produce identical hashes.
    """
    normalized = raw_bytes.replace(b"\r\n", b"\n")
    return hashlib.sha256(normalized).hexdigest()


def compute_json_sha256(data: Any) -> str:
    """Returns a deterministic SHA-256 hex digest of any JSON-serializable object."""
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def format_aligned_row(left_text: str, badge: str, preferred_width: int = 72) -> str:
    """
    Formats a single console line with left-aligned text and a right-aligned 8-char badge,
    clamped below terminal width so lines never wrap. The left text is guaranteed
    to be no longer than the available target width, keeping the badge aligned.
    """
    term_cols = shutil.get_terminal_size((88, 24)).columns
    max_text_width = max(24, term_cols - len(badge) - 2)
    target_width = max(len(badge) + 4, min(preferred_width, max_text_width))

    if len(left_text) > target_width:
        if target_width >= 4:
            left_text = left_text[: target_width - 4] + "... "
        else:
            left_text = left_text[:target_width]
    padding = " " * max(0, target_width - len(left_text))
    return f"{left_text}{padding}{badge}"


class StepSpinner:
    """Single-row animated loader for global pre/post tasks (manifest fetch, uninstall, etc.)."""

    def __init__(self, label: str, width: int = 72):
        self.base_label = label
        self.detail = ""
        self.width = width
        self.final_badge: str | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._frame_idx = 0
        self._is_tty = bool(sys.stdout and hasattr(sys.stdout, "isatty") and sys.stdout.isatty())

    def set_detail(self, detail: str) -> None:
        with self._lock:
            self.detail = detail

    def set_badge(self, badge: str) -> None:
        with self._lock:
            self.final_badge = badge

    def _render(self, badge: str) -> str:
        with self._lock:
            text = f"  {self.base_label}"
            if self.detail:
                text += f" ({self.detail})"
        return "\r" + format_aligned_row(text, badge, self.width)

    def _animate(self) -> None:
        while not self._stop_event.is_set():
            frame = SPINNER_FRAMES[self._frame_idx % len(SPINNER_FRAMES)]
            self._frame_idx += 1
            sys.stdout.write(self._render(frame))
            sys.stdout.flush()
            self._stop_event.wait(0.14)

    def __enter__(self) -> "StepSpinner":
        if self._is_tty:
            self._thread = threading.Thread(target=self._animate, daemon=True)
            self._thread.start()
        else:
            sys.stdout.write(f"  {self.base_label}...\n")
            sys.stdout.flush()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self._stop_event.set()
        if self._thread:
            self._thread.join()

        if exc_type:
            badge = BADGE_FAIL
        else:
            badge = self.final_badge or BADGE_OK

        if self._is_tty:
            sys.stdout.write(self._render(badge) + "\n")
        else:
            sys.stdout.write(f"  {self.base_label} {badge}\n")
        sys.stdout.flush()
        return False


class ProgressSink:
    """Minimal interface shared by StepSpinner and MultiInstallBoard rows."""

    def set_detail(self, detail: str) -> None:
        raise NotImplementedError


@dataclass
class _BoardRowState:
    app_id: str
    app_name: str
    step_label: str = "Queued"
    detail: str = ""
    status: str = "waiting"  # "running" | "waiting" | "done" | "skip" | "fail"


class MultiInstallBoard:
    """
    Live multi-row terminal dashboard for parallel app installations.
    Renders one persistent line per app with an 8-char status indicator
    ([  ... ], [ WAIT ], [ DONE ], [ SKIP ], [ FAIL ]).
    """

    def __init__(self, apps: list[dict], width: int = 76):
        self.width = width
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._frame_idx = 0
        self._rows: list[_BoardRowState] = [
            _BoardRowState(app_id=app["id"], app_name=app["name"]) for app in apps
        ]
        self._index_by_id: dict[str, int] = {
            app["id"]: idx for idx, app in enumerate(apps)
        }
        is_tty = bool(sys.stdout and hasattr(sys.stdout, "isatty") and sys.stdout.isatty())
        self._ansi_enabled = is_tty and enable_windows_ansi()
        self._lines_drawn = 0

    def _format_row(self, row: _BoardRowState, spinner_frame: str) -> str:
        badge = {
            "running": spinner_frame,
            "waiting": BADGE_WAIT,
            "done": BADGE_OK,
            "skip": BADGE_SKIP,
            "fail": BADGE_FAIL,
        }.get(row.status, spinner_frame)

        left = f"  [{row.app_name}] {row.step_label}"
        if row.detail:
            left += f" ({row.detail})"
        return format_aligned_row(left, badge, self.width)

    def _draw_all_locked(self) -> None:
        if not self._ansi_enabled or not self._rows:
            return
        frame = SPINNER_FRAMES[self._frame_idx % len(SPINNER_FRAMES)]
        self._frame_idx += 1

        out_chunks: list[str] = []
        if self._lines_drawn > 0:
            out_chunks.append(f"\033[{self._lines_drawn}A")

        for row in self._rows:
            line = self._format_row(row, frame)
            out_chunks.append(f"\r\033[2K{line}\n")

        sys.stdout.write("".join(out_chunks))
        sys.stdout.flush()
        self._lines_drawn = len(self._rows)

    def _animate(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                self._draw_all_locked()
            self._stop_event.wait(0.14)

    def start(self) -> None:
        if not self._rows:
            return
        if self._ansi_enabled:
            with self._lock:
                self._draw_all_locked()
            self._thread = threading.Thread(target=self._animate, daemon=True)
            self._thread.start()
        else:
            for row in self._rows:
                sys.stdout.write(f"  [{row.app_name}] Queued...\n")
            sys.stdout.flush()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join()
        if self._ansi_enabled:
            with self._lock:
                self._draw_all_locked()

    def update_row(
        self,
        app_id: str,
        *,
        step_label: str | None = None,
        detail: str | None = None,
        status: str | None = None,
        log_line_on_fallback: bool = False,
    ) -> None:
        idx = self._index_by_id.get(app_id)
        if idx is None:
            return
        with self._lock:
            row = self._rows[idx]
            if step_label is not None:
                row.step_label = step_label
            if detail is not None:
                row.detail = detail
            if status is not None:
                row.status = status

            if not self._ansi_enabled and log_line_on_fallback:
                line = self._format_row(row, SPINNER_FRAMES[0])
                sys.stdout.write(line + "\n")
                sys.stdout.flush()


class AppRowReporter(ProgressSink):
    """Per-app progress handle passed into worker steps and contended lock helpers."""

    def __init__(self, board: MultiInstallBoard, app_id: str):
        self._board = board
        self._app_id = app_id
        self._active_step = "Starting"
        self._active_detail = ""
        self._observers: list[ProgressSink] = []

    def attach_observer(self, observer: ProgressSink) -> None:
        """Adds a second progress sink, e.g. the web page, alongside the board."""
        self._observers.append(observer)

    def _mirror(self, step_label: str, detail: str) -> None:
        for observer in self._observers:
            try:
                observer.set_detail(f"{step_label}: {detail}" if detail else step_label)
            except Exception:
                pass

    def start_step(self, step_label: str, detail: str = "") -> None:
        self._active_step = step_label
        self._active_detail = detail
        self._board.update_row(
            self._app_id,
            step_label=step_label,
            detail=detail,
            status="running",
        )
        self._mirror(step_label, detail)

    def set_detail(self, detail: str) -> None:
        self._active_detail = detail
        self._board.update_row(self._app_id, detail=detail)
        self._mirror(self._active_step, detail)

    def set_waiting(self, wait_reason: str) -> None:
        self._board.update_row(
            self._app_id,
            step_label=wait_reason,
            detail="",
            status="waiting",
            log_line_on_fallback=True,
        )
        self._mirror(wait_reason, "")

    def resume_running(self) -> None:
        self._board.update_row(
            self._app_id,
            step_label=self._active_step,
            detail=self._active_detail,
            status="running",
        )
        self._mirror(self._active_step, self._active_detail)

    def finish_ok(self, detail: str = "Installed") -> None:
        self._board.update_row(
            self._app_id,
            step_label="Completed",
            detail=detail,
            status="done",
            log_line_on_fallback=True,
        )
        self._mirror("Completed", detail)

    def finish_skipped(self, reason: str) -> None:
        self._board.update_row(
            self._app_id,
            step_label="Skipped",
            detail=reason,
            status="skip",
            log_line_on_fallback=True,
        )
        self._mirror("Skipped", reason)

    def finish_failed(self, failed_step: str, reason: str) -> None:
        self._board.update_row(
            self._app_id,
            step_label=f"Failed: {failed_step}",
            detail=reason,
            status="fail",
            log_line_on_fallback=True,
        )
        self._mirror(f"Failed: {failed_step}", reason)


@contextmanager
def acquire_with_wait(
    lock: threading.Lock,
    reporter: AppRowReporter | None,
    wait_reason: str,
) -> Iterator[None]:
    """
    Acquires `lock` without blocking if available; if another thread holds it,
    switches the caller's dashboard row to [ WAIT ] until the lock is released.
    """
    acquired = lock.acquire(blocking=False)
    if not acquired:
        if reporter is not None:
            reporter.set_waiting(wait_reason)
        lock.acquire(blocking=True)
        if reporter is not None:
            reporter.resume_running()
    try:
        yield
    finally:
        lock.release()


def run_step(
    label: str,
    action: Callable[[StepSpinner], T],
    allow_skip: bool = True,
) -> StepOutcome[T]:
    """
    Runs a single interactive step (used outside parallel batches).
    On failure, offers [R]etry, [C]ontinue, or [S]top in interactive console mode.
    """
    while True:
        try:
            with StepSpinner(label) as step:
                result = action(step)
            return StepOutcome(status=OutcomeStatus.OK, value=result)
        except AbortInstallation:
            raise
        except KeyboardInterrupt:
            raise AbortInstallation("Operation interrupted by user (Ctrl+C).")
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            print(f"\n  ERROR during '{label}':")
            print(f"    {err_msg}\n")

            if not can_prompt_user():
                return StepOutcome(status=OutcomeStatus.FAILED, error=err_msg)

            while True:
                if allow_skip:
                    prompt = "  Choose action: [R]etry, [C]ontinue without it, or [S]top entirely? (r/c/s): "
                else:
                    prompt = "  Choose action: [R]etry or [S]top entirely? (r/s): "

                choice = safe_input(prompt, default="s").strip().lower()
                if choice in ("r", "retry"):
                    print()
                    break
                if allow_skip and choice in ("c", "continue"):
                    print(f"  Skipping '{label}' and continuing...\n")
                    return StepOutcome(status=OutcomeStatus.SKIPPED, error=err_msg)
                if choice in ("s", "stop"):
                    raise AbortInstallation(f"Stopped by user after failure in '{label}'.")
                print("  Please enter R, C, or S." if allow_skip else "  Please enter R or S.")


def make_sandbox_temp_dir(base_install_dir: Path, prefix: str = "work_") -> Path:
    """Creates a temporary directory strictly inside ~/Documents/Apps/.tmp."""
    tmp_root = base_install_dir / ".tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    work_dir = tmp_root / f"{prefix}{uuid.uuid4().hex[:8]}"
    work_dir.mkdir(parents=True, exist_ok=True)
    return work_dir


def cleanup_sandbox_temp_dir(work_dir: Path, base_install_dir: Path) -> None:
    """Removes a staging folder and cleans up .tmp if no staging folders remain."""
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)
    tmp_root = base_install_dir / ".tmp"
    if tmp_root.exists():
        try:
            if not any(tmp_root.iterdir()):
                tmp_root.rmdir()
        except OSError:
            pass


def format_timestamp_local(iso_str: str | None) -> str:
    """Formats an ISO-8601 timestamp into the user's local readable date and time."""
    if not iso_str:
        return "Unknown time"
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone()
        return local_dt.strftime("%Y-%m-%d at %H:%M:%S (%Z)")
    except Exception:
        return iso_str


def _default_log_structure() -> dict:
    return {
        "last_run": None,
        "manifest_hash": None,
        "startup_shortcut": None,
        # Anything that must live outside the Apps folder (Start menu, Desktop,
        # Startup, registry) is recorded here so all data is accounted for.
        "external_paths": {
            "start_menu_dir": None,
            "desktop_dir": None,
            "startup_dir": None,
            "registry_root": r"HKEY_CURRENT_USER",
        },
        "apps": {},
    }


def _load_install_log_unlocked(base_install_dir: Path) -> dict:
    log_path = base_install_dir / "install_log.json"
    if not log_path.exists():
        return _default_log_structure()

    try:
        raw = json.loads(log_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Root JSON value is not an object.")
        raw.setdefault("last_run", None)
        raw.setdefault("manifest_hash", None)
        raw.setdefault("startup_shortcut", None)
        defaults = _default_log_structure()
        if not isinstance(raw.get("external_paths"), dict):
            raw["external_paths"] = dict(defaults["external_paths"])
        else:
            for key, val in defaults["external_paths"].items():
                raw["external_paths"].setdefault(key, val)
        if not isinstance(raw.get("apps"), dict):
            raw["apps"] = {}
        return raw
    except Exception as exc:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = base_install_dir / f"install_log.json.corrupt.{stamp}.bak"
        try:
            shutil.copy2(log_path, backup_path)
            print(
                f"  [!] Warning: install_log.json was unreadable ({exc}). "
                f"Backed up to {backup_path.name}."
            )
        except OSError:
            print(f"  [!] Warning: install_log.json was unreadable ({exc}).")
        return _default_log_structure()


def _save_install_log_unlocked(base_install_dir: Path, log_data: dict) -> None:
    base_install_dir.mkdir(parents=True, exist_ok=True)
    log_path = base_install_dir / "install_log.json"
    tmp_path = base_install_dir / f".install_log_{uuid.uuid4().hex[:8]}.tmp"
    payload = json.dumps(log_data, indent=2)
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, log_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def load_install_log(base_install_dir: Path, reporter: AppRowReporter | None = None) -> dict:
    with acquire_with_wait(_LOG_LOCK, reporter, "Waiting for install_log.json..."):
        return _load_install_log_unlocked(base_install_dir)


def save_install_log(
    base_install_dir: Path,
    log_data: dict,
    reporter: AppRowReporter | None = None,
) -> None:
    with acquire_with_wait(_LOG_LOCK, reporter, "Waiting for install_log.json..."):
        _save_install_log_unlocked(base_install_dir, log_data)


def update_run_metadata(base_install_dir: Path, manifest_hash: str) -> None:
    with _LOG_LOCK:
        log_data = _load_install_log_unlocked(base_install_dir)
        log_data["last_run"] = datetime.now(timezone.utc).isoformat()
        log_data["manifest_hash"] = manifest_hash
        _save_install_log_unlocked(base_install_dir, log_data)


def record_external_paths(
    base_install_dir: Path,
    start_menu_dir: Path | None = None,
    desktop_dir: Path | None = None,
    startup_dir: Path | None = None,
) -> None:
    """
    Records the directories (outside the Apps folder) that the installer may
    write to, so every piece of data the tool touches is accounted for in
    install_log.json. Only non-None values are updated.
    """
    with _LOG_LOCK:
        log_data = _load_install_log_unlocked(base_install_dir)
        ext = log_data.setdefault("external_paths", {})
        if start_menu_dir is not None:
            ext["start_menu_dir"] = str(start_menu_dir)
        if desktop_dir is not None:
            ext["desktop_dir"] = str(desktop_dir)
        if startup_dir is not None:
            ext["startup_dir"] = str(startup_dir)
        _save_install_log_unlocked(base_install_dir, log_data)


def is_active_interpreter(app_dir: Path) -> bool:
    """
    True when `app_dir` is the folder the currently-running Python lives in
    (i.e. the portable Python that is executing this script). Such an app
    cannot be safely uninstalled or replaced mid-run.
    """
    try:
        exe_parent = Path(sys.executable).resolve().parent
    except Exception:
        return False
    try:
        return exe_parent == Path(app_dir).resolve() and (exe_parent / "python.exe").exists()
    except Exception:
        return False


def register_portable_interpreter(
    base_install_dir: Path,
    manifest: dict,
    manifest_hash: str,
) -> None:
    """
    When this script is running under a portable Python that the one-click
    launcher unpacked into <Apps>\\python, record a normal install receipt for
    it so the manifest's 'python' entry shows as [INSTALLED] and can be
    uninstalled/updated like any other app.

    Does nothing when running under a system Python outside the Apps folder,
    or when a receipt already exists.
    """
    apps_by_id = {a.get("id"): a for a in manifest.get("apps", [])}
    py_app = apps_by_id.get("python")
    if not py_app:
        return

    try:
        exe = Path(sys.executable).resolve()
    except Exception:
        return
    py_dir = (base_install_dir / "python").resolve()

    # Only self-register when the interpreter lives in <Apps>\python.
    if py_dir not in exe.parents:
        return

    log_data = load_install_log(base_install_dir)
    if "python" in log_data.get("apps", {}):
        return

    record_app_log(
        base_install_dir,
        manifest_hash,
        "python",
        py_app.get("name", "Python (portable)"),
        compute_json_sha256(py_app),
        exe.name,
        py_dir,
        [],
        [],
        [],
    )


def record_app_log(
    base_install_dir: Path,
    manifest_hash: str,
    app_id: str,
    app_name: str,
    app_config_hash: str,
    asset_filename: str,
    app_dir: Path,
    external_files: list[str],
    path_entries: list[str],
    registry_keys: list[str],
    reporter: AppRowReporter | None = None,
) -> None:
    with acquire_with_wait(_LOG_LOCK, reporter, "Waiting for install_log.json..."):
        log_data = _load_install_log_unlocked(base_install_dir)
        now_iso = datetime.now(timezone.utc).isoformat()
        existing = log_data.setdefault("apps", {}).get(app_id, {})

        merged_files = sorted(set(existing.get("external_files", [])) | set(external_files))
        merged_paths = sorted(set(existing.get("path_entries", [])) | set(path_entries))
        merged_reg = sorted(set(existing.get("registry_keys", [])) | set(registry_keys))

        log_data["last_run"] = now_iso
        log_data["manifest_hash"] = manifest_hash
        log_data["apps"][app_id] = {
            "name": app_name,
            "config_hash": app_config_hash,
            "asset_filename": asset_filename,
            "app_dir": str(app_dir),
            "updated_at": now_iso,
            "external_files": merged_files,
            "path_entries": merged_paths,
            "registry_keys": merged_reg,
        }
        _save_install_log_unlocked(base_install_dir, log_data)


def detect_previous_run(base_install_dir: Path) -> tuple[bool, str | None, str | None, dict]:
    """
    Checks whether setup_apps.py has already run in base_install_dir.
    Returns (has_run, last_run_iso, stored_manifest_hash, logged_apps_dict).
    """
    log_path = base_install_dir / "install_log.json"
    if log_path.exists():
        log_data = load_install_log(base_install_dir)
        last_run = log_data.get("last_run")
        stored_hash = log_data.get("manifest_hash")
        logged_apps = log_data.get("apps", {})

        if not last_run and logged_apps:
            timestamps = [a.get("updated_at") for a in logged_apps.values() if a.get("updated_at")]
            if timestamps:
                last_run = max(timestamps)
        if not last_run:
            mtime = datetime.fromtimestamp(log_path.stat().st_mtime, tz=timezone.utc)
            last_run = mtime.isoformat()

        return True, last_run, stored_hash, logged_apps

    if base_install_dir.exists():
        existing_dirs = [
            p for p in base_install_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        ]
        if existing_dirs:
            latest_mtime = max(p.stat().st_mtime for p in existing_dirs)
            fallback_iso = datetime.fromtimestamp(latest_mtime, tz=timezone.utc).isoformat()
            return True, fallback_iso, None, {}

    return False, None, None, {}


def resolve_default_base_install_dir() -> Path:
    """
    Reads install_dir from local apps.json if present so self-updates know where
    .updater lives before downloading a remote manifest.
    """
    local_manifest = Path(__file__).resolve().parent / "apps.json"
    if local_manifest.exists():
        try:
            data = json.loads(local_manifest.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("install_dir"):
                return Path(os.path.expanduser(str(data["install_dir"]))).resolve()
        except Exception:
            pass
    return Path(os.path.expanduser("~/Documents/Apps")).resolve()


def get_appdata_dir() -> Path:
    """Returns %APPDATA%, falling back to the standard user-profile location."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata)
    return Path(os.path.expanduser(r"~\AppData\Roaming"))


def get_startup_shortcut_path() -> Path:
    startup_dir = get_appdata_dir() / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return (startup_dir / STARTUP_SHORTCUT_NAME).resolve()


def is_startup_updater_enabled(base_install_dir: Path) -> bool:
    lnk_path = get_startup_shortcut_path()
    updater_script = base_install_dir / ".updater" / "setup_apps.py"
    return lnk_path.exists() and updater_script.exists()


def sync_updater_bundle(base_install_dir: Path) -> Path:
    """Copies setup_apps.py (and local apps.json if present) into ~/Documents/Apps/.updater."""
    updater_dir = (base_install_dir / ".updater").resolve()
    updater_dir.mkdir(parents=True, exist_ok=True)

    current_script = Path(__file__).resolve()
    dest_script = (updater_dir / "setup_apps.py").resolve()
    if current_script != dest_script:
        shutil.copy2(current_script, dest_script)

    local_manifest = current_script.parent / "apps.json"
    dest_manifest = (updater_dir / "apps.json").resolve()
    if local_manifest.exists() and local_manifest.resolve() != dest_manifest:
        shutil.copy2(local_manifest, dest_manifest)

    return dest_script


def write_startup_shortcut(base_install_dir: Path, dest_script: Path) -> Path:
    """Writes the silent startup shortcut pointing to pythonw.exe."""
    lnk_path = get_startup_shortcut_path()
    py_console, py_windowless = get_python_executables()
    icon_location = f"{py_console},0"
    create_windows_shortcut(
        lnk_path=lnk_path,
        target_path=py_windowless,
        icon_location=icon_location,
        args=f'"{dest_script}" --check-updates',
        working_dir=dest_script.parent,
        via_cmd=False,
        window_style=7,
    )
    return lnk_path


def enable_startup_updater(base_install_dir: Path) -> bool:
    def step_enable(step: StepSpinner) -> None:
        step.set_detail(".updater/setup_apps.py")
        dest_script = sync_updater_bundle(base_install_dir)
        lnk_path = write_startup_shortcut(base_install_dir, dest_script)

        log_data = load_install_log(base_install_dir)
        log_data["startup_shortcut"] = str(lnk_path)
        log_data.setdefault("external_paths", {})["startup_dir"] = str(lnk_path.parent)
        save_install_log(base_install_dir, log_data)
        step.set_detail(STARTUP_SHORTCUT_NAME)

    outcome = run_step("Enabling silent startup update check...", step_enable)
    return outcome.is_ok


def disable_startup_updater(base_install_dir: Path) -> bool:
    def step_disable(step: StepSpinner) -> None:
        lnk_path = get_startup_shortcut_path()
        if lnk_path.exists():
            lnk_path.unlink()

        log_data = load_install_log(base_install_dir)
        logged_lnk = log_data.get("startup_shortcut")
        if logged_lnk and Path(logged_lnk).exists():
            Path(logged_lnk).unlink()

        updater_dir = base_install_dir / ".updater"
        if updater_dir.exists():
            shutil.rmtree(updater_dir, ignore_errors=True)

        log_data["startup_shortcut"] = None
        save_install_log(base_install_dir, log_data)
        step.set_detail("removed")

    outcome = run_step("Disabling startup update check...", step_disable)
    return outcome.is_ok


def _build_request(url: str, accept: str | None = None) -> urllib.request.Request:
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and ("api.github.com" in url or "github.com" in url):
        headers["Authorization"] = f"Bearer {token.strip()}"
    return urllib.request.Request(url, headers=headers)


def fetch_json(url: str) -> Any:
    req = _build_request(url, accept="application/vnd.github+json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_text(url: str) -> tuple[str, str]:
    req = _build_request(url, accept="text/html,application/xhtml+xml")
    with urllib.request.urlopen(req, timeout=30) as resp:
        final_url = resp.geturl()
        charset = resp.headers.get_content_charset() or "utf-8"
        return final_url, resp.read().decode(charset, errors="replace")


def fetch_bytes(url: str) -> bytes:
    req = _build_request(url)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def check_and_perform_self_update(raw_args: list[str]) -> None:
    """
    First-step integrity check against GitHub:
    1. Compares the running setup_apps.py SHA-256 against the remote script.
    2. If identical (or unconfigured), returns immediately.
    3. If unreachable, logs an informative offline notice (in console mode) and continues.
    4. If different, warns that the latest manifest may not be compatible with
       the current script and asks whether to update.
    5. On confirmation, downloads the latest setup_apps.py (and syncs local apps.json)
       into .updater, runs it, and exits this process.
    """
    if "--skip-self-update" in {a.lower() for a in raw_args}:
        return

    script_url = get_effective_script_url()
    if not script_url:
        return

    current_script = Path(__file__).resolve()
    try:
        local_bytes = current_script.read_bytes()
    except OSError as exc:
        if has_console_window():
            print(f"  [!] Warning: Could not read local script for hash check ({exc}).")
        return

    try:
        remote_bytes = fetch_bytes(script_url)
    except Exception as exc:
        if has_console_window():
            print(f"  [i] Skipping script self-update check (GitHub unreachable: {type(exc).__name__}).")
        return

    local_hash = compute_script_sha256(local_bytes)
    remote_hash = compute_script_sha256(remote_bytes)

    if local_hash == remote_hash:
        return

    if not has_console_window():
        py_console, _ = get_python_executables()
        creation_flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
        subprocess.Popen(
            [str(py_console), str(current_script), *raw_args],
            cwd=str(current_script.parent),
            creationflags=creation_flags,
        )
        sys.exit(0)

    print("\n============================================================")
    print("  [!] SCRIPT UPDATE AVAILABLE")
    print("      Your local setup_apps.py hash does not match GitHub.")
    print(f"      Local : {local_hash[:16]}...")
    print(f"      GitHub: {remote_hash[:16]}...")
    print("      Warning: The latest manifest may not be compatible with")
    print("      your current script version.")
    print("============================================================")

    while True:
        choice = safe_input("\nDo you wish to update setup_apps.py now? (y/n): ", default="n").strip().lower()
        if choice in ("y", "yes"):
            break
        if choice in ("n", "no"):
            print("  Continuing with current script version...\n")
            return
        print("  Please enter Y or N.")

    base_install_dir = resolve_default_base_install_dir()
    updater_dir = (base_install_dir / ".updater").resolve()
    updater_dir.mkdir(parents=True, exist_ok=True)
    dest_script = (updater_dir / "setup_apps.py").resolve()
    tmp_script = (updater_dir / f"setup_apps_{uuid.uuid4().hex[:8]}.tmp").resolve()

    def step_self_update(step: StepSpinner) -> Path:
        step.set_detail("validating syntax & saving")
        source_text = remote_bytes.decode("utf-8")
        compile(source_text, str(dest_script), "exec")
        tmp_script.write_bytes(remote_bytes)
        os.replace(tmp_script, dest_script)

        local_manifest = current_script.parent / "apps.json"
        dest_manifest = (updater_dir / "apps.json").resolve()
        if local_manifest.exists() and local_manifest.resolve() != dest_manifest:
            shutil.copy2(local_manifest, dest_manifest)

        if get_startup_shortcut_path().exists():
            write_startup_shortcut(base_install_dir, dest_script)

        step.set_detail(".updater/setup_apps.py")
        return dest_script

    try:
        outcome = run_step("Downloading latest setup_apps.py...", step_self_update)
    finally:
        if tmp_script.exists():
            try:
                tmp_script.unlink()
            except OSError:
                pass

    if not outcome.is_ok or not outcome.value:
        print("  Could not complete script self-update. Continuing with current script...\n")
        return

    updated_path = outcome.value
    print("  Launching updated script and closing old instance...\n")
    py_console, _ = get_python_executables()
    forward_args = [a for a in raw_args if a.lower() != "--skip-self-update"] + ["--skip-self-update"]
    subprocess.Popen(
        [str(py_console), str(updated_path), *forward_args],
        cwd=str(updated_path.parent),
    )
    sys.exit(0)


def validate_manifest(manifest: Any) -> dict:
    """
    Validates manifest structure upfront so malformed entries produce clear,
    actionable errors instead of mid-installation crashes.
    """
    if not isinstance(manifest, dict):
        raise ManifestValidationError("Manifest root must be a JSON object.")

    apps = manifest.get("apps")
    if not isinstance(apps, list) or not apps:
        raise ManifestValidationError("Manifest 'apps' must be a non-empty list.")

    seen_ids: set[str] = set()
    for idx, app in enumerate(apps):
        if not isinstance(app, dict):
            raise ManifestValidationError(f"apps[{idx}] must be a JSON object.")

        app_id = app.get("id")
        app_name = app.get("name")
        if not app_id or not isinstance(app_id, str):
            raise ManifestValidationError(f"apps[{idx}] is missing a valid string 'id'.")
        if not re.match(r"^[a-zA-Z0-9._-]+$", app_id):
            raise ManifestValidationError(
                f"App '{app_id}' has invalid characters in 'id' (use letters, digits, '.', '_', '-')."
            )
        if app_id in seen_ids:
            raise ManifestValidationError(f"Duplicate app 'id' found in manifest: '{app_id}'.")
        seen_ids.add(app_id)

        if not app_name or not isinstance(app_name, str):
            raise ManifestValidationError(f"App '{app_id}' is missing a valid string 'name'.")

        archive_type = str(app.get("archive_type", "zip")).lower()
        if archive_type not in VALID_ARCHIVE_TYPES:
            raise ManifestValidationError(
                f"App '{app_id}' has unsupported archive_type '{archive_type}'. "
                f"Expected one of: {sorted(VALID_ARCHIVE_TYPES)}."
            )

        has_url = bool(app.get("url"))
        has_repo = bool(app.get("github_repo"))
        has_listing = bool(app.get("listing_url"))
        regex_pattern = app.get("asset_regex") or app.get("asset_match")
        if not has_url and not has_listing and not (has_repo and regex_pattern):
            raise ManifestValidationError(
                f"App '{app_id}' must define 'url', 'listing_url', or both 'github_repo' and 'asset_regex'."
            )
        if has_listing and not regex_pattern:
            raise ManifestValidationError(
                f"App '{app_id}' uses 'listing_url' and must also define 'asset_regex'."
            )
        if app.get("version_json_path") and not app.get("version_url"):
            raise ManifestValidationError(
                f"App '{app_id}' sets 'version_json_path' without 'version_url'."
            )
        if app.get("version_url"):
            template = str(app.get("url") or app.get("listing_url") or "")
            if "{version}" not in template:
                raise ManifestValidationError(
                    f"App '{app_id}' sets 'version_url' but neither 'url' nor 'listing_url' "
                    f"contains a '{{version}}' placeholder."
                )

        for regex_key in ("asset_regex", "asset_match", "asset_exclude_regex"):
            pat = app.get(regex_key)
            if pat:
                try:
                    re.compile(pat)
                except re.error as exc:
                    raise ManifestValidationError(
                        f"App '{app_id}' has invalid regex in '{regex_key}': {exc}"
                    ) from exc

        # archive_type 'file' installs a single download, so it must know the
        # filename to deploy it under.
        if archive_type == "file" and not (app.get("target_filename") or app.get("target_exe")):
            if not app.get("download_filename"):
                raise ManifestValidationError(
                    f"App '{app_id}' uses archive_type 'file' and needs a 'target_filename' "
                    f"(or 'download_filename')."
                )

        # extract_include only applies to 7z extraction.
        if app.get("extract_include") and archive_type != "7z":
            raise ManifestValidationError(
                f"App '{app_id}' sets 'extract_include' but archive_type is '{archive_type}' "
                f"(only '7z' supports it)."
            )

        # Optional checksum(s): allow a single hex digest or a dict of
        # {asset_suffix: sha256}. Validate shape but don't require it.
        checksum = app.get("sha256")
        if checksum is not None:
            if isinstance(checksum, str):
                if not re.fullmatch(r"[a-fA-F0-9]{64}", checksum):
                    raise ManifestValidationError(
                        f"App '{app_id}' has an invalid 'sha256' (expected 64 hex chars)."
                    )
            elif isinstance(checksum, dict):
                for key, val in checksum.items():
                    if not isinstance(val, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", val):
                        raise ManifestValidationError(
                            f"App '{app_id}' has an invalid 'sha256' digest for '{key}'."
                        )
            else:
                raise ManifestValidationError(
                    f"App '{app_id}' 'sha256' must be a hex string or an object."
                )

    return manifest


def load_manifest() -> dict:
    local_manifest = Path(__file__).resolve().parent / "apps.json"
    raw_manifest: Any = None

    if MANIFEST_URL.strip():
        try:
            with StepSpinner("Fetching remote manifest...") as step:
                raw_manifest = fetch_json(MANIFEST_URL.strip())
                step.set_detail("GitHub")
        except Exception as exc:
            print(f"  Warning: Could not fetch remote manifest ({exc}). Falling back to local file.")

    if raw_manifest is None:
        if not local_manifest.exists():
            raise FileNotFoundError(
                "No remote MANIFEST_URL configured (or fetch failed) and no local apps.json found."
            )
        with StepSpinner("Loading local manifest...") as step:
            step.set_detail(local_manifest.name)
            try:
                raw_manifest = json.loads(local_manifest.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ManifestValidationError(f"Invalid JSON in {local_manifest.name}: {exc}") from exc

    return validate_manifest(raw_manifest)


def resolve_github_asset_via_web(
    repo: str,
    compiled_re: re.Pattern[str],
    compiled_ex: re.Pattern[str] | None,
    include_prereleases: bool = False,
) -> tuple[str, str]:
    candidate_links: list[str] = []

    if include_prereleases:
        releases_url = f"https://github.com/{repo}/releases"
        _, page_html = fetch_text(releases_url)

        tag_matches = re.findall(r'href="/[^"]+/releases/tag/([^"?#]+)"', page_html)
        seen_tags: list[str] = []
        for t in tag_matches:
            t_clean = html.unescape(t)
            if t_clean not in seen_tags:
                seen_tags.append(t_clean)

        for tag_name in seen_tags[:5]:
            expanded_url = f"https://github.com/{repo}/releases/expanded_assets/{tag_name}"
            _, assets_html = fetch_text(expanded_url)
            candidate_links.extend(re.findall(r'href="(/[^"]+/releases/download/[^"]+)"', assets_html))
            if candidate_links:
                break

        if not candidate_links:
            candidate_links.extend(re.findall(r'href="(/[^"]+/releases/download/[^"]+)"', page_html))
    else:
        latest_url = f"https://github.com/{repo}/releases/latest"
        final_url, page_html = fetch_text(latest_url)

        tag_match = re.search(r"/releases/tag/([^/?#]+)", final_url)
        if tag_match:
            tag_name = tag_match.group(1)
            expanded_url = f"https://github.com/{repo}/releases/expanded_assets/{tag_name}"
            _, assets_html = fetch_text(expanded_url)
            candidate_links.extend(re.findall(r'href="(/[^"]+/releases/download/[^"]+)"', assets_html))

        if not candidate_links:
            candidate_links.extend(re.findall(r'href="(/[^"]+/releases/download/[^"]+)"', page_html))

    seen: set[str] = set()
    available_names: list[str] = []
    for rel_href in candidate_links:
        clean_href = html.unescape(rel_href)
        if clean_href in seen:
            continue
        seen.add(clean_href)

        filename = urllib.request.unquote(clean_href.rsplit("/", 1)[-1])
        available_names.append(filename)
        if compiled_ex and compiled_ex.search(filename):
            continue
        if compiled_re.search(filename):
            return f"https://github.com{clean_href}", filename

    release_kind = "releases (including pre-releases)" if include_prereleases else "latest release"
    available_str = ", ".join(available_names) if available_names else "none"
    raise RuntimeError(
        f"No asset matching '{compiled_re.pattern}' found in {release_kind} of {repo}. "
        f"Available assets: [{available_str}]"
    )


def resolve_github_asset_via_api(
    repo: str,
    compiled_re: re.Pattern[str],
    compiled_ex: re.Pattern[str] | None,
    include_prereleases: bool = False,
) -> tuple[str, str]:
    if include_prereleases:
        api_url = f"https://api.github.com/repos/{repo}/releases?per_page=10"
        releases = fetch_json(api_url)
        valid_releases = [r for r in releases if not r.get("draft")]
    else:
        api_url = f"https://api.github.com/repos/{repo}/releases/latest"
        valid_releases = [fetch_json(api_url)]

    available_names: list[str] = []
    for release_data in valid_releases:
        for asset in release_data.get("assets", []):
            name = asset.get("name", "")
            available_names.append(name)
            if compiled_ex and compiled_ex.search(name):
                continue
            if compiled_re.search(name):
                return asset["browser_download_url"], name

    release_kind = "releases (including pre-releases)" if include_prereleases else "latest release"
    available_str = ", ".join(available_names) if available_names else "none"
    raise RuntimeError(
        f"No asset matching '{compiled_re.pattern}' found in {release_kind} of {repo}. "
        f"Available assets: [{available_str}]"
    )


def resolve_github_asset(
    repo: str,
    regex_pattern: str,
    exclude_pattern: str | None = None,
    include_prereleases: bool = False,
) -> tuple[str, str]:
    compiled_re = re.compile(regex_pattern)
    compiled_ex = re.compile(exclude_pattern) if exclude_pattern else None

    try:
        return resolve_github_asset_via_web(repo, compiled_re, compiled_ex, include_prereleases)
    except Exception as web_exc:
        try:
            return resolve_github_asset_via_api(repo, compiled_re, compiled_ex, include_prereleases)
        except Exception as api_exc:
            raise RuntimeError(f"Web resolver failed ({web_exc}); API fallback failed ({api_exc})") from api_exc


def _parse_hrefs(html: str) -> list[str]:
    """Extracts href values from an Apache-style directory listing."""
    return [m.group(1) for m in re.finditer(r'href="([^"]+)"', html)]


def _version_key(name: str) -> tuple[int, ...]:
    """Sort key for dotted version strings; non-numeric parts sort last."""
    parts = re.findall(r"\d+", name)
    return tuple(int(p) for p in parts) if parts else (0,)


def resolve_listing_asset(
    listing_url: str,
    regex_pattern: str,
    exclude_pattern: str | None = None,
    versioned_dirs: bool = False,
) -> tuple[str, str]:
    """
    Resolve the newest file in a plain HTTP directory listing.

    When `versioned_dirs` is true, `listing_url` is treated as a parent that
    contains one sub-directory per version (e.g. KDE's
    https://download.kde.org/stable/krita/ -> 6.0.5/). The highest version
    directory is chosen, then `regex_pattern` is matched against the files
    inside it. Otherwise the files are matched directly in `listing_url`.

    Returns (download_url, filename).
    """
    compiled_re = re.compile(regex_pattern)
    compiled_ex = re.compile(exclude_pattern) if exclude_pattern else None

    base = listing_url.rstrip("/") + "/"

    def pick(names: list[str]) -> str | None:
        matches = [
            n for n in names
            if compiled_re.search(n) and not (compiled_ex and compiled_ex.search(n))
        ]
        if not matches:
            return None
        # Prefer the highest version among matches (e.g. 5.3.1 over 5.3.0).
        return max(matches, key=_version_key)

    candidate_bases = [base]
    if versioned_dirs:
        _, html = fetch_text(base)
        dirs = []
        for href in _parse_hrefs(html):
            if href.endswith("/") and not href.startswith(("/", "?", "//")) and not href.startswith("http"):
                name = href.rstrip("/")
                if name and name != "..":
                    dirs.append(name)
        if not dirs:
            raise RuntimeError(f"No version directories found at {base}")
        # Walk newest-first and skip any directory that has no matching file,
        # instead of assuming the highest-numbered directory is complete.
        candidate_bases = [f"{base}{name}/" for name in sorted(dirs, key=_version_key, reverse=True)]

    last_url = candidate_bases[0]
    for final_base in candidate_bases:
        last_url = final_base
        final_url, html = fetch_text(final_base)
        filenames = []
        for href in _parse_hrefs(html):
            if href.startswith(("/", "?", "//", "http")):
                continue
            name = href.split("?")[0]
            if name and not name.endswith("/") and name != "..":
                filenames.append(name)

        match = pick(filenames)
        if not match:
            continue

        url_base = final_url if final_url.endswith("/") else final_url.rsplit("/", 1)[0] + "/"
        return url_base + match, match

    if versioned_dirs:
        raise RuntimeError(
            f"No file matching '{regex_pattern}' in any version directory under {base}"
        )
    raise RuntimeError(f"No file matching '{regex_pattern}' at {last_url}")


def resolve_version_pointer(app: dict) -> str | None:
    """
    Reads a small plain-text file that names the current version/revision and
    returns it, so it can be substituted into a URL via `{version}`. Used for
    hosts whose download path embeds a revision but whose directory listing is
    disabled (e.g. Chromium's LAST_CHANGE file on the snapshot bucket).
    """
    version_url = app.get("version_url")
    if not version_url:
        return None
    _, text = fetch_text(version_url)
    json_path = app.get("version_json_path")
    if json_path:
        try:
            node: Any = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Version pointer at {version_url} is not valid JSON for '{app['id']}': {exc}"
            ) from exc
        for part in str(json_path).split("."):
            # "@key" selects the first array element whose "key" is truthy,
            # e.g. "@lts.version" picks the newest LTS entry from a JSON list.
            if part.startswith("@"):
                if not isinstance(node, list):
                    raise RuntimeError(
                        f"Version pointer at {version_url}: '@{part[1:]}' needs a list at '{json_path}'."
                    )
                pick = next(
                    (item for item in node if isinstance(item, dict) and item.get(part[1:])),
                    None,
                )
                if pick is None:
                    raise RuntimeError(
                        f"Version pointer at {version_url} has no entry where '{part[1:]}' is set."
                    )
                node = pick
                continue
            if not isinstance(node, dict) or part not in node:
                raise RuntimeError(
                    f"Version pointer at {version_url} is missing path '{json_path}' for '{app['id']}'."
                )
            node = node[part]
        value = str(node).strip()
    else:
        value = text.strip().splitlines()[0].strip() if text.strip() else ""
    if not value:
        raise RuntimeError(f"Version pointer at {version_url} was empty for '{app['id']}'.")
    if not re.fullmatch(r"[\w.+-]+", value):
        raise RuntimeError(
            f"Version pointer at {version_url} resolved to '{value}', which does not look "
            f"like a version. Check 'version_json_path' for '{app['id']}'."
        )
    return value


def resolve_download_url(app: dict) -> tuple[str, str]:
    version = resolve_version_pointer(app)

    if app.get("url"):
        url = app["url"]
        if version is not None:
            url = url.replace("{version}", version)
        filename = app.get("download_filename") or f"{app['id']}_download"
        return url, filename

    listing_url = app.get("listing_url")
    if listing_url and version is not None:
        listing_url = listing_url.replace("{version}", version)
    if listing_url:
        regex_pattern = app.get("asset_regex") or app.get("asset_match")
        if not regex_pattern:
            raise ValueError(f"App '{app['id']}' with 'listing_url' needs 'asset_regex'.")
        return resolve_listing_asset(
            listing_url,
            regex_pattern,
            app.get("asset_exclude_regex"),
            bool(app.get("listing_versioned_dirs", False)),
        )

    repo = app.get("github_repo")
    regex_pattern = app.get("asset_regex") or app.get("asset_match")
    exclude_pattern = app.get("asset_exclude_regex")
    include_prereleases = bool(app.get("include_prereleases", False))

    if not repo or not regex_pattern:
        raise ValueError(
            f"App '{app['id']}' must define 'url', 'listing_url' or 'github_repo' + 'asset_regex'."
        )

    return resolve_github_asset(repo, regex_pattern, exclude_pattern, include_prereleases)


def download_file(url: str, dest: Path, sink: ProgressSink | None = None) -> None:
    tmp_dest = dest.with_name(f"{dest.name}.{uuid.uuid4().hex[:6]}.part")
    req = _build_request(url)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp_dest, "wb") as out:
            total = resp.headers.get("Content-Length")
            total_bytes = int(total) if total and total.isdigit() else None
            downloaded = 0
            chunk_size = 65536

            while True:
                if _CANCEL_EVENT.is_set():
                    raise AbortInstallation("Download cancelled.")
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                if sink:
                    if total_bytes:
                        pct = (downloaded / total_bytes) * 100
                        sink.set_detail(f"{pct:5.1f}% - {downloaded // 1024} KB")
                    else:
                        sink.set_detail(f"{downloaded // 1024} KB")

            if total_bytes is not None and downloaded != total_bytes:
                raise IOError(
                    f"Incomplete download: received {downloaded} of {total_bytes} expected bytes."
                )
            if downloaded == 0:
                raise IOError("Downloaded file is empty (0 bytes).")

        os.replace(tmp_dest, dest)
    finally:
        if tmp_dest.exists():
            try:
                tmp_dest.unlink()
            except OSError:
                pass


def file_sha256(path: Path) -> str:
    """Returns the SHA-256 hex digest of a file, streamed to keep memory flat."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def expected_sha256_for(app: dict, filename: str) -> str | None:
    """
    Resolves the expected SHA-256 for a downloaded asset from the manifest.

    'sha256' may be a single hex string or an object mapping a filename
    substring to a digest. Object keys are matched case-insensitively.
    """
    spec = app.get("sha256")
    if not spec:
        return None
    if isinstance(spec, str):
        return spec.lower()
    if isinstance(spec, dict):
        lowered = filename.lower()
        for key, val in spec.items():
            if str(key).lower() in lowered:
                return str(val).lower()
    return None


def verify_download_checksum(app: dict, path: Path, filename: str) -> None:
    """Raises if a manifest-provided checksum is present and does not match."""
    expected = expected_sha256_for(app, filename)
    if not expected:
        return
    actual = file_sha256(path)
    if actual != expected:
        raise RuntimeError(
            f"Checksum mismatch for '{filename}': expected {expected[:16]}..., "
            f"got {actual[:16]}... The download may be corrupt or tampered with."
        )


def png_bytes_to_ico_bytes(png_data: bytes) -> bytes:
    """
    Wraps a PNG byte payload in a valid Windows ICO container (supported natively
    on Windows Vista/7/8/10/11) without requiring third-party image libraries.
    """
    if len(png_data) < 24 or png_data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Provided icon data is not a valid PNG or ICO file.")

    width, height = struct.unpack(">II", png_data[16:24])
    ico_w = 0 if width >= 256 else width
    ico_h = 0 if height >= 256 else height

    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", ico_w, ico_h, 0, 0, 1, 32, len(png_data), 22)
    return header + entry + png_data


def write_icon_bytes_as_ico(raw_bytes: bytes, dest_ico: Path) -> None:
    dest_ico.parent.mkdir(parents=True, exist_ok=True)
    if len(raw_bytes) >= 6 and raw_bytes[:4] == b"\x00\x00\x01\x00":
        dest_ico.write_bytes(raw_bytes)
        return
    if len(raw_bytes) >= 8 and raw_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        dest_ico.write_bytes(png_bytes_to_ico_bytes(raw_bytes))
        return
    raise ValueError("Unsupported icon format (expected .ico or .png).")


def install_app_icon(app: dict, app_dir: Path, sink: ProgressSink) -> Path | None:
    """
    Downloads an icon from 'icon_url' and/or extracts a matching image from a local
    .jar/.zip archive ('icon_from_archive'), saving a valid Windows .ico file in app_dir.
    """
    icon_url = app.get("icon_url")
    archive_spec = app.get("icon_from_archive")
    if not icon_url and not archive_spec:
        return None

    icon_filename = app.get("icon_filename") or f"{app['id']}.ico"
    dest_ico = (app_dir / icon_filename).resolve()
    errors: list[str] = []

    if icon_url:
        try:
            sink.set_detail("downloading")
            raw_bytes = fetch_bytes(icon_url)
            write_icon_bytes_as_ico(raw_bytes, dest_ico)
            sink.set_detail(dest_ico.name)
            return dest_ico
        except Exception as exc:
            errors.append(f"icon_url failed ({exc})")

    if archive_spec:
        try:
            sink.set_detail("extracting from archive")
            arc_name = archive_spec.get("archive", "")
            pattern = archive_spec.get("pattern", r"(?i)icon\.(ico|png)$")
            arc_path = find_executable_fallback(app_dir, arc_name) if arc_name else None
            if not arc_path:
                raise FileNotFoundError(f"Icon source archive not found: {arc_name}")

            compiled = re.compile(pattern)
            with zipfile.ZipFile(arc_path, "r") as zf:
                matches = [n for n in zf.namelist() if compiled.search(n) and not n.endswith("/")]
                if not matches:
                    raise FileNotFoundError(f"No icon matching '{pattern}' inside {arc_path.name}")
                matches.sort(key=lambda n: (0 if n.lower().endswith(".ico") else 1, len(n)))
                raw_bytes = zf.read(matches[0])
                write_icon_bytes_as_ico(raw_bytes, dest_ico)
                sink.set_detail(dest_ico.name)
                return dest_ico
        except Exception as exc:
            errors.append(f"icon_from_archive failed ({exc})")

    raise RuntimeError("; ".join(errors) if errors else "No icon source succeeded.")


def _find_installed_7zip(base_install_dir: Path) -> Path | None:
    """
    Return a 7z.exe from a 7-Zip installed through this tool, if present.

    Looks at the install_log.json receipt for the '7zip' app and checks a few
    likely exe locations inside its folder (the official 7-Zip installer layout
    keeps 7z.exe at the root; some portable builds nest it).
    """
    try:
        entry = load_install_log(base_install_dir).get("apps", {}).get("7zip")
    except Exception:
        return None
    if not entry:
        return None

    candidate_dir = Path(entry.get("app_dir") or (base_install_dir / "7zip"))
    for rel in ("7z.exe", "7za.exe", "7-Zip/7z.exe", "Files/7z.exe", "bin/7z.exe"):
        exe = candidate_dir / rel
        if exe.is_file():
            return exe
    return None


def find_or_bootstrap_7zip(
    base_install_dir: Path,
    reporter: AppRowReporter,
) -> Path:
    """
    Finds an existing 7-Zip binary or downloads standalone 7za.exe into
    ~/Documents/Apps/.tools/7zip. Serialized with _SEVEN_ZIP_LOCK so concurrent
    threads show [ WAIT ] while the first thread caches 7za.exe.
    """
    with acquire_with_wait(_SEVEN_ZIP_LOCK, reporter, "Waiting for 7-Zip setup..."):
        # Prefer a 7-Zip the user installed through this tool (e.g. the "7zip"
        # manifest entry). Its receipt in install_log.json points at the folder,
        # so we can reuse the full 7z.exe instead of bootstrapping 7za.exe.
        installed_7z = _find_installed_7zip(base_install_dir)
        if installed_7z is not None:
            reporter.set_detail("installed 7-Zip")
            return installed_7z

        for candidate_name in ("7z.exe", "7za.exe"):
            found = shutil.which(candidate_name)
            if found:
                reporter.set_detail("system 7-Zip")
                return Path(found)

        for common_path in (
            Path(r"C:\Program Files\7-Zip\7z.exe"),
            Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
        ):
            if common_path.exists():
                reporter.set_detail("system 7-Zip")
                return common_path

        tools_7z_dir = base_install_dir / ".tools" / "7zip"
        local_7za = tools_7z_dir / "7za.exe"
        if local_7za.exists():
            reporter.set_detail(".tools/7zip")
            return local_7za

        tools_7z_dir.mkdir(parents=True, exist_ok=True)
        work_dir = make_sandbox_temp_dir(base_install_dir, prefix="7z_bootstrap_")
        try:
            reporter.set_detail("fetching 7zr.exe")
            url_7zr, name_7zr = resolve_github_asset("ip7z/7zip", r"^7zr\.exe$")
            bin_7zr = work_dir / name_7zr
            download_file(url_7zr, bin_7zr, reporter)

            # The official extra bundle is "7z<version>-extra.7z". Match the
            # versioned form explicitly so we can't accidentally pick a source
            # archive (7zXXXX-src.7z) or another auxiliary archive.
            reporter.set_detail("fetching 7z-extra")
            url_extra, name_extra = resolve_github_asset(
                "ip7z/7zip", r"^7z\d+([\w.]*)?-extra\.7z$"
            )
            arc_extra = work_dir / name_extra
            download_file(url_extra, arc_extra, reporter)

            reporter.set_detail("unpacking 7za.exe")
            proc = subprocess.run(
                [str(bin_7zr), "x", str(arc_extra), f"-o{tools_7z_dir}", "-y", "7za.exe"],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"7zr.exe failed (exit {proc.returncode}): {proc.stderr.strip()}")
        finally:
            cleanup_sandbox_temp_dir(work_dir, base_install_dir)

        if not local_7za.exists():
            raise RuntimeError("Failed to bootstrap 7za.exe from ip7z/7zip.")
        reporter.set_detail("ready")
        return local_7za


def ensure_safe_subpath(root_dir: Path, candidate: Path) -> None:
    """Prevents path traversal (ZipSlip) outside the intended extraction directory."""
    resolved_root = root_dir.resolve()
    resolved_cand = candidate.resolve()
    if resolved_cand != resolved_root and resolved_root not in resolved_cand.parents:
        raise RuntimeError(f"Unsafe archive entry outside target directory: {candidate}")


def extract_zip_to_staging(archive_path: Path, staging_dir: Path) -> None:
    with zipfile.ZipFile(archive_path, "r") as zf:
        bad_member = zf.testzip()
        if bad_member is not None:
            raise zipfile.BadZipFile(f"Corrupt archive entry detected: {bad_member}")

        for member in zf.infolist():
            dest_member = staging_dir / member.filename
            ensure_safe_subpath(staging_dir, dest_member)
        zf.extractall(staging_dir)


def _list_archive_entries(seven_zip: Path, archive_path: Path) -> list[str]:
    """Returns every member path inside an archive (works for 7z and SFX .exe)."""
    proc = subprocess.run(
        [str(seven_zip), "l", "-ba", "-slt", str(archive_path)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"7-Zip could not list '{archive_path.name}': {detail}")
    return [
        line[len("Path = "):]
        for line in proc.stdout.splitlines()
        if line.startswith("Path = ")
    ]


def resolve_7z_includes(
    seven_zip: Path,
    archive_path: Path,
    include_files: list[str],
) -> list[str]:
    """
    Maps manifest 'extract_include' patterns to real archive member names.

    Matching is case-insensitive and supports plain filenames plus glob
    wildcards (`*`, `?`). 7-Zip's own filters are case-sensitive, so we
    translate each allow-list match into the exact member name to extract.
    """
    entries = _list_archive_entries(seven_zip, archive_path)
    resolved: list[str] = []
    missing: list[str] = []
    for pattern in include_files:
        pat_lower = pattern.lower()
        if any(ch in pattern for ch in "*?["):
            hits = [e for e in entries if fnmatch.fnmatch(e.lower(), pat_lower)]
        else:
            hits = [e for e in entries if e.lower() == pat_lower or e.lower().endswith("/" + pat_lower)]
        if not hits:
            missing.append(pattern)
        for hit in hits:
            if hit not in resolved:
                resolved.append(hit)
    if missing:
        raise RuntimeError(
            f"No archive entries in '{archive_path.name}' matched extract_include "
            f"{missing}. Available sample: {entries[:8]}"
        )
    return resolved


def extract_7z_to_staging(
    archive_path: Path,
    staging_dir: Path,
    seven_zip: Path,
    include_files: list[str] | None = None,
) -> None:
    """
    Extracts a 7z (or self-extracting exe) archive into staging_dir.

    Include filters are resolved case-insensitively against the archive's real
    member names before extraction. 7-Zip filters are case-sensitive by default
    and silently extract nothing when they don't match, which previously
    surfaced later as a confusing "zero usable files" error.
    """
    cmd = [str(seven_zip), "x", str(archive_path), f"-o{staging_dir}", "-y"]
    include_list_file: Path | None = None
    try:
        if include_files:
            real_names = resolve_7z_includes(seven_zip, archive_path, include_files)
            # Pass the resolved names through a listfile so archives with many
            # matching entries (e.g. Vivaldi/Chromium) don't exceed Windows'
            # command-line length limit.
            include_list_file = archive_path.with_name(
                f"{archive_path.name}.{uuid.uuid4().hex[:8]}.includes.txt"
            )
            include_list_file.write_text("\n".join(real_names) + "\n", encoding="utf-8")
            cmd.append(f"-i@{include_list_file}")

        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"7-Zip extraction failed (exit {proc.returncode}): {detail}")
    finally:
        if include_list_file is not None:
            try:
                include_list_file.unlink()
            except OSError:
                pass

    if include_files and not any(
        p.name != "$PLUGINSDIR" for p in staging_dir.iterdir()
    ):
        raise RuntimeError(
            f"7-Zip extracted nothing from '{archive_path.name}' for extract_include "
            f"{include_files}. Check the manifest."
        )


def resolve_extracted_root(staging_dir: Path, strip_root: bool) -> Path:
    entries = [p for p in staging_dir.iterdir() if p.name != "$PLUGINSDIR"]
    if not entries:
        raise RuntimeError("Archive extracted zero usable files.")
    if strip_root and len(entries) == 1 and entries[0].is_dir():
        inner_entries = [p for p in entries[0].iterdir() if p.name != "$PLUGINSDIR"]
        if not inner_entries:
            raise RuntimeError(f"Archive root folder '{entries[0].name}' is empty.")
        return entries[0]
    return staging_dir


def copy_tree_contents(source_root: Path, target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for item in source_root.iterdir():
        if item.name == "$PLUGINSDIR":
            continue
        dest_item = target_dir / item.name
        ensure_safe_subpath(target_dir, dest_item)
        if item.is_dir():
            shutil.copytree(item, dest_item, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dest_item)
        copied += 1
    if copied == 0:
        raise RuntimeError(
            f"Refusing to deploy an empty tree from '{source_root}': no files were staged."
        )


def atomic_deploy_staged_tree(
    source_root: Path,
    target_dir: Path,
    base_install_dir: Path,
    preserve_dirs: list[str],
    in_place: bool,
    preserve_files: list[str] | None = None,
) -> None:
    """
    Deploys a verified staging tree into `target_dir` atomically:
      - In `in_place` mode: overlays files directly into `target_dir`, leaving
        any files the app manages itself untouched (e.g. a self-updating client).
      - In clean-replace mode: moves existing `target_dir` aside into a rollback
        backup first, copies the new tree, restores `preserve_dirs` and
        `preserve_files`, and only deletes the rollback backup once the new tree
        is completely in place. If any step fails, the previous `target_dir` is
        restored intact.

    An empty staging tree is always rejected so a misconfigured `extract_include`
    can never wipe or blank out an existing installation.
    """
    preserve_files = preserve_files or []
    if in_place or not target_dir.exists():
        copy_tree_contents(source_root, target_dir)
        for rel_name in preserve_dirs:
            (target_dir / rel_name).mkdir(parents=True, exist_ok=True)
        return

    rollback_root = make_sandbox_temp_dir(base_install_dir, prefix="rollback_")
    prev_backup = rollback_root / "previous"
    moved_previous = False

    def restore_path(rel_name: str, create_missing_dir: bool) -> None:
        preserved_src = prev_backup / rel_name
        preserved_dst = target_dir / rel_name
        if preserved_src.exists():
            if preserved_dst.exists():
                if preserved_dst.is_dir():
                    shutil.rmtree(preserved_dst)
                else:
                    preserved_dst.unlink()
            preserved_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(preserved_src), str(preserved_dst))
        elif create_missing_dir and not preserved_dst.exists():
            preserved_dst.mkdir(parents=True, exist_ok=True)

    try:
        shutil.move(str(target_dir), str(prev_backup))
        moved_previous = True

        copy_tree_contents(source_root, target_dir)

        for rel_name in preserve_dirs:
            restore_path(rel_name, create_missing_dir=True)
        for rel_name in preserve_files:
            restore_path(rel_name, create_missing_dir=False)
    except Exception:
        if moved_previous and prev_backup.exists():
            if target_dir.exists():
                shutil.rmtree(target_dir, ignore_errors=True)
            shutil.move(str(prev_backup), str(target_dir))
        raise
    finally:
        cleanup_sandbox_temp_dir(rollback_root, base_install_dir)


def _extract_nested_member(
    outer_archive: Path,
    staging_dir: Path,
    seven_zip: Path,
    nested_name: str,
    sink: ProgressSink,
) -> Path:
    """
    Pull a single named member (e.g. 'vivaldi.7z') out of an outer archive into
    a scratch folder and return its path. The caller then extracts it properly.
    """
    entries = _list_archive_entries(seven_zip, outer_archive)
    match = next(
        (e for e in entries if Path(e).name.lower() == nested_name.lower()),
        None,
    )
    if match is None:
        raise RuntimeError(
            f"Expected '{nested_name}' inside '{outer_archive.name}', found: {entries[:8]}"
        )

    holder = staging_dir / "_nested"
    holder.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [str(seven_zip), "x", str(outer_archive), f"-o{holder}", "-y", match],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Failed to extract '{match}' (exit {proc.returncode}): {detail}")

    inner = holder / match
    ensure_safe_subpath(holder, inner)
    if not inner.exists():
        raise RuntimeError(f"Expected '{match}' after extraction but it is missing.")
    return inner


def install_archive_or_file(
    archive_type: str,
    downloaded_file: Path,
    app_dir: Path,
    base_install_dir: Path,
    seven_zip_bin: Path | None,
    strip_root: bool,
    preserve_dirs: list[str],
    in_place: bool,
    target_filename: str,
    extract_include: list[str] | None,
    sink: ProgressSink,
    nested_archive: str | None = None,
    preserve_files: list[str] | None = None,
) -> None:
    staging_dir = make_sandbox_temp_dir(base_install_dir, prefix="stage_")
    try:
        if archive_type == "zip":
            sink.set_detail("extracting zip")
            extract_zip_to_staging(downloaded_file, staging_dir)
            source_root = resolve_extracted_root(staging_dir, strip_root)
        elif archive_type == "7z":
            if seven_zip_bin is None:
                raise RuntimeError("7-Zip binary was not initialized.")
            if nested_archive:
                # The outer exe is a thin wrapper around one inner archive (e.g.
                # Vivaldi's setup exe contains just vivaldi.7z). Pull only that
                # file out, then extract the real payload into a clean folder so
                # the wrapper and scratch files never reach the app directory.
                sink.set_detail("extracting installer")
                inner_path = _extract_nested_member(
                    downloaded_file, staging_dir, seven_zip_bin, nested_archive, sink
                )
                payload_dir = staging_dir / "_payload"
                payload_dir.mkdir(parents=True, exist_ok=True)
                sink.set_detail(f"unpacking {inner_path.name}")
                extract_7z_to_staging(inner_path, payload_dir, seven_zip_bin, extract_include)
                source_root = resolve_extracted_root(payload_dir, strip_root)
            else:
                sink.set_detail("extracting 7z")
                extract_7z_to_staging(downloaded_file, staging_dir, seven_zip_bin, extract_include)
                source_root = resolve_extracted_root(staging_dir, strip_root)
        else:
            sink.set_detail(target_filename)
            shutil.copy2(downloaded_file, staging_dir / target_filename)
            source_root = staging_dir

        sink.set_detail(f"deploying to {app_dir.name}")
        atomic_deploy_staged_tree(
            source_root,
            app_dir,
            base_install_dir,
            preserve_dirs,
            in_place,
            preserve_files=preserve_files,
        )
    finally:
        cleanup_sandbox_temp_dir(staging_dir, base_install_dir)


def create_wrappers(app_dir: Path, wrappers: list[dict], sink: ProgressSink) -> None:
    for wrapper in wrappers:
        sink.set_detail(wrapper["name"])
        wrapper_path = (app_dir / wrapper["name"]).resolve()
        ensure_safe_subpath(app_dir, wrapper_path)
        wrapper_path.parent.mkdir(parents=True, exist_ok=True)

        if "content" in wrapper:
            content = wrapper["content"].replace("{app_dir}", str(app_dir))
        else:
            target_path = (app_dir / wrapper["target"]).resolve()
            args = wrapper.get("args", "%*")
            content = f'@echo off\r\n"{target_path}" {args}\r\n'

        wrapper_path.write_text(content, encoding="utf-8", newline="")


def broadcast_env_change() -> None:
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None)


def add_to_user_path(
    new_paths: list[Path],
    reporter: AppRowReporter | None = None,
) -> list[str]:
    with acquire_with_wait(_PATH_LOCK, reporter, "Waiting for User PATH lock..."):
        recorded_entries: list[str] = []
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                current_path, reg_type = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                current_path, reg_type = "", winreg.REG_EXPAND_SZ

            existing_entries = [p.strip() for p in current_path.split(";") if p.strip()]
            normalized_existing = {os.path.normcase(os.path.normpath(p)) for p in existing_entries}

            added_count = 0
            for path_obj in new_paths:
                resolved_str = str(path_obj.resolve())
                recorded_entries.append(resolved_str)
                norm_candidate = os.path.normcase(os.path.normpath(resolved_str))
                if norm_candidate not in normalized_existing:
                    existing_entries.append(resolved_str)
                    normalized_existing.add(norm_candidate)
                    added_count += 1

            if added_count > 0:
                new_value = ";".join(existing_entries)
                winreg.SetValueEx(key, "Path", 0, reg_type, new_value)
                broadcast_env_change()
                if reporter:
                    reporter.set_detail(f"+{added_count} added")
            else:
                if reporter:
                    reporter.set_detail("already set")

        return recorded_entries


def remove_from_user_path(paths_to_remove: list[str]) -> int:
    if not paths_to_remove:
        return 0
    targets_norm = {os.path.normcase(os.path.normpath(p)) for p in paths_to_remove}
    removed_count = 0

    with _PATH_LOCK:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                current_path, reg_type = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                return 0

            existing_entries = [p.strip() for p in current_path.split(";") if p.strip()]
            kept_entries: list[str] = []
            for entry in existing_entries:
                if os.path.normcase(os.path.normpath(entry)) in targets_norm:
                    removed_count += 1
                else:
                    kept_entries.append(entry)

            if removed_count > 0:
                winreg.SetValueEx(key, "Path", 0, reg_type, ";".join(kept_entries))
                broadcast_env_change()

    return removed_count


def create_windows_shortcut(
    lnk_path: Path,
    target_path: Path,
    icon_location: str,
    args: str = "",
    working_dir: Path | None = None,
    via_cmd: bool = False,
    window_style: int | None = None,
) -> None:
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir = working_dir or target_path.parent

    if via_cmd or target_path.suffix.lower() in (".bat", ".cmd"):
        comspec = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe"
        effective_target = comspec
        extra_args = f" {args}" if args else ""
        effective_args = f'/c ""{target_path}"{extra_args}"'
        effective_style = window_style if window_style is not None else 7
    else:
        effective_target = target_path
        effective_args = args
        effective_style = window_style if window_style is not None else 1

    ps_lnk = str(lnk_path).replace("'", "''")
    ps_target = str(effective_target).replace("'", "''")
    ps_icon = icon_location.replace("'", "''")
    ps_args = effective_args.replace("'", "''")
    ps_work = str(work_dir).replace("'", "''")

    ps_script = (
        f"$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{ps_lnk}'); "
        f"$s.TargetPath = '{ps_target}'; "
        f"$s.Arguments = '{ps_args}'; "
        f"$s.WorkingDirectory = '{ps_work}'; "
        f"$s.IconLocation = '{ps_icon}'; "
        f"$s.WindowStyle = {effective_style}; "
        f"$s.Save()"
    )
    encoded_cmd = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded_cmd],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"PowerShell shortcut creation failed: {proc.stderr.strip()}")


def register_context_menus(app_dir: Path, context_menus: list[dict], sink: ProgressSink) -> list[str]:
    registered_keys: list[str] = []
    for menu in context_menus:
        key_name = menu["key_name"]
        label = menu["label"]
        exe_path = (app_dir / menu["exe"]).resolve()
        scopes = menu.get("scopes", ["files", "directories", "background"])

        if not exe_path.exists():
            raise FileNotFoundError(f"Context menu executable not found: {exe_path}")

        for scope in scopes:
            if scope not in CONTEXT_MENU_SCOPES:
                raise ValueError(f"Unknown context menu scope '{scope}'")

            base_subkey, arg_placeholder = CONTEXT_MENU_SCOPES[scope]
            shell_key_path = f"{base_subkey}\\{key_name}"
            cmd_key_path = f"{shell_key_path}\\command"

            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, shell_key_path) as shell_key:
                winreg.SetValueEx(shell_key, "", 0, winreg.REG_SZ, label)
                winreg.SetValueEx(shell_key, "Icon", 0, winreg.REG_SZ, f'"{exe_path}"')

            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, cmd_key_path) as cmd_key:
                winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, f'"{exe_path}" {arg_placeholder}')

            registered_keys.append(shell_key_path)
            sink.set_detail(f"{len(registered_keys)} scope(s)")

    return registered_keys


def delete_hkcu_registry_tree(subkey_path: str) -> bool:
    """Recursively deletes an HKCU registry key and all its subkeys."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey_path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
            while True:
                try:
                    child_name = winreg.EnumKey(key, 0)
                    delete_hkcu_registry_tree(f"{subkey_path}\\{child_name}")
                except OSError:
                    break
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey_path)
        return True
    except FileNotFoundError:
        return False


WEB_MODE_SITE = "https://install.potatogamer.uk/apps"


class WebSession:
    """
    State shared between the local HTTP server and the install workers.

    The server is deliberately short lived: it starts when the user picks Web
    mode, serves the apps page, and stops when the tab goes away.
    """

    def __init__(self, token: str) -> None:
        self.token = token
        self.lock = threading.Lock()
        self.apps: dict[str, dict] = {}          # id -> latest state snapshot
        self.install_lock = threading.Lock()     # one install batch at a time
        self.busy: str | None = None             # id currently installing, if any
        self.last_seen = time.monotonic()
        self.stopped = threading.Event()

    def snapshot(self) -> dict:
        with self.lock:
            return {"busy": self.busy, "apps": [dict(entry) for entry in self.apps.values()]}

    def set_app(self, app_id: str, **fields: Any) -> None:
        with self.lock:
            entry = self.apps.setdefault(app_id, {"id": app_id, "status": "idle"})
            entry.update(fields)

    def touch(self) -> None:
        self.last_seen = time.monotonic()

    def idle_seconds(self) -> float:
        return time.monotonic() - self.last_seen


class _WebSink(ProgressSink):
    """Bridges installer progress into the WebSession for the apps page."""

    def __init__(self, session: WebSession, app_id: str):
        self._session = session
        self._app_id = app_id

    def set_detail(self, detail: str) -> None:
        self._session.set_app(self._app_id, step=detail)


def _web_origin_allowed(origin: str | None) -> bool:
    """Only the Universal-Installer site may read responses from this server."""
    if not origin:
        return False
    # Exact matches only. A `null` origin (file:// pages) is rejected on purpose.
    if origin in ("https://install.potatogamer.uk", "https://www.install.potatogamer.uk"):
        return True
    # Allow local copies of the site while developing it.
    return bool(re.fullmatch(r"http://(localhost|127\.0\.0\.1)(:\d+)?", origin))


def find_free_port() -> int:
    """Asks the OS for a free loopback port, then releases it for the server."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _make_web_handler(session: WebSession, manifest: dict, base_install_dir: Path, config: dict):
    """Builds the request handler class. Kept per session so it can hold state."""
    apps_by_id = {app["id"]: app for app in manifest["apps"] if not app.get("hidden")}

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "UniversalInstaller"
        protocol_version = "HTTP/1.1"

        # Keep the console quiet; this runs windowless anyway.
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _cors(self) -> None:
            origin = self.headers.get("Origin")
            if _web_origin_allowed(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Session")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

        def _json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)

        def _token_ok(self) -> bool:
            supplied = self.headers.get("X-Session") or ""
            if not supplied:
                # The page's unload handler cannot set headers, so a passed
                # ?token= is also accepted.
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                supplied = (query.get("token") or [""])[0]
            if not supplied:
                return False
            # compare_digest needs ASCII-only str of the same type on both sides.
            return secrets.compare_digest(supplied.encode("utf-8"), session.token.encode("utf-8"))

        def do_OPTIONS(self) -> None:  # noqa: N802 (http.server naming)
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self._cors()
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlsplit(self.path).path
            if path == "/ping":
                # Unauth call, used only to show that the server is alive.
                self._json(200, {"ok": True})
                return
            if not self._token_ok():
                self._json(403, {"ok": False, "error": "Bad or missing session token."})
                return
            if path == "/state":
                session.touch()
                snap = session.snapshot()
                snap["ok"] = True
                with session.lock:
                    snap["catalog"] = [
                        {
                            "id": app["id"],
                            "name": app["name"],
                            "status": session.apps.get(app["id"], {}).get("status", "idle"),
                            "step": session.apps.get(app["id"], {}).get("step", ""),
                            "installed": session.apps.get(app["id"], {}).get("installed", False),
                        }
                        for app in apps_by_id.values()
                    ]
                self._json(200, snap)
                return
            if path == "/close":
                # The page is done; shut the server down and free the port.
                # GET so the page can reach it with a plain request (an
                # image-style load) that needs no CORS preflight.
                self._json(200, {"ok": True})
                session.stopped.set()
                return
            self._json(404, {"ok": False, "error": "Not found."})

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlsplit(self.path).path
            if not self._token_ok():
                self._json(403, {"ok": False, "error": "Bad or missing session token."})
                return
            session.touch()
            length = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, TypeError):
                self._json(400, {"ok": False, "error": "Invalid JSON."})
                return

            if path == "/install":
                app_id = str(payload.get("id", "")).strip().lower()
                app = apps_by_id.get(app_id)
                if app is None:
                    self._json(404, {"ok": False, "error": f"Unknown app '{app_id}'."})
                    return
                if not session.install_lock.acquire(blocking=False):
                    self._json(409, {"ok": False, "error": "An install is already running."})
                    return
                session.set_app(app_id, status="queued", step="Queued", installed=False)
                threading.Thread(
                    target=_web_install_one,
                    args=(session, app, manifest, base_install_dir, config),
                    daemon=True,
                ).start()
                self._json(202, {"ok": True, "id": app_id})
                return

            self._json(404, {"ok": False, "error": "Not found."})

    return Handler


def _web_install_one(
    session: WebSession,
    app: dict,
    manifest: dict,
    base_install_dir: Path,
    config: dict,
) -> None:
    """Installs a single app on behalf of the web page and reports progress."""
    try:
        session.busy = app["id"]
        session.set_app(app["id"], status="running", step="Starting")
        reports = execute_install_batch_with_recovery(
            selected_apps=[app],
            manifest_hash=config["manifest_hash"],
            base_install_dir=base_install_dir,
            start_menu_subfolder=config["start_menu_subfolder"],
            create_desktop=config["create_desktop"],
            force_reinstall_map={app["id"]: False},
            is_auto_update=False,
            non_interactive=True,
            sink_factory=lambda aid: _WebSink(session, aid),
        )
        update_run_metadata(base_install_dir, config["manifest_hash"])
        rep = reports[0] if reports else None
        if rep is None:
            session.set_app(app["id"], status="failed", step="No result", error="No result.")
        else:
            status = {
                OutcomeStatus.OK: "installed",
                OutcomeStatus.SKIPPED: "skipped",
                OutcomeStatus.FAILED: "failed",
            }[rep.status]
            session.set_app(
                app["id"],
                status=status,
                step=rep.detail or status,
                installed=rep.status in (OutcomeStatus.OK, OutcomeStatus.SKIPPED),
                error=rep.detail if rep.status is OutcomeStatus.FAILED else "",
            )
    except Exception as exc:  # never let a worker kill the session silently
        session.set_app(app["id"], status="failed", step=str(exc), error=str(exc))
    finally:
        session.busy = None
        session.install_lock.release()


def run_headless_install(
    app_id: str,
    manifest: dict,
    manifest_hash: str,
    base_install_dir: Path,
    start_menu_subfolder: str,
    create_desktop: bool,
) -> int:
    """Installs one app with no prompts and prints the result (`--install`)."""
    ensure_valid_stdio()
    wanted = app_id.strip().lower()
    app = next(
        (a for a in manifest["apps"] if a["id"] == wanted and not a.get("hidden")),
        None,
    )
    if app is None:
        print(f"[!] No installable app with id '{wanted}'. See 'python setup_apps.py' for the list.")
        return 2

    logged = load_install_log(base_install_dir).get("apps", {})
    if app["id"] in logged:
        print(f"[i] {app['name']} is already installed.")
        return 0

    print(f"[i] Installing {app['name']}...")
    reports = execute_install_batch_with_recovery(
        selected_apps=[app],
        manifest_hash=manifest_hash,
        base_install_dir=base_install_dir,
        start_menu_subfolder=start_menu_subfolder,
        create_desktop=create_desktop,
        force_reinstall_map={app["id"]: False},
        is_auto_update=False,
        non_interactive=True,
    )
    update_run_metadata(base_install_dir, manifest_hash)
    rep = reports[0] if reports else None
    if rep is not None and rep.status is OutcomeStatus.OK:
        print(f"[OK] {app['name']} installed.")
        return 0
    detail = rep.detail if rep else "no result"
    print(f"[!] {app['name']} failed: {detail}")
    return 1


def run_web_mode(
    manifest: dict,
    manifest_hash: str,
    base_install_dir: Path,
    start_menu_subfolder: str,
    create_desktop: bool,
    open_browser: bool = True,
) -> int:
    """
    Runs a one-off local control server for the apps page, then exits.

    The page is opened at WEB_MODE_SITE with a one-time token. Only that tab
    can talk to the server, and the server shuts down when the page asks it to
    (POST /close) or after a period with no requests.
    """
    ensure_valid_stdio()
    token = secrets.token_urlsafe(24)
    session = WebSession(token)

    # Seed installed state from install_log.json so the page can show it.
    try:
        logged = load_install_log(base_install_dir).get("apps", {})
    except Exception:
        logged = {}
    for app in manifest["apps"]:
        if app.get("hidden"):
            continue
        was = app["id"] in logged
        session.set_app(app["id"], installed=was, status="idle", step="")

    config = {
        "manifest_hash": manifest_hash,
        "start_menu_subfolder": start_menu_subfolder,
        "create_desktop": create_desktop,
    }
    handler = _make_web_handler(session, manifest, base_install_dir, config)
    port = find_free_port()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    server.daemon_threads = True

    url = (
        f"{WEB_MODE_SITE}?web=1&port={port}"
        f"&token={urllib.parse.quote(token)}"
    )
    print(f"[OK] Web mode controller listening on http://127.0.0.1:{port}")
    print(f"     Opening {WEB_MODE_SITE}")
    print("     Close the Install tab (or press Ctrl+C) to stop the server.")

    if open_browser:
        try:
            os.startfile(url)  # type: ignore[attr-defined]  # Windows only
        except AttributeError:
            import webbrowser

            webbrowser.open(url)

    def watchdog() -> None:
        # Stop as soon as the page asks (or goes quiet), but never in the
        # middle of an install.
        while not session.stopped.wait(0.5):
            pass
        while session.busy is not None:
            time.sleep(0.5)
        server.shutdown()

    def idle_guard() -> None:
        # Backstop in case the page is closed without a chance to send /close.
        while not session.stopped.is_set():
            time.sleep(3)
            if session.idle_seconds() > 120 and session.busy is None:
                session.stopped.set()

    threading.Thread(target=watchdog, daemon=True).start()
    threading.Thread(target=idle_guard, daemon=True).start()

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    print("[OK] Web mode stopped.")
    return 0


def find_executable_fallback(app_dir: Path, expected_name: str) -> Path | None:
    direct = (app_dir / expected_name).resolve()
    if direct.exists():
        return direct
    expected_lower = expected_name.lower()
    for match in app_dir.rglob("*"):
        if match.is_file() and match.name.lower() == expected_lower:
            return match.resolve()
    return None


def cleanup_app_artifacts_quiet(app_id: str, base_install_dir: Path) -> list[str]:
    """
    Headless cleanup helper used inside worker threads before a fresh reinstall.
    Returns a list of error strings if any artifact could not be removed.
    """
    errors: list[str] = []
    log_data = load_install_log(base_install_dir)
    entry = log_data.get("apps", {}).get(app_id, {})
    app_dir = Path(entry["app_dir"]) if entry.get("app_dir") else (base_install_dir / app_id).resolve()

    for file_str in entry.get("external_files", []):
        f_path = Path(file_str)
        if f_path.exists():
            try:
                f_path.unlink()
            except OSError as exc:
                errors.append(f"Could not remove shortcut '{f_path.name}': {exc}")
            parent = f_path.parent
            if parent.name != "Programs" and parent.exists():
                try:
                    if not any(parent.iterdir()):
                        parent.rmdir()
                except OSError:
                    pass

    path_entries = entry.get("path_entries", [])
    if path_entries:
        remove_from_user_path(path_entries)

    for reg_key in entry.get("registry_keys", []):
        delete_hkcu_registry_tree(reg_key)

    if app_dir.exists():
        try:
            shutil.rmtree(app_dir)
        except OSError as exc:
            errors.append(f"Could not delete '{app_dir}' (close the app if running): {exc}")

    return errors


def cleanup_app_artifacts_interactive(app_id: str, base_install_dir: Path) -> list[str]:
    """Interactive cleanup used during explicit [U]ninstall."""
    warnings: list[str] = []
    log_data = load_install_log(base_install_dir)
    entry = log_data.get("apps", {}).get(app_id, {})
    app_dir = Path(entry["app_dir"]) if entry.get("app_dir") else (base_install_dir / app_id).resolve()

    ext_files = entry.get("external_files", [])
    if ext_files:
        def step_rm_files(step: StepSpinner) -> None:
            removed = 0
            for file_str in ext_files:
                f_path = Path(file_str)
                if f_path.exists():
                    try:
                        f_path.unlink()
                        removed += 1
                    except OSError as exc:
                        warnings.append(f"Could not remove shortcut '{f_path.name}': {exc}")
                    parent = f_path.parent
                    if parent.name != "Programs" and parent.exists():
                        try:
                            if not any(parent.iterdir()):
                                parent.rmdir()
                        except OSError:
                            pass
            step.set_detail(f"{removed} removed")

        run_step("Removing external shortcuts...", step_rm_files)

    path_entries = entry.get("path_entries", [])
    if path_entries:
        run_step(
            "Cleaning User PATH...",
            lambda step: step.set_detail(f"{remove_from_user_path(path_entries)} removed"),
        )

    reg_keys = entry.get("registry_keys", [])
    if reg_keys:
        def step_rm_reg(step: StepSpinner) -> None:
            removed = sum(1 for k in reg_keys if delete_hkcu_registry_tree(k))
            step.set_detail(f"{removed} key(s) removed")

        run_step("Removing Explorer context menus...", step_rm_reg)

    if app_dir.exists():
        def step_rm_dir(step: StepSpinner) -> None:
            step.set_detail(app_dir.name)
            try:
                shutil.rmtree(app_dir)
            except OSError as exc:
                raise RuntimeError(
                    f"Could not delete '{app_dir}' (close the app if it is currently running): {exc}"
                ) from exc

        rm_outcome = run_step("Deleting existing app folder...", step_rm_dir)
        if not rm_outcome.is_ok:
            warnings.append(rm_outcome.error or f"Could not delete '{app_dir}'")
    elif not entry:
        print(f"  No existing installation found for '{app_id}'.")

    return warnings


def install_app_worker(
    app: dict,
    manifest_hash: str,
    base_install_dir: Path,
    start_menu_subfolder: str,
    create_desktop: bool,
    reporter: AppRowReporter,
    force_reinstall: bool = False,
    is_auto_update: bool = False,
    pre_resolved: tuple[str, str] | None = None,
) -> AppInstallReport:
    """
    Executes a single app installation inside a worker thread, updating its
    dedicated MultiInstallBoard row and returning a structured AppInstallReport.
    """
    app_id = app["id"]
    app_name = app["name"]
    app_config_hash = compute_json_sha256(app)
    app_dir = (base_install_dir / app_id).resolve()
    archive_type = str(app.get("archive_type", "zip")).lower()
    preserve_dirs = [] if force_reinstall else app.get("preserve_dirs", [])
    preserve_files = [] if force_reinstall else app.get("preserve_files", [])
    in_place = False if force_reinstall else bool(app.get("in_place", False))

    external_files_created: list[str] = []
    path_entries_added: list[str] = []
    registry_keys_created: list[str] = []
    non_fatal_warnings: list[str] = []
    current_step = "Initializing"

    # Apps that manage their own updates (e.g. Steam) only need their bootstrap
    # seeded once. If they are already installed and their manifest config has
    # not changed, leave the app's own files untouched instead of overwriting
    # them with a stale seed.
    if (
        app.get("install_once")
        and not force_reinstall
        and app_dir.exists()
    ):
        existing_entry = load_install_log(base_install_dir).get("apps", {}).get(app_id, {})
        stored_hash = existing_entry.get("config_hash")
        if stored_hash is None or stored_hash == app_config_hash:
            reporter.finish_skipped("Already installed (self-updating)")
            return AppInstallReport(
                app_id=app_id,
                app_name=app_name,
                status=OutcomeStatus.SKIPPED,
                detail="Already installed; app manages its own updates.",
            )

    # Never try to overwrite the Python interpreter that is currently running
    # this script. The portable Python lives in <Apps>\python; replacing it
    # while it's in use would fail on locked files, so treat it as installed.
    if is_active_interpreter(app_dir):
        reporter.finish_skipped("In use (running Python)")
        return AppInstallReport(
            app_id=app_id,
            app_name=app_name,
            status=OutcomeStatus.SKIPPED,
            detail="This is the active portable Python; it cannot be replaced while in use.",
        )

    def fail_report(step_name: str, exc_or_msg: Exception | str, next_step: str = "") -> AppInstallReport:
        msg = (
            f"{type(exc_or_msg).__name__}: {exc_or_msg}"
            if isinstance(exc_or_msg, Exception)
            else str(exc_or_msg)
        )
        reporter.finish_failed(step_name, msg)
        return AppInstallReport(
            app_id=app_id,
            app_name=app_name,
            status=OutcomeStatus.FAILED,
            detail=msg,
            failed_step=step_name,
            next_step=next_step,
        )

    try:
        if _CANCEL_EVENT.is_set():
            reporter.finish_skipped("Cancelled")
            return AppInstallReport(app_id, app_name, OutcomeStatus.SKIPPED, "Cancelled by user.")

        # Optional Step 0: Clean old installation if force_reinstall
        if force_reinstall:
            current_step = "Cleaning previous install"
            reporter.start_step(current_step)
            cleanup_errors = cleanup_app_artifacts_quiet(app_id, base_install_dir)
            if cleanup_errors or app_dir.exists():
                err_text = "; ".join(cleanup_errors) or "Existing app folder is still locked."
                return fail_report(
                    current_step,
                    err_text,
                    next_step=f"Close {app_name} if running, then retry.",
                )
            with acquire_with_wait(_LOG_LOCK, reporter, "Waiting for install_log.json..."):
                fresh_log = _load_install_log_unlocked(base_install_dir)
                fresh_log.get("apps", {}).pop(app_id, None)
                _save_install_log_unlocked(base_install_dir, fresh_log)

        # Step 1: Resolve download URL
        current_step = "Resolving release"
        reporter.start_step(current_step)
        if pre_resolved:
            download_url, filename = pre_resolved
            reporter.set_detail(filename)
        else:
            download_url, filename = resolve_download_url(app)
            reporter.set_detail(filename)

        # Optional Step 1b: Ensure 7-Zip extractor (with [ WAIT ] if another thread is bootstrapping it)
        seven_zip_bin: Path | None = None
        if archive_type == "7z":
            current_step = "Checking 7-Zip"
            reporter.start_step(current_step)
            seven_zip_bin = find_or_bootstrap_7zip(base_install_dir, reporter)

        # Step 2 & 3: Download & Atomic Extract/Deploy inside ~/Documents/Apps/.tmp
        dl_work_dir = make_sandbox_temp_dir(base_install_dir, prefix=f"dl_{app_id}_")
        try:
            tmp_file = dl_work_dir / filename

            current_step = "Downloading"
            reporter.start_step(current_step)
            download_file(download_url, tmp_file, reporter)

            current_step = "Verifying download"
            reporter.start_step(current_step)
            verify_download_checksum(app, tmp_file, filename)
            reporter.set_detail("ok" if app.get("sha256") else "no checksum configured")

            target_name = app.get("target_filename") or app.get("target_exe") or filename
            current_step = "Extracting" if archive_type in ("zip", "7z") else "Installing file"
            reporter.start_step(current_step)
            install_archive_or_file(
                archive_type=archive_type,
                downloaded_file=tmp_file,
                app_dir=app_dir,
                base_install_dir=base_install_dir,
                seven_zip_bin=seven_zip_bin,
                strip_root=bool(app.get("strip_root_folder", False)),
                preserve_dirs=preserve_dirs,
                in_place=in_place,
                target_filename=target_name,
                extract_include=app.get("extract_include"),
                nested_archive=app.get("nested_archive"),
                preserve_files=preserve_files,
                sink=reporter,
            )
        finally:
            cleanup_sandbox_temp_dir(dl_work_dir, base_install_dir)

        # Step 4: Fetch or extract custom application icon (non-fatal warning if optional icon fails)
        downloaded_icon_path: Path | None = None
        if app.get("icon_url") or app.get("icon_from_archive"):
            current_step = "Setting up icon"
            reporter.start_step(current_step)
            try:
                downloaded_icon_path = install_app_icon(app, app_dir, reporter)
            except Exception as icon_exc:
                non_fatal_warnings.append(f"Icon setup skipped: {icon_exc}")

        # Step 5: Create wrapper scripts inside Documents/Apps/<id>
        wrappers = app.get("wrappers", [])
        if wrappers:
            current_step = "Creating wrappers"
            reporter.start_step(current_step)
            create_wrappers(app_dir, wrappers, reporter)

        # Step 6: Update User PATH (with [ WAIT ] if another thread holds _PATH_LOCK)
        bin_dirs = app.get("bin_dirs", [])
        if bin_dirs:
            current_step = "Updating User PATH"
            reporter.start_step(current_step)
            bin_paths = [(app_dir / rel_dir).resolve() for rel_dir in bin_dirs]
            path_entries_added.extend(add_to_user_path(bin_paths, reporter))

        # Step 7: Create Shortcuts
        shortcuts = app.get("shortcuts", [])
        if shortcuts:
            current_step = "Creating shortcuts"
            reporter.start_step(current_step)
            start_menu_root = get_appdata_dir() / "Microsoft" / "Windows" / "Start Menu" / "Programs"
            if start_menu_subfolder:
                start_menu_root = start_menu_root / start_menu_subfolder
            desktop_dir = Path(os.path.expanduser("~")) / "Desktop"

            # Record where shortcuts live so every out-of-Apps path is logged.
            try:
                record_external_paths(
                    base_install_dir,
                    start_menu_dir=start_menu_root,
                    desktop_dir=desktop_dir if create_desktop else None,
                )
            except Exception:
                pass

            for sc in shortcuts:
                target_rel = sc.get("target") or sc.get("exe")
                if not target_rel:
                    raise ValueError(f"Shortcut '{sc.get('name', '?')}' is missing 'target'.")
                target_path = find_executable_fallback(app_dir, target_rel)
                if not target_path:
                    raise FileNotFoundError(f"Shortcut target not found: {app_dir / target_rel}")

                icon_cfg = sc.get("icon", "")
                if not icon_cfg:
                    if downloaded_icon_path and downloaded_icon_path.exists():
                        icon_location = f"{downloaded_icon_path},0"
                    else:
                        icon_location = f"{target_path},0"
                elif "," in icon_cfg or "%" in icon_cfg:
                    icon_location = icon_cfg
                else:
                    icon_file = find_executable_fallback(app_dir, icon_cfg)
                    if icon_file:
                        icon_location = f"{icon_file},0"
                    elif downloaded_icon_path and downloaded_icon_path.exists():
                        icon_location = f"{downloaded_icon_path},0"
                    else:
                        icon_location = f"{target_path},0"

                sc_filename = f"{sc['name']}.lnk"
                args = sc.get("args", "").replace("{app_dir}", str(app_dir))
                via_cmd = bool(sc.get("via_cmd", False))

                sm_lnk = (start_menu_root / sc_filename).resolve()
                create_windows_shortcut(sm_lnk, target_path, icon_location, args, via_cmd=via_cmd)
                external_files_created.append(str(sm_lnk))

                if create_desktop:
                    dt_lnk = (desktop_dir / sc_filename).resolve()
                    create_windows_shortcut(dt_lnk, target_path, icon_location, args, via_cmd=via_cmd)
                    external_files_created.append(str(dt_lnk))

                reporter.set_detail(sc["name"])

        # Step 8: Register File Explorer Context Menus
        context_menus = app.get("context_menus", [])
        if context_menus:
            current_step = "Adding context menus"
            reporter.start_step(current_step)
            registry_keys_created.extend(register_context_menus(app_dir, context_menus, reporter))

        # Step 9: First-run bootstrap (skipped during background startup updates)
        post_run = app.get("post_install_run")
        if post_run and not is_auto_update:
            current_step = "Running first-time setup"
            reporter.start_step(current_step)
            try:
                run_target = find_executable_fallback(app_dir, post_run["target"])
                if not run_target:
                    raise FileNotFoundError(f"Post-install target not found: {post_run['target']}")
                reporter.set_detail(run_target.name)
                run_args = post_run.get("args", "").replace("{app_dir}", str(app_dir))
                cmd = [str(run_target)] + ([run_args] if run_args else [])
                if post_run.get("wait", False):
                    subprocess.run(cmd, cwd=str(run_target.parent), check=False)
                else:
                    subprocess.Popen(cmd, cwd=str(run_target.parent))
            except Exception as post_exc:
                non_fatal_warnings.append(f"First-time setup skipped: {post_exc}")

        # Step 10: Record receipt in install_log.json (with [ WAIT ] if another thread holds _LOG_LOCK)
        current_step = "Recording install log"
        reporter.start_step(current_step, "install_log.json")
        record_app_log(
            base_install_dir,
            manifest_hash,
            app_id,
            app_name,
            app_config_hash,
            filename,
            app_dir,
            external_files_created,
            path_entries_added,
            registry_keys_created,
            reporter=reporter,
        )

        if non_fatal_warnings:
            warn_summary = "; ".join(non_fatal_warnings)
            reporter.finish_ok(f"{filename} (warnings)")
            return AppInstallReport(
                app_id=app_id,
                app_name=app_name,
                status=OutcomeStatus.OK,
                detail=f"{filename} installed with warning(s): {warn_summary}",
            )

        reporter.finish_ok(filename)
        return AppInstallReport(
            app_id=app_id,
            app_name=app_name,
            status=OutcomeStatus.OK,
            detail=f"{filename} -> {app_dir}",
        )

    except AbortInstallation:
        reporter.finish_skipped("Cancelled")
        return AppInstallReport(app_id, app_name, OutcomeStatus.SKIPPED, "Cancelled by user.")
    except Exception as exc:
        return fail_report(
            current_step,
            exc,
            next_step=f"Verify network/files or close {app_name} if running, then retry.",
        )


def run_parallel_batch_once(
    apps_to_run: list[dict],
    manifest_hash: str,
    base_install_dir: Path,
    start_menu_subfolder: str,
    create_desktop: bool,
    force_reinstall_map: dict[str, bool],
    is_auto_update: bool,
    pre_resolved_map: dict[str, tuple[str, str]],
    sink_factory: Callable[[str], ProgressSink] | None = None,
) -> dict[str, AppInstallReport]:
    """Runs a single parallel pass over `apps_to_run` with a live MultiInstallBoard."""
    board = MultiInstallBoard(apps_to_run)
    board.start()
    reports_by_id: dict[str, AppInstallReport] = {}
    worker_count = min(MAX_PARALLEL_INSTALLS, len(apps_to_run))

    try:
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            future_to_app = {}
            for app in apps_to_run:
                aid = app["id"]
                # The board still receives updates; an optional extra sink lets
                # another front end (the web page) watch the same progress.
                reporter = AppRowReporter(board, aid)
                if sink_factory is not None:
                    reporter.attach_observer(sink_factory(aid))
                fut = executor.submit(
                    install_app_worker,
                    app=app,
                    manifest_hash=manifest_hash,
                    base_install_dir=base_install_dir,
                    start_menu_subfolder=start_menu_subfolder,
                    create_desktop=create_desktop,
                    reporter=reporter,
                    force_reinstall=force_reinstall_map.get(aid, False),
                    is_auto_update=is_auto_update,
                    pre_resolved=pre_resolved_map.get(aid),
                )
                future_to_app[fut] = app

            for fut in as_completed(future_to_app):
                app = future_to_app[fut]
                try:
                    rep = fut.result()
                except Exception as exc:
                    rep = AppInstallReport(
                        app_id=app["id"],
                        app_name=app["name"],
                        status=OutcomeStatus.FAILED,
                        detail=f"{type(exc).__name__}: {exc}",
                        failed_step="Worker execution",
                    )
                reports_by_id[app["id"]] = rep
    except KeyboardInterrupt:
        _CANCEL_EVENT.set()
        board.stop()
        raise AbortInstallation("Parallel installation interrupted by user (Ctrl+C).")
    finally:
        board.stop()

    return reports_by_id


def execute_install_batch_with_recovery(
    selected_apps: list[dict],
    manifest_hash: str,
    base_install_dir: Path,
    start_menu_subfolder: str,
    create_desktop: bool,
    force_reinstall_map: dict[str, bool] | None = None,
    is_auto_update: bool = False,
    pre_resolved_map: dict[str, tuple[str, str]] | None = None,
    non_interactive: bool = False,
    sink_factory: Callable[[str], ProgressSink] | None = None,
) -> list[AppInstallReport]:
    """
    Runs `selected_apps` concurrently, then offers per-app selective retry/skip
    recovery if any installations failed.

    With `non_interactive`, no retry prompt is shown and failed apps are
    returned as FAILED, so a one-shot caller (e.g. `--install` or the web page) gets
    the real outcome instead of a silent skip.
    """
    _CANCEL_EVENT.clear()
    force_map = dict(force_reinstall_map or {})
    resolved_map = dict(pre_resolved_map or {})
    apps_by_id = {app["id"]: app for app in selected_apps}
    ordered_ids = [app["id"] for app in selected_apps]

    print(f"\n=== Processing {len(selected_apps)} App(s) in Parallel (up to {min(MAX_PARALLEL_INSTALLS, len(selected_apps))} threads) ===")
    final_reports = run_parallel_batch_once(
        apps_to_run=selected_apps,
        manifest_hash=manifest_hash,
        base_install_dir=base_install_dir,
        start_menu_subfolder=start_menu_subfolder,
        create_desktop=create_desktop,
        force_reinstall_map=force_map,
        is_auto_update=is_auto_update,
        pre_resolved_map=resolved_map,
        sink_factory=sink_factory,
    )

    while True:
        failed_reports = [
            final_reports[aid]
            for aid in ordered_ids
            if final_reports[aid].status == OutcomeStatus.FAILED
        ]
        if not failed_reports:
            break

        print("\n============================================================")
        print(f"  [!] {len(failed_reports)} APP(S) ENCOUNTERED ERRORS")
        print("============================================================")
        for idx, rep in enumerate(failed_reports, start=1):
            step_info = f" at '{rep.failed_step}'" if rep.failed_step else ""
            print(f"  {idx}. {rep.app_name} ({rep.app_id}) - failed{step_info}:")
            print(f"     {rep.detail}")
        print("\n  A. Retry ALL failed apps")
        print("  S. Skip all remaining failed apps")

        if not can_prompt_user():
            # No console to ask in. A one-shot --install run (non_interactive)
            # must keep failures as FAILED so the caller can report them;
            # otherwise they would be silently rewritten as SKIPPED.
            if non_interactive:
                break
            for rep in failed_reports:
                final_reports[rep.app_id] = AppInstallReport(
                    app_id=rep.app_id,
                    app_name=rep.app_name,
                    status=OutcomeStatus.SKIPPED,
                    detail=f"Skipped in non-interactive mode after error: {rep.detail}",
                    next_step=rep.next_step,
                )
            break

        choice = safe_input(
            "\nSelect failed apps to retry (e.g. 1,2 | A | S): ",
            default="s",
        ).strip().lower()

        if choice in ("s", "skip", "e", "exit", ""):
            for rep in failed_reports:
                final_reports[rep.app_id] = AppInstallReport(
                    app_id=rep.app_id,
                    app_name=rep.app_name,
                    status=OutcomeStatus.SKIPPED,
                    detail=f"Skipped by user after error: {rep.detail}",
                    next_step=rep.next_step,
                )
            break

        if choice in ("a", "all"):
            retry_ids = {rep.app_id for rep in failed_reports}
        else:
            picked_indices: set[int] = set()
            for part in choice.split(","):
                part = part.strip()
                if part.isdigit() and 1 <= int(part) <= len(failed_reports):
                    picked_indices.add(int(part) - 1)
            if not picked_indices:
                print("  Please enter valid number(s), A, or S.")
                continue
            retry_ids = {failed_reports[i].app_id for i in picked_indices}

        # Mark any unpicked failed apps as explicitly skipped
        for rep in failed_reports:
            if rep.app_id not in retry_ids:
                final_reports[rep.app_id] = AppInstallReport(
                    app_id=rep.app_id,
                    app_name=rep.app_name,
                    status=OutcomeStatus.SKIPPED,
                    detail=f"Skipped by user after error: {rep.detail}",
                    next_step=rep.next_step,
                )

        # Clear cached URLs for retried apps in case the download URL expired
        for aid in retry_ids:
            resolved_map.pop(aid, None)

        apps_to_retry = [apps_by_id[aid] for aid in ordered_ids if aid in retry_ids]
        print(f"\n=== Retrying {len(apps_to_retry)} Selected App(s) ===")
        retry_results = run_parallel_batch_once(
            apps_to_run=apps_to_retry,
            manifest_hash=manifest_hash,
            base_install_dir=base_install_dir,
            start_menu_subfolder=start_menu_subfolder,
            create_desktop=create_desktop,
            force_reinstall_map=force_map,
            is_auto_update=is_auto_update,
            pre_resolved_map=resolved_map,
            sink_factory=sink_factory,
        )
        final_reports.update(retry_results)

    return [final_reports[aid] for aid in ordered_ids]


def print_session_summary(reports: list[AppInstallReport]) -> None:
    if not reports:
        return
    print("\n============================================================")
    print("  SESSION SUMMARY")
    print("============================================================")
    for rep in reports:
        tag = {
            OutcomeStatus.OK: BADGE_OK,
            OutcomeStatus.SKIPPED: BADGE_SKIP,
            OutcomeStatus.FAILED: BADGE_FAIL,
        }[rep.status]
        print(f"  {tag} {rep.app_name} ({rep.app_id}): {rep.detail}")
        if rep.next_step:
            print(f"           Next step: {rep.next_step}")
    print("============================================================")


def uninstall_app(app_id: str, base_install_dir: Path) -> AppInstallReport:
    log_data = load_install_log(base_install_dir)
    entry = log_data.get("apps", {}).get(app_id)
    if not entry:
        return AppInstallReport(
            app_id=app_id,
            app_name=app_id,
            status=OutcomeStatus.SKIPPED,
            detail="Not found in install_log.json.",
        )

    app_name = entry.get("name", app_id)
    print(f"\n=== Uninstalling {app_name} ===")

    app_dir = Path(entry["app_dir"]) if entry.get("app_dir") else (base_install_dir / app_id).resolve()
    if is_active_interpreter(app_dir):
        return AppInstallReport(
            app_id=app_id,
            app_name=app_name,
            status=OutcomeStatus.SKIPPED,
            detail="This is the Python interpreter running the installer and cannot remove itself.",
            next_step="Close this window; delete the 'python' folder by hand only if you no longer need it.",
        )

    warnings = cleanup_app_artifacts_interactive(app_id, base_install_dir)

    if app_dir.exists():
        return AppInstallReport(
            app_id=app_id,
            app_name=app_name,
            status=OutcomeStatus.FAILED,
            detail=f"App folder still exists ({'; '.join(warnings)}).",
            next_step=f"Close {app_name} if running, then run [U]ninstall again.",
        )

    def step_update_log(step: StepSpinner) -> None:
        with _LOG_LOCK:
            fresh_log = _load_install_log_unlocked(base_install_dir)
            fresh_log.get("apps", {}).pop(app_id, None)
            fresh_log["last_run"] = datetime.now(timezone.utc).isoformat()
            _save_install_log_unlocked(base_install_dir, fresh_log)
        step.set_detail("install_log.json")

    log_outcome = run_step("Updating install log...", step_update_log, allow_skip=False)
    if not log_outcome.is_ok:
        return AppInstallReport(
            app_id=app_id,
            app_name=app_name,
            status=OutcomeStatus.FAILED,
            detail=f"Removed files, but failed to update install_log.json ({log_outcome.error}).",
        )

    return AppInstallReport(
        app_id=app_id,
        app_name=app_name,
        status=OutcomeStatus.OK,
        detail="Uninstalled cleanly.",
    )


def detect_available_updates(
    manifest: dict,
    base_install_dir: Path,
) -> UpdateCheckResult:
    """
    Checks all currently logged apps against the manifest and upstream releases.
    Returns both update candidates and any per-app resolution errors so nothing fails silently.
    """
    result = UpdateCheckResult()
    log_data = load_install_log(base_install_dir)
    logged_apps = log_data.get("apps", {})
    if not logged_apps:
        return result

    apps_by_id = {app["id"]: app for app in manifest.get("apps", [])}

    for app_id, entry in list(logged_apps.items()):
        app = apps_by_id.get(app_id)
        if not app or app.get("auto_update") is False:
            continue

        current_cfg_hash = compute_json_sha256(app)
        stored_cfg_hash = entry.get("config_hash")
        config_changed = bool(stored_cfg_hash and stored_cfg_hash != current_cfg_hash)

        # Self-updating apps that were seeded once should not be checked for a
        # newer upstream asset, but a changed manifest config still re-seeds.
        if app.get("install_once"):
            if config_changed:
                result.candidates.append({
                    "app": app,
                    "reason": "Manifest configuration changed (re-seed)",
                    "force_reinstall": True,
                    "pre_resolved": None,
                })
            continue

        if app.get("url") and not app.get("github_repo"):
            if config_changed:
                result.candidates.append({
                    "app": app,
                    "reason": "Manifest configuration changed",
                    "force_reinstall": True,
                    "pre_resolved": None,
                })
            continue

        try:
            download_url, latest_filename = resolve_download_url(app)
        except Exception as exc:
            result.errors.append((app["name"], str(exc)))
            continue

        installed_filename = entry.get("asset_filename")
        if config_changed or not installed_filename or latest_filename != installed_filename:
            if config_changed:
                reason = "Manifest configuration changed (reinstall recommended)"
            else:
                reason = f"{installed_filename or 'unknown'} -> {latest_filename}"
            result.candidates.append({
                "app": app,
                "reason": reason,
                "force_reinstall": config_changed,
                "pre_resolved": (download_url, latest_filename),
            })

    return result


def run_interactive_updates_prompt(
    check_result: UpdateCheckResult,
    manifest_hash: str,
    base_install_dir: Path,
    start_menu_subfolder: str,
    create_desktop: bool,
) -> None:
    """
    Interactive prompt shown only when updates or config changes are found.
    """
    candidates = check_result.candidates
    print("\n============================================================")
    print(f"  PORTABLE APPS UPDATE AVAILABLE ({len(candidates)} app(s))")
    print("============================================================")

    if check_result.errors:
        print("\n  [!] Could not check some apps:")
        for app_name, err_text in check_result.errors:
            print(f"      - {app_name}: {err_text}")

    items = [item["app"] for item in candidates]
    status_by_id = {item["app"]["id"]: f"  [{item['reason']}]" for item in candidates}
    selected_apps, state = interactive_select_items(
        items,
        title=f"{len(items)} update(s) available - select updates to apply",
        all_label="Update ALL",
        status_by_id=status_by_id,
    )
    if state == "empty":
        print("Updates skipped. Exiting.")
        time.sleep(1.0)
        return

    selected_ids = {app["id"] for app in selected_apps}
    selected = [item for item in candidates if item["app"]["id"] in selected_ids]

    force_map = {item["app"]["id"]: bool(item["force_reinstall"]) for item in selected}
    resolved_map = {
        item["app"]["id"]: item["pre_resolved"]
        for item in selected
        if item.get("pre_resolved") is not None
    }

    reports = execute_install_batch_with_recovery(
        selected_apps=selected_apps,
        manifest_hash=manifest_hash,
        base_install_dir=base_install_dir,
        start_menu_subfolder=start_menu_subfolder,
        create_desktop=create_desktop,
        force_reinstall_map=force_map,
        is_auto_update=True,
        pre_resolved_map=resolved_map,
    )

    update_run_metadata(base_install_dir, manifest_hash)
    print_session_summary(reports)
    safe_input("\nPress Enter to close this window...", default="")


def run_check_updates_mode(
    manifest: dict,
    manifest_hash: str,
    base_install_dir: Path,
    start_menu_subfolder: str,
    create_desktop: bool,
) -> None:
    """
    Runs silently on Windows startup (--check-updates).
    Exits with zero UI if no updates exist; opens an interactive console window
    only if updates are found.
    """
    if is_startup_updater_enabled(base_install_dir):
        try:
            dest_script = sync_updater_bundle(base_install_dir)
            write_startup_shortcut(base_install_dir, dest_script)
        except Exception:
            pass

    check_result = detect_available_updates(manifest, base_install_dir)
    update_run_metadata(base_install_dir, manifest_hash)

    if not check_result.candidates:
        if has_console_window():
            print("All installed portable apps are up to date.")
            if check_result.errors:
                print("\nWarnings while checking some apps:")
                for app_name, err_text in check_result.errors:
                    print(f"  - {app_name}: {err_text}")
        return

    if not has_console_window():
        py_console, _ = get_python_executables()
        script_path = Path(__file__).resolve()
        creation_flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
        subprocess.Popen(
            [str(py_console), str(script_path), "--apply-updates", "--skip-self-update"],
            cwd=str(script_path.parent),
            creationflags=creation_flags,
        )
        return

    run_interactive_updates_prompt(
        check_result,
        manifest_hash,
        base_install_dir,
        start_menu_subfolder,
        create_desktop,
    )


def prompt_startup_preference(base_install_dir: Path) -> None:
    if is_startup_updater_enabled(base_install_dir) or not can_prompt_user():
        return
    print()
    while True:
        ans = safe_input(
            "Would you like this script to silently check for updates on Windows startup? (y/n): ",
            default="n",
        ).strip().lower()
        if ans in ("y", "yes"):
            if enable_startup_updater(base_install_dir):
                print("  Silent startup update check enabled! It will only pop up if an update is found.")
            return
        if ans in ("n", "no", ""):
            print("  Skipped startup update check (you can enable it anytime from the main menu).")
            return
        print("  Please enter Y or N.")


def run_uninstall_menu(base_install_dir: Path) -> None:
    log_data = load_install_log(base_install_dir)
    installed = log_data.get("apps", {})
    if not installed:
        print("\nNo logged installations found in install_log.json.")
        return

    items = [
        {"id": aid, "name": info.get("name", aid)}
        for aid, info in installed.items()
    ]
    status_by_id = {}
    locked_ids: set[str] = set()
    for aid, info in installed.items():
        ext_count = len(info.get("external_files", []))
        updated_str = format_timestamp_local(info.get("updated_at"))
        app_dir = Path(info["app_dir"]) if info.get("app_dir") else (base_install_dir / aid).resolve()
        if is_active_interpreter(app_dir):
            status_by_id[aid] = "  [INTEGRAL - in use, cannot be removed here]"
            locked_ids.add(aid)
        else:
            status_by_id[aid] = f"  [installed {updated_str}, {ext_count} external file(s)]"

    selected_items, state = interactive_select_items(
        items,
        title=f"{len(items)} installed app(s) - select apps to uninstall",
        all_label="Uninstall ALL",
        status_by_id=status_by_id,
        locked_ids=locked_ids,
    )
    if state == "empty":
        print("No apps uninstalled. Exiting.")
        return

    reports: list[AppInstallReport] = []
    for item in selected_items:
        reports.append(uninstall_app(item["id"], base_install_dir))

    remaining = load_install_log(base_install_dir).get("apps", {})
    if not remaining and is_startup_updater_enabled(base_install_dir):
        disable_startup_updater(base_install_dir)

    print_session_summary(reports)


def _parse_selection_tokens(text: str, count: int) -> list[int]:
    """
    Parses a free-form selection string into zero-based indices.

    Accepts comma/space separated numbers and ranges ("1", "1,3,5",
    "2-6", "1-3,8"). Out-of-range and non-numeric tokens are ignored so a
    typo in a long list never aborts the whole session.
    """
    picked: set[int] = set()
    for token in re.split(r"[,\s]+", text.strip()):
        if not token:
            continue
        range_match = re.fullmatch(r"(\d+)\s*-\s*(\d+)", token)
        if range_match:
            start, end = int(range_match.group(1)), int(range_match.group(2))
            if start > end:
                start, end = end, start
            for n in range(start, end + 1):
                if 1 <= n <= count:
                    picked.add(n - 1)
            continue
        if token.isdigit() and 1 <= int(token) <= count:
            picked.add(int(token) - 1)
    return sorted(picked)


def _match_query(item: dict, query: str) -> bool:
    """Case-insensitive substring match across an item's name, id and tags."""
    haystack = " ".join(
        str(item.get(k) or "") for k in ("name", "id", "category", "description")
    ).lower()
    tags = item.get("tags") or []
    if isinstance(tags, list):
        haystack += " " + " ".join(str(t) for t in tags).lower()
    return all(term in haystack for term in query.lower().split())


def render_paged_list(
    items: list[dict],
    *,
    page_size: int = 25,
    page: int = 0,
    selected_ids: set[str] | None = None,
    status_by_id: dict[str, str] | None = None,
    start_index: int = 1,
) -> tuple[int, int]:
    """
    Prints a page of `items` and returns (page, page_count).

    Shows each item's 1-based index (continuing across pages), its name, id,
    optional status suffix, and a selected/checked marker.
    """
    selected_ids = selected_ids or set()
    status_by_id = status_by_id or {}
    total = len(items)
    page_count = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, page_count - 1))
    start = page * page_size
    end = min(total, start + page_size)

    for offset, item in enumerate(items[start:end]):
        idx = start + offset + start_index
        marker = "(*)" if item["id"] in selected_ids else "   "
        status = status_by_id.get(item["id"], "")
        print(f"  {idx:>4}. {marker} {item.get('name', item['id'])} ({item['id']}){status}")

    if page_count > 1:
        print(
            f"\n  Showing {start + 1}-{end} of {total} "
            f"(page {page + 1}/{page_count}). Use [N]ext / [P]rev to page."
        )
    return page, page_count


def interactive_select_items(
    items: list[dict],
    *,
    title: str,
    all_label: str,
    status_by_id: dict[str, str] | None = None,
    page_size: int = 25,
    allow_all: bool = True,
    default: str = "e",
    locked_ids: set[str] | None = None,
) -> tuple[list[dict], str]:
    """
    Searchable, paged multi-select menu that scales to hundreds of entries.

    Commands:
      numbers/ranges  toggle selection       (e.g. 1,3,5-9)
      /<text>         search by name/id/tag  ("/" alone clears the search)
      n / p           next / previous page
      c               clear current selection
      a               select all (in current filter)
      e (or Enter)    finish / exit

    Returns (selected_items_in_manifest_order, "ok" | "empty").
    The selection persists across searches, so users can filter, pick a few,
    search again, pick more, and finish once.
    """
    selected_ids: set[str] = set()
    ordered_ids = [item["id"] for item in items]
    query = ""
    page = 0
    total = len(items)

    while True:
        filtered = [it for it in items if not query or _match_query(it, query)]
        header = title
        if query:
            header += f"  [filter: '{query}' - {len(filtered)} match(es)]"
        print(f"\n  {header}")
        if not filtered:
            print("  No apps match your search.")
        else:
            page, _ = render_paged_list(
                filtered,
                page_size=page_size,
                page=page,
                selected_ids=selected_ids,
                status_by_id=status_by_id,
            )

        sel_count = len(selected_ids)
        hints = ["1,3,5-9 = toggle", "/text = search"]
        if len(filtered) > page_size:
            hints += ["n = next", "p = prev"]
        if sel_count:
            hints.append("c = clear")
        if allow_all:
            hints.append(f"a = {all_label}")
        hints.append("e = done")
        print(f"\n  Selected: {sel_count}/{total}.  [{'] ['.join(hints)}]")

        raw = safe_input("  > ", default=default).strip()
        lowered = raw.lower()

        if raw.startswith("/"):
            query = raw[1:].strip()
            page = 0
            continue
        if lowered in ("n", "next"):
            page += 1
            continue
        if lowered in ("p", "prev", "previous"):
            page -= 1
            continue
        if lowered == "c":
            selected_ids.clear()
            continue
        if lowered in ("e", "exit", "done", ""):
            chosen = [it for it in items if it["id"] in selected_ids]
            return chosen, ("ok" if chosen else "empty")
        if allow_all and lowered in ("a", "all"):
            if query:
                for it in filtered:
                    if locked_ids and it["id"] in locked_ids:
                        continue
                    selected_ids.add(it["id"])
            else:
                selected_ids = {oid for oid in ordered_ids if not (locked_ids and oid in locked_ids)}
            continue

        indices = _parse_selection_tokens(raw, len(filtered))
        if not indices:
            print("  Unrecognised input. Enter numbers, a range, /search, n/p, c, a, or e.")
            continue
        for i in indices:
            aid = filtered[i]["id"]
            if locked_ids and aid in locked_ids:
                print(f"  '{filtered[i].get('name', aid)}' is protected and cannot be selected here.")
                continue
            if aid in selected_ids:
                selected_ids.discard(aid)
            else:
                selected_ids.add(aid)


def run_install_menu(
    apps: list[dict],
    manifest_hash: str,
    logged_apps: dict,
    base_install_dir: Path,
    start_menu_subfolder: str,
    create_desktop: bool,
    force_reinstall: bool = False,
) -> None:
    mode_title = "Reinstall (Delete App Folder & Fresh Install)" if force_reinstall else "Install / Update"
    print(f"\nMode: {mode_title}")
    print(f"Install Target: {base_install_dir}")

    # Apps marked "hidden" (e.g. the portable Python the launcher manages) are
    # not offered for manual install, but are still recognized as installed and
    # remain available for uninstall/update.
    selectable_apps = [app for app in apps if not app.get("hidden", False)]

    status_by_id: dict[str, str] = {}
    for app in selectable_apps:
        aid = app["id"]
        if aid not in logged_apps:
            continue
        stored_cfg_hash = logged_apps[aid].get("config_hash")
        current_cfg_hash = compute_json_sha256(app)
        if stored_cfg_hash and stored_cfg_hash != current_cfg_hash:
            status_by_id[aid] = "  [INSTALLED - CONFIG CHANGED]"
        else:
            status_by_id[aid] = "  [INSTALLED]"

    verb = "reinstall" if force_reinstall else "install/update"
    selected_apps, state = interactive_select_items(
        selectable_apps,
        title=f"{len(selectable_apps)} available app(s) - select apps to {verb}",
        all_label="Reinstall ALL" if force_reinstall else "Install / Update ALL",
        status_by_id=status_by_id,
    )

    if state == "empty":
        print("No selection made. Exiting.")
        return

    force_map = {app["id"]: force_reinstall for app in selected_apps}
    reports = execute_install_batch_with_recovery(
        selected_apps=selected_apps,
        manifest_hash=manifest_hash,
        base_install_dir=base_install_dir,
        start_menu_subfolder=start_menu_subfolder,
        create_desktop=create_desktop,
        force_reinstall_map=force_map,
        is_auto_update=False,
    )

    update_run_metadata(base_install_dir, manifest_hash)
    if is_startup_updater_enabled(base_install_dir):
        dest_script = sync_updater_bundle(base_install_dir)
        write_startup_shortcut(base_install_dir, dest_script)

    print_session_summary(reports)
    print(f"\nApps & install_log.json are in: {base_install_dir}")
    print("Note: Restart any open terminals for User PATH changes to take effect.")
    prompt_startup_preference(base_install_dir)


def _extract_flag_value(raw_args: list[str], flag: str) -> str | None:
    """Returns the value after `flag`, or None if the flag is absent."""
    for index, arg in enumerate(raw_args):
        if arg.lower() == flag.lower() and index + 1 < len(raw_args):
            return raw_args[index + 1]
        prefix = flag.lower() + "="
        if arg.lower().startswith(prefix):
            return arg[len(prefix):]
    return None


def main() -> None:
    if os.name != "nt":
        print("This installer is designed for Windows.")
        sys.exit(1)

    ensure_valid_stdio()
    raw_args = sys.argv[1:]
    args = {a.lower() for a in raw_args}

    try:
        # Step 0: Check if setup_apps.py itself has an update on GitHub before loading manifest
        check_and_perform_self_update(raw_args)

        manifest = load_manifest()
        current_manifest_hash = compute_json_sha256(manifest)
        base_install_dir = Path(os.path.expanduser(manifest.get("install_dir", "~/Documents/Apps"))).resolve()
        start_menu_subfolder = str(manifest.get("start_menu_subfolder", "")).strip()
        create_desktop = bool(manifest.get("create_desktop_shortcuts", False))
        apps = manifest["apps"]

        # If we're running on the launcher-provided portable Python, mark it as
        # installed so the manifest's 'python' entry reflects reality.
        try:
            register_portable_interpreter(base_install_dir, manifest, current_manifest_hash)
        except Exception:
            pass

        if "--serve" in args or "--web-mode" in args:
            sys.exit(
                run_web_mode(
                    manifest,
                    current_manifest_hash,
                    base_install_dir,
                    start_menu_subfolder,
                    create_desktop,
                    open_browser="--no-browser" not in args,
                )
            )

        install_arg = _extract_flag_value(raw_args, "--install")
        if install_arg is not None:
            sys.exit(
                run_headless_install(
                    install_arg,
                    manifest,
                    current_manifest_hash,
                    base_install_dir,
                    start_menu_subfolder,
                    create_desktop,
                )
            )

        if "--enable-startup" in args:
            enable_startup_updater(base_install_dir)
            return

        if "--disable-startup" in args:
            disable_startup_updater(base_install_dir)
            return

        if "--check-updates" in args:
            run_check_updates_mode(
                manifest,
                current_manifest_hash,
                base_install_dir,
                start_menu_subfolder,
                create_desktop,
            )
            return

        if "--apply-updates" in args:
            check_result = detect_available_updates(manifest, base_install_dir)
            if not check_result.candidates:
                print("All installed portable apps are up to date.")
                if check_result.errors:
                    print("\nWarnings while checking some apps:")
                    for app_name, err_text in check_result.errors:
                        print(f"  - {app_name}: {err_text}")
                time.sleep(1.5)
                return
            run_interactive_updates_prompt(
                check_result,
                current_manifest_hash,
                base_install_dir,
                start_menu_subfolder,
                create_desktop,
            )
            return

        has_run, last_run_iso, stored_manifest_hash, logged_apps = detect_previous_run(base_install_dir)
        startup_enabled = is_startup_updater_enabled(base_install_dir)

        if has_run:
            formatted_time = format_timestamp_local(last_run_iso)
            manifest_changed = (stored_manifest_hash is None) or (stored_manifest_hash != current_manifest_hash)

            changed_app_names: list[str] = []
            for app in apps:
                aid = app["id"]
                if aid in logged_apps:
                    old_cfg = logged_apps[aid].get("config_hash")
                    if old_cfg and old_cfg != compute_json_sha256(app):
                        changed_app_names.append(app["name"])

            print("\n============================================================")
            print("  NOTICE: This setup script has already been run.")
            print(f"  Last run: {formatted_time}")
            print(f"  Startup auto-update: {'ENABLED (silent)' if startup_enabled else 'DISABLED'}")
            if logged_apps:
                names = ", ".join(info.get("name", aid) for aid, info in logged_apps.items())
                print(f"  Installed apps ({len(logged_apps)}): {names}")

            if manifest_changed:
                print("\n  [!] MANIFEST CHANGED:")
                print("      The manifest hash differs from the previous run.")
                if changed_app_names:
                    print(f"      Modified app configs: {', '.join(changed_app_names)}")
                print("      Recommendation: Choose [R]einstall to delete the app")
                print("      folder(s) and install fresh rather than updating in place.")
            else:
                print(f"  Manifest hash: {current_manifest_hash[:12]}... (unchanged)")
            print("============================================================")

            while True:
                toggle_label = "Disable" if startup_enabled else "Enable"
                mode = safe_input(
                    f"\nChoose: [I]nstall/Update, [R]einstall, [U]ninstall, [T]oggle startup ({toggle_label}), or [E]xit: ",
                    default="e",
                ).strip().lower()
                if mode in ("i", "install", "update"):
                    run_install_menu(
                        apps,
                        current_manifest_hash,
                        logged_apps,
                        base_install_dir,
                        start_menu_subfolder,
                        create_desktop,
                        force_reinstall=False,
                    )
                    return
                if mode in ("r", "reinstall"):
                    run_install_menu(
                        apps,
                        current_manifest_hash,
                        logged_apps,
                        base_install_dir,
                        start_menu_subfolder,
                        create_desktop,
                        force_reinstall=True,
                    )
                    return
                if mode in ("u", "uninstall"):
                    run_uninstall_menu(base_install_dir)
                    return
                if mode in ("t", "toggle", "startup"):
                    if startup_enabled:
                        disable_startup_updater(base_install_dir)
                    else:
                        enable_startup_updater(base_install_dir)
                    startup_enabled = is_startup_updater_enabled(base_install_dir)
                    continue
                if mode in ("e", "exit", "q", "quit"):
                    print("Exiting without making changes.")
                    return
                print("Please enter I, R, U, T, or E.")
        else:
            run_install_menu(
                apps,
                current_manifest_hash,
                logged_apps,
                base_install_dir,
                start_menu_subfolder,
                create_desktop,
                force_reinstall=False,
            )

    except AbortInstallation as abort_exc:
        print(f"\n[!] {abort_exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n[!] Operation cancelled by user (Ctrl+C).")
        sys.exit(130)
    except (ManifestValidationError, FileNotFoundError) as cfg_exc:
        print(f"\n[!] Configuration Error: {cfg_exc}")
        print("    Next step: Fix apps.json or verify MANIFEST_URL at the top of setup_apps.py.")
        sys.exit(2)


if __name__ == "__main__":
    main()
