"""Native stack trace for an access violation, from inside the process (Windows, no debugger).

A crash in Qt / sip / a vendor DLL ends the process with exit code
0xC0000005 and prints nothing; ``-X faulthandler`` only shows the Python
frames, and the Windows Application log only the faulting module and
offset. This module installs a vectored exception handler that, on an
access violation, walks the native stack with dbghelp (``StackWalk64`` uses
the DLLs' unwind tables, so no PDBs are needed) and names every frame with
the nearest *exported* symbol (Qt exports almost everything, so
``QWidgetPrivate::showChildren+0x156`` style names come out).

Run a script under it::

    .venv\\Scripts\\python.exe -X faulthandler scripts\\crashstack.py scripts\\smoke_screenshot.py out.png

or ``import crashstack; crashstack.install()`` at the top of a script. To
learn *which* object a frame was working on, call :func:`snapshot_qobjects`
at a quiet moment (it records the C++ address of every QObject under a
top-level widget); the handler then prints the registers and stack slots of
the faulting frame that point at a recorded object. That is how the
start-up crash of 2026-10-14 was pinned on a deleted dock title bar.

The handler runs Python inside the exception dispatch; it has worked for
heap use-after-free crashes, and a second crash inside the handler just
loses the report (the process was dying anyway).
"""

from __future__ import annotations

import ctypes
import os
import runpy
import sys
import time
from ctypes import POINTER, Structure, byref, c_char, c_int, c_long, c_uint16, c_uint32, c_uint64, c_void_p

__all__ = ["install", "registry", "snapshot_qobjects"]

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
dbg = ctypes.WinDLL("dbghelp", use_last_error=True)


class ADDRESS64(Structure):
    _fields_ = [("Offset", c_uint64), ("Segment", c_uint16), ("Mode", c_uint32)]


class KDHELP64(Structure):
    _fields_ = [
        ("Thread", c_uint64), ("ThCallbackStack", c_uint32), ("ThCallbackBStore", c_uint32),
        ("NextCallback", c_uint32), ("FramePointer", c_uint32), ("KiCallUserMode", c_uint64),
        ("KeUserCallbackDispatcher", c_uint64), ("SystemRangeStart", c_uint64),
        ("KiUserExceptionDispatcher", c_uint64), ("StackBase", c_uint64), ("StackLimit", c_uint64),
        ("BuildVersion", c_uint32), ("RetpolineStubFunctionTableSize", c_uint32),
        ("RetpolineStubFunctionTable", c_uint64), ("RetpolineStubOffset", c_uint32),
        ("RetpolineStubSize", c_uint32), ("Reserved0", c_uint64 * 2),
    ]


class STACKFRAME64(Structure):
    _fields_ = [
        ("AddrPC", ADDRESS64), ("AddrReturn", ADDRESS64), ("AddrFrame", ADDRESS64), ("AddrStack", ADDRESS64),
        ("AddrBStore", ADDRESS64), ("FuncTableEntry", c_void_p), ("Params", c_uint64 * 4),
        ("Far", c_int), ("Virtual", c_int), ("Reserved", c_uint64 * 3), ("KdHelp", KDHELP64),
    ]


assert ctypes.sizeof(STACKFRAME64) == 264, ctypes.sizeof(STACKFRAME64)


class SYMBOL_INFO(Structure):
    _fields_ = [
        ("SizeOfStruct", c_uint32), ("TypeIndex", c_uint32), ("Reserved", c_uint64 * 2), ("Index", c_uint32),
        ("Size", c_uint32), ("ModBase", c_uint64), ("Flags", c_uint32), ("Value", c_uint64), ("Address", c_uint64),
        ("Register", c_uint32), ("Scope", c_uint32), ("Tag", c_uint32), ("NameLen", c_uint32),
        ("MaxNameLen", c_uint32), ("Name", c_char * 1),
    ]


assert ctypes.sizeof(SYMBOL_INFO) == 88, ctypes.sizeof(SYMBOL_INFO)


class EXCEPTION_RECORD(Structure):
    pass


EXCEPTION_RECORD._fields_ = [
    ("ExceptionCode", c_uint32), ("ExceptionFlags", c_uint32), ("ExceptionRecord", POINTER(EXCEPTION_RECORD)),
    ("ExceptionAddress", c_void_p), ("NumberParameters", c_uint32), ("ExceptionInformation", c_uint64 * 15),
]


