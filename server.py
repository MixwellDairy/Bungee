"""FastAPI LAN server and Google Antigravity agent runtime for host-agent.

Runs on Computer A (default 0.0.0.0:8765), exposing a Bearer-authenticated HTTP
API and an OpenAI Skydive-inspired HUD over LAN while executing all browser, OS,
and network actions locally on Computer A.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import platform
import re
import secrets
import socket
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import uvicorn
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from google.antigravity import (
    Agent,
    CapabilitiesConfig,
    LocalAgentConfig,
    LocalOpenAIAgentConfig,
)
from google.antigravity.hooks.policy import allow, ask_user, deny
from google.antigravity.types import ToolCall
from pydantic import BaseModel, Field

from overlay import OverlayManager
from tools import (
    SCREENSHOT_DIR,
    AbortError,
    DesktopTools,
    MouseOverrideWatcher,
    RuntimeState,
    build_agent_tools,
    env_bool,
)

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("host_agent.server")

UI_HTML_PATH = Path(__file__).parent / "ui" / "index.html"

SYSTEM_INSTRUCTIONS = """\
You are Host Agent, a local desktop computer-use assistant running directly on Computer A.
All desktop, browser, and network actions you take run locally on Computer A.

Rules:
1. Before clicking UI elements, call get_host_status() and capture_screen() so you know
   the logical screen coordinates (use logical_width/logical_height, not Retina pixel size).
2. Only use the explicit desktop tools registered for you.
3. For typing into password, passcode, PIN, credit card, or payment fields, ALWAYS pass
   field_type="password" or field_type="payment" so the safety gate can require confirmation.
4. Keep actions minimal, verify screen state after key steps, and stop immediately if told.
"""

_SENSITIVE_PROMPT_RE = re.compile(
    r"\b(delete|remove|rm\s+-rf|erase|trash|send\s+(?:email|mail|message|dm|text)|"
    r"submit\s+payment|pay|checkout|purchase|transfer|password|passcode|credit\s*card|cvv)\b",
    re.IGNORECASE,
)
_DESTRUCTIVE_KEY_CHORDS = frozenset(
    {"delete", "shift+delete", "cmd+backspace", "command+backspace", "cmd+enter", "ctrl+enter"}
)
_SENSITIVE_URL_RE = re.compile(r"(checkout|pay|billing|transfer|delete)", re.IGNORECASE)


class ConfirmationRequiredError(RuntimeError):
    """Raised when a policy or guard requires explicit confirmation with an action token."""

    def __init__(self, pending: dict[str, Any]) -> None:
        super().__init__(pending.get("summary") or "Confirmation required")
        self.pending = pending


@dataclass
class PendingConfirmation:
    """Short-lived confirmation token bound to a specific pending tool action."""

    token: str
    tool_name: str
    signature: str
    summary: str
    args_preview: dict[str, Any]
    expires_at: float


class ConfirmationManager:
    """Issues and verifies one-time HMAC-checked action tokens for sensitive actions."""

    def __init__(self, ttl_seconds: int = 120) -> None:
        self.ttl_seconds = ttl_seconds
        self._pending: dict[str, PendingConfirmation] = {}

    def _prune(self) -> None:
        now = time.time()
        expired = [tok for tok, item in self._pending.items() if item.expires_at < now]
        for tok in expired:
            del self._pending[tok]

    @staticmethod
    def build_signature(tool_name: str, args: dict[str, Any]) -> str:
        """Create a deterministic signature for a tool call without leaking secrets in logs."""
        canonical = json.dumps({"tool": tool_name, "args": args}, sort_keys=True, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def sanitize_preview(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Redact sensitive text fields before returning pending action details to clients."""
        preview = dict(args)
        if tool_name == "type_text" and str(preview.get("field_type", "normal")).lower() != "normal":
            preview["text"] = "<redacted>"
        return preview

    def issue(self, tool_name: str, args: dict[str, Any], summary: str) -> dict[str, Any]:
        """Register a pending confirmation and return public metadata + action_token."""
        self._prune()
        token = secrets.token_urlsafe(24)
        signature = self.build_signature(tool_name, args)
        preview = self.sanitize_preview(tool_name, args)
        self._pending[token] = PendingConfirmation(
            token=token,
            tool_name=tool_name,
            signature=signature,
            summary=summary,
            args_preview=preview,
            expires_at=time.time() + self.ttl_seconds,
        )
        return {
            "action_token": token,
            "tool": tool_name,
            "summary": summary,
            "args": preview,
            "expires_in_seconds": self.ttl_seconds,
        }

    def verify_and_consume(
        self,
        *,
        confirm: bool,
        action_token: str | None,
        tool_name: str,
        args: dict[str, Any],
    ) -> bool:
        """Return True iff confirm=True and action_token matches an unexpired pending action."""
        self._prune()
        if not confirm or not action_token:
            return False
        matched_key: str | None = None
        for key in list(self._pending.keys()):
            if hmac.compare_digest(action_token.encode("utf-8"), key.encode("utf-8")):
                matched_key = key
                break
        if matched_key is None:
            return False

        item = self._pending[matched_key]
        if item.tool_name != tool_name:
            return False
        expected_sig = self.build_signature(tool_name, args)
        # Allow matching either exact args or same tool+non-text keys if the LLM rephrased slightly
        if not hmac.compare_digest(item.signature, expected_sig):
            return False
        del self._pending[matched_key]
        return True


