"""OS-aware desktop, screen, and input tools for host-agent.

All mouse, keyboard, and screen actions route through DesktopTools so DRY_RUN,
global stop/fail-safe state, audit logging, and Skydive overlay/HUD events are
enforced uniformly across both AI Agent mode and Remote Computer mode.
"""

from __future__ import annotations

import logging
import os
import platform
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from PIL import Image as PILImage
from PIL import ImageDraw, ImageGrab

logger = logging.getLogger("host_agent.tools")

SCREENSHOT_DIR = Path(tempfile.gettempdir()) / "host_agent_screenshots"
AUDIO_DIR = Path(tempfile.gettempdir()) / "host_agent_audio"
MAX_AUDIO_BYTES = 2 * 1024 * 1024
VALID_MOUSE_BUTTONS = frozenset({"left", "right", "middle"})
VALID_FIELD_TYPES = frozenset({"normal", "password", "payment"})


class AbortError(RuntimeError):
    """Raised when execution is aborted via /stop, fail-safe corner, or mouse override."""


def env_bool(name: str, default: bool = False) -> bool:
    """Parse a boolean environment variable cleanly."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class RuntimeState:
    """Thread-safe shared execution state for the active desktop session."""

    dry_run: bool = field(default_factory=lambda: env_bool("DRY_RUN", False))
    mouse_override: bool = field(default_factory=lambda: env_bool("MOUSE_OVERRIDE", True))
    stop_requested: bool = False
    stop_reason: str | None = None
    actions_taken: list[dict[str, Any]] = field(default_factory=list)
    latest_screenshot_path: str | None = None
    last_agent_mouse_pos: tuple[int, int] | None = None
    agent_moving_mouse: bool = False
    event_callback: Callable[[dict[str, Any]], None] | None = None
    overlay_callback: Callable[[dict[str, Any]], None] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def reset_for_run(self) -> None:
        """Clear per-run stop state and recorded actions for a fresh task."""
        with self._lock:
            self.stop_requested = False
            self.stop_reason = None
            self.actions_taken = []
            self.last_agent_mouse_pos = None
            self.agent_moving_mouse = False

    def request_stop(self, reason: str = "Stopped by user") -> None:
        """Engage the global stop latch immediately."""
        with self._lock:
            self.stop_requested = True
            self.stop_reason = reason
        self.emit_event({"type": "stopped", "reason": reason})

    def is_stopped(self) -> bool:
        """Return whether a stop has been requested."""
        with self._lock:
            return self.stop_requested

    def check_aborted(self) -> None:
        """Raise AbortError if the stop switch has been triggered."""
        with self._lock:
            if self.stop_requested:
                raise AbortError(self.stop_reason or "Task aborted")

    def record_action(self, entry: dict[str, Any]) -> None:
        """Append an action audit entry and notify listeners."""
        with self._lock:
            self.actions_taken.append(entry)
        self.emit_event({"type": "action", "action": entry})
        if self.overlay_callback is not None:
            try:
                self.overlay_callback(entry)
            except Exception:
                logger.debug("Overlay callback failed", exc_info=True)

    def get_actions(self) -> list[dict[str, Any]]:
        """Return a shallow copy of recorded actions."""
        with self._lock:
            return list(self.actions_taken)

    def set_latest_screenshot(self, path: str) -> None:
        """Record the latest screenshot path and broadcast a screen update event."""
        with self._lock:
            self.latest_screenshot_path = path
        self.emit_event({"type": "screen_updated", "path": path})

    def emit_event(self, event: dict[str, Any]) -> None:
        """Dispatch a non-blocking event to any subscribed UI/SSE listener."""
        cb = self.event_callback
        if cb is None:
            return
        try:
            cb(event)
        except Exception:
            logger.debug("Event callback failed", exc_info=True)


def _load_pyautogui() -> Any:
    """Import pyautogui lazily and enable its corner fail-safe."""
    import pyautogui  # noqa: PLC0415

    pyautogui.FAILSAFE = True
    return pyautogui


def _read_cursor_pos() -> tuple[int, int] | None:
    """Read current OS mouse coordinates without moving the cursor."""
    if platform.system() == "Darwin":
        try:
            import Quartz  # type: ignore  # noqa: PLC0415

            evt = Quartz.CGEventCreate(None)
            if evt is not None:
                loc = Quartz.CGEventGetLocation(evt)
                return (int(loc.x), int(loc.y))
        except Exception:
            pass
    try:
        pag = _load_pyautogui()
        pos = pag.position()
        return (int(pos[0]), int(pos[1]))
    except Exception:
        return None


class MouseOverrideWatcher:
    """Continuously monitors physical mouse movement while an AI task runs ('The Mouse Wins')."""

    def __init__(
        self,
        state: RuntimeState,
        on_override: Callable[[str], None] | None = None,
        threshold_px: int = 28,
        poll_interval: float = 0.06,
    ) -> None:
        self.state = state
        self.on_override = on_override
        self.threshold_px = threshold_px
        self.poll_interval = poll_interval
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self.state.dry_run or not self.state.mouse_override:
            return
        initial = _read_cursor_pos()
        if initial is None:
            return
        with self.state._lock:
            if self.state.last_agent_mouse_pos is None:
                self.state.last_agent_mouse_pos = initial
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.3)
        self._thread = None

    def _run(self) -> None:
        while not self._stop_evt.is_set() and not self.state.is_stopped():
            time.sleep(self.poll_interval)
            if self._stop_evt.is_set() or self.state.is_stopped():
                break
            with self.state._lock:
                if self.state.agent_moving_mouse:
                    continue
                expected = self.state.last_agent_mouse_pos
            if expected is None:
                continue
            cur = _read_cursor_pos()
            if cur is None:
                continue
            if abs(cur[0] - expected[0]) > self.threshold_px or abs(cur[1] - expected[1]) > self.threshold_px:
                reason = "Mouse moved by user — AI stopped ('The Mouse Wins')"
                self.state.request_stop(reason)
                if self.on_override is not None:
                    try:
                        self.on_override(reason)
                    except Exception:
                        logger.debug("on_override callback failed", exc_info=True)
                break


def _get_screen_metrics(dry_run: bool = False) -> dict[str, Any]:
    """Return OS-aware logical and pixel screen dimensions."""
    system = platform.system()
    if system == "Darwin":
        try:
            import Quartz  # type: ignore  # noqa: PLC0415

            display_id = Quartz.CGMainDisplayID()
            bounds = Quartz.CGDisplayBounds(display_id)
            logical_w = int(bounds.size.width)
            logical_h = int(bounds.size.height)
            pixel_w = int(Quartz.CGDisplayPixelsWide(display_id))
            pixel_h = int(Quartz.CGDisplayPixelsHigh(display_id))
            scale_x = round(pixel_w / logical_w, 2) if logical_w else 1.0
            scale_y = round(pixel_h / logical_h, 2) if logical_h else 1.0
            return {
                "logical_width": logical_w,
                "logical_height": logical_h,
                "pixel_width": pixel_w,
                "pixel_height": pixel_h,
                "scale_x": scale_x,
                "scale_y": scale_y,
            }
        except Exception:
            logger.debug("Quartz display query unavailable, falling back", exc_info=True)

    if not dry_run:
        try:
            pag = _load_pyautogui()
            w, h = pag.size()
            return {
                "logical_width": int(w),
                "logical_height": int(h),
                "pixel_width": int(w),
                "pixel_height": int(h),
                "scale_x": 1.0,
                "scale_y": 1.0,
            }
        except Exception:
            logger.debug("pyautogui.size unavailable", exc_info=True)

    return {
        "logical_width": 1920,
        "logical_height": 1080,
        "pixel_width": 1920,
        "pixel_height": 1080,
        "scale_x": 1.0,
        "scale_y": 1.0,
    }


def _find_window_bounds(window_title: str) -> tuple[int, int, int, int] | None:
    """Find (x, y, width, height) in logical screen coordinates for a matching window."""
    needle = window_title.strip().lower()
    if not needle:
        return None

    system = platform.system()
    if system == "Darwin":
        try:
            import Quartz  # type: ignore  # noqa: PLC0415

            options = (
                Quartz.kCGWindowListOptionOnScreenOnly
                | Quartz.kCGWindowListExcludeDesktopElements
            )
            windows = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID)
            for win in windows or []:
                title = str(win.get("kCGWindowName") or "")
                owner = str(win.get("kCGWindowOwnerName") or "")
                layer = int(win.get("kCGWindowLayer") or 0)
                if layer != 0:
                    continue
                if needle in title.lower() or needle in owner.lower():
                    b = win.get("kCGWindowBounds") or {}
                    w = int(b.get("Width", 0))
                    h = int(b.get("Height", 0))
                    if w > 0 and h > 0:
                        return (int(b.get("X", 0)), int(b.get("Y", 0)), w, h)
        except Exception:
            logger.debug("Quartz window lookup failed", exc_info=True)
        return None

    if system == "Windows":
        try:
            import pygetwindow as gw  # type: ignore  # noqa: PLC0415

            matches = gw.getWindowsWithTitle(window_title)
            for win in matches:
                if win.width > 0 and win.height > 0:
                    return (int(win.left), int(win.top), int(win.width), int(win.height))
        except Exception:
            logger.debug("pygetwindow lookup failed", exc_info=True)
        return None

    if system == "Linux" and shutil.which("wmctrl"):
        try:
            proc = subprocess.run(
                ["wmctrl", "-lG"], capture_output=True, text=True, check=False, timeout=3
            )
            for line in proc.stdout.splitlines():
                parts = line.split(None, 7)
                if len(parts) >= 8 and needle in parts[7].lower():
                    x, y, w, h = int(parts[2]), int(parts[3]), int(parts[4]), int(parts[5])
                    if w > 0 and h > 0:
                        return (x, y, w, h)
        except Exception:
            logger.debug("wmctrl window lookup failed", exc_info=True)
    return None


def _normalize_key_chord(key: str) -> list[str]:
    """Normalize a key name or '+' chord for the current OS."""
    system = platform.system()
    parts = [part.strip().lower() for part in key.split("+") if part.strip()]
    if not parts:
        raise ValueError("Key string must not be empty.")

    mapped: list[str] = []
    for part in parts:
        if part in {"cmd", "command", "super", "meta"}:
            mapped.append("command" if system == "Darwin" else "win")
        elif part in {"control", "ctrl"}:
            mapped.append("ctrl")
        elif part in {"opt", "option", "alt"}:
            mapped.append("option" if system == "Darwin" else "alt")
        elif part in {"return", "enter"}:
            mapped.append("enter")
        elif part == "esc":
            mapped.append("escape")
        else:
            mapped.append(part)
    return mapped


def _macos_type_unicode(text: str) -> bool:
    """Type arbitrary Unicode text via Quartz CGEvent on macOS."""
    if platform.system() != "Darwin":
        return False
    try:
        import Quartz  # type: ignore  # noqa: PLC0415

        source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
        for char in text:
            down = Quartz.CGEventCreateKeyboardEvent(source, 0, True)
            up = Quartz.CGEventCreateKeyboardEvent(source, 0, False)
            Quartz.CGEventKeyboardSetUnicodeString(down, len(char), char)
            Quartz.CGEventKeyboardSetUnicodeString(up, len(char), char)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
            time.sleep(0.005)
        return True
    except Exception:
        logger.debug("Quartz Unicode typing failed", exc_info=True)
        return False


def _create_dry_run_placeholder(
    dest: Path, width: int, height: int, window_title: str | None
) -> None:
    """Generate a lightweight placeholder PNG when DRY_RUN cannot grab a live display."""
    img = PILImage.new("RGB", (min(width, 1280), min(height, 720)), color=(20, 22, 26))
    draw = ImageDraw.Draw(img)
    label = f"HOST AGENT DRY RUN ({width}x{height})"
    if window_title:
        label += f" — Window: {window_title}"
    draw.text((36, 36), label, fill=(225, 232, 240))
    img.save(dest, format="PNG")


class DesktopTools:
    """Modular, OS-aware desktop automation tools bound to a RuntimeState."""

    def __init__(self, state: RuntimeState) -> None:
        self.state = state
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

    def _effective_dry_run(self) -> bool:
        """Respect either RuntimeState.dry_run or live DRY_RUN env override."""
        if os.getenv("DRY_RUN") is not None:
            return env_bool("DRY_RUN", self.state.dry_run)
        return self.state.dry_run

    def _check_safety_before_input(self) -> None:
        """Verify neither stop switch nor human mouse override has tripped."""
        self.state.check_aborted()
        if self._effective_dry_run() or not self.state.mouse_override:
            return
        expected = self.state.last_agent_mouse_pos
        if expected is None:
            return
        try:
            pag = _load_pyautogui()
            cur_x, cur_y = pag.position()
            if abs(cur_x - expected[0]) > 28 or abs(cur_y - expected[1]) > 28:
                self.state.request_stop("Human mouse override detected ('The Mouse Wins')")
                raise AbortError("Human mouse override detected ('The Mouse Wins')")
        except AbortError:
            raise
        except Exception:
            logger.debug("Could not poll mouse position for override", exc_info=True)

    def get_host_status(self) -> dict[str, Any]:
        """Return host OS details, hostname, dry_run state, and active screen resolution."""
        self.state.check_aborted()
        dry_run = self._effective_dry_run()
        metrics = _get_screen_metrics(dry_run=dry_run)
        result = {
            "os": platform.system(),
            "os_release": platform.release(),
            "hostname": socket.gethostname(),
            "dry_run": dry_run,
            "width": metrics["logical_width"],
            "height": metrics["logical_height"],
            **metrics,
        }
        self.state.record_action(
            {
                "tool": "get_host_status",
                "args": {},
                "dry_run": dry_run,
                "status": "ok",
                "timestamp": time.time(),
            }
        )
        return result

    def capture_screen(self, window_title: str | None = None) -> dict[str, Any]:
        """Capture the primary display or matching window to a temp PNG and return metadata."""
        self.state.check_aborted()
        dry_run = self._effective_dry_run()
        metrics = _get_screen_metrics(dry_run=dry_run)
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        filename = f"shot_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.png"
        dest = SCREENSHOT_DIR / filename

        captured_bounds: tuple[int, int, int, int] | None = None
        if window_title:
            captured_bounds = _find_window_bounds(window_title)
            if captured_bounds is None and not dry_run:
                entry = {
                    "tool": "capture_screen",
                    "args": {"window_title": window_title},
                    "dry_run": dry_run,
                    "status": "window_not_found",
                    "timestamp": time.time(),
                }
                self.state.record_action(entry)
                return {
                    "ok": False,
                    "error": f"No visible window matching '{window_title}' was found.",
                    "window_title": window_title,
                    "dry_run": dry_run,
                }

        capture_mode = "display"
        try:
            if captured_bounds is not None:
                x, y, w, h = captured_bounds
                img = ImageGrab.grab(bbox=(x, y, x + w, y + h))
                capture_mode = "window"
            else:
                img = ImageGrab.grab()
            img.save(dest, format="PNG")
            pixel_w, pixel_h = img.size
        except Exception as exc:
            if dry_run:
                _create_dry_run_placeholder(
                    dest, metrics["logical_width"], metrics["logical_height"], window_title
                )
                with PILImage.open(dest) as placeholder:
                    pixel_w, pixel_h = placeholder.size
                capture_mode = "dry_run_placeholder"
            else:
                raise RuntimeError(f"Screen capture failed: {exc}") from exc

        self.state.set_latest_screenshot(str(dest))
        result = {
            "ok": True,
            "path": str(dest),
            "capture_mode": capture_mode,
            "window_title": window_title,
            "width": pixel_w,
            "height": pixel_h,
            "logical_width": captured_bounds[2] if captured_bounds else metrics["logical_width"],
            "logical_height": captured_bounds[3] if captured_bounds else metrics["logical_height"],
            "scale_x": metrics["scale_x"],
            "scale_y": metrics["scale_y"],
            "dry_run": dry_run,
        }
        self.state.record_action(
            {
                "tool": "capture_screen",
                "args": {"window_title": window_title},
                "dry_run": dry_run,
                "status": "ok",
                "path": str(dest),
                "timestamp": time.time(),
            }
        )
        return result

    def click(self, x: int, y: int, button: str = "left") -> dict[str, Any]:
        """Click at logical screen coordinates (x, y) using left, right, or middle button."""
        self._check_safety_before_input()
        btn = button.strip().lower()
        if btn not in VALID_MOUSE_BUTTONS:
            raise ValueError(f"Invalid mouse button '{button}'. Must be one of {sorted(VALID_MOUSE_BUTTONS)}.")
        if x < 0 or y < 0:
            raise ValueError(f"Coordinates must be non-negative, got ({x}, {y}).")

        dry_run = self._effective_dry_run()
        if dry_run:
            logger.info("[DRY_RUN] click(x=%s, y=%s, button=%s)", x, y, btn)
        else:
            pag = _load_pyautogui()
            try:
                with self.state._lock:
                    self.state.agent_moving_mouse = True
                pag.click(x=int(x), y=int(y), button=btn)
                pos_x, pos_y = pag.position()
                with self.state._lock:
                    self.state.last_agent_mouse_pos = (int(pos_x), int(pos_y))
            except pag.FailSafeException as exc:
                self.state.request_stop("PyAutoGUI fail-safe corner triggered")
                raise AbortError("PyAutoGUI fail-safe corner triggered") from exc
            finally:
                with self.state._lock:
                    self.state.agent_moving_mouse = False

        entry = {
            "tool": "click",
            "args": {"x": int(x), "y": int(y), "button": btn},
            "x": int(x),
            "y": int(y),
            "activity_label": f"Clicking ({int(x)}, {int(y)})",
            "dry_run": dry_run,
            "status": "dry_run" if dry_run else "executed",
            "timestamp": time.time(),
        }
        self.state.record_action(entry)
        return {"ok": True, **entry}

    def type_text(self, text: str, field_type: str = "normal") -> dict[str, Any]:
        """Type text at the current focus. Sensitive field_type values are redacted in logs."""
        self._check_safety_before_input()
        ftype = field_type.strip().lower()
        if ftype not in VALID_FIELD_TYPES:
            raise ValueError(f"Invalid field_type '{field_type}'.")

        dry_run = self._effective_dry_run()
        logged_text = "<redacted>" if ftype in {"password", "payment"} else text
        if dry_run:
            logger.info("[DRY_RUN] type_text(text=%r, field_type=%s)", logged_text, ftype)
        else:
            pag = _load_pyautogui()
            try:
                if text.isascii():
                    pag.write(text, interval=0.01)
                elif not _macos_type_unicode(text):
                    pag.write(text, interval=0.01)
            except pag.FailSafeException as exc:
                self.state.request_stop("PyAutoGUI fail-safe corner triggered")
                raise AbortError("PyAutoGUI fail-safe corner triggered") from exc

        entry = {
            "tool": "type_text",
            "args": {"text": logged_text, "field_type": ftype, "length": len(text)},
            "activity_label": f"Typing {logged_text[:28]}" if ftype == "normal" else f"Typing {ftype}",
            "dry_run": dry_run,
            "status": "dry_run" if dry_run else "executed",
            "timestamp": time.time(),
        }
        self.state.record_action(entry)
        return {"ok": True, **entry}

    def press_key(self, key: str) -> dict[str, Any]:
        """Press a single key (e.g. 'enter') or '+' chord (e.g. 'cmd+l', 'ctrl+c')."""
        self._check_safety_before_input()
        chord = _normalize_key_chord(key)
        dry_run = self._effective_dry_run()

        if dry_run:
            logger.info("[DRY_RUN] press_key(key=%r -> %s)", key, chord)
        else:
            pag = _load_pyautogui()
            try:
                if len(chord) == 1:
                    pag.press(chord[0])
                else:
                    pag.hotkey(*chord)
            except pag.FailSafeException as exc:
                self.state.request_stop("PyAutoGUI fail-safe corner triggered")
                raise AbortError("PyAutoGUI fail-safe corner triggered") from exc

        entry = {
            "tool": "press_key",
            "args": {"key": key, "normalized": chord},
            "activity_label": f"Pressing {key}",
            "dry_run": dry_run,
            "status": "dry_run" if dry_run else "executed",
            "timestamp": time.time(),
        }
        self.state.record_action(entry)
        return {"ok": True, **entry}

    def scroll(self, clicks: int, x: int | None = None, y: int | None = None) -> dict[str, Any]:
        """Scroll vertically by `clicks` (positive=up, negative=down), optionally at (x, y)."""
        self._check_safety_before_input()
        dry_run = self._effective_dry_run()
        if dry_run:
            logger.info("[DRY_RUN] scroll(clicks=%s, x=%s, y=%s)", clicks, x, y)
        else:
            pag = _load_pyautogui()
            try:
                with self.state._lock:
                    self.state.agent_moving_mouse = True
                pag.scroll(int(clicks), x=x, y=y)
                pos_x, pos_y = pag.position()
                with self.state._lock:
                    self.state.last_agent_mouse_pos = (int(pos_x), int(pos_y))
            except pag.FailSafeException as exc:
                self.state.request_stop("PyAutoGUI fail-safe corner triggered")
                raise AbortError("PyAutoGUI fail-safe corner triggered") from exc
            finally:
                with self.state._lock:
                    self.state.agent_moving_mouse = False

        entry = {
            "tool": "scroll",
            "args": {"clicks": int(clicks), "x": x, "y": y},
            "x": x,
            "y": y,
            "activity_label": f"Scrolling {'up' if clicks > 0 else 'down'}",
            "dry_run": dry_run,
            "status": "dry_run" if dry_run else "executed",
            "timestamp": time.time(),
        }
        self.state.record_action(entry)
        return {"ok": True, **entry}

    def open_url(self, url: str) -> dict[str, Any]:
        """Open an http/https URL in Computer A's default local browser."""
        self.state.check_aborted()
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("open_url only accepts valid http:// or https:// URLs.")

        dry_run = self._effective_dry_run()
        if dry_run:
            logger.info("[DRY_RUN] open_url(%s)", url)
        else:
            webbrowser.open(url, new=2)

        entry = {
            "tool": "open_url",
            "args": {"url": url},
            "dry_run": dry_run,
            "status": "dry_run" if dry_run else "executed",
            "timestamp": time.time(),
        }
        self.state.record_action(entry)
        return {"ok": True, **entry}

    def play_audio_wav(self, wav_bytes: bytes) -> dict[str, Any]:
        """Play a short WAV voice clip on Computer A's speakers so the remote user hears you."""
        self.state.check_aborted()
        if not wav_bytes or len(wav_bytes) > MAX_AUDIO_BYTES:
            raise ValueError(f"Audio payload must be 1 to {MAX_AUDIO_BYTES} bytes.")
        if wav_bytes[:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE":
            raise ValueError("Audio payload must be a valid RIFF/WAVE stream.")

        dry_run = self._effective_dry_run()
        if dry_run:
            logger.info("[DRY_RUN] play_audio_wav(%d bytes)", len(wav_bytes))
        else:
            AUDIO_DIR.mkdir(parents=True, exist_ok=True)
            clip_path = AUDIO_DIR / f"voice_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.wav"
            clip_path.write_bytes(wav_bytes)

            def _play_and_cleanup(path: Path) -> None:
                try:
                    system = platform.system()
                    if system == "Darwin" and shutil.which("afplay"):
                        subprocess.run(["afplay", str(path)], check=False, timeout=15)
                    elif system == "Windows":
                        subprocess.run(
                            [
                                "powershell",
                                "-NoProfile",
                                "-Command",
                                f"(New-Object Media.SoundPlayer '{path}').PlaySync()",
                            ],
                            check=False,
                            timeout=15,
                        )
                    elif shutil.which("aplay"):
                        subprocess.run(["aplay", "-q", str(path)], check=False, timeout=15)
                    elif shutil.which("paplay"):
                        subprocess.run(["paplay", str(path)], check=False, timeout=15)
                finally:
                    path.unlink(missing_ok=True)

            threading.Thread(target=_play_and_cleanup, args=(clip_path,), daemon=True).start()

        self.state.emit_event({"type": "talking", "active": True, "dry_run": dry_run})
        return {
            "ok": True,
            "bytes": len(wav_bytes),
            "dry_run": dry_run,
            "status": "dry_run" if dry_run else "played",
        }


def build_agent_tools(desktop: DesktopTools, include_multimodal_images: bool = True) -> list[Callable[..., Any]]:
    """Build plain typed Python functions whose names match Antigravity policy rules."""

    def get_host_status() -> dict[str, Any]:
        """Get the local host OS, hostname, dry-run mode, and logical/pixel screen resolution."""
        return desktop.get_host_status()

    def capture_screen(window_title: str | None = None) -> Any:
        """Capture a screenshot of the primary display or matching window title."""
        meta = desktop.capture_screen(window_title=window_title)
        if include_multimodal_images and meta.get("ok") and meta.get("path"):
            try:
                from google.antigravity import Image as AntigravityImage  # noqa: PLC0415

                return [
                    meta,
                    AntigravityImage.from_file(
                        meta["path"],
                        description=f"Screen capture ({meta.get('capture_mode', 'display')})",
                    ),
                ]
            except Exception:
                logger.debug("Falling back to metadata-only capture_screen return", exc_info=True)
        return meta

    def click(x: int, y: int, button: str = "left") -> dict[str, Any]:
        """Click on the screen at logical coordinates (x, y) with left, right, or middle button."""
        return desktop.click(x=x, y=y, button=button)

    def type_text(text: str, field_type: str = "normal") -> dict[str, Any]:
        """Type text into the focused field. Set field_type to 'password' or 'payment' for sensitive fields."""
        return desktop.type_text(text=text, field_type=field_type)

    def press_key(key: str) -> dict[str, Any]:
        """Press a single key (e.g. 'enter', 'escape') or chord (e.g. 'cmd+l', 'ctrl+c')."""
        return desktop.press_key(key=key)

    def scroll(clicks: int, x: int | None = None, y: int | None = None) -> dict[str, Any]:
        """Scroll vertically at (x, y) or current cursor. Positive scrolls up, negative scrolls down."""
        return desktop.scroll(clicks=clicks, x=x, y=y)

    def open_url(url: str) -> dict[str, Any]:
        """Open an http:// or https:// URL in the local desktop browser on Computer A."""
        return desktop.open_url(url=url)

    return [
        get_host_status,
        capture_screen,
        click,
        type_text,
        press_key,
        scroll,
        open_url,
    ]