class EXCEPTION_POINTERS(Structure):
    _fields_ = [("ExceptionRecord", POINTER(EXCEPTION_RECORD)), ("ContextRecord", c_void_p)]


# x64 CONTEXT: 1232 bytes, 16-byte aligned; the integer registers at these offsets
CONTEXT_SIZE = 1232
REGS = {"rax": 0x78, "rcx": 0x80, "rdx": 0x88, "rbx": 0x90, "rsp": 0x98, "rbp": 0xA0, "rsi": 0xA8, "rdi": 0xB0,
        "r8": 0xB8, "r9": 0xC0, "r10": 0xC8, "r11": 0xD0, "r12": 0xD8, "r13": 0xE0, "r14": 0xE8, "r15": 0xF0,
        "rip": 0xF8}

dbg.SymInitialize.argtypes = [c_void_p, c_void_p, c_int]
dbg.SymInitialize.restype = c_int
dbg.SymSetOptions.argtypes = [c_uint32]
dbg.SymSetOptions.restype = c_uint32
dbg.SymGetModuleBase64.argtypes = [c_void_p, c_uint64]
dbg.SymGetModuleBase64.restype = c_uint64
dbg.SymFunctionTableAccess64.argtypes = [c_void_p, c_uint64]
dbg.SymFunctionTableAccess64.restype = c_void_p
dbg.SymFromAddr.argtypes = [c_void_p, c_uint64, POINTER(c_uint64), c_void_p]
dbg.SymFromAddr.restype = c_int
dbg.StackWalk64.argtypes = [c_uint32, c_void_p, c_void_p, POINTER(STACKFRAME64), c_void_p,
                            c_void_p, c_void_p, c_void_p, c_void_p]
dbg.StackWalk64.restype = c_int
k32.GetCurrentProcess.restype = c_void_p
k32.GetCurrentThread.restype = c_void_p
k32.GetModuleFileNameW.argtypes = [c_void_p, c_void_p, c_uint32]
k32.GetModuleFileNameW.restype = c_uint32
k32.AddVectoredExceptionHandler.argtypes = [c_uint32, c_void_p]
k32.AddVectoredExceptionHandler.restype = c_void_p

CODES = {0xC0000005: "ACCESS_VIOLATION", 0xC000041D: "FATAL_USER_CALLBACK", 0xC0000374: "HEAP_CORRUPTION",
         0xC0000409: "STACK_BUFFER_OVERRUN"}

registry: dict[int, str] = {}  # C++ address -> description, filled by snapshot_qobjects()
_state = {"reports": 0, "sym": False}


def snapshot_qobjects() -> int:
    """Record every QObject under a top-level widget (address -> class, objectName, parent).

    Call it before the moment under suspicion: an object that is deleted
    later is still in the record, so the handler can name a dangling
    pointer. Returns the number of objects recorded.
    """
    from qtpy import sip
    from qtpy.QtCore import QObject
    from qtpy.QtWidgets import QApplication

    def add(obj, where):
        try:
            registry[sip.unwrapinstance(obj)] = f"{type(obj).__name__}({obj.objectName()!r}) {where}"
        except Exception:
            pass

    for top in QApplication.topLevelWidgets():
        add(top, "top-level")
        for child in top.findChildren(QObject):
            try:
                parent = child.parent()
                where = f"child of {type(parent).__name__}({parent.objectName()!r})"
            except Exception:
                where = "?"
            add(child, where)
    return len(registry)


def _module_name(base: int) -> str:
    buf = ctypes.create_unicode_buffer(1024)
    if base and k32.GetModuleFileNameW(c_void_p(base), buf, 1024):
        return os.path.basename(buf.value)
    return "?"


def _symbol(hp, pc: int) -> str:
    raw = ctypes.create_string_buffer(88 + 2048)
    info = SYMBOL_INFO.from_buffer(raw)
    info.SizeOfStruct = 88
    info.MaxNameLen = 2000
    disp = c_uint64(0)
    if dbg.SymFromAddr(hp, pc, byref(disp), raw):
        return f"{raw.raw[84:84 + info.NameLen].decode('latin-1', 'replace')}+0x{disp.value:x}"
    return "?"