def needs_confirmation(
    tool_name: str, args: dict[str, Any], prompt_context: str = ""
) -> tuple[bool, str]:
    """Determine if a tool call is destructive/sensitive and requires explicit confirmation."""
    if tool_name == "type_text":
        ftype = str(args.get("field_type", "normal")).strip().lower()
        if ftype in {"password", "payment"}:
            return True, f"Typing into a {ftype} field requires explicit confirmation."
        if _SENSITIVE_PROMPT_RE.search(prompt_context):
            return True, "Prompt indicates a sensitive typing/messaging/payment action."

    if tool_name == "press_key":
        key_norm = str(args.get("key", "")).strip().lower().replace(" ", "")
        if key_norm in _DESTRUCTIVE_KEY_CHORDS:
            return True, f"Key chord '{key_norm}' may trigger send/delete and requires confirmation."
        if key_norm in {"enter", "return"} and _SENSITIVE_PROMPT_RE.search(prompt_context):
            return True, "Submitting an action in a sensitive/destructive context requires confirmation."

    if tool_name == "click" and _SENSITIVE_PROMPT_RE.search(prompt_context):
        return True, f"Clicking at ({args.get('x')}, {args.get('y')}) for a sensitive/destructive task requires confirmation."

    if tool_name == "open_url":
        url = str(args.get("url", ""))
        if _SENSITIVE_URL_RE.search(url):
            return True, f"Opening sensitive URL '{url}' requires confirmation."

    return False, ""


@dataclass
class HostConfig:
    """Mutable runtime configuration editable via env vars or authenticated /settings."""

    control_mode: Literal["api_key", "remote_computer"] = field(
        default_factory=lambda: (
            "remote_computer"
            if os.getenv("CONTROL_MODE", "api_key").strip().lower() == "remote_computer"
            else "api_key"
        )
    )
    agent_provider: Literal["gemini", "openai_compatible"] = field(
        default_factory=lambda: (
            "openai_compatible"
            if os.getenv("AGENT_PROVIDER", "gemini").strip().lower()
            in {"openai_compatible", "local", "ollama"}
            else "gemini"
        )
    )
    agent_model: str = field(
        default_factory=lambda: os.getenv("AGENT_MODEL", "gemini-4-hydrogen").strip()
    )
    gemini_api_key: str | None = field(
        default_factory=lambda: (os.getenv("GEMINI_API_KEY") or "").strip() or None
    )
    local_model_base_url: str = field(
        default_factory=lambda: os.getenv("LOCAL_MODEL_BASE_URL", "http://localhost:11434/v1").strip()
    )
    local_model_api_key: str = field(
        default_factory=lambda: os.getenv("LOCAL_MODEL_API_KEY", "ollama").strip()
    )
    enable_overlay: bool = field(default_factory=lambda: env_bool("ENABLE_OVERLAY", False))
    confirmation_ttl_seconds: int = field(
        default_factory=lambda: int(os.getenv("CONFIRMATION_TTL_SECONDS", "120"))
    )

    def public_dict(self, state: RuntimeState) -> dict[str, Any]:
        """Return non-secret settings safe to display in the Settings UI."""
        return {
            "control_mode": self.control_mode,
            "agent_provider": self.agent_provider,
            "agent_model": self.agent_model,
            "local_model_base_url": self.local_model_base_url,
            "has_api_key": bool(self.gemini_api_key),
            "dry_run": state.dry_run,
            "enable_overlay": self.enable_overlay,
            "mouse_override": state.mouse_override,
        }


