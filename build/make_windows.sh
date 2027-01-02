#!/usr/bin/env bash
# Builds dist/Lorekeeper-Windows-<version>.zip: the app, the .bat/.ps1 installer and a private Python
# (python-build-standalone, downloaded once into build/.cache and checked against its SHA-256).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIST="$ROOT/dist"; CACHE="$ROOT/build/.cache"; mkdir -p "$DIST" "$CACHE"
VER=$(grep -m1 -o 'VERSION = "[^"]*"' "$ROOT/lorekeeper.py" | cut -d'"' -f2)
# The Python that ships with Lorekeeper for Windows. To move to a newer one, change these two lines.
PY_URL="https://github.com/astral-sh/python-build-standalone/releases/download/20261026/cpython-3.13.18%2B20261026-x86_64-pc-windows-msvc-install_only_stripped.tar.gz"
PY_SHA="7369f7a35f261222a6ac8b3a87c1c88eeebee8af945d85346202591a64038dd3"
PY_TGZ="$CACHE/python-win-${PY_SHA:0:12}.tar.gz"
if [[ ! -f "$PY_TGZ" ]]; then
  echo "Downloading Python for Windows…"
  curl -fL --retry 3 -o "$PY_TGZ.part" "$PY_URL"
  mv "$PY_TGZ.part" "$PY_TGZ"
fi
echo "$PY_SHA  $PY_TGZ" | sha256sum -c --quiet - || { echo "Python download doesn't match its checksum"; rm -f "$PY_TGZ"; exit 1; }

STAGE=$(mktemp -d); trap 'rm -rf "$STAGE"' EXIT
PKG="$STAGE/Lorekeeper"; A="$PKG/app"
mkdir -p "$A/web" "$A/data"
tar xzf "$PY_TGZ" -C "$PKG"   # -> Lorekeeper/python
# leave out what Lorekeeper never uses (Tk, IDLE, turtle, headers, import libraries, cached bytecode)
( cd "$PKG/python" && rm -rf tcl include libs Lib/tkinter Lib/idlelib Lib/turtledemo Lib/turtle.py Lib/__phello__ \
    DLLs/_tkinter.pyd DLLs/tcl86t.dll DLLs/tk86t.dll && find . -name __pycache__ -type d -prune -exec rm -rf {} + )
cp "$ROOT"/windows/*.bat "$ROOT"/windows/README-Windows.txt "$PKG/"
cp "$ROOT"/README.md "$ROOT"/LICENSE "$ROOT"/THIRD_PARTY_LICENSES.md "$PKG/"
cp "$ROOT"/windows/app/*.ps1 "$A/"
cp "$ROOT"/{lorekeeper.py,quests.py,spells.py,eqfiles.py,itemwiki.py,gearplan.py,wikidataset.py} "$A/"
cp "$ROOT"/web/*.html "$A/web/"
cp "$ROOT"/data/* "$A/data/"
python3 - "$VER" "$DIST" "$STAGE" "$ROOT" <<'PY'
import glob, os, sys, zipfile
ver, dist, stage, root = sys.argv[1:]
out = os.path.join(dist, f"Lorekeeper-Windows-{ver}.zip")
for old in glob.glob(os.path.join(dist, "Lorekeeper-Windows*.zip")):
    os.remove(old)
os.chdir(stage)
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for top, dirs, files in os.walk("Lorekeeper"):
        dirs.sort()
        for f in sorted(files):
            z.write(os.path.join(top, f))
with zipfile.ZipFile(out) as z:
    assert z.testzip() is None
    n = len(z.namelist())
print(f"built {os.path.relpath(out, root)} ({os.path.getsize(out) // 1024} KB, {n} files)")
PY