def _dump_stack(ctx_ptr: int, out) -> None:
    hp, ht = k32.GetCurrentProcess(), k32.GetCurrentThread()
    if not _state["sym"]:
        os.environ.pop("_NT_SYMBOL_PATH", None)  # no symbol-server round trips while dying
        dbg.SymSetOptions(0x2 | 0x4)  # SYMOPT_UNDNAME | SYMOPT_DEFERRED_LOADS
        dbg.SymInitialize(hp, None, 1)
        _state["sym"] = True
    buf = (ctypes.c_byte * (CONTEXT_SIZE + 16))()
    ctx = (ctypes.addressof(buf) + 15) & ~15  # StackWalk64 modifies the context: walk a copy
    ctypes.memmove(ctx, ctx_ptr, CONTEXT_SIZE)
    frame = STACKFRAME64()
    frame.AddrPC.Offset = c_uint64.from_address(ctx + REGS["rip"]).value
    frame.AddrFrame.Offset = c_uint64.from_address(ctx + REGS["rbp"]).value
    frame.AddrStack.Offset = c_uint64.from_address(ctx + REGS["rsp"]).value
    frame.AddrPC.Mode = frame.AddrFrame.Mode = frame.AddrStack.Mode = 3  # AddrModeFlat
    fta = ctypes.cast(dbg.SymFunctionTableAccess64, c_void_p)
    gmb = ctypes.cast(dbg.SymGetModuleBase64, c_void_p)
    for i in range(80):
        if not dbg.StackWalk64(0x8664, hp, ht, byref(frame), ctx, None, fta, gmb, None):  # IMAGE_FILE_MACHINE_AMD64
            break
        pc = frame.AddrPC.Offset
        if pc == 0:
            break
        base = dbg.SymGetModuleBase64(hp, pc)
        out.write(f"  #{i:02d} {pc:016x} {_module_name(base)}+0x{pc - base:x}  {_symbol(hp, pc)}\n")
    out.flush()


def _dump_registry_matches(ctx_ptr: int, out) -> None:
    vals = {name: c_uint64.from_address(ctx_ptr + off).value for name, off in REGS.items()}
    out.write("  regs: " + " ".join(f"{n}={v:x}" for n, v in vals.items()) + "\n")
    for n, v in vals.items():
        if v in registry:
            out.write(f"    {n} -> {registry[v]}\n")
    try:
        raw = ctypes.string_at(vals["rsp"], 8 * 256)
    except Exception as e:
        out.write(f"  (stack read failed: {e!r})\n")
        return
    out.write("  stack slots (offset from rsp) that point at a recorded object:\n")
    for i in range(256):
        v = int.from_bytes(raw[8 * i:8 * i + 8], "little")
        if v in registry:
            out.write(f"    +0x{8 * i:x}: {v:x} -> {registry[v]}\n")
    out.flush()


@ctypes.WINFUNCTYPE(c_long, c_void_p)
def _handler(pointers):
    try:
        ep = ctypes.cast(pointers, POINTER(EXCEPTION_POINTERS)).contents
        rec = ep.ExceptionRecord.contents
        code = rec.ExceptionCode & 0xFFFFFFFF
        if code not in CODES or _state["reports"] >= 3:  # a handled first-chance fault may come first
            return 0
        _state["reports"] += 1
        out = sys.__stderr__
        info = [hex(v) for v in rec.ExceptionInformation[:rec.NumberParameters]]
        out.write(f"\n=== crashstack {time.strftime('%H:%M:%S')}: {CODES[code]} (0x{code:08X})"
                  f" at 0x{rec.ExceptionAddress or 0:x} info={info} thread={k32.GetCurrentThreadId()}\n")
        _dump_stack(ep.ContextRecord, out)
        if registry:
            _dump_registry_matches(ep.ContextRecord, out)
    except Exception as e:  # never raise out of an exception handler
        try:
            sys.__stderr__.write(f"crashstack: handler failed: {e!r}\n")
        except Exception:
            pass
    return 0  # EXCEPTION_CONTINUE_SEARCH: faulthandler and the OS still see the crash


def install() -> None:
    """Install the handler (first in the chain) for this process."""
    if not k32.AddVectoredExceptionHandler(1, ctypes.cast(_handler, c_void_p)):
        raise OSError(ctypes.get_last_error())


def main(argv: list[str]) -> None:
    if len(argv) < 2:
        sys.exit(__doc__)
    install()
    target = os.path.abspath(argv[1])
    sys.argv = [target] + argv[2:]
    runpy.run_path(target, run_name="__main__")


if __name__ == "__main__":
    main(sys.argv)