def get_required_bearer_token() -> str:
    """Return HOST_AGENT_TOKEN or raise RuntimeError if missing/blank (fail-fast)."""
    token = os.getenv("HOST_AGENT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "HOST_AGENT_TOKEN environment variable is unset or empty. "
            "Set a strong secret before starting host-agent."
        )
    return token


def build_agent_policies(
    *,
    prompt_context: str,
    confirm: bool,
    action_token: str | None,
    confirmations: ConfirmationManager,
    pending_box: dict[str, Any],
) -> list[Any]:
    """Build Antigravity SDK fail-closed policies with deny('*') and explicit allow/ask_user."""

    async def approval_handler(tool_call: ToolCall, reason: str = "") -> bool:
        args = dict(tool_call.args or {})
        if confirmations.verify_and_consume(
            confirm=confirm,
            action_token=action_token,
            tool_name=str(tool_call.name),
            args=args,
        ):
            return True

        _, detected_reason = needs_confirmation(str(tool_call.name), args, prompt_context)
        summary = reason or detected_reason or f"Confirmation required for {tool_call.name}"
        pending_box["pending"] = confirmations.issue(str(tool_call.name), args, summary)
        return False

    return [
        deny("*", name="deny_all_by_default", reason="Tool is not explicitly allowlisted."),
        allow("get_host_status", name="allow_host_status"),
        allow("capture_screen", name="allow_capture_screen"),
        allow("scroll", name="allow_scroll"),
        ask_user(
            "click",
            when=lambda args: needs_confirmation("click", args, prompt_context)[0],
            handler=approval_handler,
            name="confirm_sensitive_click",
            reason="Clicking in a sensitive/destructive context requires explicit confirmation.",
        ),
        allow("click", name="allow_click"),
        ask_user(
            "type_text",
            when=lambda args: needs_confirmation("type_text", args, prompt_context)[0],
            handler=approval_handler,
            name="confirm_sensitive_typing",
            reason="Typing into password/payment or sensitive contexts requires explicit confirmation.",
        ),
        allow("type_text", name="allow_type_text"),
        ask_user(
            "press_key",
            when=lambda args: needs_confirmation("press_key", args, prompt_context)[0],
            handler=approval_handler,
            name="confirm_sensitive_key",
            reason="Pressing potentially destructive/send key chords requires explicit confirmation.",
        ),
        allow("press_key", name="allow_press_key"),
        ask_user(
            "open_url",
            when=lambda args: needs_confirmation("open_url", args, prompt_context)[0],
            handler=approval_handler,
            name="confirm_sensitive_url",
            reason="Opening sensitive payment/destructive URLs requires explicit confirmation.",
        ),
        allow("open_url", name="allow_open_url"),
    ]


def build_agent_config(
    host_config: HostConfig,
    desktop: DesktopTools,
    policies: list[Any],
) -> LocalAgentConfig | LocalOpenAIAgentConfig:
    """Create either a Gemini LocalAgentConfig or local OpenAI-compatible config."""
    tools = build_agent_tools(desktop, include_multimodal_images=True)
    capabilities = CapabilitiesConfig(enabled_tools=[], enable_subagents=False)

    if host_config.agent_provider == "openai_compatible":
        return LocalOpenAIAgentConfig(
            model=host_config.agent_model or "gemma4:26b",
            base_url=host_config.local_model_base_url,
            system_instructions=SYSTEM_INSTRUCTIONS,
            capabilities=capabilities,
            tools=tools,
            policies=policies,
            env={"OPENAI_API_KEY": host_config.local_model_api_key},
        )

    return LocalAgentConfig(
        model=host_config.agent_model or "gemini-4-hydrogen",
        api_key=host_config.gemini_api_key,
        system_instructions=SYSTEM_INSTRUCTIONS,
        capabilities=capabilities,
        tools=tools,
        policies=policies,
    )


