"""Reads the files EverQuest Legends writes with /outputfile:

  /outputfile inventory      -> <Char>_<server>-Inventory.txt     worn, bags, bank, depot, plus the key ring
  /outputfile achievements   -> <Char>_<server>-Achievements.txt  C/I per achievement and per requirement
  /outputfile faction        -> <Char>_<server>-<CLS>-Factions.txt standing per faction
  /outputfile spellbook      -> <Char>_<server>-Spellbook.txt     level and name of each scribed spell

They're found next to the Logs folder (the EverQuest Legends folder) and re-read whenever the game rewrites
them. A file can also be loaded from anywhere by path, or uploaded from the dashboard.
"""
import glob
import os
import re
import threading

KINDS = {
    "inventory": {"label": "Inventory", "command": "/outputfile inventory", "patterns": ["*-Inventory.txt"]},
    "achievements": {"label": "Achievements", "command": "/outputfile achievements",
                     "patterns": ["*-Achievements.txt", "*-Achivements.txt"]},
    "factions": {"label": "Factions", "command": "/outputfile faction", "patterns": ["*-Factions.txt"]},
    "spellbook": {"label": "Spellbook", "command": "/outputfile spellbook", "patterns": ["*-Spellbook.txt"]},
}

UPGRADE = re.compile(r"\s+\+\d+$")            # "Earring of Bashing +6"
EXALT = " (Exaltation)"


def base_item(name):
    """The item a line is about, without its upgrade level: "Bloodmoon +4" -> "Bloodmoon"."""
    return UPGRADE.sub("", (name or "").strip())


def _rows(path):
    with open(path, encoding="utf-8", errors="replace", newline="") as fh:
        for line in fh:
            yield line.rstrip("\r\n").split("\t")


def parse_inventory(path):
    items, keyring, section = [], [], "items"
    header = None
    for row in _rows(path):
        if not any(c.strip() for c in row):
            header = None   # a blank line separates the inventory from the key ring
            continue
        if header is None:
            header = [c.strip().lower() for c in row]
            if header and header[0] == "keyring":
                section = "keyring"
            continue
        rec = dict(zip(header, (c.strip() for c in row)))
        name = rec.get("name", "")
        if not name or name == "Empty":
            continue
        try:
            iid = int(rec.get("id") or 0)
        except ValueError:
            iid = 0
        if section == "keyring":
            keyring.append({"kind": rec.get("keyring", ""), "name": name, "id": iid})
        else:
            try:
                count = int(rec.get("count") or 1)
            except ValueError:
                count = 1
            loc = rec.get("location", "")
            where = ("Bank" if loc.startswith("Bank") else "Shared bank" if loc.startswith("SharedBank") else
                     "Depot" if loc.startswith("Personal-Depot") else "Bags" if loc.startswith("General") else
                     "Held" if loc.startswith("Held") else "Worn")
            items.append({"loc": loc, "where": where, "name": name, "id": iid, "count": count,
                          "aug": name.endswith(EXALT) and "-Slot" in loc})
    return {"items": items, "keyring": keyring}


def parse_achievements(path):
    cats, cur, ach = [], None, None
    for row in _rows(path):
        if not row or not any(c.strip() for c in row):
            continue
        if len(row) == 1:                               # a category heading
            cur = {"name": row[0].strip(), "items": []}
            cats.append(cur)
            continue
        flag = row[0].strip().upper()
        if cur is None:
            cur = {"name": "", "items": []}
            cats.append(cur)
        if len(row) >= 3 and row[1] == "":              # a requirement under the last achievement
            if ach is None:
                continue
            req = {"text": row[2].strip(), "done": flag == "C"}
            if len(row) > 3 and row[3].strip():
                req["progress"] = row[3].strip()
            ach["reqs"].append(req)
        else:
            ach = {"name": row[1].strip(), "done": flag == "C", "reqs": []}
            cur["items"].append(ach)
    total = sum(len(c["items"]) for c in cats)
    done = sum(1 for c in cats for a in c["items"] if a["done"])
    return {"categories": cats, "total": total, "done": done}


def parse_factions(path):
    rows, header = [], None
    for row in _rows(path):
        if not any(c.strip() for c in row):
            continue
        if header is None:
            header = [c.strip().lower() for c in row]
            continue
        rec = dict(zip(header, (c.strip() for c in row)))
        try:
            rows.append({"id": int(rec.get("id") or 0), "name": rec.get("name", ""),
                         "value": int(rec.get("standingvalue") or 0), "to_max": int(rec.get("pointstomax") or 0)})
        except ValueError:
            continue
    return {"factions": rows}


def parse_spellbook(path):
    """Spellbook exports are sorted by level then name. Accepts "<level>\\t<name>" with or without a header and
    with an optional spell ID column."""
    spells = []
    for row in _rows(path):
        cells = [c.strip() for c in row if c.strip()]
        if not cells:
            continue
        nums = [c for c in cells if re.fullmatch(r"\d+", c)]
        words = [c for c in cells if not re.fullmatch(r"\d+", c)]
        if not nums or not words:
            continue                                    # the header, or something unexpected
        spells.append({"level": int(nums[0]), "name": max(words, key=len)})
    return {"spells": spells}


