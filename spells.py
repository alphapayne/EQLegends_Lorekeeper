"""Spell list for Lorekeeper, downloaded from eqlwiki.com on request.

The wiki keeps one page per spell in Category:Spells, each built from a {{Spellpage}} template. We ask the
MediaWiki API for those pages 50 at a time, pull out the template fields, and save a compact JSON file in the
data folder. Nothing is bundled with the app: the list is whatever the wiki says on the day you update.
"""
import json
import os
import re
import threading
import time

API = os.environ.get("LOREKEEPER_WIKI_API") or "https://eqlwiki.com/api.php"   # override only for testing
WIKI_PAGE = "https://eqlwiki.com/index.php?title="
BATCH = 50          # the most page contents MediaWiki returns per request for ordinary clients
TICK = 6            # seconds per EQ "tick"

CLASSES = ["Bard", "Beastlord", "Berserker", "Cleric", "Druid", "Enchanter", "Magician", "Monk", "Necromancer",
           "Paladin", "Ranger", "Rogue", "Shadow Knight", "Shaman", "Warrior", "Wizard"]


def _field(text, key):
    """Value of '| key = ...' up to the next top-level '| other_key =' line or the template's end."""
    m = re.search(r"^\s*\|\s*" + re.escape(key) + r"\s*=(.*?)(?=^\s*\|\s*[a-z_]+\s*=|^\}\}\s*$|\Z)",
                  text, re.S | re.M)
    return m.group(1).strip() if m else ""


def _plain(s):
    s = re.sub(r"\{\{[^{}]*\}\}", "", s)                                  # SpellSlotRow and friends
    s = re.sub(r"\[\[(?:[^\]|]*\|)?\s*([^\]]+?)\s*\]\]", r"\1", s)      # [[Link|Label]] -> Label
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"'''?", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _num(s):
    m = re.match(r"\s*(-?\d+(?:\.\d+)?)", s or "")
    return float(m.group(1)) if m else None


def duration_seconds(text):
    """'4 ticks' -> 24, '16 Min' -> 960, '1 Hour 30 Min' -> 5400, 'Instant' -> 0, unknown -> None."""
    t = (text or "").lower()
    if not t:
        return None
    if "instant" in t:
        return 0
    total, found = 0, False
    for n, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(ticks?|hours?|hrs?|h\b|min(?:ute)?s?|m\b|sec(?:ond)?s?|s\b)", t):
        n = float(n)
        found = True
        if unit.startswith("tick"):
            total += n * TICK
        elif unit.startswith("h"):
            total += n * 3600
        elif unit.startswith("m"):
            total += n * 60
        else:
            total += n
    return int(total) if found else None


# Effect groups for "warn for every Root spell" and similar. Matched against the spell's effect lines
# ({{SpellSlotRow}}) and its description; only detrimental spells get these tags.
EFFECTS = [
    ("mez", "Mez", r"\bmesmeri[sz]|\bmez\b|enchanted sleep"),
    ("charm", "Charm", r"\bcharm"),
    ("root", "Root", r"\broot(?:s|ed)?\b|\bimmobiliz"),
    ("snare", "Snare", r"\bsnare|(?:decrease|reduce|lower)s?\s+(?:your\s+|its\s+|their\s+)?movement|movement speed (?:by )?-"),
    ("slow", "Slow", r"(?:decrease|reduce|lower)s?\s+(?:your\s+|its\s+|their\s+)?attack speed|attack speed (?:by )?-|\bslows?\b"),
    ("stun", "Stun", r"\bstun"),
    ("fear", "Fear", r"\bfear\b|\bterror\b|\bflee"),
    ("blind", "Blind", r"\bblind"),
    ("silence", "Silence", r"\bsilenc"),
    ("lull", "Lull / calm", r"\blull|\bpacif|\bcalm\b|reaction radius|\bharmony\b"),
    ("dot", "Damage over time", r"(?:decrease|drain)s? (?:hit ?points|hp|health)[^.]*(?:per tick|each tick|over time)|damage over time|\bper tick\b"),
]


def effect_tags(slots, desc, spell_type):
    if (spell_type or "").lower().startswith("benef"):
        return []
    text = (" ".join(slots) + " " + (desc or "")).lower()
    return [key for key, _label, rx in EFFECTS if re.search(rx, text)]