class AgentRunner:
    """Executes prompts via the Google Antigravity SDK and tracks active cancellation."""

    def __init__(
        self,
        host_config: HostConfig,
        desktop: DesktopTools,
        state: RuntimeState,
        confirmations: ConfirmationManager,
    ) -> None:
        self.host_config = host_config
        self.desktop = desktop
        self.state = state
        self.confirmations = confirmations
        self._active_response: Any | None = None
        self._active_task: asyncio.Task[Any] | None = None

    async def abort_active(self) -> bool:
        """Cancel any active SDK response and asyncio task immediately."""
        had_active = False
        if self._active_response is not None:
            had_active = True
            try:
                await self._active_response.cancel()
            except Exception:
                logger.debug("Error cancelling active Agent response", exc_info=True)
        if self._active_task is not None and not self._active_task.done():
            had_active = True
            self._active_task.cancel()
        return had_active

    async def run_task(
        self,
        prompt: str,
        *,
        confirm: bool = False,
        action_token: str | None = None,
    ) -> dict[str, Any]:
        """Run a user prompt through the local Antigravity Agent."""
        if (
            self.host_config.agent_provider == "gemini"
            and not self.host_config.gemini_api_key
            and not os.getenv("GEMINI_API_KEY")
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="GEMINI_API_KEY is not configured. Add an API key in Settings or switch to Remote Computer / local model mode.",
            )

        pending_box: dict[str, Any] = {}
        policies = build_agent_policies(
            prompt_context=prompt,
            confirm=confirm,
            action_token=action_token,
            confirmations=self.confirmations,
            pending_box=pending_box,
        )
        config = build_agent_config(self.host_config, self.desktop, policies)

        async def _execute() -> str:
            async with Agent(config) as agent:
                response = await agent.chat(prompt)
                self._active_response = response
                try:
                    return await response.text()
                finally:
                    self._active_response = None

        self._active_task = asyncio.current_task()
        loop = asyncio.get_running_loop()

        def _on_human_mouse_move(_reason: str) -> None:
            loop.call_soon_threadsafe(lambda: asyncio.create_task(self.abort_active()))

        watcher = MouseOverrideWatcher(self.state, on_override=_on_human_mouse_move)
        watcher.start()
        try:
            result_text = await _execute()
        except asyncio.CancelledError:
            if pending_box.get("pending"):
                raise ConfirmationRequiredError(pending_box["pending"])
            return {
                "status": "stopped",
                "result": self.state.stop_reason or "Task stopped.",
                "actions_taken": self.state.get_actions(),
            }
        except AbortError as exc:
            return {
                "status": "stopped",
                "result": str(exc),
                "actions_taken": self.state.get_actions(),
            }
        finally:
            watcher.stop()
            self._active_task = None
            self._active_response = None

        if pending_box.get("pending"):
            raise ConfirmationRequiredError(pending_box["pending"])

        if self.state.is_stopped():
            return {
                "status": "stopped",
                "result": self.state.stop_reason or "Task stopped.",
                "actions_taken": self.state.get_actions(),
            }

        return {
            "status": "completed",
            "result": result_text,
            "actions_taken": self.state.get_actions(),
        }


