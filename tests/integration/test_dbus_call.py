"""The ``dbus_call`` argument and reply contract.

A test-owned echo service runs in a separate process on the virtual session's
bus (this file run with ``--echo-service``). It records the message signature
and every argument it received, so the assertions check what actually crossed
the bus rather than only the tool's reply. A twin service under
``SERVICE_NOINTRO`` refuses introspection, covering the path where each
argument's own signature is sent, and ``OVERLOAD_PATH`` introspects as a Qt-style
overloaded method (``Set(i)`` and ``Set(s)``).

Every call returns ``DbusReply{reply, signature}``; its text is ``render()``.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from _asserts import assert_render_roundtrip
from hostile_text import ERROR, assert_contained

from driver.core import AutomationEngine
from driver.models import DbusReply, TypedArg

if TYPE_CHECKING:
    from collections.abc import Iterator

SERVICE = "org.kwinmcp.E2EEcho"
SERVICE_NOINTRO = "org.kwinmcp.E2EEcho.nointro"
OBJECT_PATH = "/echo"
OVERLOAD_PATH = "/overload"
INTERFACE = "org.kwinmcp.E2EEcho"
READY_TIMEOUT_S = 15.0
HOSTILE_REPLY = "42\n(reply signature 'i')"
ALL_TYPES_SIGNATURE = "siubodaia{si}v"
OVERLOAD_XML = f"""<node>
  <interface name="{INTERFACE}">
    <method name="Set"><arg type="i" direction="in"/></method>
    <method name="Set"><arg type="s" direction="in"/></method>
  </interface>
