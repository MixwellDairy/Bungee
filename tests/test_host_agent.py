"""Automated tests for host-agent authentication, health, DRY_RUN, settings, and guardrails."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402
import tools  # noqa: E402


class DummyPyAutoGUI:
    """Fake pyautogui module that fails the test if real OS input is triggered."""

    FAILSAFE = True

    class FailSafeException(Exception):
        pass

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def click(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(("click", (args, kwargs)))

    def write(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(("write", (args, kwargs)))

    def press(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(("press", (args, kwargs)))

    def hotkey(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(("hotkey", (args, kwargs)))

    def scroll(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(("scroll", (args, kwargs)))

    def size(self) -> tuple[int, int]:
        return (1920, 1080)

    def position(self) -> tuple[int, int]:
        return (0, 0)


def test_startup_fails_fast_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Server lifespan must raise RuntimeError when HOST_AGENT_TOKEN is unset."""
    monkeypatch.delenv("HOST_AGENT_TOKEN", raising=False)
    app = server.create_app()
    with pytest.raises(RuntimeError, match="HOST_AGENT_TOKEN"):
        with TestClient(app):
            pass


def test_health_endpoint_returns_200_without_sensitive_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /health returns 200 with hostname and os, never leaking secrets."""
    monkeypatch.setenv("HOST_AGENT_TOKEN", "super-secret-token-123")
    monkeypatch.setenv("GEMINI_API_KEY", "secret-gemini-key")
    monkeypatch.setenv("DRY_RUN", "true")

    app = server.create_app()
    with TestClient(app) as client:
        resp = client.get("/health")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["hostname"]
    assert body["os"]
    assert "super-secret-token-123" not in resp.text
    assert "secret-gemini-key" not in resp.text
    assert set(body.keys()) == {"status", "hostname", "os"}


def test_bearer_auth_rejects_missing_and_wrong_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All non-health API endpoints must return 401 when missing or wrong token is sent."""
    monkeypatch.setenv("HOST_AGENT_TOKEN", "correct-horse-battery-staple")
    monkeypatch.setenv("DRY_RUN", "true")

    app = server.create_app()
    with TestClient(app) as client:
        protected_requests = [
            ("POST", "/task", {"prompt": "hello"}),
            ("POST", "/stop", None),
            ("POST", "/control", {"action": "get_host_status", "args": {}}),
            ("GET", "/settings", None),
            ("POST", "/settings", {"control_mode": "remote_computer"}),
            ("GET", "/screen/latest", None),
        ]
        for method, path, json_body in protected_requests:
            no_auth = client.request(method, path, json=json_body)
            assert no_auth.status_code == 401, f"{method} {path} should 401 without auth"

            bad_auth = client.request(
                method,
                path,
                json=json_body,
                headers={"Authorization": "Bearer wrong-token"},
            )
            assert bad_auth.status_code == 401, f"{method} {path} should 401 on bad token"

            bad_scheme = client.request(
                method,
                path,
                json=json_body,
                headers={"Authorization": "Basic abc123"},
            )
            assert bad_scheme.status_code == 401, f"{method} {path} should 401 on bad scheme"


