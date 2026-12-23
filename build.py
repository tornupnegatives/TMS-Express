#!/usr/bin/env python3
# Copyright (C) 2026 Joseph Bellahcen <joeclb@icloud.com>
"""Builds and packages TMS Express for Windows, macOS and Linux.

    python build.py                 Build a self-contained package in build/out
    python build.py --smoke-test    ... and check that the package works

The package is a .zip on Windows and macOS, and an AppImage on Linux. Qt, and
libsndfile on Windows, are downloaded into build/deps on the first run. The
compiler, CMake and a few system libraries must be installed first: see
"Packaging" in README.md.
"""

import argparse
import hashlib
import math
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import venv
import wave
import zipfile
from pathlib import Path

AQT_VERSION = "3.3.0"
QT_VERSION = "6.10.3"

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build"
DEPS = BUILD / "deps"
OUT = BUILD / "out"

SYSTEM = platform.system()
MACHINE = platform.machine().lower()

# aqtinstall names for the official Qt builds: host, architecture
QT_BUILDS = {
    "Windows": ("windows", "win64_msvc2022_64"),
    "Darwin": ("mac", "clang_64"),
    "Linux": ("linux", "linux_gcc_64"),
}

# Pinned downloads: URL, SHA-256
SNDFILE = (
    "https://github.com/libsndfile/libsndfile/releases/download/1.2.2/"
    "libsndfile-1.2.2-win64.zip",
    "2173935c0c1ed13cf627951d34483f9d405ead2eb473190461c42ba220643a3f")
LINUXDEPLOY = (
    "https://github.com/linuxdeploy/linuxdeploy/releases/download/"
    "1-alpha-20251107-1/linuxdeploy-x86_64.AppImage",
    "c20cd71e3a4e3b80c3483cef793cda3f4e990aca14014d23c544ca3ce1270b4d")
LINUXDEPLOY_QT = (
    "https://github.com/linuxdeploy/linuxdeploy-plugin-qt/releases/download/"
    "1-alpha-20250213-1/linuxdeploy-plugin-qt-x86_64.AppImage",
    "15106be885c1c48a021198e7e1e9a48ce9d02a86dd0a1848f00bdbf3c1c92724")


def run(*command, **kwargs):
    command = [str(arg) for arg in command]
    print("+", " ".join(command), flush=True)
    subprocess.run(command, check=True, **kwargs)


###############################################################################
# Dependencies ################################################################
###############################################################################

def download(source):
    """Downloads a pinned file into build/deps, unless it is there already."""
    url, sha256 = source
    path = DEPS / url.rsplit("/", 1)[1]

    if not path.exists():
        print("Downloading", url, flush=True)
        DEPS.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(url) as response:
            data = response.read()

        if hashlib.sha256(data).hexdigest() != sha256:
            sys.exit(f"Checksum mismatch: {url}")

        path.write_bytes(data)
        path.chmod(0o755)

    return path


def find_qt():
    """Returns the root of the downloaded Qt, or None."""
    for config in (DEPS / "qt" / QT_VERSION).glob("*/lib/cmake/Qt6"):
        return config.parents[2]
    return None


def install_qt():
    """Downloads the official Qt build. No Qt account is needed."""
    if find_qt():
        return find_qt()

    # A virtual environment leaves the user's Python installation alone
    env_dir = DEPS / "venv"
    venv.create(env_dir, with_pip=True, clear=True)
    python = env_dir / ("Scripts/python.exe" if SYSTEM == "Windows"
                        else "bin/python")
    run(python, "-m", "pip", "install", "--quiet",
        f"aqtinstall=={AQT_VERSION}")

    # Download to a temporary name, so that an interrupted download is not
    # mistaken for a complete one
    partial = DEPS / "qt-partial"
    shutil.rmtree(partial, ignore_errors=True)
    host, arch = QT_BUILDS[SYSTEM]
    run(python, "-m", "aqt", "install-qt", host, "desktop", QT_VERSION, arch,
        "--modules", "qtmultimedia", "--outputdir", partial, cwd=DEPS)

    shutil.rmtree(DEPS / "qt", ignore_errors=True)
    partial.rename(DEPS / "qt")
    return find_qt() or sys.exit("Qt was downloaded, but could not be found")


