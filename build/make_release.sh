#!/usr/bin/env bash
# Builds both downloads and the update feed for the version in lorekeeper.py:
#   dist/Lorekeeper-Linux-<v>.zip, dist/Lorekeeper-Windows-<v>.zip, dist/latest.json, dist/release-notes.md
# With --publish it also tags v<version>, pushes, and creates the GitHub release with those files attached
# (needs the GitHub CLI, gh, signed in to an account that can write to the repo). Every copy of Lorekeeper
# that checks for updates reads latest.json from the newest release.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
bash build/make_linux.sh
bash build/make_windows.sh
python3 - <<'PY'
import ast, hashlib, json, os, re
src = open("lorekeeper.py", encoding="utf-8").read()
ver = re.search(r'^VERSION = "(.+?)"', src, re.M).group(1)
repo = re.search(r'^REPO = "(.+?)"', src, re.M).group(1)
log = next(ast.literal_eval(n.value) for n in ast.parse(src).body
           if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "CHANGELOG" for t in n.targets))
entry = next((e for e in log if e[0] == ver), None)
if not entry:
    raise SystemExit(f"CHANGELOG has no entry for {ver}")
notes = entry[2]
assets = {}
for kind, name in (("linux", f"Lorekeeper-Linux-{ver}.zip"), ("windows", f"Lorekeeper-Windows-{ver}.zip")):
    path = os.path.join("dist", name)
    h = hashlib.sha256(open(path, "rb").read()).hexdigest()
    assets[kind] = {"name": name, "url": f"https://github.com/{repo}/releases/download/v{ver}/{name}",
                    "sha256": h, "size": os.path.getsize(path)}
json.dump({"app": "Lorekeeper", "version": ver, "date": entry[1], "notes": notes, "assets": assets},
          open("dist/latest.json", "w"), indent=1)
label = {"new": "New", "improved": "Improved", "fix": "Bug fix"}
lines = [f"## Lorekeeper {ver}", ""]
for n in notes:
    m = re.match(r"\[(new|improved|fix)\]\s*(.*)", n, re.S)
    lines.append(f"- **{label[m.group(1)]}:** {m.group(2)}" if m else f"- {n}")
lines += ["", "### Download", "",
          f"- **Windows:** `Lorekeeper-Windows-{ver}.zip`. Extract it and run *Install or Update Lorekeeper.bat*.",
          f"- **Linux:** `Lorekeeper-Linux-{ver}.zip`. Extract it and run `bash Lorekeeper-Install.sh`.",
          "", "Already have Lorekeeper 1.28.0 or newer? It finds this update by itself: click the Update button at the top.",
          "", "SHA-256:", ""] + [f"- `{a['name']}`: `{a['sha256']}`" for a in assets.values()]
open("dist/release-notes.md", "w").write("\n".join(lines) + "\n")
print(f"wrote dist/latest.json and dist/release-notes.md for {ver}")
PY
if [[ "${1:-}" == "--publish" ]]; then
  VER=$(grep -m1 -o 'VERSION = "[^"]*"' lorekeeper.py | cut -d'"' -f2)
  git diff --quiet && git diff --cached --quiet || { echo "Commit your changes before publishing."; exit 1; }
  git tag -a "v$VER" -m "Lorekeeper $VER" 2>/dev/null || echo "(tag v$VER already exists)"
  git push origin HEAD "v$VER"
  gh release create "v$VER" dist/Lorekeeper-Linux-"$VER".zip dist/Lorekeeper-Windows-"$VER".zip dist/latest.json \
    --title "Lorekeeper $VER" --notes-file dist/release-notes.md --latest
  echo "Published v$VER"
fi
