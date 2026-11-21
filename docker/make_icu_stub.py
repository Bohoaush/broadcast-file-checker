#!/usr/bin/env python3
"""Build-time stand-in for the Windows system ICU (icuuc.dll etc.), used only inside the Wine image.

Qt 6 for Windows links against the ICU that ships with Windows 10/11 (System32\\icuuc.dll).
Wine does not provide it, so PySide6 cannot even be imported - which Nuitka must do to inspect it.
This script scans the installed Qt DLLs for ICU imports and writes a C stub exporting those
functions (returning 0). The stub goes into Wine's System32, which Nuitka never bundles, so the
built application uses the real ICU of the user's Windows.

usage: make_icu_stub.py <PySide6 dir> <out dir>    -> <out dir>/<dll name>.c for every ICU DLL
"""
import glob
import os
import sys

import pefile

src, out = sys.argv[1], sys.argv[2]
needed: dict[str, set[str]] = {}
for path in glob.glob(os.path.join(src, "*.dll")) + glob.glob(os.path.join(src, "*.pyd")):
    pe = pefile.PE(path, fast_load=True)
    pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]])
    for entry in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []):
        dll = entry.dll.decode().lower()
        if dll.startswith("icu"):
            needed.setdefault(dll, set()).update(i.name.decode() for i in entry.imports if i.name)
os.makedirs(out, exist_ok=True)
for dll, names in needed.items():
    base = dll[:-4]
    with open(os.path.join(out, base + ".c"), "w") as f:
        f.write("/* generated stub - build-time only, never shipped */\n")
        for n in sorted(names):
            f.write(f"__declspec(dllexport) void *{n}(void) {{ return 0; }}\n")
    print(f"{dll}: {len(names)} stub exports")
