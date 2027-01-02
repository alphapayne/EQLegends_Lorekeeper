"""Item lookups on the EverQuest Legends Wiki (eqlwiki.com): what an item is for (related quests, tradeskill
recipes, what crafts it), its stats, merchant value, where it's sold and where it drops.

Pages are read through the wiki's MediaWiki API and the answers are cached on disk for a week, so an item you
looked at once opens instantly (and still opens, from the cache, when the wiki can't be reached).
"""
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

WIKI = "https://eqlwiki.com"
API = WIKI + "/api.php"
CACHE_DAYS = 7
TAG_DAYS = 7              # the quest-item / tradeskill lists
TAG_CATEGORIES = {"quest": "Category:Quest Items", "ts": "Category:Tradeskill Ingredient"}
MISSING_DAYS = 1          # an item with no page yet: ask again tomorrow
PARSER_VERSION = 3        # bump when parse_page changes: saved cards from an older parser are read again
_lock = threading.Lock()


def page_url(name):
    return WIKI + "/" + urllib.parse.quote(name.replace(" ", "_"))


# ---- a small HTML tree --------------------------------------------------------------------------------------
class _Node:
    __slots__ = ("tag", "attrs", "kids", "parent")

    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.kids, self.parent = tag, dict(attrs), [], parent

    def text(self):
        out = []
        for k in self.kids:
            if isinstance(k, str):
                out.append(k)
            elif k.tag == "br":
                out.append("\n")
            else:
                out.append(k.text())
        return "".join(out)

    def cls(self):
        return (self.attrs.get("class") or "").split()

    def find_all(self, tag=None, cls=None):
        for k in self.kids:
            if isinstance(k, _Node):
                if (tag is None or k.tag == tag) and (cls is None or cls in k.cls()):
                    yield k
                yield from k.find_all(tag, cls)

    def elements(self):
        return [k for k in self.kids if isinstance(k, _Node)]


