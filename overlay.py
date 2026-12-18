"""Optional OpenAI Skydive-inspired native desktop HUD overlay for Computer A.

Runs as a separate helper subprocess when ENABLE_OVERLAY=true so GUI event loops
stay on the process main thread (required by macOS AppKit/Cocoa) and never block
FastAPI/uvicorn. Degrades cleanly to a no-op when disabled or headless.
"""

from __future__ import annotations

import json
import logging
import platform
import subprocess
import sys
import threading
import time
from typing import Any

logger = logging.getLogger("host_agent.overlay")


class OverlayManager:
    """Manages an optional floating top-center Skydive pill and target reticles."""

    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        """Launch the overlay helper process if enabled."""
        if not self.enabled:
            return
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            try:
                self._proc = subprocess.Popen(
                    [sys.executable, __file__, "--worker"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
            except Exception:
                logger.warning("Failed to launch native Skydive overlay", exc_info=True)
                self._proc = None

    def stop(self) -> None:
        """Terminate the overlay helper process cleanly."""
        with self._lock:
            if self._proc is None:
                return
            try:
                if self._proc.stdin:
                    self._proc.stdin.write(json.dumps({"type": "shutdown"}) + "\n")
                    self._proc.stdin.flush()
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            finally:
                self._proc = None

    def notify(self, payload: dict[str, Any]) -> None:
        """Send an action or status update to the overlay worker."""
        if not self.enabled:
            return
        with self._lock:
            if self._proc is None or self._proc.poll() is not None or not self._proc.stdin:
                return
            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
            except Exception:
                logger.debug("Failed to write to overlay worker", exc_info=True)


def _run_macos_overlay() -> None:
    """Render a frosted-glass top-center pill and click-through reticle on macOS."""
    import AppKit  # type: ignore  # noqa: PLC0415
    import Foundation  # type: ignore  # noqa: PLC0415

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

    screen = AppKit.NSScreen.mainScreen()
    frame = screen.frame() if screen else Foundation.NSMakeRect(0, 0, 1440, 900)
    pill_w, pill_h = 340.0, 40.0
    pill_x = (frame.size.width - pill_w) / 2.0
    pill_y = frame.size.height - pill_h - 46.0

    style = AppKit.NSWindowStyleMaskBorderless
    pill_win = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Foundation.NSMakeRect(pill_x, pill_y, pill_w, pill_h),
        style,
        AppKit.NSBackingStoreBuffered,
        False,
    )
    pill_win.setLevel_(AppKit.NSFloatingWindowLevel)
    pill_win.setOpaque_(False)
    pill_win.setBackgroundColor_(AppKit.NSColor.clearColor())
    pill_win.setIgnoresMouseEvents_(True)
    pill_win.setHasShadow_(True)
    pill_win.setCollectionBehavior_(
        AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
        | AppKit.NSWindowCollectionBehaviorStationary
    )

    effect = AppKit.NSVisualEffectView.alloc().initWithFrame_(
        Foundation.NSMakeRect(0, 0, pill_w, pill_h)
    )
    effect.setMaterial_(AppKit.NSVisualEffectMaterialHUDWindow)
    effect.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
    effect.setState_(AppKit.NSVisualEffectStateActive)
    effect.setWantsLayer_(True)
    effect.layer().setCornerRadius_(20.0)
    effect.layer().setBorderWidth_(1.0)
    effect.layer().setBorderColor_(
        AppKit.NSColor.colorWithWhite_alpha_(1.0, 0.16).CGColor()
    )

    label = AppKit.NSTextField.labelWithString_("Host Agent · Skydive HUD Ready")
    label.setFrame_(Foundation.NSMakeRect(16, 10, pill_w - 32, 20))
    label.setAlignment_(AppKit.NSTextAlignmentCenter)
    label.setTextColor_(AppKit.NSColor.colorWithWhite_alpha_(0.96, 1.0))
    label.setFont_(AppKit.NSFont.systemFontOfSize_weight_(12.5, AppKit.NSFontWeightMedium))
    effect.addSubview_(label)

    pill_win.setContentView_(effect)
    pill_win.orderFrontRegardless()

    # Click-through Figma-style rounded blue cursor + attached status pill
    cursor_win_w, cursor_win_h = 270.0, 64.0
    reticle_win = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Foundation.NSMakeRect(-400, -400, cursor_win_w, cursor_win_h),
        style,
        AppKit.NSBackingStoreBuffered,
        False,
    )
    reticle_win.setLevel_(AppKit.NSFloatingWindowLevel + 1)
    reticle_win.setOpaque_(False)
    reticle_win.setBackgroundColor_(AppKit.NSColor.clearColor())
    reticle_win.setIgnoresMouseEvents_(True)

    reticle_view = AppKit.NSView.alloc().initWithFrame_(
        Foundation.NSMakeRect(0, 0, cursor_win_w, cursor_win_h)
    )
    reticle_view.setWantsLayer_(True)

    # Rounded blue cursor tip
    pointer_dot = AppKit.NSView.alloc().initWithFrame_(
        Foundation.NSMakeRect(0, cursor_win_h - 22.0, 20.0, 20.0)
    )
    pointer_dot.setWantsLayer_(True)
    pointer_dot.layer().setCornerRadius_(10.0)
    pointer_dot.layer().setBorderWidth_(2.0)
    pointer_dot.layer().setBorderColor_(AppKit.NSColor.whiteColor().CGColor())
    pointer_dot.layer().setBackgroundColor_(
        AppKit.NSColor.colorWithRed_green_blue_alpha_(0.22, 0.54, 1.0, 0.96).CGColor()
    )
    reticle_view.addSubview_(pointer_dot)

    # Attached frosted dark glass status badge matching top Skydive pill
    cursor_pill = AppKit.NSVisualEffectView.alloc().initWithFrame_(
        Foundation.NSMakeRect(22.0, cursor_win_h - 46.0, 236.0, 28.0)
    )
    cursor_pill.setMaterial_(AppKit.NSVisualEffectMaterialHUDWindow)
    cursor_pill.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
    cursor_pill.setState_(AppKit.NSVisualEffectStateActive)
    cursor_pill.setWantsLayer_(True)
    cursor_pill.layer().setCornerRadius_(14.0)
    cursor_pill.layer().setBorderWidth_(1.0)
    cursor_pill.layer().setBorderColor_(
        AppKit.NSColor.colorWithWhite_alpha_(1.0, 0.16).CGColor()
    )

    cursor_label = AppKit.NSTextField.labelWithString_("Agent Active")
    cursor_label.setFrame_(Foundation.NSMakeRect(10, 5, 216, 18))
    cursor_label.setTextColor_(AppKit.NSColor.colorWithWhite_alpha_(0.96, 1.0))
    cursor_label.setFont_(AppKit.NSFont.systemFontOfSize_weight_(11.5, AppKit.NSFontWeightSemibold))
    cursor_pill.addSubview_(cursor_label)
    reticle_view.addSubview_(cursor_pill)
    reticle_win.setContentView_(reticle_view)

    hide_reticle_at = 0.0
    running = True

    def read_stdin() -> None:
        nonlocal hide_reticle_at, running
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("type") == "shutdown":
                running = False
                break

            activity = msg.get("activity_label") or msg.get("tool") or msg.get("type") or "active"
            dry_tag = " · DRY RUN" if msg.get("dry_run") else ""
            text = f"Host Agent · {activity}{dry_tag}"

            def apply_ui(m: dict[str, Any] = msg, t: str = text, act: str = f"{activity}{dry_tag}") -> None:
                nonlocal hide_reticle_at
                label.setStringValue_(t)
                cursor_label.setStringValue_(act[:34])
                if m.get("x") is not None and m.get("y") is not None:
                    cx = float(m["x"])
                    cy = float(m["y"])
                    cocoa_y = frame.size.height - cy - cursor_win_h + 10.0
                    cocoa_x = cx - 10.0
                    reticle_win.setFrameOrigin_(Foundation.NSMakePoint(cocoa_x, cocoa_y))
                    reticle_win.orderFrontRegardless()
                    hide_reticle_at = time.time() + 2.4

            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(apply_ui)

    threading.Thread(target=read_stdin, daemon=True).start()

    while running:
        until = Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.08)
        app.nextEventMatchingMask_untilDate_inMode_dequeue_(
            AppKit.NSEventMaskAny, until, Foundation.NSDefaultRunLoopMode, True
        )
        if hide_reticle_at and time.time() > hide_reticle_at:
            reticle_win.orderOut_(None)
            hide_reticle_at = 0.0


