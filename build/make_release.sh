#!/usr/bin/env bash
# Builds both downloads and the update feed for the version in lorekeeper.py:
#   dist/Lorekeeper-Linux-<v>.zip, dist/Lorekeeper-Windows-<v>.zip, dist/latest.json, dist/release-notes.md
# With --publish it also tags v<version>, pushes, and creates the GitHub release with those files attached
# (needs the GitHub CLI, gh, signed in to an account that can write to the repo). Every copy of Lorekeeper
# that checks for updates reads latest.json from the newest release.
#
# Betas: give lorekeeper.py a version like 1.29.0-beta.1 and add --beta. It's published as a GitHub
# pre-release, which only copies that joined the beta (Settings > About) see; everyone else keeps getting
# the newest official release.
#   bash build/make_release.sh --publish          official release
#   bash build/make_release.sh --publish --beta   beta (pre-release)
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PUBLISH=0; BETA=0
for a in "$@"; do
  case "$a" in --publish) PUBLISH=1 ;; --beta) BETA=1 ;; *) echo "Unknown option: $a"; exit 1 ;; esac
done
VER=$(grep -m1 -o 'VERSION = "[^"]*"' lorekeeper.py | cut -d'"' -f2)
if [[ $BETA == 1 && "$VER" != *-beta.* ]]; then
  echo "This is a beta release, but lorekeeper.py says VERSION = \"$VER\" (expected something like 1.29.0-beta.1)."; exit 1
fi
if [[ $BETA == 0 && "$VER" == *-beta.* ]]; then
  echo "VERSION is $VER, a beta. Add --beta to publish it as a beta, or change VERSION for an official release."; exit 1
fi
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
          "", ("**This is a beta (test) version.** Only copies that joined the beta (Settings > About > Join the beta) are "
               "offered it automatically. It may have bugs; please report anything odd." if "-beta" in ver else
               "Already have Lorekeeper 1.28.0 or newer? It finds this update by itself: click the Update button at the top."),
          "", "SHA-256:", ""] + [f"- `{a['name']}`: `{a['sha256']}`" for a in assets.values()]
open("dist/release-notes.md", "w").write("\n".join(lines) + "\n")
print(f"wrote dist/latest.json and dist/release-notes.md for {ver}")
PY
if [[ $PUBLISH == 1 ]]; then
  git diff --quiet && git diff --cached --quiet || { echo "Commit your changes before publishing."; exit 1; }
  # The release is made from the commit you have, so it has to be on GitHub already (git pull, not local edits)
  git fetch -q origin
  HEAD_SHA=$(git rev-parse HEAD)
  if ! git branch -r --contains "$HEAD_SHA" | grep -q .; then
    echo "This commit isn't on GitHub yet. Run 'git pull' (or push your commit) first."; exit 1
  fi
  if gh release view "v$VER" >/dev/null 2>&1; then
    echo "There's already a release v$VER on GitHub. Change VERSION in lorekeeper.py for a new one."; exit 1
  fi
  if [[ $BETA == 1 ]]; then KIND=(--prerelease --latest=false); TITLE="Lorekeeper $VER (beta)"
  else KIND=(--latest); TITLE="Lorekeeper $VER"; fi
  # gh makes the v<version> tag on GitHub, on this exact commit (no local tag, so no git name/email needed)
  gh release create "v$VER" dist/Lorekeeper-Linux-"$VER".zip dist/Lorekeeper-Windows-"$VER".zip dist/latest.json \
    --target "$HEAD_SHA" --title "$TITLE" --notes-file dist/release-notes.md "${KIND[@]}"
  echo "Published $TITLE: https://github.com/alphapayne/EQLegends_Lorekeeper/releases/tag/v$VER"
fi