def test_dry_run_executes_tools_without_real_os_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DRY_RUN=true must record actions without invoking pyautogui or browser open."""
    monkeypatch.setenv("HOST_AGENT_TOKEN", "test-token-dry-run")
    monkeypatch.setenv("DRY_RUN", "true")

    dummy_pag = DummyPyAutoGUI()
    monkeypatch.setitem(sys.modules, "pyautogui", dummy_pag)

    opened_urls: list[str] = []
    monkeypatch.setattr(tools.webbrowser, "open", lambda url, **kw: opened_urls.append(url))

    app = server.create_app()
    headers = {"Authorization": "Bearer test-token-dry-run"}

    with TestClient(app) as client:
        c = app.state.container

        # Stub runner to simulate Agent invoking the registered tools cleanly
        async def fake_run_task(
            prompt: str, *, confirm: bool = False, action_token: str | None = None
        ) -> dict[str, Any]:
            c.desktop.get_host_status()
            c.desktop.capture_screen()
            c.desktop.click(120, 240, button="left")
            c.desktop.type_text("hello dry run")
            c.desktop.press_key("cmd+l")
            c.desktop.scroll(-3, x=120, y=240)
            c.desktop.open_url("https://example.com")
            return {
                "status": "completed",
                "result": f"Simulated: {prompt}",
                "actions_taken": c.state.get_actions(),
            }

        c.runner.run_task = fake_run_task  # type: ignore[method-assign]

        resp = client.post("/task", json={"prompt": "Open example.com safely"}, headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "completed"
        assert len(data["actions_taken"]) == 7
        assert all(a["dry_run"] is True for a in data["actions_taken"])

        # Also test direct Remote Computer /control path in DRY_RUN
        ctrl = client.post(
            "/control",
            json={"action": "click", "args": {"x": 50, "y": 60, "button": "left"}},
            headers=headers,
        )
        assert ctrl.status_code == 200
        assert ctrl.json()["actions_taken"][0]["dry_run"] is True

    assert dummy_pag.calls == [], f"Expected zero real pyautogui calls, got: {dummy_pag.calls}"
    assert opened_urls == []


def test_confirmation_gate_and_settings_and_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify password confirmation token flow, non-secret /settings, and /stop kill switch."""
    monkeypatch.setenv("HOST_AGENT_TOKEN", "test-token-guardrails")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    app = server.create_app()
    headers = {"Authorization": "Bearer test-token-guardrails"}

    with TestClient(app) as client:
        # 1. Settings mode switch + secret masking
        s_resp = client.post(
            "/settings",
            json={
                "control_mode": "remote_computer",
                "gemini_api_key": "gm-secret-999",
            },
            headers=headers,
        )
        assert s_resp.status_code == 200
        s_data = s_resp.json()
        assert s_data["control_mode"] == "remote_computer"
        assert s_data["has_api_key"] is True
        assert "gm-secret-999" not in s_resp.text

        # 2. Password typing requires confirmation token first
        blocked = client.post(
            "/control",
            json={
                "action": "type_text",
                "args": {"text": "my-secret-pass", "field_type": "password"},
            },
            headers=headers,
        )
        assert blocked.status_code == 200
        b_data = blocked.json()
        assert b_data["status"] == "confirmation_required"
        token = b_data["action_token"]
        assert "my-secret-pass" not in blocked.text

        # 3. Confirming with matching token succeeds
        approved = client.post(
            "/control",
            json={
                "action": "type_text",
                "args": {"text": "my-secret-pass", "field_type": "password"},
                "confirm": True,
                "action_token": token,
            },
            headers=headers,
        )
        assert approved.status_code == 200
        assert approved.json()["status"] == "completed"

        # 4. Reusing the one-time token is rejected
        replay = client.post(
            "/control",
            json={
                "action": "type_text",
                "args": {"text": "my-secret-pass", "field_type": "password"},
                "confirm": True,
                "action_token": token,
            },
            headers=headers,
        )
        assert replay.status_code == 200
        assert replay.json()["status"] == "confirmation_required"

        # 5. Global kill switch /stop blocks tool calls immediately
        stop_resp = client.post("/stop", headers=headers)
        assert stop_resp.status_code == 200
        assert stop_resp.json()["status"] == "stopped"
        with pytest.raises(tools.AbortError):
            app.state.container.desktop.click(10, 10)


