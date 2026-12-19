"""Quest tracking for Lorekeeper: Plane of Sky class quests and step-based quest checklists.

Everything is rebuilt from log events stored in the character's SQLite database, so
replaying a log twice never double-counts (rows are keyed by timestamp + file offset).
"""
import csv
import difflib
import glob
import json
import os
import re
import sqlite3
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
UPGRADE_RE = re.compile(r"\s*\+\d+$")

# Motes and fragments of potential, lowest to highest (EQL wiki, Mote Guide). Constructed Potential condenses
# two of a tier into one of the next, up to Grand -> Ascendant.
POTENTIAL_TIERS = ["Infinitesimal", "Minor", "Lesser", "", "Major", "Greater", "Superior", "Grand", "Ascendant",
                   "Infinite"]
P_POTENTIAL = re.compile(r"^(Mote|Fragment) of (?:(\w+) )?Potential$", re.I)


def currency_kind(name):
    """(group, tier) for sorting: motes and fragments by tier, then Wind Runes, then anything else."""
    m = P_POTENTIAL.match(name or "")
    if m:
        t = (m.group(2) or "").capitalize()
        return ("1 " + m.group(1).capitalize() + "s", POTENTIAL_TIERS.index(t) if t in POTENTIAL_TIERS else 99)
    if (name or "").lower().startswith("wind rune "):
        return ("2 Wind Runes", 0)
    return ("3 Other", 0)


def currency_name(name):
    """The properly capitalised name ("mote of major potential" -> "Mote of Major Potential")."""
    m = P_POTENTIAL.match(name or "")
    if m:
        t = (m.group(2) or "").capitalize()
        return f"{m.group(1).capitalize()} of {t + ' ' if t else ''}Potential"
    if (name or "").lower().startswith("wind rune "):
        return "Wind Rune " + name.split()[-1].capitalize()
    return name


def is_currency(name):
    n = (name or "").lower()
    return bool(P_POTENTIAL.match(name or "")) or n.startswith("wind rune ")


def next_tier(name):
    """The tier Constructed Potential turns two of this into, or None."""
    m = P_POTENTIAL.match(name or "")
    if not m:
        return None
    t = (m.group(2) or "").capitalize()
    if t not in POTENTIAL_TIERS:
        return None
    i = POTENTIAL_TIERS.index(t)
    if i >= POTENTIAL_TIERS.index("Grand") + 1:   # Ascendant and up don't condense
        return None
    up = POTENTIAL_TIERS[i + 1]
    return f"{m.group(1).capitalize()} of {up + ' ' if up else ''}Potential"

SCHEMA = """
CREATE TABLE IF NOT EXISTS q_removed(ts INTEGER, off INTEGER, item TEXT, qty INTEGER, reason TEXT, UNIQUE(ts, off, item));
CREATE TABLE IF NOT EXISTS q_turnins(ts INTEGER, off INTEGER, npc TEXT, quest TEXT, items TEXT, manual INTEGER DEFAULT 0,
  UNIQUE(ts, off, quest));
CREATE TABLE IF NOT EXISTS q_adjust(item TEXT PRIMARY KEY, delta INTEGER);
CREATE TABLE IF NOT EXISTS q_snapshot(ts INTEGER, item TEXT PRIMARY KEY, qty INTEGER);
CREATE TABLE IF NOT EXISTS q_sky_undone(quest TEXT PRIMARY KEY, ts INTEGER);
CREATE TABLE IF NOT EXISTS currency_ev(ts INTEGER, off INTEGER, item TEXT, delta INTEGER, reason TEXT,
  UNIQUE(ts, off, item, reason));
CREATE TABLE IF NOT EXISTS q_gone(ts INTEGER, off INTEGER, item TEXT, reason TEXT, UNIQUE(ts, off, item));
CREATE TABLE IF NOT EXISTS q_steps(quest TEXT, step TEXT, ts INTEGER, manual INTEGER DEFAULT 0, PRIMARY KEY(quest, step));
CREATE TABLE IF NOT EXISTS faction(ts INTEGER, off INTEGER, faction TEXT, delta INTEGER, maxed TEXT DEFAULT '', UNIQUE(ts, off));
CREATE TABLE IF NOT EXISTS crawls(ts INTEGER, off INTEGER, zone TEXT, UNIQUE(ts, off));
CREATE TABLE IF NOT EXISTS trades(ts INTEGER, off INTEGER, npc TEXT, items TEXT, UNIQUE(ts, off));
CREATE TABLE IF NOT EXISTS says(ts INTEGER, off INTEGER, text TEXT, UNIQUE(ts, off));
CREATE INDEX IF NOT EXISTS faction_name ON faction(faction);
"""


# Plane of Sky rewards whose EQ Legends name differs from the quest data's (from the game's own exports)
REWARD_ALIASES = {
    "Fae Amulet": ["Amulet of the Fae"],
    "Harmonic Spear": ["Spear of Harmony"],
    "Griffon-Hide Armguards": ["Griffin-Hide Armguards"],
    "Griffon Wing Spauldors": ["Griffon Wing Spaulders"],
    "Scintillating Bracer of Protection": ["Shimmering Bracer of Protection"],
}


def norm_item(name):
    return UPGRADE_RE.sub("", (name or "").strip()).lower()


ARTICLE_RE = re.compile(r"^(?:a|an|the)\s+")


def norm_thing(name):
    """Item/mob/NPC name for loose matching: no '+N' upgrade suffix, no leading article, lower case."""
    return ARTICLE_RE.sub("", norm_item(name))


def name_match(want, got):
    """True when the name from a quest step appears as whole words in the name from the log
    ("Hayle" matches "Brother Hayle", "Merko" matches "Merko Quetalis")."""
    w, g = norm_thing(want), norm_thing(got)
    return bool(w) and (w == g or re.search(r"(?:^|\s)" + re.escape(w) + r"(?:$|\s)", g) is not None)


