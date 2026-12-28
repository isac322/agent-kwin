"""Run a program under ptrace and report which files below one directory it asks for.

    python _syscall_trace.py REPORT ROOT PROGRAM [ARG...]

All threads of the program are traced, its child processes are not. Tracing ends when the program
executes another one. REPORT receives the paths as a JSON list, in order; the exit code is the
program's.
"""

import ctypes
import json
import os
import signal
import struct
import sys
from pathlib import Path

_TRACEME, _DETACH, _SYSCALL = 0, 17, 24
_SETOPTIONS, _GET_SYSCALL_INFO = 0x4200, 0x420E
_TRACESYSGOOD, _TRACECLONE, _TRACEEXEC, _EXITKILL = 0x1, 0x8, 0x10, 0x100000
_EVENT_EXEC = 4
_ENTRY = 1
_WALL = 0x40000000

_libc = ctypes.CDLL(None, use_errno=True)
_libc.ptrace.restype = ctypes.c_long
_libc.ptrace.argtypes = [ctypes.c_long, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]


def _ptrace(request: int, pid: int, address: int = 0, data: int = 0) -> int:
    result = _libc.ptrace(request, pid, address, data)
    if result == -1:
        code = ctypes.get_errno()
        raise OSError(code, f"ptrace {request:#x}: {os.strerror(code)}")
    return result


def _string(pid: int, address: int) -> str:
    """The C string at an address, or "" when the argument is no pointer to one."""
    if not 4096 <= address < 1 << 56:
        return ""
    data = b""
    try:
        with open(f"/proc/{pid}/mem", "rb", buffering=0) as memory:
            while b"\0" not in data and len(data) < 4096:
                memory.seek(address + len(data))
                chunk = memory.read(4096 - (address + len(data)) % 4096)
                if not chunk:
                    return ""
                data += chunk
    except OSError:
        return ""
    return os.fsdecode(data.partition(b"\0")[0])


def _accessed_path(pid: int, root: str) -> str | None:
    """The path below ``root`` that the system call starting here names, if any."""
    info = ctypes.create_string_buffer(88)
    _ptrace(_GET_SYSCALL_INFO, pid, len(info), ctypes.addressof(info))
    if info.raw[0] != _ENTRY:
        return None
    paths = (_string(pid, argument) for argument in struct.unpack_from("<2Q", info.raw, 32))
    return next((path for path in paths if path == root or path.startswith(root + "/")), None)


def _exit_code(status: int) -> int:
    code = os.waitstatus_to_exitcode(status)
    return 128 - code if code < 0 else code


def run(root: str, argv: list[str], accesses: list[str]) -> int:
    child = os.fork()
    if child == 0:
        _ptrace(_TRACEME, 0)
        os.kill(os.getpid(), signal.SIGSTOP)
        os.execv(argv[0], argv)
    os.waitpid(child, 0)
    _ptrace(_SETOPTIONS, child, 0, _TRACESYSGOOD | _TRACECLONE | _TRACEEXEC | _EXITKILL)
    _ptrace(_SYSCALL, child)
    known = {child}
    started = False
    while True:
        pid, status = os.waitpid(-1, _WALL)
        if not os.WIFSTOPPED(status):
            if pid == child:
                return _exit_code(status)
            continue
        stop, event = os.WSTOPSIG(status), status >> 16
        deliver = 0
        try:
            if stop == signal.SIGTRAP | 0x80:
                if started and (path := _accessed_path(pid, root)):
                    accesses.append(path)
            elif event == _EVENT_EXEC and started:
                _ptrace(_DETACH, pid)
                return _exit_code(os.waitpid(pid, 0)[1])
            elif event:
                started = started or event == _EVENT_EXEC
            elif pid in known:
                deliver = stop
            # Otherwise the SIGSTOP every new thread begins with.
            known.add(pid)
            _ptrace(_SYSCALL, pid, 0, deliver)
        except ProcessLookupError:
            continue  # Killed by another thread's exit; its wait status follows.


def main() -> int:
    report, root, *argv = sys.argv[1:]
    accesses: list[str] = []
    try:
        return run(root, argv, accesses)
    finally:
        Path(report).write_text(json.dumps(accesses))


if __name__ == "__main__":
    sys.exit(main())
