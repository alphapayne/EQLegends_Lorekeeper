#!/usr/bin/env bash
# Builds dist/Lorekeeper-Linux-<version>.zip: Lorekeeper-Install.sh (a bash script with the app tarball
# appended) plus the readmes. Lorekeeper's updater installs straight from this zip, no extracting needed.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIST="$ROOT/dist"; mkdir -p "$DIST"
VER=$(grep -m1 -o 'VERSION = "[^"]*"' "$ROOT/lorekeeper.py" | cut -d'"' -f2)
STAGE=$(mktemp -d); trap 'rm -rf "$STAGE"' EXIT
APP="$STAGE/lorekeeper"; mkdir -p "$APP/web" "$APP/data"
cp "$ROOT"/{lorekeeper.py,quests.py,spells.py,eqfiles.py,itemwiki.py,gearplan.py,wikidataset.py,install.sh,lorekeeper-update,README.md,README-Linux.txt,LICENSE,THIRD_PARTY_LICENSES.md} "$APP/"
cp "$ROOT"/web/*.html "$APP/web/"
cp "$ROOT"/data/* "$APP/data/"
tar czf "$STAGE/app.tar.gz" -C "$STAGE" lorekeeper
{
cat <<HDR
#!/usr/bin/env bash
# Lorekeeper $VER installer and updater for Linux.
# Run it with:   bash Lorekeeper-Install.sh
# It stops Lorekeeper if it's running, installs or updates it for your user (no root needed), and starts it.
# Your settings, history and voices are kept. Add --no-start to install without starting it.
set -euo pipefail
TMP=\$(mktemp -d); trap 'rm -rf "\$TMP"' EXIT
LINE=\$(awk '/^__LOREKEEPER_PAYLOAD__\$/{print NR+1; exit}' "\$0")
tail -n +"\$LINE" "\$0" | tar xz -C "\$TMP"
echo "Lorekeeper $VER"
LOREKEEPER_START=1 bash "\$TMP/lorekeeper/install.sh" "\$@"
exit 0
__LOREKEEPER_PAYLOAD__
HDR
cat "$STAGE/app.tar.gz"
} > "$STAGE/Lorekeeper-Install.sh"
chmod +x "$STAGE/Lorekeeper-Install.sh"
python3 - "$VER" "$DIST" "$STAGE" "$ROOT" <<'PY'
import glob, os, sys, zipfile
ver, dist, stage, root = sys.argv[1:]
out = os.path.join(dist, f"Lorekeeper-Linux-{ver}.zip")   # the version in the name: easy to tell downloads apart
for old in glob.glob(os.path.join(dist, "Lorekeeper-Linux*.zip")):
    os.remove(old)
files = [(os.path.join(stage, "Lorekeeper-Install.sh"), 0o755)] + \
        [(os.path.join(root, n), 0o644) for n in ("README-Linux.txt", "README.md", "LICENSE")]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for path, mode in files:
        info = zipfile.ZipInfo.from_file(path, "Lorekeeper-Linux/" + os.path.basename(path))
        info.external_attr = (0o100000 | mode) << 16   # keeps the installer runnable after extracting
        info.compress_type = zipfile.ZIP_DEFLATED
        with open(path, "rb") as fh:
            z.writestr(info, fh.read())
print(f"built {os.path.relpath(out, root)} ({os.path.getsize(out) // 1024} KB)")
PY
