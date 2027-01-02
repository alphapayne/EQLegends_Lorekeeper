#!/usr/bin/env bash
# Lorekeeper installer - per-user, no root needed.
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/.local/share/lorekeeper-app"
BIN="$HOME/.local/bin"
APPS="$HOME/.local/share/applications"

command -v python3 >/dev/null || { echo "python3 is required (sudo dnf install python3)"; exit 1; }

# --- stop any running Lorekeeper so its files can be replaced ---------------------------------------------
# Only Python processes running lorekeeper.py: never an editor or shell that merely mentions the file.
LK_PAT='^([^ ]*/)?python[0-9.]*( [^ ]+)* ([^ ]*/)?lorekeeper\.py( |$)'
running() { pgrep -f "$LK_PAT" >/dev/null 2>&1; }
WAS_RUNNING=0
if running; then
  WAS_RUNNING=1
  echo "Stopping the running Lorekeeper…"
  # ask it to quit nicely on its configured port (same as the Quit button)
  python3 - <<'PY' 2>/dev/null || true
import json, os, urllib.request
cfg = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "lorekeeper", "config.json")
try:
    port = json.load(open(cfg)).get("port", 8765)
except Exception:
    port = 8765
try:
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/quit", data=b"{}",
                           headers={"Content-Type": "application/json"}), timeout=3)
except Exception:
    pass
PY
  for _ in $(seq 1 20); do running || break; sleep 0.25; done
  if running; then pkill -f "$LK_PAT" || true; sleep 1; fi
  if running; then pkill -9 -f "$LK_PAT" || true; fi
fi
# and any Piper voice still speaking from Lorekeeper's own Piper
pkill -f "${XDG_DATA_HOME:-$HOME/.local/share}/lorekeeper/piper-venv/" 2>/dev/null || true

mkdir -p "$DEST/web" "$DEST/data" "$BIN" "$APPS"
cp "$SRC/lorekeeper.py" "$SRC/quests.py" "$SRC/spells.py" "$SRC/eqfiles.py" "$SRC/itemwiki.py" "$SRC/gearplan.py" "$SRC/wikidataset.py" "$DEST/"
cp "$SRC/web/"*.html "$DEST/web/"
cp "$SRC/README-Linux.txt" "$DEST/" 2>/dev/null || true
cp "$SRC/data/"*.json "$SRC/data/"*.md "$SRC/data/"*.txt "$DEST/data/"
rm -f "$DEST/data/quests/torrid_corruptor.json"   # quests are now added from the wiki
chmod +x "$DEST/lorekeeper.py"

cat > "$BIN/lorekeeper" <<EOF
#!/usr/bin/env bash
exec python3 "$DEST/lorekeeper.py" "\$@"
EOF
chmod +x "$BIN/lorekeeper"

# "Update Lorekeeper" in the app menu: installs the newest Lorekeeper-Install.sh from Downloads
if [[ -f "$SRC/lorekeeper-update" ]]; then
  cp "$SRC/lorekeeper-update" "$BIN/lorekeeper-update"
  chmod +x "$BIN/lorekeeper-update"
  cat > "$APPS/lorekeeper-update.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Update Lorekeeper
Comment=Install the newest Lorekeeper-Install.sh from your Downloads folder
Exec=$BIN/lorekeeper-update
Icon=system-software-update
Terminal=true
Categories=Game;Utility;
EOF
fi

cat > "$APPS/lorekeeper.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Lorekeeper
Comment=EverQuest Legends log parser, loot tracker and alerts
Exec=$BIN/lorekeeper
Icon=accessories-text-editor
Terminal=false
Categories=Game;Utility;
StartupWMClass=Lorekeeper
EOF
command -v update-desktop-database >/dev/null && update-desktop-database "$APPS" >/dev/null 2>&1 || true

echo "Installed $(grep -m1 -o 'VERSION = "[^"]*"' "$DEST/lorekeeper.py" | cut -d\" -f2). Launch 'Lorekeeper' from your app menu, or run: lorekeeper"
echo
missing=()
command -v notify-send >/dev/null || missing+=("libnotify")
command -v pw-play >/dev/null || command -v paplay >/dev/null || missing+=("pipewire-utils")
command -v spd-say >/dev/null || command -v espeak-ng >/dev/null || missing+=("espeak-ng")
if ((${#missing[@]})); then
  echo "Optional, for notifications / sounds / speech:"
  echo "  sudo dnf install ${missing[*]}"
fi
case ":$PATH:" in *":$BIN:"*) ;; *) echo "Note: $BIN is not on your PATH; the app menu entry still works.";; esac

# --- start it again (pass --no-start to skip) ----------------------------------------------------------------
if [[ "${1:-}" != "--no-start" ]] && { [[ $WAS_RUNNING == 1 ]] || [[ "${LOREKEEPER_START:-}" == 1 ]]; }; then
  echo "Starting Lorekeeper…"
  ARGS=(); [[ "${LOREKEEPER_NO_BROWSER:-}" == 1 ]] && ARGS=(--no-browser)   # an open dashboard reloads itself
  setsid -f "$BIN/lorekeeper" "${ARGS[@]}" >/dev/null 2>&1 < /dev/null || nohup "$BIN/lorekeeper" "${ARGS[@]}" >/dev/null 2>&1 &
fi