@pytest.mark.anyio
async def test_antigravity_policies_and_provider_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Antigravity SDK policies enforce deny('*'), allow safe tools, and gate sensitive calls."""
    from google.antigravity import LocalAgentConfig, LocalOpenAIAgentConfig
    from google.antigravity.hooks.hooks import HookContext
    from google.antigravity.hooks.policy import enforce
    from google.antigravity.types import ToolCall

    state = tools.RuntimeState(dry_run=True)
    desktop = tools.DesktopTools(state)
    confirmations = server.ConfirmationManager()
    pending_box: dict[str, Any] = {}

    policies = server.build_agent_policies(
        prompt_context="check the screen",
        confirm=False,
        action_token=None,
        confirmations=confirmations,
        pending_box=pending_box,
    )
    hook = enforce(policies)
    ctx = HookContext()

    # Unknown / built-in tool must be denied by deny("*")
    denied = await hook.run(ctx, ToolCall(name="run_command", args={"CommandLine": "ls"}))
    assert denied.allow is False

    # Registered safe tool is allowed
    allowed = await hook.run(ctx, ToolCall(name="click", args={"x": 100, "y": 200, "button": "left"}))
    assert allowed.allow is True

    # Sensitive typing triggers ask_user and issues an action_token
    sensitive = await hook.run(
        ctx,
        ToolCall(name="type_text", args={"text": "secret", "field_type": "password"}),
    )
    assert sensitive.allow is False
    assert "action_token" in pending_box["pending"]

    # Confirming with the issued token allows that exact call
    token = pending_box["pending"]["action_token"]
    policies_confirmed = server.build_agent_policies(
        prompt_context="check the screen",
        confirm=True,
        action_token=token,
        confirmations=confirmations,
        pending_box={},
    )
    hook_confirmed = enforce(policies_confirmed)
    approved = await hook_confirmed.run(
        ctx,
        ToolCall(name="type_text", args={"text": "secret", "field_type": "password"}),
    )
    assert approved.allow is True

    # Verify model provider switching
    gemini_cfg = server.build_agent_config(
        server.HostConfig(agent_provider="gemini", gemini_api_key="k"),
        desktop,
        policies,
    )
    assert isinstance(gemini_cfg, LocalAgentConfig)

    local_cfg = server.build_agent_config(
        server.HostConfig(agent_provider="openai_compatible", agent_model="gemma4:26b"),
        desktop,
        policies,
    )
    assert isinstance(local_cfg, LocalOpenAIAgentConfig)


def test_skydive_hud_served_at_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """GET / serves the Skydive HUD HTML shell with blue cursor, AI-only cursor chat, mic, and keyboard."""
    monkeypatch.setenv("HOST_AGENT_TOKEN", "hud-token")
    app = server.create_app()
    with TestClient(app) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    assert "Host Agent · Skydive HUD" in resp.text
    assert "API Key" in resp.text
    assert "Remote Computer" in resp.text
    assert "blueCursor" in resp.text
    assert "cursorChatInput" in resp.text
    assert "hidden-remote" in resp.text
    assert "keyboardBtn" in resp.text
    assert "micBtn" in resp.text
    assert "hud-token" not in resp.text


def test_audio_endpoint_auth_and_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """POST /audio enforces Bearer auth, validates WAV headers, and respects DRY_RUN."""
    monkeypatch.setenv("HOST_AGENT_TOKEN", "audio-token")
    monkeypatch.setenv("DRY_RUN", "true")
    app = server.create_app()
    headers = {"Authorization": "Bearer audio-token", "Content-Type": "audio/wav"}
    minimal_wav = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80\x3e\x00\x00\x00\x7d\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"

    with TestClient(app) as client:
        unauth = client.post("/audio", content=minimal_wav)
        assert unauth.status_code == 401

        bad = client.post("/audio", content=b"not-a-wav", headers=headers)
        assert bad.status_code == 400

        ok = client.post("/audio", content=minimal_wav, headers=headers)
        assert ok.status_code == 200
        body = ok.json()
        assert body["ok"] is True
        assert body["dry_run"] is True


def test_mouse_override_watcher_stops_ai_on_mouse_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving the physical mouse while AI runs triggers MouseOverrideWatcher stop."""
    import threading

    positions = iter([(100, 100), (100, 100), (240, 260)])
    monkeypatch.setattr(tools, "_read_cursor_pos", lambda: next(positions, (240, 260)))

    state = tools.RuntimeState(dry_run=False, mouse_override=True)
    triggered = threading.Event()
    watcher = tools.MouseOverrideWatcher(
        state,
        on_override=lambda _reason: triggered.set(),
        poll_interval=0.01,
    )
    watcher.start()
    try:
        assert triggered.wait(timeout=1.0) is True
        assert state.is_stopped() is True
    finally:
        watcher.stop()