class EventHub:
    """Broadcasts JSON events to connected Skydive HUD SSE subscribers."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def publish(self, event: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(self._offer, q, event)
            else:
                self._offer(q, event)

    @staticmethod
    def _offer(q: asyncio.Queue[dict[str, Any]], event: dict[str, Any]) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)


class TaskRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=10_000)
    confirm: bool = False
    action_token: str | None = None


class ControlRequest(BaseModel):
    action: Literal[
        "get_host_status",
        "capture_screen",
        "click",
        "type_text",
        "press_key",
        "scroll",
        "open_url",
    ]
    args: dict[str, Any] = Field(default_factory=dict)
    confirm: bool = False
    action_token: str | None = None


class SettingsUpdate(BaseModel):
    control_mode: Literal["api_key", "remote_computer"] | None = None
    agent_provider: Literal["gemini", "openai_compatible"] | None = None
    agent_model: str | None = None
    gemini_api_key: str | None = None
    local_model_base_url: str | None = None
    local_model_api_key: str | None = None
    dry_run: bool | None = None
    enable_overlay: bool | None = None
    mouse_override: bool | None = None


@dataclass
class AppContainer:
    """Holds per-application runtime services cleanly for tests and lifespan."""

    host_config: HostConfig
    state: RuntimeState
    desktop: DesktopTools
    confirmations: ConfirmationManager
    overlay: OverlayManager
    events: EventHub
    runner: AgentRunner
    execution_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    expected_token: str = ""


def build_container(
    *,
    runner_override: AgentRunner | None = None,
) -> AppContainer:
    host_config = HostConfig()
    events = EventHub()
    overlay = OverlayManager(enabled=host_config.enable_overlay)
    state = RuntimeState(
        event_callback=events.publish,
        overlay_callback=overlay.notify,
    )
    desktop = DesktopTools(state)
    confirmations = ConfirmationManager(ttl_seconds=host_config.confirmation_ttl_seconds)
    runner = runner_override or AgentRunner(host_config, desktop, state, confirmations)
    return AppContainer(
        host_config=host_config,
        state=state,
        desktop=desktop,
        confirmations=confirmations,
        overlay=overlay,
        events=events,
        runner=runner,
    )


def create_app(runner_override: AgentRunner | None = None) -> FastAPI:
    """FastAPI application factory."""
    container = build_container(runner_override=runner_override)

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        container.expected_token = get_required_bearer_token()
        container.events.bind_loop(asyncio.get_running_loop())
        container.overlay.start()
        app_instance.state.container = container
        logger.info(
            "host-agent started (os=%s, dry_run=%s, mode=%s, overlay=%s)",
            platform.system(),
            container.state.dry_run,
            container.host_config.control_mode,
            container.host_config.enable_overlay,
        )
        try:
            yield
        finally:
            await container.runner.abort_active()
            container.overlay.stop()

    app = FastAPI(title="Host Agent (Skydive LAN Edition)", lifespan=lifespan)
    app.state.container = container

    def get_container(request: Request) -> AppContainer:
        return request.app.state.container

    def verify_bearer_token(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> str:
        c = get_container(request)
        expected = c.expected_token or os.getenv("HOST_AGENT_TOKEN", "").strip()
        if not expected:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Server token misconfigured.",
            )
        if not authorization:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing Authorization header.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        parts = authorization.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Authorization scheme.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        provided = parts[1].strip()
        if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid bearer token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return provided

    @app.get("/", response_class=HTMLResponse)
    async def serve_skydive_hud() -> HTMLResponse:
        """Serve the static Skydive Web HUD shell (no secrets or host state)."""
        if not UI_HTML_PATH.exists():
            raise HTTPException(status_code=404, detail="UI bundle not found.")
        return HTMLResponse(UI_HTML_PATH.read_text(encoding="utf-8"))

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Unauthenticated health probe returning non-sensitive host metadata."""
        return {
            "status": "ok",
            "hostname": socket.gethostname(),
            "os": platform.system(),
        }

    @app.get("/settings", dependencies=[Depends(verify_bearer_token)])
    async def get_settings(request: Request) -> dict[str, Any]:
        c = get_container(request)
        return c.host_config.public_dict(c.state)

    @app.post("/settings", dependencies=[Depends(verify_bearer_token)])
    async def update_settings(body: SettingsUpdate, request: Request) -> dict[str, Any]:
        c = get_container(request)
        if body.control_mode is not None:
            c.host_config.control_mode = body.control_mode
        if body.agent_provider is not None:
            c.host_config.agent_provider = body.agent_provider
        if body.agent_model is not None:
            c.host_config.agent_model = body.agent_model.strip()
        if body.gemini_api_key is not None and body.gemini_api_key.strip():
            c.host_config.gemini_api_key = body.gemini_api_key.strip()
        if body.local_model_base_url is not None:
            c.host_config.local_model_base_url = body.local_model_base_url.strip()
        if body.local_model_api_key is not None:
            c.host_config.local_model_api_key = body.local_model_api_key.strip()
        if body.dry_run is not None:
            c.state.dry_run = body.dry_run
        if body.mouse_override is not None:
            c.state.mouse_override = body.mouse_override
        if body.enable_overlay is not None:
            c.host_config.enable_overlay = body.enable_overlay
            c.overlay.enabled = body.enable_overlay
            if body.enable_overlay:
                c.overlay.start()
            else:
                c.overlay.stop()

        public = c.host_config.public_dict(c.state)
        c.events.publish({"type": "settings_updated", "settings": public})
        return public

    @app.post("/task", dependencies=[Depends(verify_bearer_token)])
    async def run_task(body: TaskRequest, request: Request) -> dict[str, Any]:
        c = get_container(request)
        if c.execution_lock.locked():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Another task is currently controlling the host desktop. Call POST /stop first.",
            )

        async with c.execution_lock:
            c.state.reset_for_run()
            c.events.publish({"type": "task_started", "prompt": body.prompt})
            try:
                outcome = await c.runner.run_task(
                    body.prompt,
                    confirm=body.confirm,
                    action_token=body.action_token,
                )
            except ConfirmationRequiredError as exc:
                payload = {
                    "status": "confirmation_required",
                    "result": exc.pending["summary"],
                    "action_token": exc.pending["action_token"],
                    "pending_action": exc.pending,
                    "actions_taken": c.state.get_actions(),
                }
                c.events.publish({"type": "confirmation_required", **payload})
                return payload

            c.events.publish({"type": "task_finished", **outcome})
            return outcome

    @app.post("/control", dependencies=[Depends(verify_bearer_token)])
    async def direct_control(body: ControlRequest, request: Request) -> dict[str, Any]:
        """Direct LAN input endpoint used by Skydive Remote Computer mode."""
        c = get_container(request)
        if c.execution_lock.locked():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Host desktop is busy with an active task.",
            )

        async with c.execution_lock:
            c.state.reset_for_run()
            requires_confirm, summary = needs_confirmation(body.action, body.args)
            if requires_confirm and not c.confirmations.verify_and_consume(
                confirm=body.confirm,
                action_token=body.action_token,
                tool_name=body.action,
                args=body.args,
            ):
                pending = c.confirmations.issue(body.action, body.args, summary)
                payload = {
                    "status": "confirmation_required",
                    "result": pending["summary"],
                    "action_token": pending["action_token"],
                    "pending_action": pending,
                    "actions_taken": c.state.get_actions(),
                }
                c.events.publish({"type": "confirmation_required", **payload})
                return payload

            fn = getattr(c.desktop, body.action)
            try:
                output = fn(**body.args)
            except AbortError as exc:
                return {
                    "status": "stopped",
                    "result": str(exc),
                    "actions_taken": c.state.get_actions(),
                }
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            return {
                "status": "completed",
                "result": output,
                "actions_taken": c.state.get_actions(),
            }

    @app.post("/audio", dependencies=[Depends(verify_bearer_token)])
    async def play_voice_audio(request: Request) -> dict[str, Any]:
        """Receive WAV voice audio from Computer B and play it on Computer A's speakers."""
        c = get_container(request)
        raw = await request.body()
        try:
            return c.desktop.play_audio_wav(raw)
        except AbortError as exc:
            return {"ok": False, "status": "stopped", "detail": str(exc)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/stop", dependencies=[Depends(verify_bearer_token)])
    async def stop_all(request: Request) -> dict[str, Any]:
        """Global kill switch: abort active agent execution and block pending inputs."""
        c = get_container(request)
        c.state.request_stop("Global stop triggered via POST /stop")
        aborted = await c.runner.abort_active()
        return {
            "status": "stopped",
            "aborted_active_task": aborted,
            "actions_taken": c.state.get_actions(),
        }

    @app.get("/screen/latest", dependencies=[Depends(verify_bearer_token)])
    async def latest_screen(request: Request) -> FileResponse:
        """Return the latest captured desktop PNG (capturing one safely if none exists)."""
        c = get_container(request)
        path_str = c.state.latest_screenshot_path
        if not path_str or not Path(path_str).exists():
            meta = c.desktop.capture_screen()
            path_str = meta.get("path")
        if not path_str or not Path(path_str).exists():
            raise HTTPException(status_code=404, detail="No screenshot available.")
        resolved = Path(path_str).resolve()
        if SCREENSHOT_DIR.resolve() not in resolved.parents:
            raise HTTPException(status_code=403, detail="Invalid screenshot path.")
        return FileResponse(resolved, media_type="image/png")

    @app.get("/events", dependencies=[Depends(verify_bearer_token)])
    async def event_stream(request: Request) -> StreamingResponse:
        """Server-Sent Events stream for real-time Skydive HUD updates."""
        c = get_container(request)
        queue = c.events.subscribe()

        async def _gen():
            try:
                yield f"data: {json.dumps({'type': 'connected', 'dry_run': c.state.dry_run})}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"data: {json.dumps(event, default=str)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                c.events.unsubscribe(queue)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    return app


app = create_app()


if __name__ == "__main__":
    get_required_bearer_token()
    host = os.getenv("HOST_AGENT_HOST", "0.0.0.0")
    port = int(os.getenv("HOST_AGENT_PORT", "8765"))
    uvicorn.run(app, host=host, port=port)