PARSERS = {"inventory": parse_inventory, "achievements": parse_achievements, "factions": parse_factions,
           "spellbook": parse_spellbook}


def file_char(path):
    """'Cazmira_rivervale-BRD-Factions.txt' -> ('Aldwyn', 'rivervale')"""
    m = re.match(r"([^_\-]+)_([^\-]+)-", os.path.basename(path))
    return (m.group(1), m.group(2)) if m else (None, None)


class EQFiles:
    def __init__(self, upload_dir):
        self.upload_dir = upload_dir
        self.lock = threading.Lock()
        self.data = {}       # kind -> {"path", "mtime", "parsed", "error"}
        self.manual = {}     # kind -> a path chosen by hand (or uploaded)

    def candidates(self, kind, log_path, char):
        dirs = []
        if log_path:
            logs = os.path.dirname(os.path.abspath(log_path))
            dirs = [os.path.dirname(logs), logs]
        dirs.append(self.upload_dir)
        found = []
        for d in dirs:
            for pat in KINDS[kind]["patterns"]:
                found += glob.glob(os.path.join(d, pat))
        if char:
            mine = [p for p in found if (file_char(p)[0] or "").lower() == char.lower()]
            found = mine or ([] if any(file_char(p)[0] for p in found) else found)
        return sorted(set(found), key=os.path.getmtime, reverse=True)

    def refresh(self, log_path, char):
        """Pick up new or rewritten files. Cheap: only stats files unless one changed. Returns changed kinds."""
        changed = []
        for kind in KINDS:
            path = self.manual.get(kind)
            if not path or not os.path.isfile(path):
                c = self.candidates(kind, log_path, char)
                path = c[0] if c else None
            cur = self.data.get(kind)
            if not path:
                if cur:
                    with self.lock:
                        self.data.pop(kind, None)
                    changed.append(kind)
                continue
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if cur and cur["path"] == path and cur["mtime"] == mtime:
                continue
            try:
                parsed, err = PARSERS[kind](path), None
            except Exception as exc:   # a half-written file: keep the last good copy
                parsed, err = (cur or {}).get("parsed"), f"{type(exc).__name__}: {exc}"
            with self.lock:
                self.data[kind] = {"path": path, "mtime": mtime, "parsed": parsed, "error": err}
            changed.append(kind)
        return changed

    def use_path(self, kind, path):
        if kind not in KINDS:
            raise ValueError("Unknown file type")
        path = os.path.expanduser(path.strip())
        if not os.path.isfile(path):
            raise ValueError("That file doesn't exist")
        PARSERS[kind](path)   # raises if it can't be read
        self.manual[kind] = path

    def upload(self, kind, filename, text):
        if kind not in KINDS:
            raise ValueError("Unknown file type")
        os.makedirs(self.upload_dir, exist_ok=True)
        name = os.path.basename(filename or f"upload-{kind}.txt") or f"upload-{kind}.txt"
        path = os.path.join(self.upload_dir, name)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        self.use_path(kind, path)
        return path

    def get(self, kind):
        with self.lock:
            d = self.data.get(kind)
            return d["parsed"] if d else None

    def summary(self):
        out = {}
        with self.lock:
            for kind, meta in KINDS.items():
                d = self.data.get(kind)
                p = d["parsed"] if d else None
                count = None
                if p:
                    count = (len(p.get("items", [])) + len(p.get("keyring", [])) if kind == "inventory" else
                             p.get("total") if kind == "achievements" else
                             len(p.get("factions", [])) if kind == "factions" else len(p.get("spells", [])))
                out[kind] = {"label": meta["label"], "command": meta["command"],
                             "path": d["path"] if d else None, "mtime": d["mtime"] if d else None,
                             "count": count, "error": d["error"] if d else None,
                             "manual": kind in self.manual}
        return out

    # -- facts other parts of the app use ------------------------------------------------------------------
    def owned_items(self):
        """Base names of everything in the inventory and key ring (lower case), for quest checks."""
        inv = self.get("inventory") or {}
        names = set()
        for it in inv.get("items", []) + inv.get("keyring", []):
            n = it["name"]
            if n.endswith(EXALT):
                n = n[:-len(EXALT)]
            names.add(base_item(n).lower())
        return names

    def item_count(self, name):
        inv = self.get("inventory") or {}
        want = base_item(name).lower()
        return sum(it.get("count", 1) for it in inv.get("items", [])
                   if not it["name"].endswith(EXALT) and base_item(it["name"]).lower() == want)

    def achievements_done(self):
        """{lower-case achievement name: done} and the set of finished requirement texts."""
        a = self.get("achievements") or {}
        names, reqs = {}, set()
        for c in a.get("categories", []):
            for it in c["items"]:
                names[it["name"].lower()] = names.get(it["name"].lower(), False) or it["done"]
                for r in it["reqs"]:
                    if r["done"]:
                        reqs.add(r["text"].lower().rstrip("."))
        return names, reqs

    def scribed(self):
        sb = self.get("spellbook") or {}
        return {s["name"].lower() for s in sb.get("spells", [])}