class _Tree(HTMLParser):
    VOID = {"br", "img", "hr", "meta", "link", "input", "source", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", {}, None)
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        n = _Node(tag, attrs, self.cur)
        self.cur.kids.append(n)
        if tag not in self.VOID:
            self.cur = n

    def handle_startendtag(self, tag, attrs):
        self.cur.kids.append(_Node(tag, attrs, self.cur))

    def handle_endtag(self, tag):
        n = self.cur
        while n is not None and n.tag != tag:
            n = n.parent
        if n is not None and n.parent is not None:
            self.cur = n.parent

    def handle_data(self, data):
        self.cur.kids.append(data)


def _clean(s):
    return re.sub(r"[ \t ]+", " ", s).strip()


def _lines(s):
    return [l for l in (_clean(x) for x in s.split("\n")) if l]


def _link(a):
    href = a.attrs.get("href") or ""
    return {"name": _clean(a.text()), "url": WIKI + href if href.startswith("/") else href}


def _drop_hover_boxes(node):
    """Remove the item pop-ups (<span class="hb">) the wiki puts next to every item link. Each holds that item's
    whole stat box, so a zone or mob page that mentions items would otherwise read as one of those items."""
    keep = []
    for k in node.kids:
        if isinstance(k, _Node):
            if k.tag == "span" and "hb" in k.cls():
                continue
            _drop_hover_boxes(k)
        keep.append(k)
    node.kids = keep


def _page_link(a):
    """A link to another wiki page, or None for links to missing pages ("redlinks"), edit links and the like."""
    href = a.attrs.get("href") or ""
    if "new" in a.cls() or not href.startswith("/") or href.startswith("/index.php") or href.startswith("/File:"):
        return None
    return _link(a)


def _fact_rows(tbl):
    """Rows of a "label: value" info table (zoneTopTable, questTopTable), with the links in each value."""
    facts = []
    for tr in tbl.find_all("tr"):
        th = next((k for k in tr.elements() if k.tag == "th"), None)
        td = next((k for k in tr.elements() if k.tag == "td"), None)
        if th is None or td is None:
            continue
        label = _clean(th.text()).rstrip(":").strip()
        for k in td.find_all():   # crossed-out old values ("<s>75</s> 100") aren't the current one
            if k.tag in ("s", "del", "strike"):
                k.kids = []
        value = _clean(td.text().replace("\n", " "))
        if not label or not value:
            continue
        links = [l for l in (_page_link(a) for a in td.find_all("a")) if l and l["name"]]
        facts.append({"label": label, "value": value, "links": links})
    return facts


def _same_name(a, b):
    n = lambda x: re.sub(r"[\s_]+", " ", (x or "").replace("\u2019", "'").replace("`", "'")).strip().lower()
    return n(a) == n(b)


def _own_item_box(root, title):
    """The page's own item stat box: the one titled with the page's name, or one at the very top of the page
    (before any heading). An item box elsewhere belongs to something the page mentions, not to the page."""
    for top in root.find_all("div", "itemtopbg"):
        t = next(top.find_all("div", "itemtitle"), None)
        if t is not None and _same_name(t.text(), title):
            box = top.parent
            data = next(box.find_all("div", "itemdata"), None) if box is not None else None
            if data is not None:
                return data
    for i, el in enumerate(root.elements()):
        if el.tag == "div" and "mw-heading" in el.cls() or i > 4:
            break
        data = next(el.find_all("div", "itemdata"), None) if not ("itemdata" in el.cls()) else el
        if data is not None:
            return data
    return None


def parse_page(title, html_text):
    """Turn a rendered wiki page into a dict: kind "item" (item pages), "npc" (mob pages), "zone" or "page"."""
    t = _Tree()
    t.feed(html_text)
    _drop_hover_boxes(t.root)
    root = next(t.root.find_all("div", "mw-parser-output"), t.root)
    # Creature and zone pages are recognised by their own tables first: they can carry item boxes too
    if next(root.find_all("table", "mobStatsBox"), None) is not None:
        return _parse_npc(title, root)
    if next(root.find_all("table", "zoneTopTable"), None) is not None:
        return _parse_other(title, root)
    data = _own_item_box(root, title)
    if data is None:
        return _parse_other(title, root)
    info = {"kind": "item", "name": title, "url": page_url(title), "stats": [], "notes": [], "value": None,
            "quests": [], "recipes": [], "crafted": [], "sold_by": [], "drops": []}
    if data is not None:
        info["stats"] = _lines(data.text())
    # walk the top-level blocks: notes until the first heading, then one section per heading
    section = None
    blocks = {}
    for el in root.elements():
        if el.tag == "div" and "mw-heading" in el.cls():
            h = next(el.find_all("h2"), None) or next(el.find_all("h3"), None)
            section = (h.attrs.get("id") if h is not None else "") or _clean(el.text())
            blocks[section] = []
            continue
        if section is None:
            if el.tag == "p" and "itemtopbg" not in el.cls():
                for line in _lines(el.text()):
                    m = re.match(r"Merchant resale value:\s*(.+)$", line)
                    if m:
                        info["value"] = m.group(1).strip()
                    else:
                        info["notes"].append(line)
        else:
            blocks[section].append(el)

    def documented(els):
        # "No … has been documented." comes in a <ul class="esec">
        return [e for e in els if not (e.tag == "ul" and "esec" in e.cls())]

    for el in documented(blocks.get("Related_quests", [])):
        for li in el.find_all("li"):
            a = next(li.find_all("a"), None)
            info["quests"].append(_link(a) if a is not None else {"name": _clean(li.text()), "url": None})

    for el in documented(blocks.get("Tradeskill_recipes", [])):
        if el.tag != "ul":
            continue
        for skill_li in [k for k in el.elements() if k.tag == "li"]:
            a = next((k for k in skill_li.elements() if k.tag == "a"), None)
            skill = _clean(a.text()) if a is not None else _clean(skill_li.kids[0] if skill_li.kids and isinstance(skill_li.kids[0], str) else "")
            items = []
            for sub in [k for k in skill_li.elements() if k.tag == "ul"]:
                for li in sub.find_all("li"):
                    ra = next(li.find_all("a"), None)
                    m = re.search(r"Trivial:\s*([^)]+)\)", li.text())
                    if ra is None and _clean(li.text()).lower() in ("need info", "???", ""):
                        continue
                    items.append({"name": _clean(ra.text()) if ra is not None else _clean(li.text()),
                                  "url": _link(ra)["url"] if ra is not None else None,
                                  "trivial": _clean(m.group(1)) if m else None})
            if items:
                info["recipes"].append({"skill": skill or "Tradeskill", "items": items})

    # merchants: a table of zone / merchant / area / loc (or a plain list on some pages)
    for el in documented(blocks.get("Sold_by", [])):
        if el.tag == "table":
            for tr in el.find_all("tr"):
                cells = [_clean(td.text()) for td in tr.elements() if td.tag == "td"]
                if len(cells) >= 2:
                    info["sold_by"].append({"zone": cells[0], "merchant": cells[1],
                                            "area": cells[2] if len(cells) > 2 else "",
                                            "loc": cells[3] if len(cells) > 3 else ""})
        elif el.tag in ("ul", "ol"):
            for li in el.find_all("li"):
                if _clean(li.text()):
                    info["sold_by"].append({"zone": "", "merchant": _clean(li.text()), "area": "", "loc": ""})

    # how it's made: "Skill (Trivial: n)" with the container under it, then the ingredients in a <dl>
    recipe = None
    for el in documented(blocks.get("Player_crafted", [])):
        if el.tag == "ul":
            for li in [k for k in el.elements() if k.tag == "li"]:
                a = next((k for k in li.elements() if k.tag == "a"), None)
                head = _clean("".join(k if isinstance(k, str) else (k.text() if k.tag != "ul" else "")
                                      for k in li.kids))
                m = re.search(r"Trivial:\s*([^)]+)\)", head)
                container = None
                for sub in li.find_all("li"):
                    t = _clean(sub.text())
                    if t.startswith("In "):
                        container = t[3:].rstrip(":").strip()
                recipe = {"skill": _clean(a.text()) if a is not None else head.split("(")[0].strip(),
                          "trivial": _clean(m.group(1)) if m else None, "container": container, "components": []}
                info["crafted"].append(recipe)
        elif el.tag == "dl" and recipe is not None:
            for dd in el.find_all("dd"):
                if any(k.tag == "dl" for k in dd.elements()):
                    continue
                t = _clean(dd.text())
                if t:
                    recipe["components"].append(t)

    zone = None
    for el in documented(blocks.get("Drops_From", [])):
        if el.tag == "p":
            a = next(el.find_all("a"), None)
            name = _clean(a.text()) if a is not None else _clean(el.text())
            if name:
                zone = {"zone": name, "mobs": []}
                info["drops"].append(zone)
        elif el.tag == "ul":
            if zone is None:
                zone = {"zone": "", "mobs": []}
                info["drops"].append(zone)
            for li in el.find_all("li"):
                m = _clean(li.text())
                if m and m.lower() not in {x.lower() for x in zone["mobs"]}:
                    zone["mobs"].append(m)
    return info


def _parse_npc(title, root):
    """A mob / NPC page: its stat block (race, class, level, zone, location...), description, loot, factions,
    related quests."""
    info = {"kind": "npc", "name": title, "url": page_url(title), "facts": [], "description": [],
            "loot": [], "money": [], "factions": [], "opposing": [], "related_quests": []}
    box = next(root.find_all("table", "mobStatsBox"), None)
    for td in box.find_all("td"):
        b = next(td.find_all("b"), None)
        if b is None:
            continue
        label = _clean(b.text()).rstrip(":")
        value = _clean(td.text()[len(b.text()):].replace("\n", " ").lstrip(": "))
        value = re.sub(r"\s*\(\d+%?\)$", "", value) if label in ("HP", "Attacks per round") else value
        if label and value and value.lower() not in ("none",):
            info["facts"].append({"label": label, "value": value})

    def section(h2id):
        h = next((h for h in root.find_all("h2") if h.attrs.get("id") == h2id), None)
        return h.parent if h is not None else None

    d = section("Description")
    if d is not None:
        for p in d.find_all("p"):
            info["description"] += _lines(p.text())
    for key, h2id in (("loot", "Known_Loot"), ("factions", "Factions"), ("opposing", "Opposing_Factions"),
                      ("related_quests", "Related_Quests")):
        sec = section(h2id)
        if sec is None:
            continue
        for li in sec.find_all("li"):
            a = next(li.find_all("a"), None)
            txt = _clean(li.text())
            if not txt or txt.lower() == "none":
                continue
            if key == "loot" and a is None:
                # coin: "1 - 1 Platinums" -> "1 platinum", "5 - 12 Golds" -> "5-12 gold"
                m = re.match(r"(\d+)\s*-\s*(\d+)\s+(Platinum|Gold|Silver|Copper)s?\b", txt, re.I)
                if m:
                    lo, hi = m.group(1), m.group(2)
                    info["money"].append(f"{lo if lo == hi else lo + '-' + hi} {m.group(3).lower()}")
                    continue
            if a is not None:
                link = _link(a)
                note = _clean(txt[len(link["name"]):]) if txt.startswith(link["name"]) else ""
                info[key].append(dict(link, text=txt, note=note))
            else:
                info[key].append({"name": None, "url": None, "text": txt, "note": ""})
    return info


def _parse_other(title, root):
    """Any other page (a zone, a quest, a faction): its first paragraphs and headings, as a short summary."""
    paras, heads, intro_done = [], [], False
    for el in root.elements():
        if el.tag == "p":
            t = _clean(el.text().replace("\n", " "))
            if len(t) > 3 and not (intro_done and paras):   # the introduction (or, without one, the first text)
                paras.append(t)
        elif el.tag == "div" and "mw-heading" in el.cls():
            intro_done = True
            h = next((k for k in el.elements() if k.tag in ("h2", "h3", "h4")), None)
            heads.append(_clean((h if h is not None else el).text()))
    zone = next(root.find_all("table", "zoneTopTable"), None)
    if zone is not None:   # zone pages: level range, monsters, notable NPCs, unique items, quests, neighbours…
        return {"kind": "zone", "name": title, "url": page_url(title), "summary": paras[:3],
                "facts": _fact_rows(zone), "sections": [h for h in heads if h.lower() != "contents"][:12]}
    for tbl in root.find_all("table"):   # quest pages: Start Zone / Quest Giver / Level table
        if "questTopTable" in tbl.cls():
            return {"kind": "page", "name": title, "url": page_url(title), "summary": paras[:3],
                    "facts": _fact_rows(tbl), "sections": heads[:12]}
    return {"kind": "page", "name": title, "url": page_url(title), "summary": paras[:3], "facts": [],
            "sections": heads[:12]}


# ---- fetching and the cache ---------------------------------------------------------------------------------
class ItemWiki:
    def __init__(self, cache_dir, user_agent):
        self.path = os.path.join(cache_dir, "item_wiki_cache.json")
        self.ua = user_agent
        self.cache = {}
        try:
            with open(self.path, encoding="utf-8") as fh:
                self.cache = json.load(fh)
        except (OSError, ValueError):
            self.cache = {}

    # ---- quest / tradeskill flags for every item, without opening each page ----
    def _load_tags(self):
        if getattr(self, "_tags", None) is None:
            try:
                with open(self.tags_path, encoding="utf-8") as fh:
                    self._tags = json.load(fh)
            except (OSError, ValueError):
                self._tags = {"fetched": 0}
        return self._tags

    @property
    def tags_path(self):
        return os.path.join(os.path.dirname(self.path), "item_wiki_tags.json")

    def _category(self, title):
        names, cont = [], None
        for _ in range(60):   # 500 a page
            q = {"action": "query", "list": "categorymembers", "cmtitle": title, "cmlimit": "500",
                 "cmnamespace": "0", "cmprop": "title", "format": "json", "formatversion": "2"}
            if cont:
                q["cmcontinue"] = cont
            req = urllib.request.Request(f"{API}?{urllib.parse.urlencode(q)}", headers={"User-Agent": self.ua})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            names += [m["title"].lower() for m in (data.get("query") or {}).get("categorymembers", [])]
            cont = (data.get("continue") or {}).get("cmcontinue")
            if not cont:
                break
        return names

    def refresh_tags(self, force=False):
        """Download the quest-item and tradeskill-ingredient lists (weekly). Safe to call from a thread."""
        tags = self._load_tags()
        if not force and time.time() - tags.get("fetched", 0) < TAG_DAYS * 86400:
            return False
        if getattr(self, "_tag_busy", False):
            return False
        self._tag_busy = True
        try:
            new = {k: sorted(set(self._category(cat))) for k, cat in TAG_CATEGORIES.items()}
            new["fetched"] = time.time()
            self._tags = new
            tmp = self.tags_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(new, fh)
            os.replace(tmp, self.tags_path)
            return True
        except (urllib.error.URLError, OSError, ValueError):
            return False
        finally:
            self._tag_busy = False

    def tags(self):
        """{"quest": [names], "ts": [names], "fetched": ts}: lower-case item names. Items you've opened count too
        (an item page can list a quest before the wiki's category does)."""
        t = self._load_tags()
        quest, ts = set(t.get("quest") or []), set(t.get("ts") or [])
        with _lock:
            for k, info in self.cache.items():
                if info.get("found") and info.get("kind", "item") == "item":
                    if info.get("quests"):
                        quest.add(k)
                    if info.get("recipes"):
                        ts.add(k)
        return {"quest": sorted(quest), "ts": sorted(ts), "fetched": t.get("fetched", 0)}

    def _save(self):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.cache, fh)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def _fetch(self, name):
        q = urllib.parse.urlencode({"action": "parse", "page": name, "prop": "text", "format": "json",
                                    "formatversion": "2", "redirects": "1", "disablelimitreport": "1"})
        req = urllib.request.Request(f"{API}?{q}", headers={"User-Agent": self.ua})
        with urllib.request.urlopen(req, timeout=12) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    def lookup(self, name, refresh=False):
        """{"found": True, ...item...}, {"found": False, "name":, "url":} or {"error": "..."}."""
        name = (name or "").strip()
        if not name:
            return {"error": "No item name."}
        key = name.lower()
        with _lock:
            hit = self.cache.get(key)
        if hit and not refresh and hit.get("pv") == PARSER_VERSION:
            age = time.time() - hit.get("fetched", 0)
            if age < (CACHE_DAYS if hit.get("found") else MISSING_DAYS) * 86400:
                return dict(hit, cached=True)
        try:
            data = self._fetch(name)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            if hit:   # offline: the old answer is better than none
                return dict(hit, cached=True, stale=True)
            return {"error": f"Couldn't reach the EverQuest Legends Wiki ({getattr(exc, 'reason', exc)}).",
                    "name": name, "url": page_url(name)}
        if "error" in data:
            code = (data.get("error") or {}).get("code") or ""
            if code not in ("missingtitle", "invalidtitle", "missing"):
                # the wiki refused (since 31 Dec 2026 it needs apps to identify themselves) or failed: an
                # error, not "no such page", so nothing is remembered and it's asked again next time
                msg = (data["error"].get("info") or code)[:200]
                if hit:
                    return dict(hit, cached=True, stale=True)
                return {"error": f"The EverQuest Legends Wiki refused the lookup ({code}: {msg})",
                        "name": name, "url": page_url(name), "code": code}
            info = {"found": False, "name": name, "url": page_url(name)}
        else:
            p = data.get("parse") or {}
            try:
                info = parse_page(p.get("title") or name, p.get("text") or "")
            except Exception as exc:   # an odd page: still offer the link
                info = {"name": p.get("title") or name, "url": page_url(p.get("title") or name),
                        "stats": [], "notes": [f"(Couldn't read this page: {exc})"], "value": None,
                        "quests": [], "recipes": [], "crafted": [], "sold_by": [], "drops": []}
            info["found"] = True
        info["fetched"] = time.time()
        info["pv"] = PARSER_VERSION
        with _lock:
            self.cache[key] = info
            if len(self.cache) > 5000:   # keep the newest
                for k in sorted(self.cache, key=lambda k: self.cache[k].get("fetched", 0))[:-4000]:
                    del self.cache[k]
            self._save()
        return info


if __name__ == "__main__":   # quick check: python3 itemwiki.py "Black Pearl"
    import sys
    print(json.dumps(ItemWiki(".", "Lorekeeper test").lookup(" ".join(sys.argv[1:]) or "Black Pearl"), indent=1)[:3000])