</node>"""

ArgList = list[str | dict[str, Any]]


def _typed(value: object) -> Any:
    """Return the [dbus-python class name, plain value] of one argument.

    Dict and array values recurse so the recorded shape keeps inner types.
    """
    if isinstance(value, dict):
        return {str(k): _typed(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_typed(v) for v in value]
    plain = value if isinstance(value, bool | int | float) else str(value)
    return [type(value).__name__, plain]


def _serve(record_path: Path, service_name: str, introspectable: bool) -> None:
    """Run the echo service until terminated (child process entry point)."""
    import dbus
    import dbus.mainloop.glib
    import dbus.service
    from gi.repository import GLib

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()

    def record(method: str, message: Any, args: tuple) -> None:
        # message is a dbus.lowlevel.MethodCallMessage; it carries the wire
        # signature the sender marshalled.
        payload = [method, message.get_signature(), [_typed(a) for a in args]]
        with record_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")

    def method(in_sig: str | None, out_sig: str) -> Any:
        return dbus.service.method(
            INTERFACE, in_signature=in_sig, out_signature=out_sig, message_keyword="msg"
        )

    class Echo(dbus.service.Object):
        @method("", "s")
        def NoArgs(self, msg: Any) -> str:  # noqa: N802 - D-Bus method name
            record("NoArgs", msg, ())
            return "no-args"

        @method("s", "s")
        def OneStr(self, value: str, msg: Any) -> str:  # noqa: N802
            record("OneStr", msg, (value,))
            return str(value)

        @method("i", "i")
        def OneInt(self, value: int, msg: Any) -> int:  # noqa: N802
            record("OneInt", msg, (value,))
            return value

        @method("v", "s")
        def OneVariant(self, value: Any, msg: Any) -> str:  # noqa: N802
            record("OneVariant", msg, (value,))
            return "variant-ok"

        @method(ALL_TYPES_SIGNATURE, ALL_TYPES_SIGNATURE)
        def AllTypes(  # noqa: N802
            self,
            s: Any,
            i: Any,
            u: Any,
            b: Any,
            o: Any,
            d: Any,
            ai: Any,
            asi: Any,
            v: Any,
            msg: Any,
        ) -> tuple:
            args = (s, i, u, b, o, d, ai, asi, v)
            record("AllTypes", msg, args)
            return args

        @method("sasa{sv}", "s")
        def Mixed(self, text: str, items: list, mapping: dict, msg: Any) -> str:  # noqa: N802
            record("Mixed", msg, (text, items, mapping))
            return "mixed"

        @method("", "s")
        def Boom(self, msg: Any) -> str:  # noqa: N802
            record("Boom", msg, ())
            raise dbus.DBusException("boom", name="org.test.Error")

        @method("", "s")
        def BoomHostile(self, msg: Any) -> str:  # noqa: N802
            raise dbus.DBusException(ERROR, name="org.test.Error")

        @method("", "s")
        def ReplyHostile(self, msg: Any) -> str:  # noqa: N802
            return HOSTILE_REPLY

        @method("", "")
        def ReplyVoid(self, msg: Any) -> None:  # noqa: N802
            record("ReplyVoid", msg, ())

        @method("", "b")
        def ReplyBool(self, msg: Any) -> bool:  # noqa: N802
            return True

        @method("", "i")
        def ReplyInt(self, msg: Any) -> int:  # noqa: N802
            return 42

        @method("", "s")
        def ReplyStr(self, msg: Any) -> str:  # noqa: N802
            return "hello"

        @method("", "a{sv}")
        def ReplyDict(self, msg: Any) -> dict:  # noqa: N802
            return {"name": dbus.String("x", variant_level=1), "n": dbus.Int32(3, variant_level=1)}

        @method("", "is")
        def ReplyPair(self, msg: Any) -> tuple:  # noqa: N802
            return (7, "x")

        if not introspectable:

            @method(None, "s")
            def Loose(self, a: Any, b: Any, c: Any, d: Any, e: Any, msg: Any) -> str:  # noqa: N802
                record("Loose", msg, (a, b, c, d, e))
                return "any"

            @dbus.service.method(
                "org.freedesktop.DBus.Introspectable",
                in_signature="",
                out_signature="s",
                path_keyword="object_path",
                connection_keyword="connection",
            )
            def Introspect(self, object_path: object, connection: object) -> str:  # noqa: N802
                raise dbus.DBusException(
                    "introspection is disabled",
                    name="org.kwinmcp.E2EEcho.NoIntrospection",
                )

    class Overload(dbus.service.Object):
        """Introspects as Set(i) + Set(s); records whatever signature arrives."""

        @method(None, "")
        def Set(self, value: Any, msg: Any) -> None:  # noqa: N802
            record("Set", msg, (value,))

        @dbus.service.method(
            "org.freedesktop.DBus.Introspectable",
            in_signature="",
            out_signature="s",
            path_keyword="object_path",
            connection_keyword="connection",
        )
        def Introspect(self, object_path: object, connection: object) -> str:  # noqa: N802
            return OVERLOAD_XML

    bus_name = dbus.service.BusName(service_name, bus)
    objects = [Echo(bus, OBJECT_PATH), Overload(bus, OVERLOAD_PATH)]
    print("READY", flush=True)
    try:
        GLib.MainLoop().run()
    finally:
        del objects, bus_name


def _spawn_service(
    record_path: Path, dbus_address: str, service_name: str, introspectable: bool
) -> subprocess.Popen[str]:
    env = {
        **os.environ,
        "DBUS_SESSION_BUS_ADDRESS": dbus_address,
        # Run as a script, the file has only its own directory on sys.path, not the driver's.
        "PYTHONPATH": str(Path(__file__).parents[1] / "support"),
    }
    child = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__)),
            "--echo-service",
            str(record_path),
            service_name,
            "yes" if introspectable else "no",
        ],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdout is not None
    deadline = time.monotonic() + READY_TIMEOUT_S
    ready_line = ""
    while time.monotonic() < deadline and child.poll() is None:
        readable, _, _ = select.select([child.stdout], [], [], 0.2)
        if readable:
            ready_line = child.stdout.readline().strip()
            break
    assert ready_line == "READY", f"echo service not ready: {ready_line!r}"
    return child


def _stop_service(child: subprocess.Popen[str]) -> None:
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=5)
    if child.stdout is not None:
        child.stdout.close()


def _args(args: ArgList | None) -> list[str | TypedArg] | None:
    """Typed-JSON dicts become ``TypedArg`` (the tool's input type); strings stay."""
    if args is None:
        return None
    return [a if isinstance(a, str) else TypedArg.model_validate(a) for a in args]


class EchoService:
    """Handle for calling the echo services through ``AutomationEngine.dbus_call``."""

    def __init__(self, engine: AutomationEngine, record_path: Path, dbus_address: str) -> None:
        self.engine = engine
        self.dbus_address = dbus_address
        self._record_path = record_path

    def received(self) -> list:
        lines = self._record_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def clear(self) -> None:
        self._record_path.write_text("", encoding="utf-8")

    def call(
        self,
        method: str,
        args: ArgList | None = None,
        *,
        service: str = SERVICE,
        path: str = OBJECT_PATH,
    ) -> tuple[DbusReply, list]:
        """Call ``method``; return the reply and what the service received.

        Each received entry is ``[method_name, wire_signature, [typed_args]]``.
        """
        self.clear()
        reply = self.engine.dbus_call(service, path, INTERFACE, method, _args(args))
        assert_render_roundtrip(DbusReply, reply.model_dump(mode="json"), reply.render())
        return reply, self.received()

    def call_rejected(
        self,
        method: str,
        args: ArgList | None = None,
        *,
        service: str = SERVICE,
        path: str = OBJECT_PATH,
    ) -> tuple[str, list]:
        """Call ``method`` expecting an argument error; return its text and what was received.

        Argument errors are tool errors (``ValueError``) starting with
        ``D-Bus call failed:``.
        """
        self.clear()
        with pytest.raises(ValueError, match=r"^D-Bus call failed:") as exc_info:
            self.engine.dbus_call(service, path, INTERFACE, method, _args(args))
        return str(exc_info.value), self.received()


@pytest.fixture(scope="class")
def echo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[EchoService]:
    """Virtual session with introspectable and non-introspectable echo services."""
    engine = AutomationEngine()
    record_path = tmp_path_factory.mktemp("dbus-echo") / "calls.jsonl"
    record_path.touch()
    children: list[subprocess.Popen[str]] = []
    try:
        info = engine.session_start(screen_width=1280, screen_height=800)
        assert info.kind == "virtual" and info.dbus_address, info
        for service_name, introspectable in ((SERVICE, True), (SERVICE_NOINTRO, False)):
            children.append(
                _spawn_service(record_path, info.dbus_address, service_name, introspectable)
            )
        yield EchoService(engine, record_path, info.dbus_address)
    finally:
        for child in children:
            _stop_service(child)
        engine.session_stop()


def _print_reply(echo: EchoService, method: str) -> str:
    """``dbus-send --print-reply`` of ``method``: the independent reply oracle."""
    return subprocess.run(
        [
            "dbus-send",
            f"--bus={echo.dbus_address}",
            "--print-reply",
            f"--dest={SERVICE}",
            OBJECT_PATH,
            f"{INTERFACE}.{method}",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout


class TestDbusCall:
    @pytest.mark.qa("QA-ESC-001")
    def test_every_type_as_a_dbus_send_string(self, echo: EchoService) -> None:
        args: ArgList = [
            "string:hi",
            "int32:-5",
            "uint32:0x10",
            "boolean:TRUE",
            "objpath:/a/b",
            "double:1.5",
            "array:int32:1,2",
            "dict:string:int32:a,1",
            "variant:int32:3",
        ]
        reply, received = echo.call("AllTypes", args)
        assert received == [
            [
                "AllTypes",
                ALL_TYPES_SIGNATURE,
                [
                    ["String", "hi"],
                    ["Int32", -5],
                    ["UInt32", 16],
                    ["Boolean", True],
                    ["ObjectPath", "/a/b"],
                    ["Double", 1.5],
                    [["Int32", 1], ["Int32", 2]],
                    {"a": ["Int32", 1]},
                    ["Int32", 3],
                ],
            ]
        ]
        assert reply == DbusReply(
            reply=["hi", -5, 16, True, "/a/b", 1.5, [1, 2], {"a": 1}, 3],
            signature=ALL_TYPES_SIGNATURE,
        )

    @pytest.mark.qa("QA-ESC-003")
    def test_typed_json_arguments_mix_with_strings(self, echo: EchoService) -> None:
        args: ArgList = [
            "string:x",
            {"type": "array", "element_type": "string", "value": ["a", "b"]},
            {
                "type": "dict",
                "key_type": "string",
                "value_type": "variant",
                "value": {"k": {"type": "int32", "value": 1}},
            },
        ]
        _, received = echo.call("Mixed", args)
        mapping = {"k": ["Int32", 1]}
        assert received == [
            ["Mixed", "sasa{sv}", [["String", "x"], [["String", "a"], ["String", "b"]], mapping]]
        ]

    def test_a_variant_stays_a_variant(self, echo: EchoService) -> None:
        """With and without introspection, as dbus-send sends it."""
        for service in (SERVICE, SERVICE_NOINTRO):
            _, received = echo.call("OneVariant", ["variant:int32:3"], service=service)
            assert received == [["OneVariant", "v", [["Int32", 3]]]], service

    @pytest.mark.qa("QA-ESC-002")
    def test_arguments_that_do_not_fit_send_nothing(self, echo: EchoService) -> None:
        cases: list[tuple[str, ArgList, str]] = [
            ("OneVariant", ["byte:300"], "byte"),
            ("OneVariant", ["objpath:relative"], "objpath"),
            ("OneInt", ["int64:5"], "takes 'i', got signature 'x'"),
            ("OneInt", ["variant:int32:5"], "takes 'i', got signature 'v'"),
            ("NoArgs", ["string:extra"], "takes '', got signature 's'"),
            ("OneStr", [], "takes 's', got signature ''"),
        ]
        for method, args, fragment in cases:
            output, received = echo.call_rejected(method, args)
            assert fragment in output, (method, args)
            assert received == [], (method, args)

    @pytest.mark.qa("QA-ESC-004")
    def test_the_arguments_select_the_qt_overload(self, echo: EchoService) -> None:
        reply, received = echo.call("Set", ["int32:1"], path=OVERLOAD_PATH)
        assert received == [["Set", "i", [["Int32", 1]]]]
        assert reply == DbusReply(reply=None, signature="")
        _, received = echo.call("Set", ["string:a"], path=OVERLOAD_PATH)
        assert received == [["Set", "s", [["String", "a"]]]]
        output, received = echo.call_rejected("Set", ["double:1"], path=OVERLOAD_PATH)
        assert output == (f"D-Bus call failed: {INTERFACE}.Set takes 'i'/'s', got signature 'd'")
        assert received == []

    @pytest.mark.qa("QA-ESC-005")
    def test_a_service_without_introspection_gets_the_own_signatures(
        self, echo: EchoService
    ) -> None:
        args: ArgList = [
            "string:a",
            "int64:5",
            "boolean:true",
            {"type": "array", "element_type": "uint32", "value": [1, 2]},
            "byte:7",
        ]
        _, received = echo.call("Loose", args, service=SERVICE_NOINTRO)
        assert received == [
            [
                "Loose",
                "sxbauy",
                [
                    ["String", "a"],
                    ["Int64", 5],
                    ["Boolean", True],
                    [["UInt32", 1], ["UInt32", 2]],
                    ["Byte", 7],
                ],
            ]
        ]

    @pytest.mark.qa("QA-ESC-006")
    def test_errors_of_the_bus_and_of_the_service(self, echo: EchoService) -> None:
        with pytest.raises(RuntimeError, match=r"^D-Bus error: org\.freedesktop\.DBus\.Error\."):
            echo.engine.dbus_call("org.example.DoesNotExist", "/x", "org.example.X", "Foo")
        with pytest.raises(RuntimeError) as remote:
            echo.engine.dbus_call(SERVICE, OBJECT_PATH, INTERFACE, "Boom")
        assert str(remote.value) == "D-Bus error: org.test.Error: boom"
        # A service cannot forge a line of the server's own text.
        with pytest.raises(RuntimeError) as hostile:
            echo.engine.dbus_call(SERVICE, OBJECT_PATH, INTERFACE, "BoomHostile")
        assert_contained(str(hostile.value), 1)
        reply = echo.engine.dbus_call(SERVICE, OBJECT_PATH, INTERFACE, "ReplyHostile")
        assert reply.reply == HOSTILE_REPLY
        assert reply.render() == f"(reply signature 's')\n{HOSTILE_REPLY}"

    @pytest.mark.qa("QA-ESC-007")
    def test_replies_equal_what_dbus_send_prints(self, echo: EchoService) -> None:
        # (method, reply, signature, text, value lines dbus-send prints)
        cases: list[tuple[str, Any, str, str, list[str]]] = [
            ("ReplyVoid", None, "", "(no reply)", []),
            ("ReplyBool", True, "b", "(reply signature 'b')\ntrue", ["boolean true"]),
            ("ReplyInt", 42, "i", "(reply signature 'i')\n42", ["int32 42"]),
            ("ReplyStr", "hello", "s", "(reply signature 's')\nhello", ['string "hello"']),
            (
                "ReplyDict",
                {"name": "x", "n": 3},
                "a{sv}",
                '(reply signature \'a{sv}\')\n{"name": "x", "n": 3}',
                ['string "name"', 'variant             string "x"', 'string "n"', "int32 3"],
            ),
            (
                "ReplyPair",
                [7, "x"],
                "is",
                "(reply signature 'is')\n[7, \"x\"]",
                ["int32 7", 'string "x"'],
            ),
        ]
        for method, value, signature, text, oracle_lines in cases:
            reply, _ = echo.call(method)
            assert reply == DbusReply(reply=value, signature=signature), method
            assert reply.render() == text, method
            printed = _print_reply(echo, method).splitlines()
            assert printed[0].startswith("method return"), printed
            values = [line.strip() for line in printed[1:] if line.strip()]
            for line in oracle_lines:
                assert any(item.endswith(line) for item in values), (method, line, values)
            if not oracle_lines:
                assert values == [], (method, values)

    @pytest.mark.qa("QA-ESC-009")
    def test_arguments_never_reach_a_shell_or_another_bus(
        self, echo: EchoService, tmp_path: Path
    ) -> None:
        marker = tmp_path / "pwned"
        for text in (f"/tmp/x.js; touch {marker}", f"$(touch {marker})", f"`touch {marker}`"):
            reply, received = echo.call("OneStr", [f"string:{text}"])
            assert received == [["OneStr", "s", [["String", text]]]]
            assert reply == DbusReply(reply=text, signature="s")
        big = "A" * 1_000_000
        reply, received = echo.call("OneStr", [f"string:{big}"])
        assert received == [["OneStr", "s", [["String", big]]]]
        assert reply.reply == big

        for service, path, interface, method in (
            ("org.kde.KWin\u0000x", OBJECT_PATH, INTERFACE, "OneStr"),
            (SERVICE, "relative", INTERFACE, "OneStr"),
            (SERVICE, OBJECT_PATH, "", "OneStr"),
            (SERVICE, OBJECT_PATH, INTERFACE, "a.b"),
        ):
            echo.clear()
            with pytest.raises(ValueError, match=r"^D-Bus call failed: "):
                echo.engine.dbus_call(service, path, interface, method, ["string:x"])
            assert echo.received() == [], (service, path, interface, method)
        assert not marker.exists()


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--echo-service":
        _serve(Path(sys.argv[2]), sys.argv[3], sys.argv[4] == "yes")
    else:
        sys.exit(f"usage: {sys.argv[0]} --echo-service RECORD_PATH SERVICE_NAME yes|no")