def _run_tk_overlay() -> None:
    """Cross-platform fallback overlay using tkinter."""
    import tkinter as tk  # noqa: PLC0415

    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    try:
        root.attributes("-alpha", 0.86)
    except Exception:
        pass

    screen_w = root.winfo_screenwidth()
    pill_w, pill_h = 340, 38
    x_pos = max(0, (screen_w - pill_w) // 2)
    root.geometry(f"{pill_w}x{pill_h}+{x_pos}+18")
    root.configure(bg="#18181b")

    label = tk.Label(
        root,
        text="Host Agent · Skydive HUD Ready",
        fg="#f4f4f5",
        bg="#18181b",
        font=("Helvetica", 11, "bold"),
    )
    label.pack(expand=True, fill="both")

    def poll_stdin() -> None:
        import select  # noqa: PLC0415

        while sys.stdin in select.select([sys.stdin], [], [], 0)[0]:
            line = sys.stdin.readline()
            if not line:
                root.destroy()
                return
            try:
                msg = json.loads(line.strip())
            except json.JSONDecodeError:
                continue
            if msg.get("type") == "shutdown":
                root.destroy()
                return
            tool = msg.get("tool") or msg.get("type") or "active"
            dry_tag = " · DRY RUN" if msg.get("dry_run") else ""
            label.config(text=f"Host Agent · {tool}{dry_tag}")
        root.after(100, poll_stdin)

    root.after(100, poll_stdin)
    root.mainloop()


def _worker_main() -> None:
    if platform.system() == "Darwin":
        try:
            _run_macos_overlay()
            return
        except Exception:
            logger.debug("macOS AppKit overlay failed, falling back to tk", exc_info=True)
    try:
        _run_tk_overlay()
    except Exception:
        logger.debug("tk overlay unavailable in current environment", exc_info=True)


if __name__ == "__main__":
    if "--worker" in sys.argv:
        _worker_main()
