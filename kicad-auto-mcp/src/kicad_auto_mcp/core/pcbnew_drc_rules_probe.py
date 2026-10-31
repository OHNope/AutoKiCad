"""Small entry point executed by KiCad's bundled Python interpreter.

``python pcbnew_drc_rules_probe.py CANARY_BOARD PROJECT_BOARD REPORT`` loads each board and asks
pcbnew's ``WriteDRCReport`` for a DRC.  That first runs ``DRC_ENGINE::InitEngine`` -- the same
rule parse and condition compile kicad-cli runs -- on the board's sibling ``.kicad_dru``; on a
rule error it prints ``Init DRC engine: err <message>`` to stderr and returns False before any
test runs.  ``drc_custom_rules`` reads the verdict from stderr between the ``@@`` markers below.

Once the rules load, a standalone KiCad 10.0.5 pcbnew faults in the first test provider
(``DRC_TEST_PROVIDER_LIBRARY_PARITY`` needs the KiCad application).  The fault handler turns
that into a plain ``_exit(signal)`` so no crash report is written; reaching it means the rules
loaded.
"""

from __future__ import annotations

import ctypes
import signal
import sys

if sys.platform != "win32":  # Windows has no libc signal(); the fault exits 0xC0000005 instead
    _libc = ctypes.CDLL(None)
    _libc.signal.restype = ctypes.c_void_p
    _libc.signal.argtypes = [ctypes.c_int, ctypes.c_void_p]
    for _number in (signal.SIGSEGV, signal.SIGBUS):
        _libc.signal(int(_number), ctypes.cast(_libc._exit, ctypes.c_void_p).value)

import pcbnew  # noqa: E402  (after the handler: importing pcbnew may already touch wx)

MARKER = "@@kicad_auto_rules_probe"


def main() -> int:
    canary, project, report = sys.argv[1:4]
    for tag, path in (("canary", canary), ("project", project)):
        sys.stderr.write(f"\n{MARKER} {tag}\n")
        sys.stderr.flush()
        board = pcbnew.LoadBoard(path)
        print(f"{tag} loaded", flush=True)
        returned = pcbnew.WriteDRCReport(board, report, pcbnew.EDA_UNITS_MM, False)
        print(f"{tag} returned {bool(returned)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