def install_sndfile():
    archive = download(SNDFILE)
    if not (DEPS / archive.stem).exists():
        with zipfile.ZipFile(archive) as z:
            z.extractall(DEPS)
    return DEPS / archive.stem


###############################################################################
# Build & Package #############################################################
###############################################################################

def build(qt):
    """Compiles TMS Express and installs it to a staging directory."""
    tree = BUILD / "package"
    stage = BUILD / "stage"
    shutil.rmtree(stage, ignore_errors=True)

    prefixes = [qt]
    options = []
    if SYSTEM == "Windows":
        prefixes.append(install_sndfile())
        options = ["-A", "x64"]

    deploy = "OFF" if SYSTEM == "Linux" else "ON"
    run("cmake", "-S", ROOT, "-B", tree, *options,
        "-DCMAKE_BUILD_TYPE=Release",
        "-DCMAKE_PREFIX_PATH=" + ";".join(p.as_posix() for p in prefixes),
        "-DTMSEXPRESS_BUILD_TESTS=OFF", f"-DTMSEXPRESS_DEPLOY={deploy}")
    run("cmake", "--build", tree, "--config", "Release", "--parallel")

    prefix = stage / "usr" if SYSTEM == "Linux" else stage / "TMS-Express"
    run("cmake", "--install", tree, "--config", "Release", "--prefix", prefix)
    return stage


def package(stage, qt):
    """Turns the staging directory into a single file."""
    OUT.mkdir(parents=True, exist_ok=True)

    if SYSTEM == "Linux":
        output = OUT / "TMS-Express-Linux-x86_64.AppImage"
        linuxdeploy = download(LINUXDEPLOY)
        download(LINUXDEPLOY_QT)  # linuxdeploy finds plugins beside itself
        env = dict(
            os.environ,
            APPIMAGE_EXTRACT_AND_RUN="1",  # Do not require FUSE
            NO_STRIP="1",  # The bundled strip rejects newer binaries
            QMAKE=str(qt / "bin" / "qmake"),
            LD_LIBRARY_PATH=str(qt / "lib"),
            LDAI_OUTPUT=str(output))
        # linuxdeploy expects every system to have libOpenGL, but many do not
        libraries = subprocess.run(["/sbin/ldconfig", "-p"], check=True,
                                   capture_output=True, text=True).stdout
        opengl = re.search(r"libOpenGL\.so\.0 .*x86-64.* => (\S+)", libraries)
        if not opengl:
            sys.exit("Missing libOpenGL. See \"Packaging\" in README.md")

        run(linuxdeploy, "--appdir", stage, "--library", opengl[1],
            "--desktop-file", ROOT / "dist/linux/TMS-Express.desktop",
            "--icon-file", ROOT / "dist/linux/tmsexpress.png",
            "--plugin", "qt", "--output", "appimage", env=env, cwd=BUILD)
        return output

    if SYSTEM == "Darwin":
        # Unlike zipfile, ditto preserves symbolic links and signatures
        output = OUT / f"TMS-Express-macOS-{MACHINE}.zip"
        output.unlink(missing_ok=True)
        run("ditto", "-c", "-k", stage, output)
        return output

    return Path(shutil.make_archive(
        str(OUT / "TMS-Express-Windows-x64"), "zip", stage))


###############################################################################
# Smoke Test ##################################################################
###############################################################################

def write_tone(path):
    """Writes one second of a 150 Hz sawtooth."""
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, 8000, 0, "NONE", None))
        for i in range(8000):
            sample = int(12000 * math.sin(2 * math.pi * 150 * i / 8000)
                         + 6000 * math.sin(2 * math.pi * 900 * i / 8000))
            f.writeframes(struct.pack("<h", sample))


