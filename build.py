#!/usr/bin/env python3
"""Build a native, self-contained BroadcastFileChecker application with Nuitka.

    python build.py            # build for the current OS (Linux or Windows)

Nuitka compiles the Python sources to C and then to machine code, so the
distribution contains no .py/.pyc source files. Result:

    dist/<os>/BroadcastFileChecker/            the application folder
        BroadcastFileChecker[.exe]             start this
        ffmpeg/bin, ffmpeg/lib            bundled LGPL FFmpeg
    dist/BroadcastFileChecker-<ver>-<os>-x64.zip|.tar.gz

The official builds are made in Docker (tools/docker-build.sh, also used by GitHub Actions):
Linux in Ubuntu 22.04, Windows under Wine with the Windows CPython and MinGW64.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP = "BroadcastFileChecker"
IS_WIN = os.name == "nt"
PLAT = "windows" if IS_WIN else "linux"


def version() -> str:
    text = (ROOT / "broadcastchecker" / "__init__.py").read_text(encoding="utf-8")
    return re.search(r'__version__ = "([^"]+)"', text).group(1)


# Libraries the Qt X11 (xcb) platform plugin needs that desktops often lack (e.g. libxcb-cursor0
# is missing on Linux Mint / Ubuntu by default; Debian splits every xcb extension into its own
# package). Nuitka treats them as system libraries and does not bundle them. They are protocol
# libraries depending only on the core libxcb.so.1, which every X11/XWayland desktop has and which
# stays the system's - as do libX11 and the OpenGL/EGL stack.
XCB_BUNDLE = re.compile(r"^lib(xcb-[a-z0-9-]+|xkbcommon(-x11)?)\.so\.\d+$")


def bundle_xcb_libs(out_dir: Path) -> bool:
    plugin = next(out_dir.rglob("libqxcb.so"), None)
    if plugin is None:
        print("ERROR: Qt xcb platform plugin not found in the build", file=sys.stderr)
        return False
    deps: dict[str, str] = {}
    for lib in (plugin, out_dir / "libQt6XcbQpa.so.6"):
        res = subprocess.run(["ldd", str(lib)], capture_output=True, text=True,
                             env={**os.environ, "LD_LIBRARY_PATH": str(out_dir)})
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[1] == "=>" and XCB_BUNDLE.match(parts[0]):
                deps[parts[0]] = parts[2]
    missing = sorted(n for n, p in deps.items() if p == "not")
    if missing:
        print(f"ERROR: install these libraries on the build machine first: {missing}", file=sys.stderr)
        return False
    for name, path in sorted(deps.items()):
        if not (out_dir / name).exists():
            shutil.copy2(os.path.realpath(path), out_dir / name)
            print(f"bundled {name}")
    return True


def main() -> int:
    ver = version()
    subprocess.run([sys.executable, str(ROOT / "tools" / "fetch_ffmpeg.py"), PLAT], check=True)
    build_dir = ROOT / "build" / PLAT
    dist = ROOT / "dist"
    shutil.rmtree(build_dir, ignore_errors=True)
    out_dir = dist / PLAT / APP
    shutil.rmtree(out_dir, ignore_errors=True)

    cmd = [
        sys.executable, "-m", "nuitka",
        "--standalone",
        "--assume-yes-for-downloads",
        "--no-deployment-flag=self-execution",  # our CLI uses -m for --mode
        "--enable-plugin=pyside6",
        "--include-qt-plugins=sensible",
        "--noinclude-qt-translations",
        "--python-flag=no_docstrings",
        "--python-flag=-O",
        "--nofollow-import-to=tkinter,unittest,pydoc,doctest,pytest",
        # web interface of the watch-folder service (--server)
        f"--include-data-dir={ROOT / 'broadcastchecker' / 'server' / 'static'}=broadcastchecker/server/static",
        f"--include-data-files={ROOT / 'assets' / 'icon.ico'}=broadcastchecker/icon.ico",
        f"--output-dir={build_dir}",
        f"--output-filename={APP}",
        f"--product-name={APP}",
        f"--file-version={ver}",
        f"--product-version={ver}",
        "--file-description=Broadcast file QC: format, time code and EBU R128 loudness",
        "--copyright=BroadcastFileChecker",
        str(ROOT / "app.py"),
    ]
    if IS_WIN:
        cmd += [
            # MinGW64 (downloaded by Nuitka) - the same compiler locally under Wine and in CI.
            "--mingw64",
            # Pure-Python DLL dependency scan (Dependency Walker is a GUI tool that fails under Wine).
            "--experimental=force-dependencies-pefile",
            f"--windows-icon-from-ico={ROOT / 'assets' / 'icon.ico'}",
            # GUI app without a console window; when started from a terminal with
            # --cli it attaches to that terminal so output is visible.
            "--windows-console-mode=attach",
        ]
    else:
        cmd += [f"--linux-icon={ROOT / 'assets' / 'icon.png'}"]
    env = dict(os.environ)
    # make tools installed into the build venv (e.g. pip's patchelf) visible to Nuitka
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    print(" ".join(cmd))
    subprocess.run(cmd, check=True, cwd=ROOT, env=env)

    built = build_dir / "app.dist"
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(built), out_dir)
    shutil.copytree(ROOT / "vendor" / "ffmpeg" / PLAT, out_dir / "ffmpeg", symlinks=True)
    shutil.copy2(ROOT / "README.md", out_dir / "README.md")
    shutil.copy2(ROOT / "assets" / "icon.png", out_dir / "icon.png")
    if not IS_WIN:
        shutil.copy2(ROOT / "packaging" / "install-linux.sh", out_dir / "install-linux.sh")
        (out_dir / "install-linux.sh").chmod(0o755)
        if not bundle_xcb_libs(out_dir):
            return 1

    leftovers = [p for p in out_dir.rglob("*") if p.suffix in (".py", ".pyc") and "broadcastchecker" in p.as_posix()]
    if leftovers:
        print("ERROR: application source leaked into the build:", leftovers, file=sys.stderr)
        return 1

    archive_base = dist / f"{APP}-{ver}-{PLAT}-x64"
    if IS_WIN:
        archive = Path(str(archive_base) + ".zip")
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for p in sorted(out_dir.rglob("*")):
                zf.write(p, Path(APP) / p.relative_to(out_dir))
    else:
        archive = Path(str(archive_base) + ".tar.gz")
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(out_dir, arcname=APP)
    print(f"\nBuilt {out_dir}\nArchive {archive} ({archive.stat().st_size / 1e6:.0f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
