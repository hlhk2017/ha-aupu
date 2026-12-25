#!/bin/bash
# Build AupuTokenSync.exe on Linux via Docker + Wine (PyInstaller).
# Usage: ./build_exe.sh   (requires Docker; output: ./dist/AupuTokenSync.exe)
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
IMAGE="${AUPU_PYI_IMAGE:-cdrx/pyinstaller-windows:python3}"
docker run --rm -t -v "$SRC":/src "$IMAGE" "sh /src/build_in_container.sh"
ls -la "$SRC/dist/AupuTokenSync.exe"