def check_macos_libraries(app):
    """Fails if anything in the app would load a library from outside it."""
    for path in app.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        result = subprocess.run(["otool", "-L", path], capture_output=True,
                                text=True)
        for line in result.stdout.splitlines()[1:]:
            library = line.strip().split(" (")[0]
            if library.startswith("/") and not library.endswith(":") and \
                    not library.startswith(("/usr/lib/", "/System/")):
                sys.exit(f"{path} depends on {library}")
    run("codesign", "--verify", "--deep", "--strict", app)


def smoke_test(archive):
    """Runs the packaged program without access to the build's libraries."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("QT", "LD_", "DYLD_"))}
    env["QT_FORCE_STDERR_LOGGING"] = "1"

    # Windows may hold on to an executable for a moment after it exits
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp)
        gui = None

        if SYSTEM == "Windows":
            with zipfile.ZipFile(archive) as z:
                z.extractall(tmp)
            env["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32")
            cli = tmp / "TMS-Express" / "bin" / "tmsexpress.exe"
            gui = tmp / "TMS-Express" / "bin" / "TMS Express.exe"
        elif SYSTEM == "Darwin":
            run("ditto", "-x", "-k", archive, tmp)
            app = tmp / "TMS-Express" / "tmsexpress.app"
            check_macos_libraries(app)
            cli = app / "Contents" / "MacOS" / "tmsexpress"
        else:
            env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
            cli = archive.resolve()

        # Command line. The exit status is not checked, because tmsexpress
        # returns 0 even when it fails
        write_tone(tmp / "tone.wav")
        run(cli, "encode", "tone.wav", "tone.lpc", cwd=tmp, env=env)
        bitstream = (tmp / "tone.lpc").read_text().strip()
        if not re.fullmatch(r"[0-9a-fA-F]{2}(,[0-9a-fA-F]{2}){20,},?",
                            bitstream):
            sys.exit(f"Unexpected bitstream: {bitstream[:200]!r}")
        print("Command line works:", bitstream[:40], "...")

        # GUI: it should still be running after a few seconds
        if SYSTEM == "Linux" and "DISPLAY" not in env:
            print("Skipping the GUI check, because there is no display")
            return

        for program in filter(None, [cli, gui]):
            log_path = tmp / "gui.log"
            with open(log_path, "wb") as log:
                process = subprocess.Popen([str(program)], env=env, cwd=tmp,
                                           stdout=log, stderr=log)
                time.sleep(15)
                status = process.poll()
                process.terminate()
                process.wait()

            text = log_path.read_text(errors="replace")
            print(text)
            if status is not None:
                sys.exit(f"{program.name} exited with status {status}")
            if "No QtMultimedia backends found" in text:
                sys.exit("Audio playback is missing from the package")
            print("GUI works:", program.name)


###############################################################################
# Main ########################################################################
###############################################################################

def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--qt-dir", type=Path, metavar="DIR",
                        help="use this Qt instead of downloading one")
    parser.add_argument("--smoke-test", action="store_true",
                        help="run the package after building it")
    parser.add_argument("--test-only", type=Path, metavar="PACKAGE",
                        help="run an existing package, and build nothing")
    args = parser.parse_args()

    if sys.version_info < (3, 10):
        sys.exit("Python 3.10 or later is required")
    if SYSTEM not in QT_BUILDS:
        sys.exit(f"Unsupported system: {SYSTEM}")

    if args.test_only:
        smoke_test(args.test_only)
        return

    if SYSTEM != "Darwin" and MACHINE not in ("x86_64", "amd64"):
        sys.exit(f"Packaging on {SYSTEM} supports x86-64 only, not {MACHINE}")

    tools = ["cmake"] if SYSTEM == "Windows" else ["cmake", "pkg-config"]
    missing = [tool for tool in tools if not shutil.which(tool)]
    if missing:
        sys.exit(f"Missing {' and '.join(missing)}. "
                 "See \"Packaging\" in README.md")

    qt = args.qt_dir.resolve() if args.qt_dir else install_qt()
    output = package(build(qt), qt)
    print("Created", output, flush=True)

    if args.smoke_test:
        smoke_test(output)


if __name__ == "__main__":
    main()
