"""``AutomationEngine`` as an MCP stdio client of the agent-kwin binary."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import threading
import weakref
from typing import Any, ClassVar, TypeVar, cast

from pydantic import BaseModel

from driver import models
from driver._binary import BINARY

_Model = TypeVar("_Model", bound=BaseModel)

SESSION_RUNNING_TEXT = "Session already running.\nCall session_stop first."
NO_SESSION_TEXT = (
    "No session running.\nCall session_start (virtual) or session_connect (live desktop)."
)
NO_INPUT_TEXT = (
    "No input backend (KWin EIS unavailable); install kwin-common or reconnect.\n"
    "Call session_stop, then session_start or session_connect again."
)
NO_CLIPBOARD_TEXT = (
    "Clipboard not enabled.\n"
    "Pass enable_clipboard=true to session_start, or use session_connect "
    "(clipboard is always enabled for live sessions)."
)


class EngineError(RuntimeError):
    """The text of a tool error, or of a protocol error."""


def _wire(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True, exclude_unset=True)
    if isinstance(value, list | tuple):
        return [_wire(item) for item in value]
    if isinstance(value, dict):
        return {key: _wire(item) for key, item in value.items()}
    return value


class AutomationEngine:
    #: Every engine that may still have a server process.
    instances: ClassVar[weakref.WeakSet[AutomationEngine]] = weakref.WeakSet()

    #: What the client declares in its ``initialize`` request.
    capabilities: ClassVar[dict[str, Any]] = {}

    def __init__(self, screenshot_max_edge: int = 0) -> None:
        self.instances.add(self)
        self._args = [f"--screenshot-max-edge={screenshot_max_edge}"] if screenshot_max_edge else []
        self._server: subprocess.Popen[bytes] | None = None
        self._id = 0
        # Tests stop a session from a second thread; replies must reach their own caller.
        self._turn = threading.RLock()

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._turn:
            return self._exchange(method, params)

    def _exchange(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        # Started on first use, so a test's monkeypatched environment reaches the server.
        if self._server is None:
            self._server = subprocess.Popen(
                [BINARY, "mcp", *self._args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                env=dict(os.environ),
            )
            self._request(
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": self.capabilities,
                    "clientInfo": {"name": "agent-kwin-tests", "version": "1"},
                },
            )
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._id += 1
        self._send({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        assert self._server.stdout is not None
        while line := self._server.stdout.readline():
            message = json.loads(line)
            if message.get("id") == self._id and "method" not in message:
                if "error" in message:
                    raise EngineError(message["error"]["message"])
                return message["result"]
        raise EngineError(f"agent-kwin exited with {self._server.wait()} during {method}")

    def _send(self, message: dict[str, Any]) -> None:
        assert self._server is not None and self._server.stdin is not None
        self._server.stdin.write(json.dumps(message).encode() + b"\n")
        self._server.stdin.flush()

    def call_tool(self, tool: str, /, **arguments: object) -> tuple[dict[str, Any], str]:
        """Call ``tool`` and return its structured result and its text.

        Arguments that are ``None`` are left out, so the tool's own defaults apply.
        """
        wired = {k.rstrip("_"): _wire(v) for k, v in arguments.items() if v is not None}
        result = self._request("tools/call", {"name": tool, "arguments": wired})
        text = "\n".join(c["text"] for c in result["content"] if c["type"] == "text")
        if result.get("isError"):
            raise EngineError(text.removeprefix(f"Error executing tool {tool}: "))
        return result["structuredContent"], text

    def _call(self, model: type[_Model], tool: str, /, **arguments: object) -> _Model:
        structured, text = self.call_tool(tool, **arguments)
        reply = model.model_validate(structured)
        assert cast("Any", reply).render() == text
        return reply

    def session_start(
        self,
        screen_width: int | None = None,
        screen_height: int | None = None,
        enable_clipboard: bool | None = None,
        home: models.HomeMode | None = None,
        retention: models.Retention | None = None,
        output_count: int | None = None,
        enable_xwayland: bool | None = None,
    ) -> models.SessionInfo:
        return self._call(
            models.SessionInfo,
            "session_start",
            screen_width=screen_width,
            screen_height=screen_height,
            enable_clipboard=enable_clipboard,
            home=home,
            retention=retention,
            output_count=output_count,
            enable_xwayland=enable_xwayland,
        )

    def session_connect(
        self,
        dbus_address: str | None = None,
        wayland_display: str | None = None,
        enable_accessibility: bool | None = None,
        retention: models.Retention | None = None,
    ) -> models.SessionInfo:
        return self._call(
            models.SessionInfo,
            "session_connect",
            dbus_address=dbus_address,
            wayland_display=wayland_display,
            enable_accessibility=enable_accessibility,
            retention=retention,
        )

    def session_stop(self) -> models.SessionStopResult:
        return self._call(models.SessionStopResult, "session_stop")

    def session_info(self) -> models.SessionInfoResult:
        return self._call(models.SessionInfoResult, "session_info")

    def app_launch(
        self,
        command: str,
        env: dict[str, str] | None = None,
    ) -> models.AppLaunchResult:
        return self._call(models.AppLaunchResult, "app_launch", command=command, env=env)

    def app_log(
        self,
        pid: int,
        last_n_lines: int | None = None,
    ) -> models.AppLogResult:
        return self._call(models.AppLogResult, "app_log", pid=pid, last_n_lines=last_n_lines)

    def screen_capture(
        self,
        region: models.Rect | None = None,
        max_edge: int | None = None,
        include_cursor: bool | None = None,
        window: models.WindowSelector | None = None,
    ) -> models.ScreenCaptureResult:
        return self._call(
            models.ScreenCaptureResult,
            "screen_capture",
            window=window,
            region=region,
            max_edge=max_edge,
            include_cursor=include_cursor,
        )

    def element_query(
        self,
        locator: models.Locator | None = None,
        max_depth: int | None = None,
        wait: models.Wait | None = None,
    ) -> models.ElementList:
        return self._call(
            models.ElementList, "element_query", locator=locator, max_depth=max_depth, wait=wait
        )

    def element_act(
        self,
        element: models.RefAddr | models.StrictAddr,
        action: str,
    ) -> models.ElementActResult:
        return self._call(models.ElementActResult, "element_act", element=element, action=action)

    def window_list(
        self,
        filter: models.WindowSelector | None = None,  # noqa: A002
    ) -> models.WindowList:
        return self._call(models.WindowList, "window_list", filter=filter)

    def desktop_list(self) -> models.DesktopList:
        return self._call(models.DesktopList, "desktop_list")

    def window_focus(
        self,
        window: models.WindowSelector,
    ) -> models.WindowFocusResult:
        return self._call(models.WindowFocusResult, "window_focus", window=window)

    def window_place(
        self,
        window: models.WindowSelector,
        frame: models.PartialRect | None = None,
        desktop: str | None = None,
    ) -> models.WindowPlaceResult:
        return self._call(
            models.WindowPlaceResult,
            "window_place",
            window=window,
            frame=frame,
            desktop=desktop,
        )

    def window_close(
        self,
        window: models.WindowSelector,
    ) -> models.WindowCloseResult:
        return self._call(models.WindowCloseResult, "window_close", window=window)

    def pointer_click(
        self,
        target: models.Point | models.ElementPoint,
        button: models.MouseButtonName | None = None,
        count: int | None = None,
        modifiers: models.KeyChord | None = None,
        hold_ms: int | None = None,
        capture: models.Capture | None = None,
    ) -> models.PointerClickResult:
        return self._call(
            models.PointerClickResult,
            "pointer_click",
            target=target,
            button=button,
            count=count,
            modifiers=modifiers,
            hold_ms=hold_ms,
            capture=capture,
        )

    def pointer_move(
        self,
        target: models.Point | models.ElementPoint,
    ) -> models.PointerMoveResult:
        return self._call(models.PointerMoveResult, "pointer_move", target=target)

    def pointer_scroll(
        self,
        target: models.Point | models.ElementPoint,
        delta: int,
        axis: models.ScrollAxis | None = None,
        unit: models.ScrollUnit | None = None,
        steps: int | None = None,
    ) -> models.PointerScrollResult:
        return self._call(
            models.PointerScrollResult,
            "pointer_scroll",
            target=target,
            delta=delta,
            axis=axis,
            unit=unit,
            steps=steps,
        )

    def pointer_drag(
        self,
        from_: models.Point | models.ElementPoint,
        to: models.Point | models.ElementPoint,
        modifiers: models.KeyChord | None = None,
        waypoints: list[models.Waypoint] | None = None,
        dwell_ms: int | None = None,
    ) -> models.PointerDragResult:
        return self._call(
            models.PointerDragResult,
            "pointer_drag",
            from_=from_,
            to=to,
            modifiers=modifiers,
            waypoints=waypoints,
            dwell_ms=dwell_ms,
        )

    def pointer_hold(
        self,
        phase: models.PointerHoldPhase,
        target: models.Point | models.ElementPoint,
        button: models.MouseButtonName | None = None,
    ) -> models.PointerHoldResult:
        return self._call(
            models.PointerHoldResult,
            "pointer_hold",
            phase=phase,
            target=target,
            button=button,
        )

    def keyboard_press(
        self,
        keys: models.KeyChord,
        capture: models.Capture | None = None,
    ) -> models.KeyboardPressResult:
        return self._call(models.KeyboardPressResult, "keyboard_press", keys=keys, capture=capture)

    def keyboard_type(
        self,
        text: str,
        method: models.TypeMethod | None = None,
    ) -> models.KeyboardTypeResult:
        return self._call(models.KeyboardTypeResult, "keyboard_type", text=text, method=method)

    def keyboard_hold(
        self,
        phase: models.KeyboardHoldPhase,
        keys: models.KeyChord,
    ) -> models.KeyboardHoldResult:
        return self._call(models.KeyboardHoldResult, "keyboard_hold", phase=phase, keys=keys)

    def touch_tap(
        self,
        target: models.Point | models.ElementPoint,
        hold_ms: int | None = None,
    ) -> models.TouchTapResult:
        return self._call(models.TouchTapResult, "touch_tap", target=target, hold_ms=hold_ms)

    def touch_swipe(
        self,
        from_: models.Point | models.ElementPoint,
        to: models.Point | models.ElementPoint,
        fingers: int | None = None,
        duration_ms: int | None = None,
    ) -> models.TouchSwipeResult:
        return self._call(
            models.TouchSwipeResult,
            "touch_swipe",
            from_=from_,
            to=to,
            fingers=fingers,
            duration_ms=duration_ms,
        )

    def touch_pinch(
        self,
        center: models.Point | models.ElementPoint,
        start_distance: int,
        end_distance: int,
    ) -> models.TouchPinchResult:
        return self._call(
            models.TouchPinchResult,
            "touch_pinch",
            center=center,
            start_distance=start_distance,
            end_distance=end_distance,
        )

    def clipboard_read(self) -> models.ClipboardText:
        return self._call(models.ClipboardText, "clipboard_read")

    def clipboard_write(
        self,
        text: str,
    ) -> models.ClipboardWriteResult:
        return self._call(models.ClipboardWriteResult, "clipboard_write", text=text)

    def dbus_call(
        self,
        service: str,
        path: str,
        interface: str,
        method: str,
        args: list[str | models.TypedArg] | None = None,
    ) -> models.DbusReply:
        return self._call(
            models.DbusReply,
            "dbus_call",
            service=service,
            path=path,
            interface=interface,
            method=method,
            args=args,
        )

    def wayland_list(
        self,
        filter: str | None = None,  # noqa: A002
    ) -> models.WaylandGlobals:
        return self._call(models.WaylandGlobals, "wayland_list", filter=filter)

    def close(self) -> None:
        if self._server is not None:
            with contextlib.suppress(OSError):
                assert self._server.stdin is not None and self._server.stdout is not None
                self._server.stdin.close()
                self._server.stdout.close()
            self._server.wait(timeout=60)
            self._server = None

    def __del__(self) -> None:
        self.close()
