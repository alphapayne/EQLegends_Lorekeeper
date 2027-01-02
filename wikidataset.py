"""The EverQuest Legends Wiki's daily item dataset, for lookups in bulk (the Gear planner).

Since December 31, 2026 the wiki only answers API requests from apps that identify themselves, and it asks
apps to use this dataset for bulk lookups instead of asking page by page (eqlwiki.com/API_Documentation). It's
published on GitHub as one compressed JSON file with a manifest (version, size, SHA-256), built from the wiki
every day. Lorekeeper downloads it when the version changes (checking at most every few hours), checks the size
and checksum, and keeps the last good copy. The content is the wiki's (CC BY-NC-SA 4.0 for new contributions).
"""
import gzip
import hashlib
import json
import os
import re
import threading
import time
import urllib.request

BASE = os.environ.get("LOREKEEPER_DATASET_BASE") or "https://raw.githubusercontent.com/Maergoth/EQL-EOZ/dataset/"
MANIFEST = BASE + "manifest.json"
CHECK_EVERY = 6 * 3600
WIKI = "https://eqlwiki.com/"


def _url_title(t):
    from urllib.parse import quote
    return WIKI + quote((t or "").replace(" ", "_"), safe="_:'`(),-")


class Dataset:
    def __init__(self, data_dir, user_agent):
        self.dir = data_dir
        self.ua = user_agent
        self.pack = os.path.join(data_dir, "eqlwiki_dataset.json.gz")
        self.meta_path = os.path.join(data_dir, "eqlwiki_dataset.json")
        self.lock = threading.Lock()
        self.items = None        # lower-case name / wiki title -> item
        self.meta = {}
        self.error = None
        try:
            with open(self.meta_path, encoding="utf-8") as fh:
                self.meta = json.load(fh)
        except (OSError, ValueError):
            self.meta = {}

    def _get(self, url, timeout=60):
        req = urllib.request.Request(url, headers={"User-Agent": self.ua})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()

    def _load(self):
        with gzip.open(self.pack, "rb") as fh:
            data = json.loads(fh.read().decode("utf-8"))
        idx = {}
        for it in data.get("items") or []:
            for k in (it.get("name"), it.get("wikiTitle")):
                if k:
                    idx.setdefault(k.lower(), it)
        self.items = idx
        self.meta["built"] = (data.get("meta") or {}).get("generatedAt") or self.meta.get("built")

    def ensure(self, progress=None):
        """Make sure a copy is loaded; download a newer one if it's time to check. Returns True if items are
        available (perhaps an older copy, with self.error saying why it couldn't update)."""
        with self.lock:
            self.error = None
            have = os.path.exists(self.pack)
            due = not have or time.time() - self.meta.get("checked", 0) > CHECK_EVERY
            if due:
                try:
                    man = json.loads(self._get(MANIFEST, timeout=20).decode("utf-8"))
                    self.meta["checked"] = time.time()
                    if not have or man.get("version") != self.meta.get("version"):
                        if progress:
                            progress(man.get("bytes"))
                        blob = self._get(BASE + man["pack"], timeout=180)
                        if man.get("bytes") and len(blob) != int(man["bytes"]):
                            raise ValueError("the download was the wrong size")
                        if man.get("sha256") and hashlib.sha256(blob).hexdigest() != man["sha256"].lower():
                            raise ValueError("the download didn't match its checksum")
                        json.loads(gzip.decompress(blob).decode("utf-8"))["items"]   # readable before it replaces the old one
                        tmp = self.pack + ".tmp"
                        with open(tmp, "wb") as fh:
                            fh.write(blob)
                        os.replace(tmp, self.pack)
                        self.meta.update(version=man.get("version"), downloaded=time.time())
                        self.items = None
                    self._save_meta()
                except Exception as exc:   # offline, GitHub down, a bad file: keep what we have
                    self.error = f"Couldn't update the wiki's item data ({type(exc).__name__}: {exc})"
                    if have:
                        self.meta["checked"] = time.time() - CHECK_EVERY + 1800   # try again in half an hour
                        self._save_meta()
            if self.items is None and os.path.exists(self.pack):
                try:
                    self._load()
                except Exception as exc:
                    self.error = f"Couldn't read the wiki's item data ({type(exc).__name__}: {exc})"
            return self.items is not None

    def _save_meta(self):
        try:
            os.makedirs(self.dir, exist_ok=True)
            with open(self.meta_path, "w", encoding="utf-8") as fh:
                json.dump(self.meta, fh)
        except OSError:
            pass

    def info(self):
        return {"version": self.meta.get("version"), "built": self.meta.get("built"),
                "checked": self.meta.get("checked"), "error": self.error, "loaded": self.items is not None}

    def lookup(self, name):
        """An item as the wiki lookup would give it (kind, stats lines, drops), or {"found": False}."""
        it = (self.items or {}).get((name or "").strip().lower())
        if it is None:
            return {"found": False, "name": name, "cached": True, "source": "dataset"}
        lines = list(it.get("displayLines") or [])
        text = " ".join(lines)
        # some effects (foci, mostly) are only in the card's details, not its lines
        for d in it.get("details") or []:
            label, value = (d.get("label") or "").strip(), (d.get("value") or "").strip()
            if label.lower().endswith("effect") and value and value.split(" (")[0] not in text:
                lines.append(("Focus Effect" if label.lower().startswith("focus") else
                              "Worn Effect" if label.lower().startswith("worn") else "Effect") + ": " + value)
        drops = {}
        for src in it.get("dropSources") or []:
            z = drops.setdefault(src.get("zone") or "", {"zone": src.get("zone") or "", "mobs": []})
            if src.get("name") and src["name"] not in z["mobs"]:
                z["mobs"].append(src["name"])
        notes = it.get("notes")
        notes = " ".join(notes) if isinstance(notes, list) else (notes or "")
        return {"found": True, "kind": "item", "name": it.get("name"), "url": _url_title(it.get("wikiTitle") or it.get("name")),
                "stats": lines, "drops": list(drops.values()), "cached": True, "source": "dataset",
                "upgrade_note": notes if re.search(r"upgrad", notes, re.I) else "", "wiki_notes": notes}