def _load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


class QuestEngine:
    def __init__(self, engine):
        self.engine = engine
        self.sky = _load_json(os.path.join(DATA_DIR, "plane_of_sky_quests.json"))
        self.sky_items = {}  # normalized -> display name
        self.sky_by_giver = {}
        for c in self.sky["classes"]:
            for q in c["quests"]:
                q["_class"] = c["name"]
                self.sky_by_giver.setdefault(q["quest_giver"].lower(), []).append(q)
                for r in q["requirements"]:
                    self.sky_items[norm_item(r["name"])] = r["name"]
        self.reload_checklists()

    # ---- checklist quests ---------------------------------------------------
    def reload_checklists(self):
        quests = []
        for q in self.engine.cfg.get("custom_quests", []) or []:
            q = dict(q)
            q["builtin"] = False
            quests.append(q)
        self.checklists = quests
        # index auto-steps by type for quick matching
        self.auto = {}
        for q in quests:
            for st in q.get("steps", []):
                a = st.get("auto") or {}
                t = a.get("type", "manual")
                if t == "text" and a.get("pattern"):
                    try:
                        a["_rx"] = re.compile(a["pattern"], re.I)
                    except re.error:
                        continue
                self.auto.setdefault(t, []).append((q["id"], st["id"], a))
        self.has_text_steps = bool(self.auto.get("text"))

    def _step_done(self, qid, sid, ts):
        self.engine._db("INSERT OR IGNORE INTO q_steps(quest, step, ts, manual) VALUES (?,?,?,0)", (qid, sid, ts))

    def _match_steps(self, kind, ts, key, value):
        if not (value or "").strip():
            return
        for qid, sid, a in self.auto.get(kind, ()):
            want = (a.get(key) or "").strip()
            if not want:
                continue
            if kind == "say":
                ok = want.lower().strip(" .!?") in value.lower()
            elif kind == "loot":
                ok = norm_thing(want) == norm_thing(value)
            else:
                ok = name_match(want, value)
            if ok:
                self._step_done(qid, sid, ts)

    # ---- events from the parser ----------------------------------------------
    def on_loot(self, ts, item):
        self._match_steps("loot", ts, "item", norm_item(item))

    def on_kill(self, ts, mob):
        self._match_steps("kill", ts, "mob", mob)

    def on_zone(self, ts, zone):
        self._match_steps("zone", ts, "zone", zone)

    def on_say(self, ts, off, text):
        self.engine._db("INSERT OR IGNORE INTO says(ts, off, text) VALUES (?,?,?)", (ts, off, text))
        self._match_steps("say", ts, "text", text)

    def on_line(self, ts, msg):
        for qid, sid, a in self.auto.get("text", ()):
            rx = a.get("_rx")
            if rx and rx.search(msg):
                self._step_done(qid, sid, ts)

    def on_destroyed(self, ts, off, qty, item):
        n = norm_item(item)
        self.engine._db("INSERT OR IGNORE INTO q_gone(ts, off, item, reason) VALUES (?,?,?,?)",
                        (ts, off, n.lower(), "destroyed"))
        if n in self.sky_items:
            self.engine._db("INSERT OR IGNORE INTO q_removed(ts, off, item, qty, reason) VALUES (?,?,?,?,?)",
                            (ts, off, n, qty, "destroyed"))

    def on_trade(self, ts, off, npc, given):
        """given: {normalized item: qty}. Called when a trade with an NPC completes."""
        npc_l = npc.lower()
        # Plane of Sky: the quest whose giver matches and whose requirements were all handed in
        best = None
        for q in self.sky_by_giver.get(npc_l, ()):
            reqs = [norm_item(r["name"]) for r in q["requirements"]]
            if reqs and all(r in given for r in reqs):
                if best is None or len(reqs) > len(best["requirements"]):
                    best = q
        if best:
            self.engine._db("INSERT OR IGNORE INTO q_turnins(ts, off, npc, quest, items) VALUES (?,?,?,?,?)",
                            (ts, off, npc, best["name"], json.dumps(given)))
            for item, qty in given.items():
                if item in self.sky_items:
                    self.engine._db("INSERT OR IGNORE INTO q_removed(ts, off, item, qty, reason) VALUES (?,?,?,?,?)",
                                    (ts, off, item, qty, "turn-in: " + best["name"]))
        self.engine._db("INSERT OR IGNORE INTO trades(ts, off, npc, items) VALUES (?,?,?,?)", (ts, off, npc, json.dumps(given)))
        self._currency_trade(ts, off, npc, given)
        for item in given:
            self.engine._db("INSERT OR IGNORE INTO q_gone(ts, off, item, reason) VALUES (?,?,?,?)",
                            (ts, off, norm_item(item).lower(), f"given to {npc}"))
        done = {(q, st) for q, st in self.engine.db.execute("SELECT quest, step FROM q_steps")}
        for qid, sid in self.match_turnins(npc, given, done=done):
            self._step_done(qid, sid, ts)

    # ---- currencies (motes, fragments, Wind Runes: the currency tab, which /outputfile doesn't export) --------
    def _currency_trade(self, ts, off, npc, given):
        """A completed trade: currency handed over leaves you; Constructed Potential gives back one of the next
        tier for every two motes or fragments (up to Grand -> Ascendant). The result isn't in the log, so it's
        worked out here."""
        condense = npc.strip().lower() == "constructed potential"
        for item, qty in given.items():
            if not is_currency(item):
                continue
            self.engine._db("INSERT OR IGNORE INTO currency_ev(ts, off, item, delta, reason) VALUES (?,?,?,?,?)",
                            (ts, off, item, -qty, f"given to {npc}"))
            up = next_tier(item) if condense else None
            if up and qty // 2:
                self.engine._db("INSERT OR IGNORE INTO currency_ev(ts, off, item, delta, reason) VALUES (?,?,?,?,?)",
                                (ts, off, up, qty // 2, "condensed"))

    def currency_view(self, db_path):
        """Balances per currency: your starting count (typed in, from the currency tab) plus what the log shows
        since then. Currencies you haven't set count everything in the log."""
        con = self._con(db_path)
        try:
            ev = []
            for item, qty, ts, dest in con.execute("SELECT item, qty, ts, dest FROM loot WHERE looter='You'"):
                n = norm_item(item)
                if (dest or "").startswith("sold") or not (is_currency(n) or (dest or "").endswith("your currency")):
                    continue
                ev.append((ts or 0, n, qty or 1, "looted"))
            try:
                for ts, item, delta, reason in con.execute("SELECT ts, item, delta, reason FROM currency_ev"):
                    ev.append((ts or 0, item, delta, reason))
            except sqlite3.OperationalError:
                pass
        finally:
            con.close()
        base = {k.lower(): v for k, v in (self.engine.cfg.get("currency_baseline") or {}).items()}
        rows = {}
        for ts, item, delta, reason in ev:
            key = item.lower()
            r = rows.setdefault(key, {"name": currency_name(item), "gained": 0, "spent": 0, "log_total": 0, "last": 0})
            r["log_total"] += delta
            b = base.get(key)
            if b and ts <= b.get("ts", 0):
                continue
            if delta > 0:
                r["gained"] += delta
            else:
                r["spent"] -= delta
            r["last"] = max(r["last"], ts)
        for key, b in base.items():
            rows.setdefault(key, {"name": currency_name(b.get("name") or key), "gained": 0, "spent": 0, "log_total": 0, "last": 0})
        out = []
        for key, r in rows.items():
            b = base.get(key)
            r["baseline"] = b.get("count") if b else None
            r["baseline_ts"] = b.get("ts") if b else None
            r["balance"] = (b.get("count", 0) if b else 0) + r["gained"] - r["spent"]
            r["kind"], r["tier"] = currency_kind(r["name"])
            out.append(r)
        out.sort(key=lambda r: (r["kind"], r["tier"], r["name"].lower()))
        return out

    def currency_balances(self, db_path):
        """{lower name: balance} for currencies you have more than zero of."""
        return {r["name"].lower(): r["balance"] for r in self.currency_view(db_path) if r["balance"] > 0}

    def match_turnins(self, npc, given, only_quest=None, done=frozenset()):
        """Checklist turn-in steps satisfied by one trade. A step that names its items wins; otherwise
        only the first not-yet-done item-less step for that NPC ticks, so repeat visits go in order."""
        have = {norm_thing(k) for k in given}
        hits = []
        for qid, sid, a in self.auto.get("turnin", ()):
            if only_quest and qid != only_quest:
                continue
            if not name_match(a.get("npc", ""), npc):
                continue
            if a.get("no_items") and given:
                continue  # e.g. paying coin: the log lists offered items but not coin
            items = [norm_thing(i) for i in a.get("items", [])]
            if all(i in have for i in items):
                hits.append((qid, sid, bool(items)))
        specific = {q for q, _, has in hits if has}
        out, used = [], set()
        for q, st, has in hits:
            if has:
                out.append((q, st))
            elif q not in specific and q not in used and (q, st) not in done:
                out.append((q, st))
                used.add(q)
        return out

    # ---- inventory export ----------------------------------------------------
    def sync_inventory(self, path):
        """Use an /outputfile inventory export as the baseline for Sky quest items (not Wind Runes,
        which live on the currency tab and aren't in the export)."""
        counts = {}
        with open(path, encoding="utf-8", errors="replace", newline="") as fh:
            rows = csv.reader(fh, delimiter="\t")
            header = next(rows, [])
            try:
                ni, ci = header.index("Name"), header.index("Count")
            except ValueError:
                raise ValueError("inventory export has no Name/Count columns")
            for row in rows:
                if len(row) <= max(ni, ci):
                    continue
                name = row[ni].strip()
                if name.endswith(" (Exaltation)"):
                    continue
                n = norm_item(name)
                if n in self.sky_items and not n.startswith("wind rune "):
                    try:
                        counts[n] = counts.get(n, 0) + max(0, int(row[ci].strip() or 0))
                    except ValueError:
                        pass
        ts = int(os.path.getmtime(path))
        db = self.engine.db
        for n in self.sky_items:
            if n.startswith("wind rune "):
                continue
            db.execute("INSERT OR REPLACE INTO q_snapshot(ts, item, qty) VALUES (?,?,?)", (ts, n, counts.get(n, 0)))
        db.execute("DELETE FROM q_adjust WHERE item NOT LIKE 'wind rune %'")
        db.commit()
        return {"file": path, "items": sum(1 for v in counts.values() if v), "ts": ts}

    def find_inventory_export(self, filename=None):
        log = self.engine.log_path
        if not log:
            return None
        logs_dir = os.path.dirname(log)
        dirs = [os.path.dirname(logs_dir), logs_dir]
        if filename:
            for d in dirs:
                p = os.path.join(d, filename)
                if os.path.isfile(p):
                    return p
        cands = []
        for d in dirs:
            cands += glob.glob(os.path.join(d, "*-Inventory.txt"))
        if self.engine.char:
            mine = [p for p in cands if os.path.basename(p).lower().startswith(self.engine.char.lower() + "_")]
            cands = mine or cands
        return max(cands, key=os.path.getmtime) if cands else None

    # ---- views ---------------------------------------------------------------
    @staticmethod
    def _con(db_path):
        con = sqlite3.connect(db_path, timeout=10)
        con.executescript(SCHEMA)
        return con

    def held_items(self, con):
        snap = {r[0]: (r[1], r[2]) for r in con.execute("SELECT item, ts, qty FROM q_snapshot")}
        held = {}
        for item, qty, ts, dest in con.execute("SELECT item, qty, ts, dest FROM loot WHERE looter='You'"):
            n = norm_item(item)
            if n not in self.sky_items or (dest or "").startswith("sold") or (dest or "").startswith("created"):
                continue
            if n in snap and ts <= snap[n][0]:
                continue
            held[n] = held.get(n, 0) + (qty or 1)
        for n, (ts, qty) in snap.items():
            held[n] = held.get(n, 0) + qty
        for item, qty, ts in con.execute("SELECT item, qty, ts FROM q_removed"):
            if item in snap and ts <= snap[item][0]:
                continue
            held[item] = held.get(item, 0) - qty
        for item, delta in con.execute("SELECT item, delta FROM q_adjust"):
            held[item] = held.get(item, 0) + delta
        return {k: max(0, v) for k, v in held.items()}

    @staticmethod
    def reward_names(reward):
        """The names a reward can go by: the quest data's, plus EQ Legends' current name where it differs."""
        return [reward.lower()] + [a.lower() for a in REWARD_ALIASES.get(reward, ())]

    @staticmethod
    def _fuzzy_in(name, pool):
        """Same item despite word order or a small spelling change ("Fae Amulet" / "Amulet of the Fae")."""
        words = lambda x: frozenset(w for w in re.findall(r"[a-z0-9']+", x) if w not in ("of", "the", "a", "an"))
        key = words(name)
        for other in pool:
            if words(other) == key or difflib.SequenceMatcher(None, name, other).ratio() >= 0.93:
                return True
        return False

    def reward_done(self, rewards, owned, ach_reqs):
        """'achievements' or 'inventory' if the files show this quest's reward was obtained, else None."""
        obtain = {r[len("obtain "):] for r in ach_reqs if r.startswith("obtain ")}
        for rw in rewards:
            names = self.reward_names(rw)
            if any(n in obtain for n in names) or any(self._fuzzy_in(n, obtain) for n in names):
                return "achievements"
            if any(n in owned for n in names):
                return "inventory"
        return None

    def file_facts(self):
        """What the /outputfile exports say: owned item names, finished achievements, finished requirements."""
        f = getattr(self.engine, "eqfiles", None)
        if f is None:
            return set(), {}, set()
        names, reqs = f.achievements_done()
        return f.owned_items(), names, reqs

    def sky_view(self, db_path, classes):
        con = self._con(db_path)
        try:
            held = self.held_items(con)
            done = {}
            last = {}
            for quest, n, ts in con.execute("SELECT quest, COUNT(*), MAX(ts) FROM q_turnins GROUP BY quest"):
                done[quest], last[quest] = n, ts
            snap_ts = con.execute("SELECT MAX(ts) FROM q_snapshot").fetchone()[0]
            try:   # quests you undid: what the achievements / inventory files say doesn't count for them
                undone = {r[0] for r in con.execute("SELECT quest FROM q_sky_undone")}
            except sqlite3.OperationalError:
                undone = set()
        finally:
            con.close()
        want = {c.lower() for c in classes} if classes else None
        owned, _ach, ach_reqs = self.file_facts()
        out = []
        rune_need = {}
        for c in self.sky["classes"]:
            if want is not None and c["name"].lower() not in want:
                continue
            qs = []
            for q in c["quests"]:
                reqs = []
                ok_all = True
                for r in q["requirements"]:
                    n = norm_item(r["name"])
                    have = held.get(n, 0)
                    ok = have >= r["quantity"]
                    ok_all &= ok
                    reqs.append({"name": r["name"], "kind": r["kind"], "need": r["quantity"], "have": have, "ok": ok,
                                 "island": r.get("island"), "drops_from": r.get("drops_from", ""),
                                 "hint": r.get("source_hint", ""), "no_drop": r.get("no_drop", False)})
                    if r["kind"] == "rune" and not done.get(q["name"]) and (
                            q["name"] in undone or not self.reward_done(q["rewards"], owned, ach_reqs)):
                        rune_need[r["name"]] = rune_need.get(r["name"], 0) + r["quantity"]
                count = done.get(q["name"], 0)
                # finished before Lorekeeper saw it: you own the reward, or the achievements file says so
                via = None if count or q["name"] in undone else self.reward_done(q["rewards"], owned, ach_reqs)
                if via:
                    count = 1
                shown = [rw + (f" ({REWARD_ALIASES[rw][0]} in EQ Legends)" if rw in REWARD_ALIASES else "") for rw in q["rewards"]]
                qs.append({"name": q["name"], "giver": q["quest_giver"], "rewards": shown, "reqs": reqs,
                           "done": count, "last": last.get(q["name"]), "via": via,
                           "undone": q["name"] in undone and not count,
                           "status": "done" if count else "ready" if ok_all else "progress",
                           "have_count": sum(1 for r in reqs if r["ok"]), "req_count": len(reqs)})
            out.append({"name": c["name"], "npc": c["quest_npc"], "quests": qs,
                        "done": sum(1 for q in qs if q["done"]), "total": len(qs)})
        runes = sorted({n for n in self.sky_items if n.startswith("wind rune ")})
        rune_rows = [{"name": self.sky_items[n], "have": held.get(n, 0), "need": rune_need.get(self.sky_items[n], 0)}
                     for n in runes]
        return {"classes": out, "runes": rune_rows, "all_classes": [c["name"] for c in self.sky["classes"]],
                "snapshot": snap_ts, "source": self.sky.get("source")}

    def faction_totals(self, con, names):
        out = {}
        for name in names:
            r = con.execute("SELECT COALESCE(SUM(delta),0), COUNT(*), MAX(ts) FROM faction WHERE lower(faction)=lower(?)",
                            (name,)).fetchone()
            m = con.execute("SELECT maxed FROM faction WHERE lower(faction)=lower(?) AND maxed != '' ORDER BY ts DESC LIMIT 1",
                            (name,)).fetchone()
            out[name] = {"net": r[0], "changes": r[1], "last": r[2], "maxed": m[0] if m else ""}
        return out

    def checklist_view(self, db_path):
        con = self._con(db_path)
        try:
            steps = {}
            for quest, step, ts, manual in con.execute("SELECT quest, step, ts, manual FROM q_steps"):
                steps[(quest, step)] = {"ts": ts, "manual": bool(manual)}
            fnames = {st["auto"]["faction"] for q in self.checklists for st in q.get("steps", [])
                      if (st.get("auto") or {}).get("faction")}
            factions = self.faction_totals(con, fnames)
            # for "loot this" steps: when you last looted each item (not auto-sold), and when it left you
            last_loot = {}
            for item, ts, dest in con.execute("SELECT item, ts, dest FROM loot WHERE looter='You'"):
                if (dest or "").startswith("sold"):
                    continue
                n = norm_item(item).lower()
                last_loot[n] = max(last_loot.get(n, 0), ts or 0)
            gone = {}
            try:
                for item, ts, reason in con.execute("SELECT item, ts, reason FROM q_gone ORDER BY ts"):
                    gone.setdefault(item, []).append((ts, reason))
            except sqlite3.OperationalError:
                pass
        finally:
            con.close()
        owned, ach, _reqs = self.file_facts()
        try:
            owned = set(owned) | set(self.currency_balances(db_path))   # the currency tab isn't in the export
        except Exception:
            pass
        inv = (getattr(self.engine, "eqfiles", None) and self.engine.eqfiles.data.get("inventory")) or {}
        inv_time = inv.get("mtime") if inv and not inv.get("error") else None
        out = []
        for q in self.checklists:
            rows = []
            by_ach = ach.get((q.get("name") or "").lower().strip()) is True
            for st in q.get("steps", []):
                a = st.get("auto") or {}
                d = steps.get((q["id"], st["id"]))
                if not d and (by_ach or (a.get("type") == "loot" and a.get("item")
                                         and norm_item(a["item"]).lower() in owned)):
                    d = {"ts": None, "manual": False, "via": "achievements" if by_ach else "inventory"}
                rows.append({"id": st["id"], "title": st.get("title", ""), "detail": st.get("detail", ""), "group": st.get("group", ""),
                             "links": st.get("links") or [],
                             "auto": {k: v for k, v in a.items() if not k.startswith("_")},
                             "done": bool(d), "ts": d["ts"] if d else None, "manual": d["manual"] if d else False,
                             "via": d.get("via") if d else None,
                             "faction": factions.get(a.get("faction")) if a.get("faction") else None})
            # A "loot this item" step ticked from the log only counts while you still have the item, or once
            # you're past it in the quest (a later step is done: you probably handed it in).
            for i, (st, row) in enumerate(zip(q.get("steps", []), rows)):
                a = st.get("auto") or {}
                if a.get("type") != "loot" or not a.get("item") or not row["done"] or row["manual"] \
                        or row["via"] in ("achievements", "inventory"):
                    continue
                if any(r["done"] and (st2.get("auto") or {}).get("type") != "loot"
                       for st2, r in zip(q.get("steps", [])[i + 1:], rows[i + 1:])):
                    continue   # a later turn-in / kill / say is done: you've moved on with it
                item = norm_item(a["item"]).lower()
                if item in owned:
                    continue
                got = max(row["ts"] or 0, last_loot.get(item, 0))
                why = None
                left = [(t, r) for t, r in gone.get(item, ()) if t >= got]
                if left:
                    why = left[-1][1]
                elif inv_time and inv_time > got + 5:
                    why = "not in your last inventory export"
                if why:
                    row.update(done=False, gone=why, gone_ts=left[-1][0] if left else inv_time, looted_ts=got)
            out.append({"id": q["id"], "name": q.get("name", q["id"]), "summary": q.get("summary", ""),
                        "reward": q.get("reward", ""), "source": q.get("source", ""), "builtin": q.get("builtin", False),
                        "steps": rows, "done": sum(1 for r in rows if r["done"]), "total": len(rows),
                        "complete_by": "achievements" if by_ach else None})
        return {"quests": out}

    # ---- history -------------------------------------------------------------
    def backfill(self, qid):
        """Tick steps of a newly tracked quest from what Lorekeeper has already recorded."""
        con = self.engine.db
        loot = [(norm_thing(i), ts) for i, ts in con.execute("SELECT item, MIN(ts) FROM loot WHERE looter='You' GROUP BY item")]
        kills = list(con.execute("SELECT mob, MIN(ts) FROM kills GROUP BY mob"))
        says = list(con.execute("SELECT text, ts FROM says ORDER BY ts"))
        trades = list(con.execute("SELECT npc, items, ts FROM trades ORDER BY ts"))
        n = 0
        for q in self.checklists:
            if q["id"] != qid:
                continue
            for st in q.get("steps", []):
                a = st.get("auto") or {}
                t, ts = a.get("type"), None
                if t == "loot" and a.get("item"):
                    want = norm_thing(a["item"])
                    ts = min((t2 for i, t2 in loot if i == want), default=None)
                elif t == "kill" and a.get("mob"):
                    ts = min((t2 for m, t2 in kills if name_match(a["mob"], m)), default=None)
                elif t == "say" and a.get("text"):
                    w = a["text"].lower().strip(" .!?")
                    ts = next((t2 for txt, t2 in says if w in txt.lower()), None)
                if ts:
                    self._step_done(qid, st["id"], ts)
                    n += 1
            done = {(qid, st) for st, in con.execute("SELECT step FROM q_steps WHERE quest=?", (qid,))}
            for npc, items, ts in trades:
                for q2, sid in self.match_turnins(npc, json.loads(items or "{}"), only_quest=qid, done=done):
                    self._step_done(q2, sid, ts)
                    done.add((q2, sid))
                    n += 1
        con.commit()
        return n

    # ---- manual edits --------------------------------------------------------
    def set_step(self, qid, sid, done):
        db = self.engine.db
        if done:
            db.execute("INSERT OR REPLACE INTO q_steps(quest, step, ts, manual) VALUES (?,?,?,1)", (qid, sid, int(time.time())))
        else:
            db.execute("DELETE FROM q_steps WHERE quest=? AND step=?", (qid, sid))
        db.commit()

    def reset_quest(self, qid):
        self.engine.db.execute("DELETE FROM q_steps WHERE quest=?", (qid,))
        self.engine.db.commit()

    def set_sky_done(self, quest, done):
        """Mark done, or undo. Undo also overrides the achievements / inventory files (a class unlock bought in
        the store shows there as the reward), so the quest stays open until you do it or mark it done again."""
        db = self.engine.db
        if done:
            db.execute("INSERT OR IGNORE INTO q_turnins(ts, off, npc, quest, items, manual) VALUES (?,?,?,?,?,1)",
                       (int(time.time()), -1, "", quest, "{}"))
            db.execute("DELETE FROM q_sky_undone WHERE quest=?", (quest,))
        else:
            db.execute("DELETE FROM q_turnins WHERE quest=?", (quest,))
            db.execute("INSERT OR REPLACE INTO q_sky_undone(quest, ts) VALUES (?, ?)", (quest, int(time.time())))
        db.commit()

    def adjust_item(self, item, delta):
        n = norm_item(item)
        if n not in self.sky_items:
            raise ValueError("not a Plane of Sky quest item")
        db = self.engine.db
        db.execute("INSERT INTO q_adjust(item, delta) VALUES (?, ?) ON CONFLICT(item) DO UPDATE SET delta = delta + excluded.delta",
                   (n, int(delta)))
        db.commit()


# ---------------------------------------------------------------------------
# Importing a quest from the EverQuest Legends wiki
# ---------------------------------------------------------------------------

WIKI_HOSTS = {"eqlwiki.com", "www.eqlwiki.com"}
LINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
FACTION_LEVELS = ("ally", "warmly", "kindly", "amiably", "amiable", "indifferently", "apprehensively", "dubiously",
                  "threateningly", "scowls")


def wiki_title_from_url(url):
    """Accepts https://eqlwiki.com/Page_Name, .../index.php?title=Page_Name, .../wiki/Page_Name or a bare page name."""
    from urllib.parse import urlparse, parse_qs, unquote
    url = (url or "").strip()
    if not url:
        raise ValueError("Paste an eqlwiki.com page address")
    if "://" not in url:
        return url.replace(" ", "_")
    u = urlparse(url)
    if u.hostname not in WIKI_HOSTS:
        raise ValueError("Only eqlwiki.com pages are supported")
    title = parse_qs(u.query).get("title", [None])[0]
    if not title:
        path = unquote(u.path).lstrip("/")
        if path.startswith("wiki/"):
            path = path[5:]
        if path.startswith("index.php"):
            path = ""
        title = path
    if not title:
        raise ValueError("Couldn't find a page name in that address")
    return unquote(title).replace(" ", "_")


def fetch_wiki(title, timeout=20):
    """Return (title, wikitext) for an eqlwiki page, following one redirect."""
    import urllib.request
    from urllib.parse import quote
    for _ in range(2):
        url = "https://eqlwiki.com/index.php?title=" + quote(title, safe="") + "&action=raw"
        req = urllib.request.Request(url, headers={"User-Agent": "Lorekeeper (EverQuest Legends log parser)"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                text = r.read(2_000_000).decode("utf-8", errors="replace")
        except Exception as exc:
            if "404" in str(exc):
                raise ValueError(f"The wiki has no page called {title.replace('_', ' ')}")
            raise ValueError(f"Couldn't reach eqlwiki.com: {exc}")
        m = re.match(r"\s*#REDIRECT\s*\[\[([^\]|#]+)", text, re.I)
        if not m:
            return title.replace("_", " "), text
        title = m.group(1).strip().replace(" ", "_")
    raise ValueError("Too many redirects")


def _plain(s):
    """Wikitext -> readable text (links show their label)."""
    s = re.sub(r"<ref[^>]*>.*?</ref>", "", s, flags=re.S)
    s = re.sub(r"\{\{:?([^}|]+)(\|[^}]*)?\}\}", lambda m: m.group(1) if m.group(0).startswith("{{:") else "", s)
    s = LINK_RE.sub(lambda m: m.group(2) or m.group(1), s)
    s = re.sub(r"<[^>]+>", "", s)
    s = s.replace("'''", "").replace("''", "")
    return re.sub(r"\s+", " ", s).strip()


def _link_pairs(s):
    """[{"text": shown label, "page": wiki page}] for the links in a line (files and categories left out)."""
    out = []
    for m in LINK_RE.finditer(s):
        t = m.group(1).strip()
        if ":" in t.split("/")[0] and t.split(":")[0].lower() in ("file", "image", "category"):
            continue
        label = _plain(m.group(2) or m.group(1))
        if label and not any(o["text"] == label for o in out):
            out.append({"text": label, "page": t})
    return out


def _links(s):
    """Link targets in order, ignoring files/categories."""
    out = []
    for m in LINK_RE.finditer(s):
        t = m.group(1).strip()
        if ":" in t.split("/")[0] and t.split(":")[0].lower() in ("file", "image", "category"):
            continue
        out.append(t)
    return out


def _section(text, names, contains=None):
    """Body of the first == Section == whose title is in names (or, failing that, contains the word
    `contains`, e.g. "High-level Checklist")."""
    heads = list(re.finditer(r"^(=+)\s*(.+?)\s*\1\s*$", text, re.M))
    picks = [i for i, h in enumerate(heads) if _plain(h.group(2)).lower() in names]
    if not picks and contains:
        picks = [i for i, h in enumerate(heads) if contains in _plain(h.group(2)).lower()]
    for i in picks[:1]:
        h = heads[i]
        if True:
            end = len(text)
            for h2 in heads[i + 1:]:
                if len(h2.group(1)) <= len(h.group(1)):
                    end = h2.start()
                    break
            return text[h.end():end]
    return ""


def _infobox(text):
    info = {}
    m = re.search(r"\{\|[^\n]*questTopTable(.*?)\n\|\}", text, re.S)
    if not m:
        return info
    key = None
    for line in m.group(1).splitlines():
        line = line.strip()
        if line.startswith("!"):
            key = _plain(line[1:]).rstrip(":").strip()
        elif line.startswith("|") and not line.startswith("|-") and key:
            info[key] = _plain(line[1:])
            key = None
    return info


def _first_words(s):
    """Plain words at the start of s, up to a link or a separator."""
    s = s.split("[[")[0].strip()
    if not s:
        return ""
    s = re.split(r"\s(?:in|at|for|to|from|and|with|the|a|an|-)\s|[(,.;!]", s + " ")[0]
    return s.strip()


def classify_step(raw):
    """Guess how a checklist line can be detected in the log. Returns an auto dict."""
    text = _plain(raw)
    low = text.lower()
    links = _links(raw)
    # faction requirements: the log only shows changes, so these stay manual with a faction hint
    if re.search(r"\bfaction\b", low):
        fm = re.search(r"faction with \[\[([^\]|]+)", raw, re.I) or re.search(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]\s*faction", raw, re.I)
        level = next((lv for lv in FACTION_LEVELS if re.search(rf"\b{lv}\b", low)), "")
        a = {"type": "manual"}
        if fm:
            a["faction"] = fm.group(1).strip()
        if level:
            a["level"] = level.capitalize()
        return a
    # things you say
    q = re.search(r"\b(?:say|tell|ask)\b[^\"']*[\"“']([^\"”']{3,})[\"”']", text, re.I)
    if q:
        return {"type": "say", "text": q.group(1).strip()}
    # turn-ins
    m = re.match(r"(?:turn in|hand in|give|hand|return|bring|take)\b(.*)", low)
    if m:
        body = raw[len(raw) - len(raw.lstrip()):]
        body = re.sub(r"^\s*(?:turn in|hand in|give|hand|return|bring|take)\s*", "", raw, flags=re.I)
        recv = re.split(r"\(to receive", body, flags=re.I)[0]
        npc, items = None, []
        tm = re.search(r"\bto\s+(\[\[[^\]]+\]\]|[A-Z][\w'`]+(?: [A-Z][\w'`]+)*)", recv)
        if tm and not re.match(r"to (spawn|receive|get)", recv[tm.start():], re.I):
            target = tm.group(1)
            npc = _links(target)[0] if target.startswith("[[") else target
            items = [l for l in _links(recv[:tm.start()])]
        else:
            # "Give [[NPC]] items" or "Give Lord Grimrot [[Item]]"
            if body.strip().startswith("[["):
                npc = _links(body)[0]
                items = _links(recv)[1:]
            else:
                npc = _first_words(body) or None
                items = _links(recv)
            items = [i for i in items if not re.search(r"\bto spawn\b", recv.split(f"[[{i}")[0][-12:], re.I)]
        if npc:
            a = {"type": "turnin", "npc": npc}
            coin = re.search(r"\b\d+\s*(pp|platinum|gold|gp)\b", low)
            spawn_split = re.split(r"\bto spawn\b", recv, flags=re.I)[0]
            items = [i for i in items if i in _links(spawn_split)]
            if coin and not items:
                a["no_items"] = True
            elif items:
                a["items"] = items
            return a
    # kills
    m = re.match(r"(?:kill|murder|slay|defeat)\s+(.*)", text, re.I)
    if m:
        mob = links[0] if raw_after_verb_starts_with_link(raw) else _first_words(m.group(1))
        if mob:
            return {"type": "kill", "mob": mob}
    # loot / obtain an item
    m = re.match(r"(?:loot|obtain|acquire|get|collect|forage|brew/obtain|bake/obtain|craft|buy|purchase)\b", low)
    if m and links:
        return {"type": "loot", "item": links[0]}
    m = re.search(r"\band give (?:him|her|it)\b", low)
    if m and links:
        return {"type": "turnin", "npc": links[0], "items": [l for l in _links(raw[raw.lower().find("and give"):])]}
    m = re.search(r"\b(?:obtain|loot)\s+\[\[([^\]|]+)", raw, re.I)
    if m:
        return {"type": "loot", "item": m.group(1).strip()}
    return {"type": "manual"}


def raw_after_verb_starts_with_link(raw):
    return bool(re.match(r"\s*\w+\s+\[\[", raw))


def _checkbox_span(text):
    """The text between {{CheckboxList}} and its {{End}} for the checklist: the one after a "...Checklist"
    heading, else the longest one with steps in it. None when the page has no such block."""
    spans = []
    for m in re.finditer(r"\{\{\s*CheckboxList\s*\}\}", text, re.I):
        e = re.search(r"\{\{\s*End\s*\}\}", text[m.end():], re.I)
        body = text[m.end(): m.end() + e.start()] if e else text[m.end():]
        before = [h for h in re.finditer(r"^(=+)\s*(.+?)\s*\1\s*$", text[:m.start()], re.M)]
        head = _plain(before[-1].group(2)).lower() if before else ""
        steps = len(re.findall(r"^[:*#]*[*#]", body, re.M))
        if steps:
            spans.append(("checklist" in head, steps, body))
    if not spans:
        return None
    return max(spans, key=lambda x: (x[0], x[1]))[2]


def parse_wiki_quest(title, text, url):
    info = _infobox(text)
    reward_sec = _section(text, {"reward", "rewards"})
    rewards = [m.group(1).strip() for m in re.finditer(r"\{\{:([^}|]+)\}\}", reward_sec)] or _links(reward_sec)
    # list lines: "*", "#", and the ":*" / "::*" indented style some pages use
    bullet = re.compile(r"^([:*#]*[*#][:*#]*)\s*(.*)$")
    heading = re.compile(r"^(=+)\s*(.+?)\s*\1\s*$")
    # Many pages wrap the checklist in {{CheckboxList}} ... {{End}}, and some spread it over several sections
    # ("== Checklist ==", then "== Making the Hardened Mixture ==", ... up to {{End}}): read the whole span.
    body = _checkbox_span(text)
    if body is None:
        body = _section(text, {"checklist"}, contains="checklist")
    source_kind = "checklist"
    if not any(bullet.match(l.strip()) for l in body.splitlines()):
        body = _section(text, {"walkthrough", "steps", "quest steps", "short walkthrough"}, contains="walkthrough")
        source_kind = "walkthrough"
    items = []  # (depth, raw)
    for line in body.splitlines():
        h = heading.match(line.strip())
        if h:   # a section heading inside the checklist: a group for the steps under it
            items.append((0, _plain(h.group(2))))
            continue
        m = bullet.match(line.strip())
        if m and m.group(2).strip():
            items.append((len(m.group(1)), m.group(2).strip()))
    steps = []
    groups = {}   # depth -> label of the open group at that depth
    for i, (depth, raw) in enumerate(items):
        for d in [d for d in groups if d >= depth]:
            del groups[d]
        if depth == 0:
            groups[0] = raw
            continue
        has_children = i + 1 < len(items) and items[i + 1][0] > depth
        text_ = _plain(re.split(r"<br\s*/?>", raw)[0])
        # a heading line ("Renux", "[[Cazic Quill]]") opens a group; a real step with sub-points keeps them as notes
        head = raw.strip()
        # ("Swirling Sphere of Color + Shiny Tin Bowl = Refined Mithril Blade": a recipe line heading its steps)
        if has_children and (head.startswith("'''") or text_.endswith(":") or len(text_.split()) <= 6
                             or (" = " in text_ and classify_step(head)["type"] == "manual")):
            groups[depth] = text_.rstrip(":").lstrip("*").strip()
            continue
        parent_step = steps and steps[-1].get("_depth", 0) < depth and steps[-1].get("_kids")
        own = classify_step(re.split(r"<br\s*/?>", raw)[0])
        if parent_step and own["type"] == "manual" and not re.match(r"\s*(?:\[\[|give|kill|slay|loot|hail|say|ask|talk|speak|find|forage|combine|track)", _plain(raw), re.I):
            steps[-1]["detail"] = (steps[-1]["detail"] + " " + _plain(raw)).strip()
            steps[-1]["links"] = steps[-1].get("links", []) + [l for l in _link_pairs(raw)
                                                                if l["text"] not in {x["text"] for x in steps[-1].get("links", [])}]
            continue
        detail = ""
        extra = re.split(r"<br\s*/?>", raw, maxsplit=1)
        if len(extra) > 1:
            detail = _plain(extra[1])
        rm = re.search(r"\(to (receive|loot) ([^)]+)\)", text_, re.I)
        if rm:
            detail = ((f"Gives {rm.group(2)}." if rm.group(1).lower() == "receive" else f"Drops {rm.group(2)}.")
                      + (" " + detail if detail else ""))
        group = " › ".join(groups[d] for d in sorted(groups) if d < depth)
        auto = classify_step(extra[0])
        # "[[Item]] from [[Zone]]" under "Forage the following…": foraging that item
        if auto["type"] == "manual" and raw.lstrip().startswith("[[") and any(
                "forag" in (groups.get(d) or "").lower() for d in groups) | ("forag" in (steps[-1]["title"].lower() if steps and steps[-1].get("_kids") else "")):
            auto = {"type": "loot", "item": _links(raw)[0]}
        steps.append({"id": f"s{len(steps) + 1}", "group": group, "title": text_,
                      "detail": detail, "auto": auto, "links": _link_pairs(raw),
                      "_depth": depth, "_kids": has_children})
    for st in steps:
        st.pop("_depth", None)
        st.pop("_kids", None)
    # the walkthrough often names the phrase to say even when the checklist doesn't
    if source_kind == "checklist":
        for m in re.finditer(r"(?:tell|say)[^\"\n]{0,40}\"'*([^\"'\n]{3,80})'*\"", text, re.I):
            phrase = m.group(1).strip()
            if not any(s["auto"].get("text", "").lower() == phrase.lower() for s in steps):
                steps.insert(max(0, len(steps) - 1), {"id": f"s{len(steps) + 1}", "group": "",
                                                       "title": f"Say \"{phrase}\"", "detail": "From the walkthrough.",
                                                       "auto": {"type": "say", "text": phrase}})
    if not steps:
        raise ValueError("That page has no checklist or step list Lorekeeper can read. You can still add steps by hand.")
    summary = " · ".join(f"{k}: {info[k]}" for k in ("Start Zone", "Quest Giver", "Minimum Level", "Classes") if info.get(k))
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return {"id": "wiki-" + slug, "name": title, "summary": summary, "reward": ", ".join(rewards),
            "source": url, "steps": steps, "imported": int(time.time())}
