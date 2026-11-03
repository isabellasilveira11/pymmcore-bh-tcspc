"""Locate and load the Becker & Hickl 64-bit DLLs.

Search order for each DLL:

1. The directory named in the ``PYMMCORE_BH_DLL_DIR`` environment variable
   (all three DLLs are expected there).
2. The default vendor install layout under ``BH_with_DLL``
   (``SPCM\\DLL\\spcm64.dll`` etc.).
3. Whatever the normal Windows DLL search finds (System32, PATH).
"""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

DEFAULT_ROOT = Path(r"C:\Program Files (x86)\BH_with_DLL")

# name -> relative path under the vendor install root
_VENDOR_LAYOUT = {
    "spcm64": Path("SPCM") / "DLL" / "spcm64.dll",
    "dcc64": Path("DCC") / "DLL" / "dcc64.dll",
    "gvd64": Path("GVD") / "DLL" / "gvd64.dll",
}


class BHDLLNotFound(OSError):
    """Raised when a vendor DLL cannot be located or loaded."""


def candidate_paths(name: str) -> list[Path]:
    """Return the ordered list of locations tried for ``name`` (e.g. ``spcm64``)."""
    paths: list[Path] = []
    env_dir = os.environ.get("PYMMCORE_BH_DLL_DIR")
    if env_dir:
        paths.append(Path(env_dir) / f"{name}.dll")
    paths.append(DEFAULT_ROOT / _VENDOR_LAYOUT[name])
    return paths


def find_dll(name: str) -> Path | None:
    for p in candidate_paths(name):
        if p.is_file():
            return p
    return None


def load_dll(name: str) -> ctypes.CDLL:
    """Load ``name`` (``spcm64``, ``dcc64`` or ``gvd64``) as a cdecl library."""
    if sys.platform != "win32":
        raise BHDLLNotFound("Becker & Hickl DLLs are Windows-only")
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        raise BHDLLNotFound("64-bit Python is required for the *64.dll libraries")

    path = find_dll(name)
    if path is not None:
        # The vendor DLLs may depend on other DLLs in the same folder (ftd2xx etc.).
        with os.add_dll_directory(str(path.parent)):
            return ctypes.CDLL(str(path))

    # Fall back to the system search path (user may have copied DLLs to System32).
    try:
        return ctypes.CDLL(f"{name}.dll")
    except OSError as e:
        tried = ", ".join(str(p) for p in candidate_paths(name))
        raise BHDLLNotFound(
            f"Could not load {name}.dll. Tried: {tried}; then the system search path. "
            "Set PYMMCORE_BH_DLL_DIR to the folder containing the DLLs."
        ) from e