def parse_spellpage(title, text):
    """Return a spell dict from a page's wikitext, or None if it isn't a spell page."""
    if "{{Spellpage" not in text:
        return None
    name = _plain(_field(text, "spellname")) or title
    classes_raw = _field(text, "classes")
    classes = {}
    for cls, lvl in re.findall(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]\s*-\s*Level\s*(\d+)", classes_raw):
        classes[cls.strip()] = int(lvl)
    npc = not classes and "npc" in classes_raw.lower()
    dur_text = _plain(_field(text, "duration"))
    slots = [_plain(x) for x in re.findall(r"\{\{\s*SpellSlotRow\s*\|\s*\d+\s*\|([^{}]*)\}\}", text)]
    slots = [x for x in slots if x]
    spell = {
        "name": name,
        "classes": classes,
        "npc": npc,
        "desc": _plain(_field(text, "description"))[:400],
        "skill": _plain(_field(text, "skill")),
        "mana": _num(_field(text, "mana")),
        "range": _plain(_field(text, "range")),
        "cast": _num(_field(text, "casting_time")),
        "recast": _num(_field(text, "recast_time")),
        "duration": dur_text,
        "duration_s": duration_seconds(dur_text),
        "target": _plain(_field(text, "target_type")),
        "type": _plain(_field(text, "spell_type")),
        "resist": _plain(_field(text, "resist")),
        "wears_off": _plain(_field(text, "msg_wears_off")),
        "on_other": _plain(_field(text, "msg_cast_on_other")),
        "slots": slots,
    }
    spell["effects"] = effect_tags(slots, spell["desc"], spell["type"])
    for k in ("mana", "cast", "recast"):
        if spell[k] is not None and spell[k] == int(spell[k]) and k == "mana":
            spell[k] = int(spell[k])
    return spell


class SpellBook:
    """The downloaded list plus a background updater. All methods are thread-safe."""

    def __init__(self, path, api=API):
        self.path = path
        self.api = api
        self.lock = threading.Lock()
        self.spells = []
        self.updated = None
        self.job = None          # {"running", "done", "total", "error", "started"}
        self._by_name = {}
        self.load()

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            self._set(data.get("spells", []), data.get("updated"))
        except (OSError, ValueError):
            pass

    def _set(self, spells, updated):
        spells.sort(key=lambda s: s["name"].lower())
        with self.lock:
            self.spells = spells
            self.updated = updated
            self._by_name = {s["name"].lower(): s for s in spells}

    def get(self, name):
        """Look a spell up by name, ignoring a trailing rank ('Mesmerization IX')."""
        n = (name or "").strip().lower()
        with self.lock:
            s = self._by_name.get(n)
            if s is None:
                s = self._by_name.get(re.sub(r" [ivxl]+$", "", n))
            return s

    def names(self):
        with self.lock:
            return [s["name"] for s in self.spells]

    def view(self):
        with self.lock:
            return {"spells": self.spells, "updated": self.updated, "job": self.job, "classes": CLASSES,
                    "wiki": WIKI_PAGE, "effects": [{"key": k, "label": lbl} for k, lbl, _ in EFFECTS],
                    "has_effects": bool(self.spells) and "effects" in self.spells[0]}

    def with_effect(self, key):
        with self.lock:
            return [s["name"] for s in self.spells if key in (s.get("effects") or ())]

    # -- updating -----------------------------------------------------------------------------------------
    def start_update(self):
        with self.lock:
            if self.job and self.job.get("running"):
                return False
            self.job = {"running": True, "done": 0, "total": None, "error": None, "started": time.time()}
        threading.Thread(target=self._update, daemon=True).start()
        return True

    def _get(self, params):
        import urllib.request
        from urllib.parse import urlencode
        url = self.api + "?" + urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "Lorekeeper (EverQuest Legends log parser)"})
        last = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return json.loads(r.read().decode("utf-8", errors="replace"))
            except Exception as exc:   # a flaky request shouldn't sink a 40-request download
                last = exc
                time.sleep(1.5 * (attempt + 1))
        raise last

    def _update(self):
        try:
            info = self._get({"action": "query", "prop": "categoryinfo", "titles": "Category:Spells",
                              "format": "json", "formatversion": "2"})
            try:
                total = info["query"]["pages"][0]["categoryinfo"]["pages"]
            except (KeyError, IndexError, TypeError):
                total = None
            with self.lock:
                self.job["total"] = total
            spells, cont = [], {}
            while True:
                params = {"action": "query", "generator": "categorymembers", "gcmtitle": "Category:Spells",
                          "gcmtype": "page", "gcmlimit": str(BATCH), "prop": "revisions", "rvprop": "content",
                          "rvslots": "main", "format": "json", "formatversion": "2"}
                params.update(cont)
                data = self._get(params)
                if "error" in data:
                    raise ValueError(data["error"].get("info") or "The wiki returned an error")
                for page in (data.get("query") or {}).get("pages", []):
                    try:
                        text = page["revisions"][0]["slots"]["main"]["content"]
                    except (KeyError, IndexError, TypeError):
                        text = ""
                    s = parse_spellpage(page.get("title", ""), text)
                    if s:
                        spells.append(s)
                    with self.lock:
                        self.job["done"] += 1
                cont = data.get("continue") or {}
                cont.pop("continue", None)
                if not cont:
                    break
                time.sleep(0.3)   # be polite to a community wiki
            if not spells:
                raise ValueError("The wiki returned no spell pages")
            updated = time.time()
            tmp = self.path + ".tmp"
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"updated": updated, "source": self.api, "spells": spells}, fh, separators=(",", ":"))
            os.replace(tmp, self.path)
            self._set(spells, updated)
            with self.lock:
                self.job.update(running=False, count=len(spells))
        except Exception as exc:
            with self.lock:
                self.job.update(running=False, error=f"Couldn't update from eqlwiki.com: {exc}")
