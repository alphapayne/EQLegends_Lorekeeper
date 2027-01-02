#!/usr/bin/env python3
"""
Lorekeeper - an EverQuest Legends log parser for Linux.

Follows your eqlog_<Character>_<server>.txt file live and serves a local
dashboard (http://127.0.0.1:8765) with detailed damage breakdowns, session
statistics, loot tracking with drop rates, and configurable alerts that use
desktop notifications, sounds and text-to-speech.

Standard library only. Python 3.9+.
"""
import argparse
import csv
import io
import json
import glob
import os
import re
import shlex
import shutil
import sqlite3
import string
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

APP = "Lorekeeper"
VERSION = "1.33.0-beta.15"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import quests  # noqa: E402  (lives next to this file)
import spells  # noqa: E402
import eqfiles  # noqa: E402
import itemwiki  # noqa: E402
import gearplan  # noqa: E402
import wikidataset  # noqa: E402
WEB_DIR = os.path.join(HERE, "web")
IS_WIN = os.name == "nt"

# Where Lorekeeper lives online: releases (and the update feed) on GitHub, tips on Ko-fi.
REPO = "alphapayne/EQLegends_Lorekeeper"
PROJECT_URL = f"https://github.com/{REPO}"
RELEASES_URL = os.environ.get("LOREKEEPER_RELEASES_URL") or f"{PROJECT_URL}/releases"   # (override: testing)
UPDATE_FEED = f"{RELEASES_URL}/latest/download/latest.json"   # newest official release (never a beta)
RELEASES_API = os.environ.get("LOREKEEPER_RELEASES_API") or f"https://api.github.com/repos/{REPO}/releases"
DOWNLOAD_PREFIX = f"{RELEASES_URL}/download/"   # update downloads must come from here
SUPPORT_URL = "https://ko-fi.com/cazimira"
if IS_WIN:
    CONFIG_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "Lorekeeper")
    DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Lorekeeper")
else:
    CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "lorekeeper")
    DATA_DIR = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "lorekeeper")
# Windows: don't flash console windows for helper programs (PowerShell, pip, Piper)
NOWIN = {"creationflags": 0x08000000} if IS_WIN else {}  # CREATE_NO_WINDOW
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
VOICES_DIR = os.path.join(DATA_DIR, "voices")
PIPER_DIR = os.path.join(DATA_DIR, "piper-bin")       # 2023 standalone build (fallback)
PIPER_VENV = os.path.join(DATA_DIR, "piper-venv")     # current Piper from PyPI (preferred)
PIPER_RELEASE = "https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_linux_{arch}.tar.gz"
PIPER_RELEASE_WIN = "https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_windows_amd64.zip"
VENV_BIN = "Scripts" if IS_WIN else "bin"
EXE = ".exe" if IS_WIN else ""
PIPER_VOICE_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/{lang}/{locale}/{speaker}/{quality}/{name}{ext}"

JUDGE_DELAY = 20   # seconds after a fight ends before checking whether you took part (XP and loot come after the kill)
FIGHT_IDLE_SECONDS = 30      # a fight closes after this long without activity
FADE_GROUP_SECONDS = 4       # fade warnings due within this many seconds of each other are announced together
RECAST_HOLD = 5              # backstop: hold a re-cast spell's fade warnings at most this long (normally ends when it lands)
PET_FORGET = 600             # stop pet alerts if the pet hasn't been seen for 10 minutes
COMBAT_WINDOW = 6            # you count as "in combat" for this long after you attack or are attacked
XP_ATTRIBUTION_WINDOW = 4    # seconds after a kill in which XP is credited to it

# --------------------------------------------------------------------------
# Line patterns (EverQuest Legends log formats)
# --------------------------------------------------------------------------

LINE_RE = re.compile(r"^\[\w{3} (\w{3}) +(\d{1,2}) (\d\d):(\d\d):(\d\d) (\d{4})\] (.*?)\s*$")
MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}

_VERBS_SINGULAR = ["backstab", "bash", "bite", "cleave", "claw", "crush", "frenzy on", "hit", "kick",
                   "maul", "pierce", "punch", "reave", "shoot", "slash", "slice", "smash", "smite",
                   "sting", "strike", "gore", "rend", "slam"]
_PLURAL = {"bash": "bashes", "crush": "crushes", "frenzy on": "frenzies on", "punch": "punches",
           "slash": "slashes", "smash": "smashes"}
VERB_NORMAL = {}
for _v in _VERBS_SINGULAR:
    VERB_NORMAL[_v] = _v
    VERB_NORMAL[_PLURAL.get(_v, _v + "s")] = _v
_VERB_ALT = "|".join(sorted((re.escape(v) for v in VERB_NORMAL), key=len, reverse=True))
_MISS_ALT = "|".join(sorted((re.escape(v) for v in _VERBS_SINGULAR), key=len, reverse=True))
_DMG_TAIL = r"for (\d+) points? of ((?:[A-Za-z-]+ )?damage)"

P_DAMAGE = re.compile(rf"^(.+?) ({_VERB_ALT}) (.+?) {_DMG_TAIL}(?: by ([^.]+?))?\.(?: \(([^)]+)\))?$")
P_MISS = re.compile(rf"^(.+?) (?:try|tries) to ({_MISS_ALT}) (.+?), but (.+?)!(?: \(([^)]+)\))?$")
P_YOUR_DS = re.compile(rf"^(.+?) (?:is|are) (.+?) by YOUR (.+?) {_DMG_TAIL}[.!](?: \(([^)]+)\))?$")
P_OTHER_DS = re.compile(rf"^(.+?) (?:is|are) (.+?) by (.+?)(?:'s|`s) (.+?) {_DMG_TAIL}[.!](?: \(([^)]+)\))?$")
P_YOUR_DOT = re.compile(r"^(.+?) (?:has|have) taken (\d+) damage from your (.+?)\.(?: \(([^)]+)\))?$")
P_OTHER_DOT = re.compile(r"^(.+?) (?:has|have) taken (\d+) damage from (.+?) by (.+?)\.(?: \(([^)]+)\))?$")
P_ORPHAN_DOT = re.compile(r"^(.+?) (?:has|have) taken (\d+) damage from (.+?)\.(?: \(([^)]+)\))?$")
P_HEAL = re.compile(r"^(.+?) healed (.+?)( over time)? for (\d+)(?: \((\d+)\))? hit points?(?: by (.+?))?\.(?: \(([^)]+)\))?$")
P_YOU_SLAIN = re.compile(r"^You have slain (.+)!$")
P_SLAIN_BY = re.compile(r"^(.+?) (?:has|have) been slain by (.+)!$")
P_DIED = re.compile(r"^(.+) died\.$")
P_XP = re.compile(r"^You gain (party )?experience(?: \(with a bonus\))?!(?: \(([\d.]+)%\))?$")
P_LEVEL = re.compile(r"^You have gained a level! Welcome to level (\d+)!$")
P_ZONE = re.compile(r"^You have entered (.+)\.$")
P_LOOT = re.compile(r"^--(.+?) (?:have|has) looted (.+?)(?: from (.+?))?\.--$")
P_LOOT_RESULT = re.compile(r"^You looted (.+?) from (.+?) (?:(and sold it for (.+?))|(and stored it in (.+?))|(to create (.+?)))\.?$")
P_COIN_CORPSE = re.compile(r"^You receive (.+?) from the corpse\.$")
P_COIN_SPLIT = re.compile(r"^You receive (.+?) as your split\.$")
P_MERCHANT = re.compile(r"^You receive (.+?) from (.+?) for the (.+?)\(s\)\.$")
P_TELL = re.compile(r"^(.+?) tells you, '(.*)'$")
P_RESISTED = re.compile(r"^(.+?) resisted your (.+?)!$")
P_YOU_RESIST = re.compile(r"^You resist (.+?)(?:'s|`s) (.+?)!$")
P_INTERRUPTED = re.compile(r"^Your (.+?) spell is interrupted\.$")
P_CAST = re.compile(r"^You begin (?:casting|singing) (.+?)\.$")
P_DS_ABSORB = re.compile(r"^(.+?)(?:'s|`s) magical skin absorbs the damage of YOUR (.+?)\.$")
P_NONMELEE_YOU = re.compile(r"^You were hit by non-melee for (\d+) damage\.$")
P_DOT_BY = re.compile(r"^(.+?) (?:has|have) taken (\d+) damage by (.+?)\.$")
P_FACTION = re.compile(r"^Your faction standing with (.+?) has been adjusted by (-?\d+)\.$")
P_FACTION_MAX = re.compile(r"^Your faction standing with (.+?) could not possibly get any (better|worse)\.$")
P_COIN_FROM = re.compile(r"^You receive (.+?) from (.+?)\.$")
P_COIN_ITEM = re.compile(r"^You received (.+?) from that item\.$")
P_PURCHASE = re.compile(r"^You purchased ([\d,]+) (.+?) from (.+?) for (.+?)\.$")
P_SKILL = re.compile(r"^You have become better at (.+?)! \((\d+)\)$")
P_AA = re.compile(r"^You have gained (an|\d+) ability point(?:\(s\)|s)?!\s+You now have (\d+) ability point")
P_OFFER = re.compile(r"^You offered ([\d,]+) (.+?) to (.+?)\.$")
P_TRADE_DONE = re.compile(r"^You complete the trade with (.+?)\.$")
P_TRADE_CANCEL = re.compile(r"^(?:You have|.+? has) cancelled the trade\.$")
P_REJECT = re.compile(r"^(.+?) says, 'I have no need for this, .+?\. You can have it back\.'$")
P_DESTROYED = re.compile(r"^You successfully destroyed ([\d,]+) (.+?)\.$")
P_OUTPUTFILE = re.compile(r"^Outputfile Complete:\s+(.+-Inventory\.txt)\s*$")
P_SAY = re.compile(r"^You say, '(.*)'$")
P_CHAT = re.compile(r"^.+? (?:tells|says|shouts|auctions)\b[^']*, '")
P_SPEAKER = re.compile(r"^(.+?) (?:tells|says|shouts|auctions)\b")
# every kind of chat line: says/tells/shouts/auctions/whispers, yours ("You say to your guild", "You tell your
# party", "You told Bob") and others' ("Bob told you", "Bob tells the guild", "Brisa says, in Elvish, '...'")
P_ANY_CHAT = re.compile(r"^(.+?) (say|says|tell|tells|told|shout|shouts|auction|auctions|whisper|whispers)\b([^']*), '")
CRAWL_DONE = "You have completed the Dungeon Crawl and earned reward loot!"
# /pet leader -> "Petname says, 'My leader is Owner.'" (wording as in EverQuest; a few variants accepted)
P_PET_LEADER = re.compile(r"^(.+?) (?:says|told you), '(?:My leader is|My master is|I serve|I belong to) ([A-Z][A-Za-z`']+)[.!]?'$")
# replies a pet only gives to its own master
P_PET_MASTER = re.compile(r"^(.+?) (?:says|told you), '(?:Following you, Master|Sorry, Master|Guarding with my life|Attacking .+ Master|"
                          r"(?:Now|No longer) taunting attackers, Master|Changing position, Master|At your service|"
                          r"I am unable to wake .+,? Master|Now (?:greater )?holding,? [Mm]aster|Now regrouping,? [Mm]aster|"
                          r"No longer holding,? [Mm]aster)[^']*'$")
P_GROUP_JOIN = re.compile(r"^([A-Z][a-z]+) (?:has|have) joined the group\.$")
P_GROUP_LEAVE = re.compile(r"^([A-Z][a-z]+|Your group) (?:has|have) (?:left the group|been removed from the group|"
                           r"been disbanded)\.$")
P_FORAGED = re.compile(r"^You have scrounged up (?:an? |some )?(.+?)\.$", re.I)
P_HAS_BEEN_CHARMED = re.compile(r"^(.+?) has been charmed\.$")
P_OTHER_CAST = re.compile(r"^(.+?) begins (?:casting|singing) (.+?)\.$")
P_CC_LANDED = re.compile(r"^(.+?) (?:has been|is) (mesmerized|enthralled|entranced|dazzled|charmed)\.$")
P_AWAKENED = re.compile(r"^(.+?) has been awakened by (.+?)\.$")
P_WORN_OFF = re.compile(r"^Your (.+?) spell has worn off of (.+?)\.$")
P_COIN_PART = re.compile(r"(\d+) (platinum|gold|silver|copper)")
P_QTY = re.compile(r"^(?:(a|an)|(?:a stack of )?([\d,]+)) (.+)$")
P_PET = re.compile(r"^(.+?)(?:'s|`s) (pet|warder|familiar|companion)$")
P_NPC_PET = re.compile(r"^(.+?) pet$", re.I)   # EQ Legends: "Hoptor Thaggelum pet", "A bok ghoul knight pet"

COIN_VALUE = {"platinum": 1000, "gold": 100, "silver": 10, "copper": 1}
SELF_WORDS = {"you", "yourself"}
REFLEXIVE = {"himself", "herself", "itself", "themselves", "themself"}


def coin_to_copper(text):
    return sum(int(n) * COIN_VALUE[u] for n, u in P_COIN_PART.findall(text or ""))


def split_qty(text):
    m = P_QTY.match(text.strip())
    if not m:
        return 1, text.strip()
    if m.group(1):
        return 1, m.group(3)
    return int(m.group(2).replace(",", "")), m.group(3)


def pet_label(raw):
    """How a pet is named in its owner's breakdown: "Kabanab", or "Bob's pet" for an unnamed one."""
    n = norm_name(raw)
    return re.sub(r"^your ", "Your ", n.replace("`s ", "'s "), flags=re.I)


def norm_name(name):
    """Normalise capitalisation of mob names that start a sentence ("A rat" -> "a rat")."""
    name = name.strip()
    if name.startswith("A ") or name.startswith("An "):
        name = name[0].lower() + name[1:]
    if name.endswith("'s corpse") or name.endswith("`s corpse"):
        name = name[:-9]
    return name


class NameDict(dict):
    """A dict of mob names that ignores the case of the first letter: the log writes "skeletal guardian" mid-
    sentence but "Skeletal guardian told you…" at the start of one, and both are the same mob."""
    @staticmethod
    def _k(name):
        return name[:1].lower() + name[1:] if isinstance(name, str) else name

    def _find(self, name):
        if dict.__contains__(self, name):
            return name
        k = self._k(name)
        for key in self.keys():
            if self._k(key) == k:
                return key
        return None

    def __contains__(self, name):
        return self._find(name) is not None

    def __getitem__(self, name):
        key = self._find(name)
        if key is None:
            raise KeyError(name)
        return dict.__getitem__(self, key)

    def __setitem__(self, name, value):
        key = self._find(name)
        dict.__setitem__(self, name if key is None else key, value)

    def __delitem__(self, name):
        key = self._find(name)
        if key is None:
            raise KeyError(name)
        dict.__delitem__(self, key)

    def get(self, name, default=None):
        key = self._find(name)
        return default if key is None else dict.__getitem__(self, key)

    def pop(self, name, *default):
        key = self._find(name)
        if key is None:
            if default:
                return default[0]
            raise KeyError(name)
        return dict.pop(self, key)

    def setdefault(self, name, value=None):
        key = self._find(name)
        if key is None:
            dict.__setitem__(self, name, value)
            return value
        return dict.__getitem__(self, key)


def looks_npc(name):
    """Player names are one word; anything with a space is a mob ("a rock golem", "Coercer T`vala"),
    apart from "Name`s warder"-style pet names."""
    if name.startswith(("a ", "an ", "the ")):
        return True
    m = P_PET.match(name)
    return " " in name and not (m and " " not in m.group(1))


# --------------------------------------------------------------------------
# Statistics containers
# --------------------------------------------------------------------------

class Stat:
    __slots__ = ("kind", "hits", "total", "min", "max", "crits", "crit_total", "misses",
                 "avoids", "flags", "overheal", "min2", "max2")

    def __init__(self, kind):
        self.kind = kind
        self.hits = self.total = self.crits = self.crit_total = self.misses = self.overheal = 0
        self.min = None
        self.max = 0
        self.min2 = None   # second-lowest and second-highest hit: what min and max become if one hit is taken
        self.max2 = 0      # out (a killing blow, see without())
        self.avoids = {}
        self.flags = {}

    def hit(self, amount, flags=None, overheal=0):
        self.hits += 1
        self.total += amount
        self.overheal += overheal
        if self.min is None or amount < self.min:
            self.min2, self.min = self.min, amount
        elif self.min2 is None or amount < self.min2:
            self.min2 = amount
        if amount > self.max:
            self.max2, self.max = self.max, amount
        elif amount > self.max2:
            self.max2 = amount
        if flags:
            self.flags[flags] = self.flags.get(flags, 0) + 1
            if "Critical" in flags or "Crippling" in flags or "Deadly" in flags or "Finishing" in flags:
                self.crits += 1
                self.crit_total += amount

    @staticmethod
    def _is_crit(flags):
        return bool(flags) and ("Critical" in flags or "Crippling" in flags or "Deadly" in flags or "Finishing" in flags)

    def without(self, amount, flags=None):
        """A copy with one hit taken out (a killing blow, which EverQuest Legends cuts to the HP the mob had left)."""
        c = Stat(self.kind)
        for k in ("hits", "total", "crits", "crit_total", "misses", "overheal", "min", "max", "min2", "max2"):
            setattr(c, k, getattr(self, k))
        c.avoids, c.flags = dict(self.avoids), dict(self.flags)
        if c.hits <= 0:
            return c
        c.hits -= 1
        c.total -= amount
        if flags:
            c.flags[flags] = c.flags.get(flags, 0) - 1
            if c.flags[flags] <= 0:
                del c.flags[flags]
            if self._is_crit(flags):
                c.crits -= 1
                c.crit_total -= amount
        if c.hits == 0:
            c.min, c.max = None, 0
        else:
            if amount == c.min:
                c.min = c.min2 if c.min2 is not None else c.min
            if amount == c.max:
                c.max = c.max2 or c.max
        c.min2, c.max2 = None, 0   # only one hit per fight is ever taken out
        return c

    def miss(self, outcome):
        self.misses += 1
        self.avoids[outcome] = self.avoids.get(outcome, 0) + 1

    def merge(self, o):
        self.hits += o.hits
        self.total += o.total
        self.crits += o.crits
        self.crit_total += o.crit_total
        self.misses += o.misses
        self.overheal += o.overheal
        lows = sorted(v for v in (self.min, self.min2, o.min, o.min2) if v is not None)
        highs = sorted((v for v in (self.max, self.max2, o.max, o.max2) if v), reverse=True)
        self.min, self.min2 = (lows + [None, None])[:2]
        self.max, self.max2 = (highs + [0, 0])[:2]
        for k, v in o.avoids.items():
            self.avoids[k] = self.avoids.get(k, 0) + v
        for k, v in o.flags.items():
            self.flags[k] = self.flags.get(k, 0) + v

    def to_json(self, name, grand_total, seconds):
        attempts = self.hits + self.misses
        normal = self.hits - self.crits
        return {
            "name": name, "kind": self.kind, "hits": self.hits, "misses": self.misses,
            "attempts": attempts,
            "acc": round(100.0 * self.hits / attempts, 1) if attempts else None,
            "total": self.total,
            "pct": round(100.0 * self.total / grand_total, 1) if grand_total else 0,
            "avg": round(self.total / self.hits, 1) if self.hits else 0,
            "min": self.min or 0, "max": self.max,
            "crits": self.crits,
            # damage shields can't crit: no crit rate for them
            "critpct": None if self.kind == "ds" else round(100.0 * self.crits / self.hits, 1) if self.hits else 0,
            "avgcrit": round(self.crit_total / self.crits, 1) if self.crits else 0,
            "avgnorm": round((self.total - self.crit_total) / normal, 1) if normal else 0,
            "dps": round(self.total / seconds, 1) if seconds else 0,
            "overheal": self.overheal,
            "avoids": self.avoids, "flags": self.flags,
        }


# When True, every damage number (totals, DPS, average, min/max hit, crits, the DPS graph) leaves out killing
# blows. EverQuest Legends cuts a killing blow to the HP the mob had left, so those hits read low. Set from
# the "skip_killing_blows" setting.
SKIP_KB = False
LATE_LOOT_WINDOW = 600   # Live: loot from a previous fight's corpse, up to 10 minutes after it died
KB_WINDOW = 2   # seconds between the last hit and the death line for that hit to count as the killing blow


class Fight:
    def __init__(self, fid, enemy, ts, zone):
        self.id = fid
        self.enemy = enemy
        self.zone = zone
        self.start = ts
        self.last = ts
        self.closed = False
        self.killed = False
        self.killer = None
        self.xp = 0.0
        self.enc = 0
        self.out = defaultdict(dict)        # attacker -> ability -> Stat
        self.inc = defaultdict(dict)        # victim -> (source, ability) -> Stat
        self.heals = defaultdict(dict)      # healer -> (target, spell) -> Stat
        self.hostile_healers = set()        # healers seen on the enemy side (a mob healing itself or its friends)
        self.timeline = defaultdict(lambda: defaultdict(int))  # attacker -> ts -> dmg
        self.timeline_in = defaultdict(int)
        self.active = defaultdict(set)      # attacker -> set of seconds with damage
        self.pet_active = defaultdict(set)  # owner -> seconds their pet did damage
        self.pet_names = defaultdict(set)   # owner -> names of the pets whose damage is credited to them
        self.loot = []                      # loot entries taken from this mob's corpse
        self.coin = 0                       # coin (copper) you got from its corpse
        self.hidden = None                  # "marked" / "auto" once it's taken out as not your fight
        self.last_hit = None                # (attacker, ability, amount, flags, ts): the latest hit on the enemy
        self.kb = None                      # the killing blow, the same shape, once the enemy dies

    def view_out(self):
        """Damage dealt, as it's shown: without the killing blow when that setting is on."""
        if not SKIP_KB or not self.kb:
            return self.out
        src, ability, amount, flags, _ts = self.kb
        abil = self.out.get(src)
        st = abil.get(ability) if abil else None
        if st is None or st.hits <= 0:
            return self.out
        out = dict(self.out)
        out[src] = dict(abil)
        out[src][ability] = st.without(amount, flags)
        return out

    def view_timeline(self):
        if not SKIP_KB or not self.kb:
            return self.timeline
        src, _ability, amount, _flags, ts = self.kb
        series = self.timeline.get(src)
        if not series or ts not in series:
            return self.timeline
        tl = dict(self.timeline)
        tl[src] = dict(series)
        tl[src][ts] = max(0, tl[src][ts] - amount)
        return tl

    @property
    def duration(self):
        return max(1, self.last - self.start + 1)

    def stat(self, table, key, kind):
        st = table.get(key)
        if st is None:
            st = table[key] = Stat(kind)
        return st

    def dmg_by(self, who):
        return sum(s.total for s in self.view_out().get(who, {}).values())

    def total_out(self):
        return sum(s.total for a in self.view_out().values() for s in a.values())

    def taken_by(self, who):
        return sum(s.total for s in self.inc.get(who, {}).values())

    def brief(self):
        you = self.dmg_by("You")
        total = self.total_out()
        return {
            "id": self.id, "enemy": self.enemy, "zone": self.zone, "start": self.start,
            "duration": self.duration, "killed": self.killed, "active": not self.closed,
            "you": you, "you_dps": round(you / self.duration, 1), "total": total,
            "total_dps": round(total / self.duration, 1), "taken": self.taken_by("You"),
            "xp": round(self.xp, 3), "enc": self.enc,
            "kb": {"by": self.kb[0], "ability": self.kb[1], "amount": self.kb[2]} if self.kb else None,
        }


def you_row_abilities(fights):
    merged = {}
    for f in fights:
        for name, st in f.view_out().get("You", {}).items():
            merged.setdefault(name, Stat(st.kind)).merge(st)
    return [st.to_json(n, 1, 1) for n, st in merged.items()]


def mob_table(kills):
    """Kills grouped by mob: count, average time to kill, your average damage, XP."""
    mobs = {}
    for k in kills:
        d = mobs.setdefault(k["mob"], {"mob": k["mob"], "count": 0, "ttk": 0, "ttk_n": 0, "you": 0, "xp": 0.0, "you_kills": 0})
        d["count"] += 1
        if k["ttk"]:
            d["ttk"] += k["ttk"]
            d["ttk_n"] += 1
        f = k.get("fight")
        d["you"] += f.dmg_by("You") if f is not None else k["you"]   # (honours "leave out killing blows")
        d["xp"] += k["xp"]
        if k["killer"] == "You":
            d["you_kills"] += 1
    rows = [{"mob": d["mob"], "count": d["count"],
             "avg_ttk": round(d["ttk"] / d["ttk_n"], 1) if d["ttk_n"] else None,
             "avg_you": round(d["you"] / d["count"]) if d["count"] else 0,
             "avg_xp": round(d["xp"] / d["count"], 3) if d["count"] else 0,
             "xp": round(d["xp"], 3), "you_kills": d["you_kills"]} for d in mobs.values()]
    rows.sort(key=lambda r: -r["count"])
    return rows


def union_seconds(intervals):
    total = 0
    cur_s = cur_e = None
    for s, e in sorted(intervals):
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        total += cur_e - cur_s
    return total


def encounter_title(fights):
    names = []
    for f in sorted(fights, key=lambda f: f.start):
        if f.enemy not in names:
            names.append(f.enemy)
    if not names:
        return ""
    if len(names) <= 3:
        return ", ".join(names)
    return f"{names[0]}, {names[1]} + {len(names) - 2} more"


def crit_pct(stats):
    """Crit rate over the hits that can crit: damage shield hits never crit, so they're left out."""
    hits = sum(st.hits for st in stats if st.kind != "ds")
    crits = sum(st.crits for st in stats if st.kind != "ds")
    return round(100.0 * crits / hits, 1) if hits else 0


def breakdown(fights, include_timeline=True):
    """Merge one or more fights into a full damage/healing breakdown."""
    if not fights:
        return None
    combat = max(1, union_seconds([(f.start, f.last + 1) for f in fights]))
    out = {}
    secs = defaultdict(set)
    pet_secs, pet_names = defaultdict(set), defaultdict(set)
    inc = {}
    heals = {}
    hostile_healers = set()
    tl = defaultdict(lambda: defaultdict(int))
    tl_in = defaultdict(int)
    for f in fights:
        for att, abil in f.view_out().items():
            dst = out.setdefault(att, {})
            for name, st in abil.items():
                dst.setdefault(name, Stat(st.kind)).merge(st)
            secs[att] |= f.active[att]
        for owner, ss in f.pet_active.items():
            pet_secs[owner] |= ss
        for owner, names in f.pet_names.items():
            pet_names[owner] |= names
        for victim, abil in f.inc.items():
            dst = inc.setdefault(victim, {})
            for key, st in abil.items():
                dst.setdefault(key, Stat(st.kind)).merge(st)
        for healer, abil in f.heals.items():
            dst = heals.setdefault(healer, {})
            for key, st in abil.items():
                dst.setdefault(key, Stat(st.kind)).merge(st)
        hostile_healers |= getattr(f, "hostile_healers", set())
        if include_timeline:
            for att, series in f.view_timeline().items():
                for t, v in series.items():
                    tl[att][t] += v
            for t, v in f.timeline_in.items():
                tl_in[t] += v

    grand = sum(s.total for a in out.values() for s in a.values())
    combatants = []
    for att, abil in out.items():
        total = sum(s.total for s in abil.values())
        merged = Stat("all")
        for s in abil.values():
            merged.merge(s)
        active = max(1, len(secs[att]))
        by_kind = defaultdict(int)
        for s in abil.values():
            by_kind[s.kind] += s.total
        pet_total = sum(s.total for n, s in abil.items() if n.startswith("Pet: "))   # their pet's share
        pet = None
        if pet_total or any(n.startswith("Pet: ") for n in abil):
            pm = Stat("pet")
            for n, s in abil.items():
                if n.startswith("Pet: "):
                    pm.merge(s)
            p_active = max(1, len(pet_secs[att]))
            pet = {"names": sorted(pet_names[att]), "total": pet_total,
                   "pct": round(100.0 * pet_total / total, 1) if total else 0,
                   "dps": round(pet_total / combat, 1), "sdps": round(pet_total / p_active, 1), "active": p_active,
                   "hits": pm.hits, "misses": pm.misses,
                   "acc": round(100.0 * pm.hits / (pm.hits + pm.misses), 1) if pm.hits + pm.misses else None,
                   "critpct": crit_pct([s for n, s in abil.items() if n.startswith("Pet: ")]), "max": pm.max,
                   "abilities": sorted((s.to_json(n[5:], pet_total, combat) for n, s in abil.items() if n.startswith("Pet: ")),
                                       key=lambda r: -r["total"])}
        own = total - pet_total
        combatants.append({
            "name": att, "total": total,
            "pct": round(100.0 * total / grand, 1) if grand else 0,
            "dps": round(total / combat, 1), "sdps": round(total / active, 1),
            "pet_total": pet_total, "pet_dps": round(pet_total / combat, 1), "pet": pet,
            "own_abilities": sorted((s.to_json(n, own, combat) for n, s in abil.items() if not n.startswith("Pet: ")),
                                    key=lambda r: -r["total"]),
            "active": active, "hits": merged.hits, "misses": merged.misses,
            "acc": round(100.0 * merged.hits / (merged.hits + merged.misses), 1) if merged.hits + merged.misses else None,
            "crits": merged.crits,
            "critpct": crit_pct(abil.values()),
            "max": merged.max, "by_kind": by_kind,
            "abilities": sorted((s.to_json(n, total, combat) for n, s in abil.items()),
                                key=lambda r: -r["total"]),
        })
    combatants.sort(key=lambda c: -c["total"])

    taken = []
    for victim, abil in inc.items():
        total = sum(s.total for s in abil.values())
        by_src = defaultdict(lambda: {"total": 0, "hits": 0, "max": 0, "misses": 0})
        avoids = defaultdict(int)
        rows = []
        for (src, name), s in abil.items():
            b = by_src[src]
            b["total"] += s.total
            b["hits"] += s.hits
            b["misses"] += s.misses
            b["max"] = max(b["max"], s.max)
            for k, v in s.avoids.items():
                avoids[k] += v
            r = s.to_json(name, total, combat)
            r["source"] = src
            rows.append(r)
        hits = sum(b["hits"] for b in by_src.values())
        misses = sum(b["misses"] for b in by_src.values())
        taken.append({
            "victim": victim, "total": total, "dtps": round(total / combat, 1),
            "hits": hits, "misses": misses,
            "avoid_pct": round(100.0 * misses / (hits + misses), 1) if hits + misses else None,
            "avoids": avoids,
            "sources": sorted(({"source": k, **v} for k, v in by_src.items()), key=lambda r: -r["total"]),
            "abilities": sorted(rows, key=lambda r: -r["total"]),
        })
    taken.sort(key=lambda t: (t["victim"] != "You", -t["total"]))

    healing = []
    foes = {f.enemy for f in fights}
    for healer, abil in heals.items():
        total = sum(s.total for s in abil.values())
        over = sum(s.overheal for s in abil.values())
        by_spell = {}
        by_target = defaultdict(int)
        for (target, spell), s in abil.items():
            by_spell.setdefault(spell, Stat(s.kind)).merge(s)
            by_target[target] += s.total
        # an enemy healer: one of the mobs you fought, one seen healing on their side, or an NPC that only
        # healed mobs. Kept in the list (it's worth knowing), but out of your side's totals and chat reports.
        enemy = healer != "You" and (healer in foes or healer in hostile_healers or
                                     (looks_npc(healer) and all(t in foes or looks_npc(t) for t in by_target)))
        healing.append({
            "healer": healer, "total": total, "overheal": over, "hps": round(total / combat, 1), "enemy": enemy,
            "spells": sorted((s.to_json(n, total, combat) for n, s in by_spell.items()), key=lambda r: -r["total"]),
            "targets": sorted(({"target": k, "total": v} for k, v in by_target.items()), key=lambda r: -r["total"]),
        })
    healing.sort(key=lambda h: (h["enemy"], -h["total"]))   # your side first

    timeline = None
    if include_timeline and tl:
        t0 = min(f.start for f in fights)
        t1 = max(f.last for f in fights)
        span = max(1, t1 - t0 + 1)
        bucket = 1 if span <= 300 else 5 if span <= 1800 else 15 if span <= 7200 else 60
        n = span // bucket + 1
        if n <= 2000:
            top = [c["name"] for c in combatants[:6]]
            series = []
            for att in top:
                arr = [0] * n
                for t, v in tl[att].items():
                    arr[(t - t0) // bucket] += v
                series.append({"name": att, "data": [round(x / bucket, 1) for x in arr]})
            arr = [0] * n
            for t, v in tl_in.items():
                arr[(t - t0) // bucket] += v
            timeline = {"start": t0, "bucket": bucket, "series": series,
                        "incoming": [round(x / bucket, 1) for x in arr]}

    first = min(fights, key=lambda f: f.start)
    enemies = sorted({f.enemy for f in fights})
    return {
        "ids": [f.id for f in fights], "title": encounter_title(fights),
        "mobs": [f.brief() for f in sorted(fights, key=lambda f: f.start)] if len(fights) <= 60 else [],
        "enemies": enemies, "zone": first.zone, "start": first.start,
        "end": max(f.last for f in fights), "duration": combat,
        "active": any(not f.closed for f in fights),
        "killed": sum(1 for f in fights if f.killed), "count": len(fights),
        "total": grand, "dps": round(grand / combat, 1),
        "kb": {"left_out": SKIP_KB, "count": sum(1 for f in fights if f.kb),
               "damage": sum(f.kb[2] for f in fights if f.kb),
               "yours": sum(1 for f in fights if f.kb and f.kb[0] == "You")},
        "combatants": combatants, "taken": taken, "healing": healing, "timeline": timeline,
        "xp": round(sum(f.xp for f in fights), 3),
        "loot": sorted(({k: v for k, v in e.items() if k != "off"} for f in fights for e in f.loot),
                       key=lambda e: e["ts"]),
        "coin": sum(f.coin for f in fights),
    }


# --------------------------------------------------------------------------
# Configuration & alerts
# --------------------------------------------------------------------------

CHARM_SPELLS = ("Charm|Beguile|Cajoling Whispers|Allure|Boltran's Agacerie|Dictate|Charm Animals|"
                "Befriend Animal|Call of Karana|Tunare's Request|Beguile Animals|Beguile Plants|"
                "Dominate Undead|Beguile Undead|Cajole Undead|Thrall of Bones|Enslave Death|"
                "Solon's Bewitching Bravura|Solon's Song of the Sirens|Lure of the Rabbit")
MEZ_SPELLS = ("Mesmerize|Enthrall|Entrance|Dazzle|Glamour of Kintaz|Rapture|Mesmerization|Fascination|"
              "Kelin's Lucid Lullaby|Crission's Pixie Strike|Song of Twilight|Lullaby|Root|Instill|"
              "Immobilize|Paralyzing Earth|Greater Immobilize|Engulfing Roots|Enveloping Roots|Fetter")
ROOT_NAMES = ["Root", "Instill", "Immobilize", "Paralyzing Earth", "Greater Immobilize", "Engulfing Roots",
              "Enveloping Roots", "Fetter"]

# Named spell lists, used in alert patterns as {@name}. Shipped lists match the spells the built-in alerts
# always covered; edit them on the Alerts tab by ticking spells from the Spells tab.
DEFAULT_SPELL_LISTS = {
    "charm": CHARM_SPELLS.split("|"),
    "mez": [n for n in MEZ_SPELLS.split("|") if n not in ROOT_NAMES],
    "root": ROOT_NAMES,
}
LIST_REF = re.compile(r"\{@([A-Za-z0-9_\-]+)\}")


def expand_lists(pattern, lists, regex=True):
    """Turn {@mez} into (?:Mesmerize|Enthrall|...)(?: [IVXL]+)? so a list also matches every rank.
    A plain-text pattern that uses a list becomes a regex with the rest of its text matched literally."""
    def sub(m):
        names = (lists or {}).get(m.group(1))
        if names is None:
            raise ValueError(f"There's no spell list called {{@{m.group(1)}}}")
        if not names:
            return "(?!)"   # an empty list matches nothing
        alts = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
        return f"(?:{alts})(?: [IVXL]+)?"
    if regex:
        return LIST_REF.sub(sub, pattern)
    out, last = [], 0
    for m in LIST_REF.finditer(pattern):
        out.append(re.escape(pattern[last:m.start()]))
        out.append(sub(m))
        last = m.end()
    out.append(re.escape(pattern[last:]))
    return "".join(out)

DEFAULT_ALERTS = [
    {"name": "Groupmate dinged", "enabled": False, "match": "regex",
     "pattern": r"^(?P<who>\w+) tells the (?:group|guild), '(?:.*\W)?(?:ding|dinged|grats me)(?:\W.*)?'$",
     "title": "{who} leveled", "body": "{line}", "sound": "complete", "speak": "{who} leveled", "delay": 0,
     "cooldown": 5},
    {"name": "Tell received", "enabled": True, "match": "regex",
     "pattern": r"^(?P<who>[A-Z][a-z]+) tells you, '(?P<msg>.*)'$",
     "title": "Tell from {who}", "body": "{msg}", "sound": "message", "speak": "", "delay": 0, "cooldown": 0},
    {"name": "You died", "enabled": True, "match": "regex",
     "pattern": r"^You have been slain by (?P<killer>.+)!$",
     "title": "You died", "body": "Slain by {killer}", "sound": "alarm", "speak": "You died", "delay": 0, "cooldown": 5},
    {"name": "Charm broke", "enabled": True, "match": "regex",
     "pattern": r"^Your (?P<spell>{@charm}) spell has worn off of (?P<target>.+)\.$",
     "title": "CHARM BROKE", "body": "{target} is free", "sound": "alarm", "speak": "Charm broke", "delay": 0, "cooldown": 2},
    {"name": "Mez / root broke", "enabled": True, "match": "regex",
     "pattern": r"^Your (?P<spell>{@mez}|{@root}) spell has worn off of (?P<target>.+)\.$",
     "title": "{spell} faded", "body": "{target}", "sound": "warning", "speak": "{spell} faded", "delay": 0, "cooldown": 2},
    {"name": "Invisibility fading", "enabled": True, "match": "text",
     "pattern": "You feel yourself starting to appear.",
     "title": "Invis fading", "body": "", "sound": "warning", "speak": "Invis fading", "delay": 0, "cooldown": 5},
    {"name": "New Ability Point Received!", "enabled": False, "match": "regex",
     "pattern": r"^You have gained (?P<gained>an|\d+) ability point(?:\(s\)|s)?!\s+You now have (?P<total>\d+) ability point",
     "title": "New Ability {gained:Point|Points} Received!", "body": "You have {total} points to spend.",
     "sound": "complete", "speak": "You now have {total} ability points.", "delay": 0, "cooldown": 0},
    {"name": "Level up", "enabled": True, "match": "regex",
     "pattern": r"^You have gained a level! Welcome to level (?P<level>\d+)!$",
     "title": "Ding! Level {level}", "body": "", "sound": "complete", "speak": "Ding! Level {level}", "delay": 0, "cooldown": 0},
    {"name": "Spell resisted", "enabled": False, "match": "regex",
     "pattern": r"^(?P<target>.+?) resisted your (?P<spell>.+?)!$",
     "title": "Resisted", "body": "{spell}", "sound": "bell", "speak": "Resisted", "delay": 0, "cooldown": 1},
    {"name": "Mez broken", "enabled": False, "match": "regex",
     "pattern": r"^(?P<target>.+?) has been awakened by (?P<who>.+?)\.$",
     "title": "Mez broken: {target}", "body": "woken by {who}", "sound": "warning", "speak": "Mez broken", "delay": 0, "cooldown": 2},
    {"name": "Dungeon Crawl complete", "enabled": True, "match": "text",
     "pattern": "You have completed the Dungeon Crawl",
     "title": "Dungeon Crawl complete", "body": "{zone}", "sound": "complete", "speak": "Dungeon crawl complete", "delay": 0, "cooldown": 5},
    {"name": "Any spell faded off target", "enabled": False, "match": "regex",
     "pattern": r"^Your (?P<spell>.+) spell has worn off of (?P<target>.+)\.$",
     "title": "{spell} faded", "body": "{target}", "sound": "bell", "speak": "", "delay": 0, "cooldown": 0},
    {"name": "Group chat", "enabled": False, "match": "regex",
     "pattern": r"^(?P<who>[A-Z][a-z]+) tells the group, '(?P<msg>.*)'$",
     "title": "{who} (group)", "body": "{msg}", "sound": "message", "speak": "", "delay": 0, "cooldown": 0},
    {"name": "Example timer: Mesmerize ending", "enabled": False, "match": "regex",
     "pattern": r"^You begin casting (?P<spell>{@mez})\.$",
     "title": "{spell} ending soon", "body": "Re-mez!", "sound": "warning", "speak": "Re mez", "delay": 20, "cooldown": 0},
]

DEFAULTS_VERSION = 6

DEFAULT_CONFIG = {
    "port": 8765,
    "log_path": "",
    "desktop_notifications": True,
    "desktop_sound": True,
    "text_to_speech": True,
    "browser_sound": False,
    "tts_strip_ranks": True,         # say "Mesmerization faded", not "Mesmerization nine faded"
    "tts_engine": "system",          # system | piper | custom
    "tts_voice": "female1",          # spd-say voice type
    "tts_rate": 0,                   # -100 (slow) .. 100 (fast)
    "sound_volume": 100,             # alert sounds, 0..100 %
    "voice_volume": 100,             # spoken alerts, 0..100 %
    "piper_voice": "en_US-lessac-medium",
    "tts_command": "spd-say -t female1 {text}",
    "merge_pets": True,
    "hide_bystander_fights": True,
    "enemy_names": [],               # names marked with "enemy?" (always counted as enemies)
    "ally_names": [],                # names marked with "ally?" (always counted on your side)   # fights nearby that you, your pet and your group had no part in
    "encounter_gap": 5,
    "defaults_version": DEFAULTS_VERSION,
    "sky_classes": [],
    "pet_idle_alert": True,          # warn when your pet does nothing during a fight
    "pet_idle_seconds": 10,          # repeats every N seconds while the pet stays idle
    "pet_target_alert": False,       # also warn when the pet isn't attacking the mob you are attacking
    "spell_fade_alert": True,        # warn shortly before your spells wear off
    "spell_fade_warn": 10,           # seconds before the expected fade
    # what the voice says; {spell} {target} {count} {seconds}, and {spells} when different spells fade together
    "spell_fade_effects": ["mez", "charm", "root"],   # warn for every spell with these effects (from the wiki)
    "spell_fade_speak_one": "{spell} fading",
    "spell_fade_speak_many": "{spell} fading on {count}",
    "spell_fade_speak_mixed": "{spells} fading",
    "spell_timers": {},              # spell -> {"enabled": bool, "duration": seconds or null (= learned)}
    "spell_learned": {},             # spell -> [median seconds, samples]  (learned from your log)
    "track_items": ["Potential"],    # loot whose name contains any of these is tallied on Session and Runs
    "custom_quests": [],
    "pet_owners": {},
    "group_members": [],             # names seen joining your current group (from the log)
    "loot_watch": [],
    "skip_killing_blows": False,     # leave killing blows out of damage numbers (they're cut to the mob's last HP)
    "update_online": True,           # check GitHub for a newer version
    "update_every_hours": 6,         # how often: 1, 3, 6, 12 or 24 hours (and a minute after starting)
    "update_channel": "stable",      # "stable": official releases only; "beta": test versions too
    "spawn_watch": {},               # {lower name: {"name": shown name}}: alert when this enemy shows up in your log
    "spawn_watch_on": True,          # alert at all (off: the watch list is kept, nothing fires)
    "spawn_watch_repeat": 30,        # seconds between reminders while it's up and you aren't fighting it (0: no reminders)
    "spawn_watch_after_death": 15,   # seconds of quiet after it dies (the end of the kill isn't a new spawn)
    "spawn_watch_fighting_quiet": True,   # no alerts while you, your pet or your group are fighting it
    "spawn_watch_sound": "alarm",
    "spawn_watch_title": "{name} is up",  # the popup; {name} is the enemy
    "spawn_watch_speak": "{name} is up",  # spoken; empty for no speech
    "app_window": True,
    "a11y": {"zoom": 100, "theme": "dark", "cvd": False, "calm": False},   # Settings > Accessibility              # open the dashboard as its own window when a Chromium-type browser exists
    "spell_lists": DEFAULT_SPELL_LISTS,
    "alerts": DEFAULT_ALERTS,
    "alerts_trash": [],              # alerts you deleted, newest first, so they can be restored
}

# Settings each "Reset to defaults" button covers. Learned data (spell durations, pet links, quests, the
# deleted-alerts list) is never reset by these.
RESET_GROUPS = {
    "delivery": ["desktop_notifications", "desktop_sound", "text_to_speech", "browser_sound", "sound_volume",
                 "voice_volume"],
    "voice": ["tts_strip_ranks", "tts_engine", "tts_voice", "tts_rate", "piper_voice", "tts_command"],
    "pet_spell": ["pet_idle_alert", "pet_idle_seconds", "pet_target_alert", "spell_fade_alert", "spell_fade_warn",
                  "spell_fade_speak_one", "spell_fade_speak_many", "spell_fade_speak_mixed", "spell_fade_effects",
                  "spell_timers"],
    "alerts": ["alerts"],
    "spell_lists": ["spell_lists"],
    "options": ["merge_pets", "encounter_gap", "app_window", "hide_bystander_fights", "update_online", "update_channel", "update_every_hours", "skip_killing_blows"],
    "a11y": ["a11y"],
    "loot": ["loot_watch", "track_items"],
    "spawn": ["spawn_watch_on", "spawn_watch_repeat", "spawn_watch_after_death", "spawn_watch_fighting_quiet",
              "spawn_watch_sound", "spawn_watch_title", "spawn_watch_speak"],   # the watch list itself is kept
}
KEEP_ON_RESET_ALL = {"port", "log_path", "defaults_version", "spell_learned", "custom_quests", "pet_owners",
                     "group_members", "alerts_trash", "sky_classes"}
TRASH_MAX = 200


def alert_key(a):
    return (a.get("name") or "", a.get("pattern") or "", a.get("match") or "")


def trash_alerts(cfg, removed):
    """Put deleted alerts at the top of the trash (no duplicates), newest first."""
    if not removed:
        return
    trash = [t for t in cfg.get("alerts_trash", []) if alert_key(t["alert"]) not in {alert_key(a) for a in removed}]
    now = time.time()
    cfg["alerts_trash"] = ([{"alert": json.loads(json.dumps(a)), "deleted": now} for a in removed] + trash)[:TRASH_MAX]

SOUND_FILES = {
    "message": ["message-new-instant.oga", "message.oga"],
    "warning": ["dialog-warning.oga", "bell.oga"],
    "alarm": ["alarm-clock-elapsed.oga", "phone-incoming-call.oga", "dialog-warning.oga"],
    "bell": ["bell.oga", "complete.oga"],
    "complete": ["complete.oga", "bell.oga"],
}
SOUND_DIRS = ["/usr/share/sounds/freedesktop/stereo", "/usr/share/sounds/ocean/stereo",
              "/usr/share/sounds/Oxygen-Sys-Warning.ogg"]


OLD_ALERT_PATTERNS = {  # patterns shipped in earlier versions -> fixed versions
    rf"^Your (?P<spell>(?:{CHARM_SPELLS})(?: [IVXL]+)?) spell has worn off of (?P<target>.+)\.$": "Charm broke",
    rf"^Your (?P<spell>(?:{MEZ_SPELLS})(?: [IVXL]+)?) spell has worn off of (?P<target>.+)\.$": "Mez / root broke",
    r"^You begin casting (?P<spell>Mesmerize|Enthrall)\.$": "Example timer: Mesmerize ending",
    rf"^Your (?P<spell>{CHARM_SPELLS}) spell has worn off of (?P<target>.+)\.$": "Charm broke",
    rf"^Your (?P<spell>{MEZ_SPELLS}) spell has worn off of (?P<target>.+)\.$": "Mez / root broke",
    r"^Your target resisted the (?P<spell>.+) spell\.$": "Spell resisted",
}
RESIST_SAMPLE = "A spite golem resisted your Clumsiness Strike!"   # how EQ Legends words it


def alert_matches(a, line):
    pat = a.get("pattern") or ""
    if a.get("match") == "regex":
        try:
            return re.search(pat, line, 0 if a.get("case") else re.I) is not None
        except re.error:
            return False
    return pat.lower() in line.lower()


def fix_resist_alerts(cfg):
    """Resist alerts written for other EQ wording ("Your target resisted the X spell", "your spell has been
    resisted") never fire on Legends logs. Point them at the real line and turn them on."""
    good = next(a for a in DEFAULT_ALERTS if a["name"] == "Spell resisted")
    changed = False
    for a in cfg.get("alerts", []):
        about_resist = "resist" in (a.get("pattern") or "").lower() or "resist" in (a.get("name") or "").lower()
        if not about_resist or alert_matches(a, RESIST_SAMPLE):
            continue
        if alert_matches(a, "You resist a wan ghoul knight's Ghoul Root!"):
            continue   # a "you resisted their spell" alert, which works fine
        a["match"], a["pattern"] = "regex", good["pattern"]
        a["enabled"] = True
        changed = True
    return changed


def migrate_config(cfg):
    defaults = {a["name"]: a for a in DEFAULT_ALERTS}
    changed = False
    for a in cfg.get("alerts", []):
        fix = OLD_ALERT_PATTERNS.get(a.get("pattern"))
        if fix and fix in defaults:
            a["pattern"] = defaults[fix]["pattern"]
            changed = True
    if cfg.get("defaults_version", 1) < 2:
        names = {a.get("name") for a in cfg.get("alerts", [])}
        if "Dungeon Crawl complete" not in names:
            cfg["alerts"].insert(6, json.loads(json.dumps(defaults["Dungeon Crawl complete"])))
        changed = True
    if cfg.get("defaults_version", 1) < 3:
        if "Mez broken" not in {a.get("name") for a in cfg.get("alerts", [])}:
            cfg["alerts"].insert(4, json.loads(json.dumps(defaults["Mez broken"])))
        if cfg.get("pet_idle_seconds") in (None, 8):
            cfg["pet_idle_seconds"] = 18
        cfg["spell_learned"] = {}   # relearn without mez breaks counted as fades
        changed = True
    if cfg.get("defaults_version", 1) < 4:
        changed |= fix_resist_alerts(cfg)
    if cfg.get("defaults_version", 1) < 5:
        if cfg.get("pet_idle_seconds") in (None, 18):
            cfg["pet_idle_seconds"] = 10
        if cfg.get("spell_fade_warn") in (None, 6):
            cfg["spell_fade_warn"] = 10
        cfg.setdefault("spell_lists", json.loads(json.dumps(DEFAULT_SPELL_LISTS)))
        changed = True
    if cfg.get("defaults_version", 1) < 6:
        # the ability point alert, switched off - unless you already made one of your own
        alerts = cfg.setdefault("alerts", [])
        trashed = {t.get("alert", {}).get("name") for t in cfg.get("alerts_trash", [])}
        mine = any("ability point" in (a.get("pattern") or "").lower() for a in alerts)
        if not mine and "New Ability Point Received!" not in {a.get("name") for a in alerts} | trashed:
            at = next((i for i, a in enumerate(alerts) if a.get("name") == "Level up"), len(alerts))
            alerts.insert(at, json.loads(json.dumps(defaults["New Ability Point Received!"])))
        changed = True
    cfg["defaults_version"] = DEFAULTS_VERSION
    return changed


# Patch notes, newest first. Shown in Settings > Patch notes, and once after an update ("What's new").
CHANGELOG = [
    ("1.33.0-beta.15", "2027-01-02", [
        "[fix] Gear planner: in the Effects table, long \"What it does\" text ran over the From column, and long "
        "entries in What to level up next and Upgrades to chase were cut off at the edge. They wrap onto more "
        "lines now.",
    ]),
    ("1.33.0-beta.14", "2027-01-01", [
        "[fix] Gear planner: its box didn't reach the bottom of the window (it kept a height from before the "
        "window was resized). It now fills the window like the other Character views.",
    ]),
    ("1.33.0-beta.13", "2027-01-01", [
        "[fix] Item pop-ups showed \"Couldn't reach the EverQuest Legends Wiki (Forbidden)\": the wiki's refusal "
        "came back as an HTTP error that the fallback missed. Pop-ups now show the item from the wiki's daily data "
        "whenever the live lookup fails, with the wiki's notes about the item.",
        "[fix] Gear planner: items that can't be upgraded (the wiki notes them, like A Failed Phylactery) aren't "
        "suggested for leveling; they're listed apart as can't be upgraded.",
        "[improved] Gear planner: What to level up next uses the game's item experience (eqlwiki.com/Item_Upgrade_"
        "System): the exp each level takes, what your spare copies give, and how many of your motes or fragments "
        "would cover it (from the Currencies tab; a mote only works below its tier), with +10 to +11 needing "
        "Void-Touched Potential. Rows your motes and spares already cover are marked ready and listed first.",
    ]),
    ("1.33.0-beta.12", "2027-01-01", [
        "[fix] Gear planner: exaltations were suggested onto items the game won't take them on. An exaltation "
        "has to come from an item that shares a slot with the one it goes on (every one in your inventory export "
        "does), and the planner now keeps to that.",
        "[new] Gear planner: Effects. Every effect on your gear and in your exaltation collection, with what it "
        "does (from the spell list), what the planner thinks it's worth, your own value, and a Must have tick "
        "that keeps an item with it in the plan. For builds the planner can't judge by itself, like a worn "
        "effect that boosts the spell you proc with Spellblade.",
        "[new] Gear planner: My damage comes mostly from (Melee, Ranged, Direct damage, DoTs, Lifetaps, Pets, "
        "Procs / Spellblade, Healing): tick what your build relies on and the plan weighs those stats, foci and "
        "effects more.",
        "[improved] Gear planner: lifetap foci and effects (Improved Vampirism, Corruption of Life, anything whose "
        "spell boosts lifetaps) count as lifetap damage, weighed by your lifetaps, Spellblade and Weapon "
        "Affinity; a worn effect that raises spell damage by a percentage counts as a damage focus.",
    ]),
    ("1.33.0-beta.11", "2027-01-01", [
        "[fix] An older copy of Lorekeeper could keep running after an update (from another folder, another "
        "port, or one that didn't answer), and the dashboard then connected to it instead of the new one. On "
        "starting, Lorekeeper now stops every other Lorekeeper process it finds, and if the dashboard's port is "
        "still taken it says so instead of quietly opening whatever holds it.",
        "[improved] Quit stops every copy of Lorekeeper and any Piper voice it started. Updates do too.",
    ]),
    ("1.33.0-beta.10", "2027-01-01", [
        "[fix] Gear planner: if something goes wrong showing the plan, it now says what happened (with details "
        "to send the developer) instead of leaving an empty space.",
    ]),
    ("1.33.0-beta.9", "2027-01-01", [
        "[fix] Since 31 December 2026 the EverQuest Legends Wiki refuses lookups from apps that don't identify "
        "themselves, so every Gear planner lookup failed. The planner now reads item cards from the wiki's daily "
        "item data (what the wiki asks apps to use for lookups in bulk): one download of about 8 MB from GitHub, "
        "refreshed when the wiki publishes a new day's copy and checked before use. A whole plan now takes "
        "seconds.",
        "[fix] Item pop-ups (\"What's this item for?\") show the item's stats and drops from the wiki's daily data "
        "when the wiki refuses the live lookup. Quests, recipes and merchants need the live lookup, which isn't "
        "available yet.",
        "[fix] A lookup the wiki refused was saved as \"no such page\" for a day. Refusals aren't saved now.",
        "[fix] Gear planner: arrows' damage counts toward your bow, and a Summoning Haste focus counts as a pet "
        "focus.",
    ]),
    ("1.33.0-beta.8", "2027-01-01", [
        "[fix] Gear planner: items the wiki didn't answer for (busy, refusing too many requests, or timing out) "
        "weren't remembered, so every replan asked the wiki for them again, slowly. They're now skipped for 15 "
        "minutes and listed in the plan, the planner eases off when the wiki pushes back, and it asks the wiki "
        "a little more gently the first time.",
        "[improved] Gear planner: the progress line says whether it's checking your saved cards (fast) or "
        "looking items up on the wiki, with how many came from each and how many the wiki didn't answer.",
    ]),
    ("1.33.0-beta.7", "2027-01-01", [
        "[fix] Gear planner: your race, stat cap, AA ranks and Keep ticks disappeared right after you set them "
        "while the planner was still looking up upgrades on the wiki: the boxes showed the last finished plan "
        "instead of your settings, and the new plan waited for the lookups to finish. The boxes now keep what you "
        "set, and a change stops the run in progress and plans again straight away (the lookups carry on after).",
    ]),
    ("1.33.0-beta.6", "2027-01-01", [
        "[improved] Gear planner: the Stat cap box hints 500+, and a cap under 500 gets a note to check it "
        "against the game (classic EverQuest's 255 doesn't apply to EverQuest Legends).",
    ]),
    ("1.33.0-beta.5", "2027-01-01", [
        "[improved] Gear planner: you type your stat cap as the game shows it, and it's used exactly as typed "
        "(before, the planner added Planar Power and reincarnation bonuses on top of it, so a cap you typed from "
        "the game came out too high). Each attribute has its own Cap box too, if one is different. With no cap "
        "typed, nothing is capped.",
    ]),
    ("1.33.0-beta.4", "2027-01-01", [
        "[new] Gear planner: Character stats and caps. Pick your race to see your expected stats (base from race, "
        "your three classes and AAs, plus gear, up to your cap), now and with the plan. Points over an attribute's "
        "cap are marked as wasted and no longer count in the plan or the level-up order. Caps grow with Planar "
        "Power and Human and Half Elf reincarnation: Lorekeeper reads those ranks (and Innate Eminence and Innate "
        "Spell Resistance) from your whole log, lists the reincarnations it found, and lets you type a rank for "
        "anything from before your log starts. Set the base cap if your game shows a different one, and keep "
        "room under the cap for buffs.",
        "[fix] Gear planner: after you typed in a box and moved to the next one, the numbers didn't update until "
        "you clicked outside the boxes.",
    ]),
    ("1.33.0-beta.3", "2027-01-01", [
        "[fix] Gear planner: the Stance and Invocation drop-downs were empty until the first plan finished "
        "(a minute or two while items are looked up on the wiki). They now list your trio's stances and "
        "invocations straight away, and follow the trio as you pick it.",
    ]),
    ("1.33.0-beta.2", "2027-01-01", [
        "[fix] Gear planner: the trio, stance and invocation drop-downs closed as soon as you opened them while "
        "the planner was looking items up, because the progress line redrew the whole page every second. The "
        "controls now stay put while you use them (and the stat and weight boxes while you type in them).",
    ]),
    ("1.33.0-beta.1", "2027-01-01", [
        "[new] Gear planner (Character tab): the best gear and exaltations for your trio from what you own "
        "(worn, bags, bank and your key ring's exaltation collection). Pick your trio, stance and invocation; "
        "stats are scaled to each item's level the way the wiki's item-level slider does, and weighed for your "
        "trio's roles and the spells you cast. It lists what to wear in each slot, which exaltations to put on "
        "which items, what to level up next (with the copies it takes and the spares you have), and upgrades to "
        "chase from items that dropped in your log, with where they drop. Set minimums for any stat, nudge any "
        "weight, or keep a slot as it is.",
        "[new] The Gear planner warns when your inventory or spellbook export is missing or out of date, with "
        "the command to type in game and a Copy button, and plans again when a newer inventory export appears.",
    ]),
    ("1.32.0", "2027-01-01", [
        "[new] Exclude Killing Blows: EverQuest Legends cuts the hit that kills a mob to the HP it had left, so "
        "killing blows read low and pull averages down. Lorekeeper now spots them (the last hit on a mob within "
        "2 seconds of its death), and with the Exclude Killing Blows switch on, every damage number skips them: "
        "totals, DPS and SDPS, each ability's average, min and max hit, crits, the DPS graphs, kills by mob, the "
        "Fights list and copied damage reports. The switch is right above Damage done on Live, Fights and Runs, "
        "right above Your abilities on Session, and in Settings > Options; it says how many killing blows there "
        "were and how much damage they made up.",
        "[fix] Live: loot you took from a corpse after the next pull had started (still deciding in the loot "
        "window) didn't show, because Live had moved on to the new fight. It now shows in Live's Loot card, "
        "marked \"previous fight\", and stays with the fight it came from on the Fights tab.",
        "[improved] Session: Your DPS per encounter and Cumulative XP % come after the Loot section.",
        "[improved] Runs: the copy buttons are only above Damage done (no second set at the top).",
    ]),
    ("1.31.2", "2026-12-19", [
        "[fix] Some zone cards still showed an item (Frontier Mountains came up as a pair of sleeves): an item "
        "box further down the page, outside the hover pop-ups, was read as the page's own. A page now counts as "
        "an item only when its item box carries the page's own name or sits at the very top, and zone and NPC "
        "pages are always shown as zones and NPCs. Saved cards are read again from the wiki.",
    ]),
    ("1.31.1", "2026-12-18", [
        "[fix] Plane of Sky: quests marked done from your achievements or inventory file had no Undo button, so "
        "a class unlock bought from the in-game store couldn't be set back to not done. Undo now works on every "
        "quest, and Lorekeeper remembers it, so the files don't mark it done again; the quest shows \"undone by "
        "you\" and its Wind Runes count toward what you need. Mark done (or turning it in) finishes it as usual.",
    ]),
    ("1.31.0", "2026-12-18", [
        "[new] Spawn watch settings on the Alerts tab: turn it on or off (your list is kept), add and remove "
        "watched enemies, how often it reminds you in minutes and seconds (0 min 0 sec: only the first time), "
        "whether it stays quiet while you're fighting the enemy and for how long after it dies, and its sound, "
        "popup text and spoken text ({name} is the enemy; leave Say empty for no speech), with a Test button.",
        "[new] Locations are clickable: click 📍-775, -1400 on an NPC card (or coordinates in its notes, in a "
        "quest step, or a zone's succor point) to copy /way -775, -1400. Paste it into EverQuest to mark the "
        "spot on your map.",
        "[new] Zone cards: monster levels, the zone's introduction, notable NPCs, unique items, related quests "
        "and neighbouring zones (all clickable), plus /who name, respawn time and ZEM.",
        "[fix] Wiki cards for zones and NPCs sometimes showed an item instead (Kithicor Forest came up as a pair "
        "of gloves, Dark Elf Corruptor as its loot). The wiki hides each mentioned item's stat box in its page "
        "for the hover pop-up, and Lorekeeper read the first one as the page itself. Those pop-ups are now "
        "ignored, and cards saved by the old version are read again from the wiki.",
        "[improved] NPC cards show each drop's rate (Always, Common…) and the coin it carries on its own line, "
        "instead of listing coin as loot.",
        "[fix] The Enemy name box in Spawn watch didn't match the other text boxes (it was white in the dark theme).",
    ]),
    ("1.30.0", "2026-12-16", [
        "[new] Check for a new version from anywhere: click the version number in the top-left corner. It says "
        "\"checking…\", then \"up to date ✓\" or shows the Update button.",
        "[new] Choose how often Lorekeeper checks GitHub for a new version: every 1, 3, 6 (the default), 12 or 24 "
        "hours, in Settings > About next to Check GitHub for new versions. It still checks a minute after "
        "starting, and Settings shows when it checked last and when it checks next.",
    ]),
    ("1.29.0", "2026-12-16", [
        "[new] Beta channel: tick Join the beta in Settings > About to get test versions of new features before "
        "they're official. Lorekeeper then offers whichever is newer, the latest beta or the latest official "
        "release, through the same Update button. Betas show a BETA badge next to the version. Untick it any "
        "time: you keep the version you have and move on with the next official release.",
    ]),
    ("1.28.0", "2026-12-16", [
        "[new] Lorekeeper now lives on GitHub (github.com/alphapayne/EQLegends_Lorekeeper) and updates itself: it "
        "checks for a new release a minute after starting and every 6 hours, and the Update button at the top "
        "appears when one is out. Click it and Lorekeeper downloads the new version, checks it against its "
        "SHA-256 checksum (a damaged or altered download is never installed), installs it and restarts. "
        "Settings > About has Check now and a switch to turn checking off. A zip in your Downloads folder still "
        "works too.",
        "[new] Lorekeeper is free and open source under the GNU GPL v3. Settings > About links to the project "
        "and to Ko-fi, if you'd like to support it. Every feature stays free.",
    ]),
    ("1.27.2", "2026-12-16", [
        "[fix] Spawn watch went off for chat that mentioned the enemy: tells you received (\"Bob told you, ...\"), "
        "your own guild, group and tell messages, and players talking in another language. All chat is now "
        "ignored (tells, guild, group, channels, auctions, /say, /shout); only the enemy itself saying or "
        "shouting something counts.",
    ]),
    ("1.27.1", "2026-12-16", [
        "[fix] Spawn watch alerted when you killed the enemy (looting its corpse and the end of the fight counted "
        "as it showing up again). It now stays quiet while you, your pet or your group are fighting it, and for "
        "15 seconds after it dies; lines about its corpse never count.",
        "[improved] Spawn watch reminds you every 30 seconds (adjustable in the card) while the enemy is around "
        "and you aren't fighting it, instead of once per 10 minutes. The card shows \"fighting\" while you're on it.",
    ]),
    ("1.27.0", "2026-12-16", [
        "[new] Spawn watch: press 🔔 next to an enemy's name (the fight title, Enemies, Fights, Kills by mob) or "
        "type a name into the Spawn watch card on Live, and Lorekeeper alerts you (alarm sound and voice: "
        "\"<name> is up\") when it shows up nearby: its buffs or spells landing, it casting, talking, emoting, "
        "fighting, or a /con. Players talking about it in chat don't count. It stays quiet while the enemy keeps "
        "showing up and alerts again once it has died or gone unseen for 10 minutes (adjustable in the card).",
    ]),
    ("1.26.1", "2026-12-16", [
        "[fix] Currencies: counts you typed in were wiped a few seconds later when the tab refreshed. The table "
        "no longer refreshes while you're typing or have unsaved counts, and unsaved boxes are outlined until "
        "you press Save counts.",
    ]),
    ("1.26.0", "2026-12-16", [
        "[new] Currencies (Character tab): motes and fragments of potential, by tier, and Wind Runes. EverQuest's "
        "/outputfile inventory leaves out the currency tab, so type in your counts from it once. From then on "
        "Lorekeeper adds what you loot and takes away what you hand in. Constructed Potential's 2-for-1 "
        "condensing is worked out too (its result isn't in the log). Before you set a count, it shows what your "
        "log alone accounts for.",
        "[improved] Quest steps that need a currency (a Wind Rune, a mote) count it as yours while your balance "
        "is above zero.",
    ]),
    ("1.25.1", "2026-12-16", [
        "[fix] Quest steps like \"Get Robe of the Kedge\" stayed ticked after you sold, destroyed or handed away the "
        "item. A looted item now counts only while you still have it: it's in your latest /outputfile inventory "
        "export, or nothing since shows it leaving. A destroy or a trade with an NPC (merchants included) after "
        "the loot unticks the step, and so does an export written later that doesn't list it. The step then says "
        "why. It stays ticked once a later turn-in, kill or say in the quest is done (you've moved on with it), and "
        "anything you tick by hand stays ticked.",
    ]),
    ("1.25.0", "2026-12-16", [
        "[new] Quest steps keep their wiki links. Click a person, place or item in a step to see it without "
        "leaving Lorekeeper. NPCs show where to find them (zone and location, marked \"you are here\" when you are), "
        "their level, the wiki's notes and tips, known loot and related quests. Items show the usual item card, and "
        "zones and other pages show a short summary. Links inside a card open over it, with Back to return.",
        "[improved] Quests imported before this have no links yet. Press \"Update from wiki\" on them, then "
        "\"Replace tracked version\".",
    ]),
    ("1.24.1", "2026-12-15", [
        "[fix] Quest import failed on pages whose checklist spans several sections (the Ranger Epic: "
        "\"Checklist\", then \"Making the Hardened Mixture\" … \"Making Earthcaller\"). It now reads everything "
        "from the checklist's start to its end, and uses those sections as groups. The Ranger Epic comes in with "
        "43 steps.",
        "[fix] Sub-steps under a step (Sionae → Nuien → Teloa → kill the Dark Elf Corruptor) stay steps of their "
        "own instead of turning into notes.",
        "[improved] More steps are detected automatically: \"Find Giz X`Tin and give him Faelin`s Ring\" is a "
        "turn-in, and \"Forage a Rose of Firiona\" or a list of items under \"Forage the following…\" ticks when "
        "you forage it (\"You have scrounged up …\").",
    ]),
    ("1.24.0", "2026-12-15", [
        "[new] A groupmate's charm is recognized from your log: \"froglok krup knight has been charmed.\" right after "
        "Thorvin begins casting Allure makes it Thorvin's pet. Its damage counts as his (\"Pet: …\"), and the "
        "mobs it fights stay enemies.",
        "[fix] With a groupmate's charmed pet around, the enemies it fought showed up as allies. Lorekeeper didn't "
        "know it was a pet, so a mob fighting it looked like it was on your side.",
        "[fix] Killing another mob with a charmed pet's name (\"You have slain froglok krup knight!\"), or the pet "
        "killing one of its own kind, no longer ends the charm.",
        "[fix] One swing or an old DoT from a mob with a charmed pet's name no longer ends a groupmate's charm. It "
        "takes the pet turning on your group for a while with nothing else from it. Your hits on a same-name mob "
        "aren't counted as hitting their pet.",
    ]),
    ("1.23.2", "2026-12-11", [
        "[fix] Quest import read only part of some wiki quests. It looked for a section called exactly "
        "\"Checklist\", so pages with a \"High-level Checklist\" (like the Rogue Epic) fell back to the walkthrough "
        "and picked up only a few lines. It also missed lists indented with \":*\". The Rogue Epic now comes in "
        "with all 23 steps, in the wiki's groups (Auxiliary Questing › Cazic Quill, and so on).",
        "[fix] A step with notes under it (\"Kill a fire beetle and loot…\" with a tip below) stays a step "
        "instead of turning into a group heading.",
        "[improved] Quest steps like \"Take X to an NPC\" and \"…, obtain [item]\" are detected automatically.",
        "[new] An \"Update from wiki\" button on imported quests reads the page again. You see the steps first, "
        "then \"Replace tracked version\".",
    ]),
    ("1.23.1", "2026-12-11", [
        "[new] Looted items are flagged without clicking. A gold Quest tag marks quest items and a TS tag marks "
        "tradeskill ingredients. They come from the EverQuest Legends Wiki's item lists (refreshed weekly) "
        "and from any item card you've opened.",
    ]),
    ("1.23.0", "2026-12-11", [
        "[new] Click any looted item (Live, Fights, Runs, Session, the Loot tab) to see what it's for, from the "
        "EverQuest Legends Wiki: the quests that use it, the tradeskill recipes it goes into, how it's made, its "
        "stats and merchant value, who sells it and what drops it (your zone first). Lookups are kept for a week "
        "and still open when the wiki can't be reached.",
    ]),
    ("1.22.4", "2026-12-09", [
        "[fix] \"Pet isn't attacking\" kept going after a charm ended or the pet died, for mobs without \"a\" in their "
        "name (\"skeletal guardian\"). The log writes them lowercase mid-sentence and capitalized at the start of one "
        "(\"Skeletal guardian told you…\"), and the two were taken for different pets. The charm wearing off only "
        "cleared one of them.",
        "[fix] Those mobs are also one name in fights now (\"Minion of Xalgoz\" and \"minion of Xalgoz\" were separate).",
        "[fix] A charm landing mid-fight no longer warns \"Pet isn't attacking\" right away. The new pet gets the "
        "full idle time first.",
        "[fix] Killing another mob with your charmed pet's name no longer ends your charm early.",
    ]),
    ("1.22.3", "2026-12-09", [
        "[improved] Patch notes label each change as New, Improved or Bug fix (new features first, bug fixes last), "
        "here and in the What's new window, back through older versions too.",
    ]),
    ("1.22.2", "2026-12-09", [
        "[fix] Fading alerts: casting the same AE mez again on several mobs with the same name restarts all of their "
        "countdowns. Before, only one restarted and the rest still warned. A mob that resisted the new cast "
        "still warns.",
    ]),
    ("1.22.1", "2026-12-07", [
        "[fix] Only one Lorekeeper runs at a time. On Windows a second copy could start alongside the first and share its "
        "port, so every alert was spoken twice. Starting it again now just opens the dashboard of the one "
        "that's running, and copies left over from older versions are closed when the new one starts.",
    ]),
    ("1.22.0", "2026-12-06", [
        "[improved] New fight layout (Live, Fights, Session, Runs): Damage done, then Healing done, then Damage taken beside Loot, "
        "then the damage-per-second chart, with Enemies in this encounter last.",
        "[improved] Healing done is a table like Damage done: healed, %, HPS, overheal, casts, crit and max per healer. Click a "
        "healer for their spells and who they healed.",
        "[fix] Crit rates leave out damage shield hits (they can't crit), so a damage shield no longer pulls the rate down.",
    ]),
    ("1.21.1", "2026-12-06", [
        "[new] Volume sliders for alert sounds and for spoken alerts (Alerts > Delivery). They work with Piper, the "
        "system voices and the sounds on Linux and Windows, and with the beep and voice in the browser tab. A "
        "custom speech command sets its own volume.",
    ]),
    ("1.21.0", "2026-12-05", [
        "[improved] Damage done: a collapsed name still shows its melee / spell / DoT / pet / DS split under the row.",
        "[improved] Collapsing or opening your own row is remembered for the next fight (and after a restart).",
        "[new] An \"ally?\" button marks a name as on your side, like \"enemy?\" does for enemies. Allies don't show the "
        "pet? / enemy? / ally? buttons. Settings > Options lists both, with ✕ to undo.",
    ]),
    ("1.20.3", "2026-12-05", [
        "[improved] The \"Not my fight\" button only shows on fights you weren't in (you or your pet dealt, took or healed no damage).",
    ]),
    ("1.20.2", "2026-12-05", [
        "[improved] When someone dies, the pets assigned to them are forgotten (their pet goes with them, and the name "
        "will belong to a new pet). That includes yours when you die.",
    ]),
    ("1.20.1", "2026-12-05", [
        "[fix] Named mobs with two words and no \"a\"/\"the\" (Coercer T`vala) were taken for players: one healing "
        "herself put her on your side. Names with a space now always count as mobs (player names are one word).",
        "[new] An \"enemy?\" button next to \"pet?\" in Damage done marks a name as an enemy if it lands on your side anyway. "
        "Lorekeeper reads the session again so that fight comes out right. Settings > Options lists the names, with Remove.",
    ]),
    ("1.20.0", "2026-12-05", [
        "[new] Not my fight: fights nearby that you, your pet and your group had no part in (no damage dealt, taken or "
        "healed, no XP or loot) are left out of your fights, session and runs. Settings > Options turns this off.",
        "[new] A \"Not my fight\" button on Live and Fights (and \"Not my fights\" for the selected rows) hides one by hand. "
        "Lorekeeper remembers it. Fights > Hidden fights lists them, with Restore.",
        "[improved] \"pet?\" now opens a list to pick the owner (you, your group, players in that fight, owners you've used "
        "before), with Other… to type a name.",
    ]),
    ("1.19.4", "2026-12-04", [
        "[new] Runs: Copy damage report and Copy healing report buttons sit under the run's title. The line names the "
        "zone, how long you were there and the kills (for example \"Plane of Hate run (1:12:30, 214 kills): ...\").",
        "[new] The Lorekeeper version now shows at the top, next to the name.",
    ]),
    ("1.19.3", "2026-12-03", [
        "[improved] Runs: the \"Hide runs with no kills\" and \"Hide runs with no loot\" boxes sit on their own line under the "
        "Runs heading, on the left.",
    ]),
    ("1.19.2", "2026-12-03", [
        "[improved] Runs: the \"Hide runs with no kills or loot\" box is now two boxes, \"Hide runs with no kills\" and "
        "\"Hide runs with no loot\", so you can hide either kind (or both) on its own.",
    ]),
    ("1.19.1", "2026-12-03", [
        "[fix] \"Pet isn't attacking\" while charmed. A mob's damage shield burning your charmed pet made that mob "
        "look friendly, so your pet's hits on it were taken for the charm breaking.",
        "[fix] Your charm counts as broken when it wears off. A DoT the mob put on your group before you charmed it, "
        "or another mob with the same name hitting you, no longer ends the charm early and leaves a "
        "\"Pet isn't attacking\" warning behind.",
        "[fix] Caster pets: casting a spell counts as attacking; a pet's damage shield and DoT ticks don't.",
        "[fix] No \"Pet isn't attacking\" while your pet is holding or backing off on your order.",
        "[fix] A charmed mob fighting mobs with its own name (\"a greater ice bones\") counts as your pet attacking, and "
        "the others hitting you no longer look like your charm breaking.",
        "[fix] Killing a master drops the fade timers on its pet for EQ Legends pet names (\"Hoptor Thaggelum pet\").",
    ]),
    ("1.19.0", "2026-12-03", [
        "[new] Patch notes: Settings > Patch notes lists what changed in each version.",
        "[new] After an update, a \"What's new\" window shows the changes since the version you had before.",
    ]),
    ("1.18.5", "2026-12-03", [
        "[fix] Trim log file: saved loot, kill and quest history is checked against the trimmed log and moved line by line, "
        "so it no longer fails with \"UNIQUE constraint failed\".",
        "[fix] If a trim ever stops part-way, Lorekeeper repairs the history the next time it starts.",
    ]),
    ("1.18.4", "2026-12-03", ["[fix] Chat lines that were cut off (no closing quote) are no longer read as combat."]),
    ("1.18.3", "2026-12-03", [
        "[fix] Chat is never read as combat, loot or kills, even when someone pastes a log line into General.",
        "[improved] Trim report lists exactly which removed lines were near a difference.",
    ]),
    ("1.18.2", "2026-12-03", [
        "[improved] Trim log file works around any spot it can't trim safely (keeps the lines there) and reports where, "
        "instead of stopping.",
    ]),
    ("1.18.1", "2026-12-03", [
        "[fix] a mez or root wearing off cancels its fade warning and teaches its duration again (broken since 1.17.8).",
        "[fix] Trim log file keeps \"worn off\" lines and the log's first line.",
    ]),
    ("1.18.0", "2026-12-03", [
        "[new] Settings > Trim log file removes chat, other people's casting lines and spell/item emotes Lorekeeper "
        "doesn't use. It checks the result first and keeps a compressed backup.",
        "[fix] Fights close on time, whatever other lines arrive in between.",
    ]),
    ("1.17.11", "2026-12-03", [
        "[fix] Fade warnings no longer fire after a charm ends: spell ranks (\"…Sirens VII\" vs \"…Sirens\") are matched.",
        "[fix] A charm or mez that never landed doesn't leave a countdown behind.",
    ]),
    ("1.17.10", "2026-12-03", ["(Replaced by 1.17.11.)"]),
    ("1.17.9", "2026-12-02", ["[fix] Speech no longer cuts off the last word (Piper voices)."]),
    ("1.17.8", "2026-11-29", [
        "[fix] Charmed mobs are no longer saved as your permanent pet; an old link clears when the charm breaks.",
        "[fix] Only a charm wearing off counts as a broken charm.",
    ]),
    ("1.17.7", "2026-11-29", ["[fix] No more \"Pet isn't attacking\" after a charm breaks."]),
    ("1.17.6", "2026-11-29", ["[fix] A mob's death also drops the fade timers on its pet."]),
    ("1.17.5", "2026-11-28", ["[fix] Enemy healers are left out of the healing report and your side's healing."]),
    ("1.17.4", "2026-11-28", ["[improved] Copy report buttons moved above the Damage done table."]),
    ("1.17.3", "2026-11-28", ["[improved] Copied reports show \"5 mobs\" instead of every enemy's name."]),
    ("1.17.2", "2026-11-28", ["[new] Copy damage / Copy healing: a one-line report to paste in chat."]),
    ("1.17.1", "2026-11-28", ["[new] Runs: hide zones where nothing was killed or looted."]),
    ("1.17.0", "2026-11-28", [
        "[improved] A session starts when you log in, and survives updates and restarts.",
        "[new] Session tab: look back at previous sessions.",
    ]),
    ("1.16.0", "2026-11-28", [
        "[new] New Runs tab: your time in each zone (kills, XP, levels, ability points, coin, loot, damage).",
        "[new] Session loot breakdown, and trackers for Potential items.",
        "[improved] Your zone is remembered after an update or restart.",
    ]),
    ("1.15.0", "2026-11-28", ["[new] Pet damage in its own section under its owner, and a Pet DPS column."]),
    ("1.14.9", "2026-11-28", [
        "[new] Ability point alert (off by default), with automatic Point/Points.",
        "[improved] Fade warnings per mob for bard songs and enemy pets; same-name mobs counted separately.",
        "[new] Custom alerts: Spells option on every alert, including spells allies cast.",
    ]),
    ("1.14.8", "2026-11-28", ["[improved] Fade warnings use a duration learned from a single fade."]),
    ("1.14.7", "2026-11-26", ["[fix] Windows: the Update button works, and shows each install step if it stalls."]),
    ("1.14.6", "2026-11-26", ["[new] Loot shown in fight breakdowns; Copy buttons for the /outputfile commands."]),
    ("1.14.5", "2026-11-25", ["[fix] Boxes sized to the window follow the zoom setting."]),
    ("1.14.0", "2026-11-24", [
        "[new] Spells tab for every class; Accessibility settings (zoom, themes, colorblind colors, reduced motion).",
        "[new] EverQuest files: inventory, achievements, factions and spellbook from /outputfile.",
        "[improved] Alerts: cast vs proc, choose spells by effect, ranks up to X.",
    ]),
    ("Earlier", "", ["Damage and healing parsing, loot, alerts and speech, quests, updates and installers."]),
]


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            user = json.load(fh)
        cfg.update(user)
        if migrate_config(cfg):
            save_config(cfg)
    except FileNotFoundError:
        save_config(cfg)
    except Exception as exc:  # keep running with defaults on a broken file
        print(f"[config] could not read {CONFIG_PATH}: {exc}", file=sys.stderr)
    return cfg


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
    os.replace(tmp, CONFIG_PATH)


# Spell ranks ("Mesmerization IX") read badly aloud. Two-or-more letter numerals (II-XXXIX) are always
# removed; a lone I/V/X only at the end, before punctuation, or before a fade word, so "I need a heal" survives.
RANK_MULTI = re.compile(r"(?<=[A-Za-z'`]) (?=[IVXL]{2,}\b)(?:XL|L?X{0,3})(?:IX|IV|V?I{0,3})\b(?![a-z'])")
RANK_SINGLE = re.compile(r"(?<=[A-Za-z'`]) [IVX](?=\s*(?:$|[.,!?;:)&]|(?:faded|fading|fades|is fading|"
                         r"broke|wore|worn|has worn|landed|resisted|and|on|in|x?\d)\b))")


VERSION_RE = r"\d+(?:\.\d+){1,3}(?:-beta\.\d+)?"


def _ver_key(v):
    """Sortable version: 1.29.0-beta.1 < 1.29.0-beta.2 < 1.29.0 < 1.29.1."""
    m = re.match(r"(\d+(?:\.\d+)*)(?:-beta\.?(\d+))?", (v or "").strip().lstrip("v"))
    if not m:
        return (0,)
    nums = [int(x) for x in m.group(1).split(".")][:4]
    nums += [0] * (4 - len(nums))
    return tuple(nums) + ((0, int(m.group(2))) if m.group(2) else (1, 0))


def is_beta(v):
    return "-beta" in (v or "")


def downloads_dir():
    if IS_WIN:
        try:   # the real Downloads folder, even if it was moved
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders") as k:
                return winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")[0]
        except OSError:
            pass
    return os.path.join(os.path.expanduser("~"), "Downloads")


def windows_update_check():
    """Windows: the newest Lorekeeper-Windows*.zip in Downloads and the version inside it."""
    import zipfile
    zips = sorted(glob.glob(os.path.join(downloads_dir(), "Lorekeeper-Windows*.zip")), key=os.path.getmtime,
                  reverse=True)
    for z in zips:
        try:
            with zipfile.ZipFile(z) as zf:
                src = zf.read("Lorekeeper/app/lorekeeper.py").decode("utf-8", "replace")
            m = re.search(r'^VERSION = "([^"]+)"', src, re.M)
            if m:
                return {"supported": True, "current": VERSION, "file": z, "version": m.group(1),
                        "newer": _ver_key(m.group(1)) > _ver_key(VERSION), "kind": "windows"}
        except (OSError, KeyError, zipfile.BadZipFile):
            continue   # still downloading, or not ours
    return {"supported": True, "current": VERSION, "file": None, "version": None, "newer": False, "kind": "windows"}


UPDATE_LOG = os.path.join(DATA_DIR, "update.log")


def windows_update_install(path):
    """Unpack the zip to a temp folder and run its installer, which stops this copy, installs and restarts.
    The installer writes each step to update.log, so the page can show progress or why it failed."""
    import tempfile
    import zipfile
    tmp = tempfile.mkdtemp(prefix="lorekeeper-update-")
    with zipfile.ZipFile(path) as zf:
        zf.extractall(tmp)
    ps1 = os.path.join(tmp, "Lorekeeper", "app", "install.ps1")
    if not os.path.isfile(ps1):
        raise ValueError("That zip doesn't contain the Lorekeeper installer")
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(UPDATE_LOG, "w", encoding="utf-8") as f:
        f.write(time.strftime("%H:%M:%S") + "  Unpacked %s, starting the installer\n" % os.path.basename(path))
    ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if not os.path.isfile(ps):
        ps = shutil.which("powershell") or "powershell"
    cmd = [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
           "-File", ps1, "-LogFile", UPDATE_LOG]
    out = open(UPDATE_LOG, "a", encoding="utf-8")
    # A hidden console of its own (PowerShell misbehaves with no console at all), its own process group,
    # and out of any job this copy runs in, so it survives this copy being stopped.
    NO_WINDOW, NEW_GROUP, BREAKAWAY = 0x08000000, 0x00000200, 0x01000000
    proc = None
    for flags in (NO_WINDOW | NEW_GROUP | BREAKAWAY, NO_WINDOW | NEW_GROUP):
        try:
            proc = subprocess.Popen(cmd, creationflags=flags, stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT, close_fds=True, cwd=tmp)
            break
        except OSError as ex:
            err = ex
    out.close()
    if proc is None:
        raise ValueError("Couldn't start PowerShell to install the update: %s" % err)
    # If it dies straight away (blocked, missing), say so now rather than leaving the page waiting.
    for _ in range(12):
        time.sleep(0.1)
        rc = proc.poll()
        if rc is not None:
            if rc != 0:
                raise ValueError("The installer stopped right away (code %s). %s" % (rc, update_log_tail(6)))
            break


def update_log_tail(n=12):
    try:
        with open(UPDATE_LOG, encoding="utf-8", errors="replace") as f:
            return " / ".join(l.strip() for l in f.read().splitlines()[-n:] if l.strip())
    except OSError:
        return ""


class OnlineUpdate:
    """New versions from GitHub: reads latest.json from the newest release ({"version", "date", "notes",
    "assets": {"linux"|"windows": {"name", "url", "sha256", "size"}}}), and on request downloads the zip for
    this system, checks its SHA-256 and installs it the same way as a zip from Downloads."""
    EVERY = 6 * 3600   # default; Settings can change it (update_every_hours)

    def __init__(self):
        self.info = None        # the newest release, when it's newer than this copy
        self.latest = None      # what the feed says, newer or not
        self.error = None
        self.checked = 0
        self.job = {"state": "idle"}   # idle / downloading / installing / error
        self.lock = threading.Lock()
        self.channel = "stable"
        self.every = self.EVERY

    @staticmethod
    def _get(url, timeout=20):
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": f"{APP}/{VERSION}", "Cache-Control": "no-cache"})
        return urllib.request.urlopen(req, timeout=timeout)

    def _beta_feed(self):
        """The beta channel: the newest release of any kind (beta or official) that has a latest.json."""
        with self._get(RELEASES_API + "?per_page=30") as r:
            releases = json.loads(r.read(2_000_000).decode("utf-8"))
        best = None
        for rel in releases:
            tag = str(rel.get("tag_name") or "").lstrip("v")
            if rel.get("draft") or not re.fullmatch(VERSION_RE, tag):
                continue
            feed = next((a.get("browser_download_url") for a in rel.get("assets") or []
                         if a.get("name") == "latest.json"), None)
            if feed and str(feed).startswith(DOWNLOAD_PREFIX) and (best is None or _ver_key(tag) > _ver_key(best[0])):
                best = (tag, feed)
        if not best:
            raise ValueError("no release has been published yet")
        return best[1]

    def check(self, force=False, channel="stable", every=None):
        with self.lock:
            if channel != self.channel:
                self.channel, force = channel, True   # just joined or left the beta: look again now
                self.info = self.latest = None
            self.every = every or self.every
            if not force and time.time() - self.checked < self.every:
                return
            self.checked = time.time()
        try:
            with self._get(self._beta_feed() if channel == "beta" else UPDATE_FEED) as r:
                feed = json.loads(r.read(200_000).decode("utf-8"))
            ver = str(feed.get("version") or "")
            if not re.fullmatch(VERSION_RE, ver):
                raise ValueError("the update feed has no version")
            asset = (feed.get("assets") or {}).get("windows" if IS_WIN else "linux") or {}
            ok = (str(asset.get("url", "")).startswith(DOWNLOAD_PREFIX)
                  and re.fullmatch(r"[0-9a-f]{64}", str(asset.get("sha256", ""))))
            latest = {"version": ver, "beta": is_beta(ver), "date": feed.get("date"), "notes": [str(n) for n in (feed.get("notes") or [])][:40],
                      "url": asset.get("url") if ok else None, "sha256": asset.get("sha256") if ok else None,
                      "size": int(asset.get("size") or 0), "name": os.path.basename(str(asset.get("url", ""))),
                      "page": f"{RELEASES_URL}/tag/v{ver}"}
            self.latest = latest
            self.info = latest if _ver_key(ver) > _ver_key(VERSION) and ok else None
            self.error = None
        except Exception as exc:
            msg = str(getattr(exc, "reason", "") or exc)
            if getattr(exc, "code", None) == 404:
                msg = "no release has been published yet"
            self.error = msg[:200]

    def view(self):
        return {"enabled": True, "channel": self.channel, "checked": self.checked or None, "error": self.error,
                "every": self.every,
                "beta": bool((self.info or {}).get("beta")),
                "latest": (self.latest or {}).get("version"), "newer": bool(self.info),
                "version": (self.info or {}).get("version"), "notes": (self.info or {}).get("notes") or [],
                "size": (self.info or {}).get("size"), "page": (self.info or {}).get("page"),
                "job": dict(self.job)}

    def _log(self, text):
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(UPDATE_LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S") + "  " + text + "\n")

    def start_install(self):
        """Download, check and install the newer release in the background. Returns an error string or None."""
        info = self.info
        if not info:
            return "There's no newer version to install"
        if self.job.get("state") in ("downloading", "installing"):
            return None
        self.job = {"state": "downloading", "pct": 0, "version": info["version"]}
        os.makedirs(DATA_DIR, exist_ok=True)
        open(UPDATE_LOG, "w").close()
        threading.Thread(target=self._install, args=(info,), daemon=True).start()
        return None

    def _install(self, info):
        import hashlib
        folder = os.path.join(DATA_DIR, "updates")
        try:
            os.makedirs(folder, exist_ok=True)
            for old in glob.glob(os.path.join(folder, "Lorekeeper-*")):
                try:
                    os.remove(old)
                except OSError:
                    pass
            path = os.path.join(folder, re.sub(r"[^\w.\-]", "_", info["name"] or "Lorekeeper-update.zip"))
            self._log(f"Downloading Lorekeeper {info['version']}")
            h = hashlib.sha256()
            got, last = 0, -1
            with self._get(info["url"], timeout=60) as r, open(path + ".part", "wb") as out:
                total = int(r.headers.get("Content-Length") or info.get("size") or 0)
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
                    got += len(chunk)
                    if total:
                        pct = min(100, got * 100 // total)
                        self.job["pct"] = pct
                        if pct // 10 != last:
                            last = pct // 10
                            self._log(f"Downloading… {pct}%")
            if h.hexdigest() != info["sha256"]:
                os.remove(path + ".part")
                raise ValueError("the download doesn't match its checksum (damaged or changed), so it wasn't installed")
            os.replace(path + ".part", path)
            self._log("Download checked; installing")
            self.job = {"state": "installing", "version": info["version"]}
            if IS_WIN:
                windows_update_install(path)
            else:
                linux_update_install(path)
        except Exception as exc:
            msg = str(getattr(exc, "reason", "") or exc)
            self._log("ERROR: " + msg)
            self.job = {"state": "error", "error": msg, "version": info["version"]}


ONLINE = OnlineUpdate()
UPDATE_EVERY_CHOICES = (1, 3, 6, 12, 24)


def update_every(cfg):
    """Seconds between update checks, from Settings (1, 3, 6, 12 or 24 hours)."""
    try:
        h = int(cfg.get("update_every_hours") or 6)
    except (TypeError, ValueError):
        h = 6
    return (h if h in UPDATE_EVERY_CHOICES else 6) * 3600


def linux_update_install(path):
    """Run the installer inside a Lorekeeper-Linux zip; it stops this copy, installs and starts the new one."""
    import zipfile
    tmp = tempfile.mkdtemp(prefix="lorekeeper-update-")
    with zipfile.ZipFile(path) as zf:
        name = next((n for n in zf.namelist() if n.endswith("Lorekeeper-Install.sh")), None)
        if not name:
            raise ValueError("That zip doesn't contain the Lorekeeper installer")
        inst = os.path.join(tmp, "Lorekeeper-Install.sh")
        with open(inst, "wb") as f:
            f.write(zf.read(name))
    log = open(UPDATE_LOG, "a")
    env = dict(os.environ, LOREKEEPER_NO_BROWSER="1")
    # its own session, so it outlives this process when the installer stops us
    subprocess.Popen(["bash", inst], stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                     start_new_session=True, env=env, cwd=tmp)


def update_check():
    """Is a newer Lorekeeper waiting in Downloads? Linux: Lorekeeper-Linux*.zip or Lorekeeper-Install*.sh; Windows: Lorekeeper-Windows*.zip (newest download)."""
    if IS_WIN:
        return windows_update_check()
    helper = shutil.which("lorekeeper-update") or os.path.expanduser("~/.local/bin/lorekeeper-update")
    if IS_WIN or not os.path.isfile(helper):
        return {"supported": False, "current": VERSION}
    try:
        out = subprocess.run([helper, "--check"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    ver, _, path = out.partition("\t")

    return {"supported": True, "current": VERSION, "helper": helper, "file": path or None, "version": ver or None,
            "newer": bool(ver) and _ver_key(ver) > _ver_key(VERSION), "kind": "linux"}


RANK_TAIL = re.compile(r" (?:XL|L?X{0,3})(?:IX|IV|V?I{0,3})$(?<! )")


def spell_base(spell):
    """A spell's name without its rank, lower case: "Solon's Song of the Sirens VII" -> "solon's song of the sirens"."""
    return RANK_TAIL.sub("", spell or "").strip().lower()


def finish_sentence(text):
    """End speech with punctuation: voices (Piper especially) can clip the last word of an unfinished phrase."""
    text = (text or "").rstrip()
    return text if not text or text[-1] in ".!?" else text + "."


def pad_wav(path, ms=400):
    """Add a little silence to the end of a WAV file. Best effort: leaves the file alone on any problem."""
    import wave
    try:
        with wave.open(path, "rb") as w:
            params, frames = w.getparams(), w.readframes(w.getnframes())
        silence = b"\x00" * (int(params.framerate * ms / 1000) * params.sampwidth * params.nchannels)
        with wave.open(path, "wb") as w:
            w.setparams(params)
            w.writeframes(frames + silence)
    except Exception as exc:
        print(f"[tts] couldn't pad {path}: {exc}", file=sys.stderr)


def volume_of(cfg, key):
    """A volume setting as 0.0 .. 1.0."""
    try:
        return max(0.0, min(1.0, float(cfg.get(key, 100)) / 100.0))
    except (TypeError, ValueError):
        return 1.0


def scale_wav(src, vol, dst=None):
    """Write src at vol (0..1) to dst (default: in place). Plain PCM WAV only; returns the path to play,
    which is src itself when there's nothing to do or the file can't be read."""
    import wave, array
    if vol >= 0.999:
        return src
    try:
        with wave.open(src, "rb") as w:
            params, frames = w.getparams(), w.readframes(w.getnframes())
        width = params.sampwidth
        if width == 1:   # 8-bit is unsigned around 128
            data = bytes(max(0, min(255, int(128 + (b - 128) * vol))) for b in frames)
        elif width in (2, 4):
            a = array.array("h" if width == 2 else "i")
            a.frombytes(frames[:len(frames) - len(frames) % width])
            if sys.byteorder == "big":
                a.byteswap()
            a = array.array(a.typecode, (int(x * vol) for x in a))
            if sys.byteorder == "big":
                a.byteswap()
            data = a.tobytes()
        else:
            return src
        out = dst or src
        with wave.open(out, "wb") as w:
            w.setparams(params)
            w.writeframes(data)
        return out
    except Exception as exc:
        print(f"[sound] couldn't change the volume of {src}: {exc}", file=sys.stderr)
        return src


def strip_ranks(text):
    if not text:
        return text
    text = RANK_MULTI.sub("", text)
    text = RANK_SINGLE.sub("", text)
    return re.sub(r"\s{2,}", " ", text).strip()


class CoinBook(dict):
    """The session's coin totals by source; each gain is also logged with its time (engine.coin_events)."""
    def __init__(self, engine, init):
        super().__init__(init)
        self._engine = engine

    def __setitem__(self, key, value):
        delta = value - self.get(key, 0)
        super().__setitem__(key, value)
        if delta:
            self._engine.coin_events.append((self._engine._cur_ts or 0, key, delta))


class SafeDict(dict):
    def __missing__(self, key):
        return ""


class AlertFormatter(string.Formatter):
    """{name:singular|plural} picks a word by the value: {gained:Point|Points} -> "Point" for 1 (or "an"/"a"),
    "Points" for anything else. Other format specs work as usual."""
    def format_field(self, value, spec):
        if "|" in spec:
            one, many = spec.split("|", 1)
            return one if str(value).strip().lower() in ("1", "a", "an", "one") else many
        try:
            return super().format_field(value, spec)
        except (ValueError, TypeError):
            return str(value)


def fmt(template, values):
    try:
        return AlertFormatter().vformat(template or "", (), SafeDict(values))
    except Exception:
        return template or ""


WIN_SOUND_FILES = {
    "message": ["Windows Notify Messaging.wav", "Windows Notify.wav"],
    "warning": ["Windows Exclamation.wav", "Windows Notify.wav"],
    "alarm": ["Alarm01.wav", "Windows Critical Stop.wav"],
    "bell": ["Windows Ding.wav", "ding.wav"],
    "complete": ["tada.wav", "Windows Notify.wav"],
}
# PowerShell snippets. Text always travels in environment variables, never inside the script.
PS_TOAST = r"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$x = $t.GetElementsByTagName('text')
$x.Item(0).AppendChild($t.CreateTextNode($env:LK_TITLE)) > $null
$x.Item(1).AppendChild($t.CreateTextNode($env:LK_BODY)) > $null
$n = [Windows.UI.Notifications.ToastNotification]::new($t)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe').Show($n)
"""
PS_SPEAK = r"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
  if ($env:LK_VOICE -like 'female*') { $s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::Female) }
  elseif ($env:LK_VOICE -like 'male*') { $s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::Male) }
  elseif ($env:LK_VOICE -like 'child*') { $s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::Female, [System.Speech.Synthesis.VoiceAge]::Child) }
} catch {}
$s.Rate = [int]$env:LK_RATE
if ($env:LK_VOLUME) { $s.Volume = [int]$env:LK_VOLUME }
$s.Speak($env:LK_TEXT)
"""


def powershell(script, env, wait=False, timeout=60):
    exe = shutil.which("powershell") or os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                                                     "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    import base64
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")  # PowerShell's -EncodedCommand format
    args = [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]
    full_env = {**os.environ, **env}
    if wait:
        return subprocess.run(args, env=full_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=timeout, **NOWIN)
    return subprocess.Popen(args, env=full_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **NOWIN)


def play_wav_windows(path, wait=False):
    import winsound
    flags = winsound.SND_FILENAME | winsound.SND_NODEFAULT | (0 if wait else winsound.SND_ASYNC)
    winsound.PlaySound(path, flags)


class Notifier:
    def __init__(self):
        if IS_WIN:
            self.notify_send = "windows-toast"
            self.player = "winsound"
            self.tts = "windows-voices"
        else:
            self.notify_send = shutil.which("notify-send")
            self.player = next((p for p in ("pw-play", "paplay", "ogg123", "canberra-gtk-play") if shutil.which(p)), None)
            self.tts = next((p for p in ("spd-say", "espeak-ng", "espeak") if shutil.which(p)), None)

    def _spawn(self, args):
        try:
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, **NOWIN)
        except Exception:
            pass

    @staticmethod
    def _play_windows(path, vol):
        """winsound has no volume: play a quieter copy of the file (then delete it)."""
        if vol >= 0.999:
            play_wav_windows(path)
            return

        def run():
            fd, tmp = tempfile.mkstemp(suffix=".wav", prefix="lorekeeper-snd-")
            os.close(fd)
            try:
                play_wav_windows(scale_wav(path, vol, tmp), wait=True)
            except Exception as exc:
                print(f"[alert] {exc}", file=sys.stderr)
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        threading.Thread(target=run, daemon=True).start()

    def sound_path(self, sound):
        if not sound or sound == "none":
            return None
        if os.path.isfile(os.path.expanduser(sound)):
            return os.path.expanduser(sound)
        if IS_WIN:
            media = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Media")
            for name in WIN_SOUND_FILES.get(sound, WIN_SOUND_FILES["bell"]):
                p = os.path.join(media, name)
                if os.path.isfile(p):
                    return p
            return None
        for name in SOUND_FILES.get(sound, SOUND_FILES["bell"]):
            for d in SOUND_DIRS:
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    return p
        return None

    # ---- speech ---------------------------------------------------------
    ESPEAK_VARIANTS = {"male1": "en-us", "male2": "en-us+m3", "male3": "en-us+m7", "female1": "en-us+f3",
                       "female2": "en-us+f4", "female3": "en-us+f2", "child_male": "en-us+m1", "child_female": "en-us+f1"}
    _speech_lock = threading.Lock()

    @staticmethod
    def piper_exe():
        for p in (os.path.join(PIPER_VENV, VENV_BIN, "piper" + EXE), shutil.which("piper"),
                  None if IS_WIN else os.path.expanduser("~/.local/bin/piper"), os.path.join(PIPER_DIR, "piper", "piper" + EXE)):
            if p and os.path.isfile(p) and (IS_WIN or os.access(p, os.X_OK)):
                return p
        return None

    @staticmethod
    def piper_kind(exe=None):
        exe = exe or Notifier.piper_exe()
        if not exe:
            return None
        return "standalone" if exe.startswith(os.path.join(PIPER_DIR, "")) else "modern"

    @staticmethod
    def piper_model(name):
        name = (name or "").strip()
        if not name:
            return None
        for cand in (os.path.expanduser(name), os.path.join(VOICES_DIR, name), os.path.join(VOICES_DIR, name + ".onnx")):
            if os.path.isfile(cand) and cand.endswith(".onnx"):
                return cand
        return None

    @staticmethod
    def piper_config(model):
        """Return a config the 2023 standalone Piper can load.

        Newer voices map multi-letter phonemes (e.g. the diphthong "aɪ") to single ids;
        the standalone Piper refuses those. We write a copy without them, so Piper falls
        back to the individual letters, which the voice also knows."""
        src = model + ".json"
        dst = model + ".lk.json"
        try:
            if os.path.isfile(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
                return dst
            with open(src, encoding="utf-8") as fh:
                conf = json.load(fh)
            changed = False
            idmap = conf.get("phoneme_id_map") or {}
            bad = [k for k in idmap if len(k) != 1]
            for k in bad:
                del idmap[k]
                changed = True
            pmap = conf.get("phoneme_map") or {}
            for k in list(pmap):
                vals = pmap[k] if isinstance(pmap[k], list) else [pmap[k]]
                if len(k) != 1 or any(len(v) != 1 for v in vals):
                    del pmap[k]
                    changed = True
            if not changed:
                return src
            with open(dst, "w", encoding="utf-8") as fh:
                json.dump(conf, fh, ensure_ascii=False)
            return dst
        except (OSError, ValueError):
            return src

    def speak(self, cfg, text):
        """Speak text with the configured engine. Never blocks the caller."""
        if not text:
            return
        threading.Thread(target=self._speak, args=(dict(cfg), text), daemon=True).start()

    def _speak(self, cfg, text, fallback=True):
        """Speak and return None, or an error message. Falls back to the system voice if Piper fails."""
        if cfg.get("tts_strip_ranks", True):
            text = strip_ranks(text)
        text = finish_sentence(text)
        engine = cfg.get("tts_engine", "system")
        rate = max(-100, min(100, int(float(cfg.get("tts_rate") or 0))))
        with self._speech_lock:  # queue alerts instead of talking over each other
            try:
                if engine == "piper":
                    err = self._speak_piper(cfg, text, rate)
                    if err:
                        print(f"[tts] {err}", file=sys.stderr)
                        if fallback:
                            self._speak_system(cfg, text, rate)
                    return err
                if engine == "custom":
                    self._speak_custom(cfg.get("tts_command") or "", text)
                else:
                    self._speak_system(cfg, text, rate)
            except Exception as exc:
                print(f"[tts] {exc}", file=sys.stderr)
                return str(exc)
        return None

    def _speak_system(self, cfg, text, rate):
        voice = cfg.get("tts_voice") or "female1"
        vol = volume_of(cfg, "voice_volume")
        if IS_WIN:
            powershell(PS_SPEAK, {"LK_TEXT": text, "LK_VOICE": voice, "LK_RATE": str(round(rate / 10)),
                                  "LK_VOLUME": str(round(100 * vol))}, wait=True)
            return
        if self.tts == "spd-say":   # -i: -100 (silent) .. 100 (full)
            subprocess.run(["spd-say", "-w", "-t", voice, "-r", str(rate), "-i", str(round(vol * 200 - 100)), "--", text],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        elif self.tts in ("espeak-ng", "espeak"):
            wpm = int(175 * (1 + rate / 200.0))
            subprocess.run([self.tts, "-v", self.ESPEAK_VARIANTS.get(voice, "en-us"), "-s", str(wpm),
                            "-a", str(round(100 * vol)), "--", text],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)

    def _speak_piper(self, cfg, text, rate):
        exe, model = self.piper_exe(), self.piper_model(cfg.get("piper_voice"))
        if not exe:
            return "Piper isn't installed - press Install Piper."
        if not model:
            return f"Voice '{cfg.get('piper_voice')}' isn't downloaded."
        if not os.path.isfile(model + ".json"):
            return f"{os.path.basename(model)}.json is missing - download the voice again."
        fd, wav = tempfile.mkstemp(suffix=".wav", prefix="lorekeeper-")
        os.close(fd)
        try:
            # Only the 2023 standalone build needs the compatibility copy of the voice config.
            conf = self.piper_config(model) if self.piper_kind(exe) == "standalone" else model + ".json"
            base = [exe, "--model", model, "--config", conf, "--output_file", wav]
            args = base + (["--length_scale", f"{1 - rate / 200.0:.2f}"] if rate else [])
            r = subprocess.run(args, input=text.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60, **NOWIN)
            if r.returncode != 0 and rate:  # older piper builds spell options differently
                r = subprocess.run(base, input=text.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60, **NOWIN)
            if r.returncode != 0:
                tail = [l for l in r.stderr.decode(errors="replace").strip().splitlines() if l.strip()][-4:]
                return f"Piper failed on {os.path.basename(model)} (exit {r.returncode}): " + " / ".join(tail)
            if os.path.getsize(wav) < 100:
                return f"Piper produced no audio with {os.path.basename(model)}."
            pad_wav(wav)   # players often stop a moment early: keep the last word out of the part that's cut
            scale_wav(wav, volume_of(cfg, "voice_volume"))
            if IS_WIN:
                play_wav_windows(wav, wait=True)
                return None
            player = next((p for p in ("pw-play", "paplay", "aplay") if shutil.which(p)), None)
            if not player:
                return "No audio player found (install pipewire-utils)."
            subprocess.run([player, wav], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            return None
        except subprocess.TimeoutExpired:
            return f"Piper took too long with {os.path.basename(model)}."
        finally:
            try:
                os.unlink(wav)
            except OSError:
                pass

    @staticmethod
    def _speak_custom(template, text):
        if not template.strip():
            return
        if IS_WIN:
            # cmd.exe expands %LK_TEXT%; the text itself never becomes part of the command line
            cmd = template.replace("{text}", '"%LK_TEXT%"') if "{text}" in template else template + ' "%LK_TEXT%"'
            subprocess.run(["cmd", "/d", "/c", cmd], env={**os.environ, "LK_TEXT": text.replace('"', "'")},
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, **NOWIN)
            return
        if any(c in template for c in "|;&><"):
            # shell pipeline: pass the text through an environment variable, never pasted into the command
            cmd = template.replace("{text}", '"$LK_TEXT"')
            subprocess.run(["sh", "-c", cmd], env={**os.environ, "LK_TEXT": text},
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        else:
            args = [text if a == "{text}" else a.replace("{text}", text) for a in shlex.split(template)]
            if "{text}" not in template:
                args.append(text)
            subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)

    def fire(self, cfg, title, body, sound, speak):
        if IS_WIN:
            try:
                if cfg.get("desktop_notifications"):
                    powershell(PS_TOAST, {"LK_TITLE": title or APP, "LK_BODY": body or " "})
                if cfg.get("desktop_sound") and volume_of(cfg, "sound_volume") > 0:
                    p = self.sound_path(sound)
                    if p and p.lower().endswith(".wav"):
                        self._play_windows(p, volume_of(cfg, "sound_volume"))
            except Exception as exc:
                print(f"[alert] {exc}", file=sys.stderr)
            if cfg.get("text_to_speech") and speak:
                self.speak(cfg, speak)
            return
        if cfg.get("desktop_notifications") and self.notify_send:
            self._spawn([self.notify_send, "-a", APP, "-u", "critical" if sound == "alarm" else "normal",
                         title or APP, body or ""])
        vol = volume_of(cfg, "sound_volume")
        if cfg.get("desktop_sound") and self.player and vol > 0:
            p = self.sound_path(sound)
            if p:
                if self.player == "canberra-gtk-play":
                    import math
                    self._spawn([self.player, "-f", p, "-V", f"{20 * math.log10(vol):.1f}"])
                elif self.player == "pw-play":
                    self._spawn([self.player, f"--volume={vol:.2f}", p])
                elif self.player == "paplay":
                    self._spawn([self.player, f"--volume={round(65536 * vol)}", p])
                else:
                    self._spawn([self.player, p])
        if cfg.get("text_to_speech") and speak:
            self.speak(cfg, speak)


# --------------------------------------------------------------------------
# History database
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS loot(id INTEGER PRIMARY KEY, ts INTEGER, off INTEGER, looter TEXT, item TEXT,
  qty INTEGER, source TEXT, zone TEXT, dest TEXT, value_cp INTEGER DEFAULT 0, UNIQUE(ts, off));
CREATE TABLE IF NOT EXISTS kills(id INTEGER PRIMARY KEY, ts INTEGER, off INTEGER, mob TEXT, zone TEXT,
  killer TEXT, ttk INTEGER, your_dmg INTEGER, total_dmg INTEGER, xp REAL DEFAULT 0, UNIQUE(ts, off));
CREATE INDEX IF NOT EXISTS loot_item ON loot(item);
CREATE INDEX IF NOT EXISTS loot_source ON loot(source);
CREATE INDEX IF NOT EXISTS kills_mob ON kills(mob);
"""


def db_path_for(log_path):
    base = os.path.splitext(os.path.basename(log_path))[0] or "default"
    return os.path.join(DATA_DIR, base + ".sqlite")


def open_db(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=10, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    con.executescript(quests.SCHEMA)
    return con


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------

class _NoOp:
    """Stands in for quests/notifier/files in a read-only engine that re-reads an old session."""
    notify_send = player = tts = None
    has_text_steps = False

    def __getattr__(self, name):
        return lambda *a, **k: None


class Engine:
    def __init__(self, cfg, view_of=None):
        self.cfg = cfg
        self.view = view_of is not None   # a read-only copy for looking at a past session
        self.lock = threading.RLock()
        if self.view:
            self.notifier = _NoOp()
            self.log_path = view_of.log_path
            self.char, self.server = view_of.char, view_of.server
            self.db = None
            self.db_path = None
            self.tailer = None
            self.reader_error = None
            self.compiled_alerts = []
            self.loot_watch = []
            self.alert_last = {}
            self.quests = _NoOp()
            self.spellbook = view_of.spellbook
            self.eqfiles = _NoOp()
            self.eqfiles_checked = 0
            self.line_log = None
            self.fight_archive = None
            self.reset_session()
            return
        self.notifier = Notifier()
        self.log_path = None
        self.db = None
        self.db_path = None
        self.char = None
        self.server = None
        self.tailer = None
        self.reader_error = None
        self._compile_alerts()
        self.quests = quests.QuestEngine(self)
        self.spellbook = spells.SpellBook(os.path.join(DATA_DIR, "spells.json"))
        self.eqfiles = eqfiles.EQFiles(os.path.join(DATA_DIR, "eqfiles"))
        self.eqfiles_checked = 0
        self.wikidata = wikidataset.Dataset(DATA_DIR, f"Lorekeeper/{VERSION} (EverQuest Legends log parser)")
        # item cards come from the wiki's daily dataset (what the wiki asks apps to use for bulk lookups); the
        # page-by-page lookup is only for an item the dataset doesn't have
        self.gearplan = gearplan.Planner(self._gear_lookup, self.spellbook.get,
                                         lambda: self.spellbook.view()["spells"], time.sleep)
        self.gearplan_thread = None
        self.gearplan_aa_state = {}
        self.reset_session()

    def _new_login(self, ts, live):
        """A login after the session began: start a fresh session from here (the old one stays in your log,
        under Session > previous sessions)."""
        for f in list(self.active.values()):
            self._close(f)
        self.reset_session()
        self.last_ts = None
        self.zone_entered = None
        self.session_login = ts
        if live:
            self.sessions_dirty = True

    def _save_cfg(self):
        if not self.view:
            save_config(self.cfg)

    # ---- session -----------------------------------------------------
    def reset_session(self):
        with self.lock:
            self.fight_seq = 0
            self.fights = []
            self.hidden_fights = []     # fights that weren't yours (marked, or nobody on your side took part)
            self._to_judge = []         # ended fights waiting a moment (for XP and loot) before that check
            self.active = {}
            self.friends = set()
            self.enemies = set()
            self.other_casts = {}       # spell (no rank, lower case) -> {"name", "by": {caster: game ts}}: others' casts
            self.zone = getattr(self, "zone", "Unknown")
            self.kills = []
            self.deaths = []
            self.friend_deaths = []
            self.xp_events = []
            self.level = getattr(self, "level", None)
            self.level_pct = None
            self.coin_events = []       # (ts, source, copper): every coin gain, so a run or zone can be totalled
            self.coin = CoinBook(self, {"corpse": 0, "split": 0, "merchant": 0, "autosell": 0, "rewards": 0, "items": 0})
            self.spent = 0
            self.spent_events = []      # (ts, copper)
            self.aa_events = []         # (ts, points gained)
            self.level_events = []      # (ts, new level)
            self.runs = []              # time in one zone: {"id", "zone", "start", "end", "entered", "partial"}
            self._cur_ts = None
            self.casts = {}
            self.last_song = None
            self.factions = {}
            self.skills = {}
            self.aa = {"earned": 0, "now": None}
            self.crawls = []
            self.trade = None
            self.killed_names = set()
            self.charmed = NameDict()   # charmed mob name -> owner, for this session only (names like "a scareling" are shared by many mobs)
            self.loot = []
            self.session_start = None
            self.session_login = None   # when the login that began this session happened, if the log shows it
            self.last_ts = None
            self.last_line_wall = time.time()
            self.last_kill = None
            self.parsed = 0
            self.unparsed = 0
            self.lines = deque(maxlen=400)
            self.alert_seq = getattr(self, "alert_seq", 0)
            self.alerts_fired = getattr(self, "alerts_fired", deque(maxlen=100))
            self.timers = []
            self.spell_timers = {}
            self.recasting = {}         # spell -> wall time you began casting it      # spell -> {"start", "end", "warned"}  (live only)
            self.last_cast = {}         # spell -> game ts of your last cast (for learning durations)
            self.dur_samples = {}
            self.pet_last_hit = None    # game ts your pet last did damage
            self.pet_seen = None        # game ts your pet was last active
            self.pet_holding = False    # told to hold or back off
            self.pet_idle_last_warn = None  # game ts of the last idle warning (repeats every pet_idle_seconds)
            self.combat_since = None    # start of your current stretch of combat (game ts)
            self.combat_last = None     # last time you attacked or were attacked
            self.engaged = {}           # enemy -> last time you attacked it or it attacked you
            self.pet_hit_on = {}        # enemy -> game ts your pet last swung at it
            self._charm_hostile = {}    # a charmed pet's name -> recent ts it swung at your side
            self._charm_act = {}        # a groupmate's charmed pet -> ts it last fought for them
            self.you_hit_on = {}        # enemy -> [first, last] game ts you (not your pet) attacked it
            self.cc_landed = {}         # mob -> (game ts, spell) when your mez/charm landed
            self.pending_fades = []     # wear-offs waiting one second to see if an "awakened by" follows
            self.records = {"hit": None, "crit": None, "fight_dps": None}
            self.replaying = False
            self._last_sweep = 0
            self.enc_seq = 0
            self.cur_enc = None
            self.enc_last = 0
            self.pending_xp = None
            self._ts_cache = {}

    # ---- log management ---------------------------------------------
    def open_log(self, path, replay="none"):
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        if self.tailer:
            self.tailer.stop()
            self.tailer.join(timeout=3)
        with self.lock:
            self.log_path = path
            m = re.match(r"eqlog_(.+?)_(.+?)\.txt$", os.path.basename(path), re.I)
            self.char, self.server = (m.group(1), m.group(2)) if m else (None, None)
            self.zone = "Unknown"
            self.zone_entered = None
            self.level = None
            self.reset_session()
            if self.db:
                self.db.close()
            self.db_path = db_path_for(path)
            self.db = open_db(self.db_path)
        self.cfg["log_path"] = path
        self._save_cfg()
        self.tailer = Tailer(self, path, replay)
        self.tailer.start()

    # ---- alerts ------------------------------------------------------
    def _compile_alerts(self):
        global SKIP_KB
        SKIP_KB = bool(self.cfg.get("skip_killing_blows"))   # (set with the other settings-derived state)
        compiled = []
        for a in self.cfg.get("alerts", []):
            if not a.get("enabled") or not a.get("pattern"):
                continue
            try:
                lists = self.cfg.get("spell_lists") or {}
                if a.get("match") == "regex":
                    rx = re.compile(expand_lists(a["pattern"], lists), 0 if a.get("case") else re.I)
                    compiled.append((a, rx, None))
                elif LIST_REF.search(a["pattern"]):
                    compiled.append((a, re.compile(expand_lists(a["pattern"], lists, regex=False), re.I), None))
                else:
                    compiled.append((a, None, a["pattern"].lower()))
            except (re.error, ValueError) as exc:
                print(f"[alerts] bad pattern in '{a.get('name')}': {exc}", file=sys.stderr)
        self.compiled_alerts = compiled
        self.loot_watch = [w.lower() for w in self.cfg.get("loot_watch", []) if w.strip()]
        self.alert_last = {}
        self._compile_spawn_watch()

    # ---- spawn watch: alert when a chosen enemy turns up --------------------------------------------------------
    # The log has no "spawned" line, but anything nearby that names it does: its buffs and spells landing
    # ("X's skin turns to stone."), it casting, emoting, saying or shouting something, hitting or being hit,
    # or a /con. The first such line alerts, and it reminds you
    # while it stays around and you aren't fighting it, every spawn_watch_repeat seconds. Fighting it (you, your
    # pet or your group) silences it; after it dies it stays quiet for spawn_watch_after_death seconds.
    def _compile_spawn_watch(self):
        names = [v.get("name") or k for k, v in (self.cfg.get("spawn_watch") or {}).items()]
        names = sorted({n.strip() for n in names if n and n.strip()}, key=len, reverse=True)
        self.spawn_re = re.compile(r"(?<![\w`])(" + "|".join(re.escape(n) for n in names) + r")(?![\w`])", re.I) \
            if names else None
        if not hasattr(self, "spawn_state"):
            self.spawn_state = {}

    def _spawn_check(self, ts, msg, live):
        m = self.spawn_re.search(msg)
        if not m:
            return
        key = m.group(1).lower()
        c = P_ANY_CHAT.match(msg) if ", '" in msg else None
        if c:
            # Chat never counts (tells, guild, group, channels, auctions, players' /say), except the enemy itself
            # saying or shouting something out loud ("Lord Kreizenn says, 'You dare...'"), which means it's here.
            if not (c.group(1).lower() == key and c.group(2) in ("says", "shouts") and not c.group(3).strip(" ,")):
                return
        if msg[m.end():m.end() + 9].lower() == "'s corpse":   # looting or dragging its corpse: it's dead
            return
        st = self.spawn_state.setdefault(key, {"seen": None, "since": None, "dead": False, "dead_ts": None,
                                               "engaged": None, "alerted": None, "line": None})
        d = P_YOU_SLAIN.match(msg) or P_SLAIN_BY.match(msg)
        if d and d.group(1).lower() == key:
            st.update(dead=True, dead_ts=ts, engaged=None, seen=ts, line=msg)
            return
        quiet_after = max(0, min(600, int(self.cfg.get("spawn_watch_after_death", 15) or 0)))
        if st["dead"] and ts - st["dead_ts"] < quiet_after:
            return   # the last lines of the kill (its spells fading, pets finishing up): not a new one yet
        fresh = st["dead"] or st["seen"] is None or ts - st["seen"] > 600
        st.update(seen=ts, dead=False, line=msg, since=ts if fresh else st["since"] or ts)
        # you, your pet or your group fighting it: no announcing while you're on it
        quiet_fighting = self.cfg.get("spawn_watch_fighting_quiet", True)
        if any(name.lower() == key and self._involved(f) for name, f in self.active.items()):
            st["engaged"] = ts
            if quiet_fighting:
                return
        elif st["engaged"] and ts - st["engaged"] < 60:   # the fight just went quiet for a moment
            if quiet_fighting:
                return
        else:
            st["engaged"] = None
        repeat = int(self.cfg.get("spawn_watch_repeat", 30) or 0)
        due = fresh or st["alerted"] is None or (repeat > 0 and ts - st["alerted"] >= max(10, repeat))
        if due:
            st["alerted"] = ts
            if live and self.cfg.get("spawn_watch_on", True):
                self._spawn_alert(m.group(1), key, msg)

    def _spawn_alert(self, found, key, line):
        name = (self.cfg.get("spawn_watch") or {}).get(key, {}).get("name") or found
        vals = SafeDict(name=name, line=line)
        title = fmt(self.cfg.get("spawn_watch_title") or "{name} is up", vals)
        self._fire("Spawn watch", title, line, self.cfg.get("spawn_watch_sound") or "alarm",
                   fmt(self.cfg.get("spawn_watch_speak") or "", vals))

    def spawn_watch_rows(self):
        out = []
        for key, v in (self.cfg.get("spawn_watch") or {}).items():
            st = self.spawn_state.get(key) or {}
            out.append({"name": v.get("name") or key, "seen": st.get("seen"), "since": st.get("since"),
                        "dead": st.get("dead", False), "engaged": bool(st.get("engaged")), "line": st.get("line")})
        return sorted(out, key=lambda r: r["name"].lower())

    def set_spawn_watch(self, name, on):
        name = re.sub(r"\s+", " ", name or "").strip()
        if not name:
            return
        w = dict(self.cfg.get("spawn_watch") or {})
        if on:
            w[name.lower()] = {"name": name}
        else:
            w.pop(name.lower(), None)
            self.spawn_state.pop(name.lower(), None)
        self.update_config({"spawn_watch": w})

    def update_config(self, new_cfg):
        if "alerts" in new_cfg:   # the page tags alerts with its own "_uid" etc.; never store those
            new_cfg["alerts"] = [{k: v for k, v in a.items() if not k.startswith("_")} for a in new_cfg["alerts"]]
        lists = new_cfg.get("spell_lists", self.cfg.get("spell_lists") or {})
        for name in lists:
            if not re.fullmatch(r"[A-Za-z0-9_\-]+", name):
                raise ValueError(f"Spell list names can only use letters, numbers, - and _ (not {name!r})")
        check = new_cfg.get("alerts", self.cfg.get("alerts", []) if "spell_lists" in new_cfg else [])
        for a in check:
            if a.get("pattern"):
                try:   # raises -> reported to the UI, naming the alert
                    re.compile(expand_lists(a["pattern"], lists, regex=a.get("match") == "regex"))
                except (re.error, ValueError) as exc:
                    raise ValueError(f"{a.get('name') or 'An alert'}: {exc}")
        with self.lock:
            if "alerts" in new_cfg:
                keep = {alert_key(a) for a in new_cfg["alerts"]}
                trash_alerts(self.cfg, [a for a in self.cfg.get("alerts", []) if alert_key(a) not in keep])
            self.cfg.update(new_cfg)
            self._save_cfg()
            if new_cfg.get("hide_bystander_fights") is False:   # turned off: bring back what it had hidden
                self.restore_fights([f.id for f in self.hidden_fights if f.hidden == "auto"], remember=False)
            self._compile_alerts()
            if "custom_quests" in new_cfg:
                self.quests.reload_checklists()

    # -- deleted alerts & resets ----------------------------------------------------------------------------
    def alerts_trash_view(self):
        have = {a.get("name") for a in self.cfg.get("alerts", [])}
        trashed = {t["alert"].get("name") for t in self.cfg.get("alerts_trash", [])}
        builtin = {a["name"] for a in DEFAULT_ALERTS}
        missing = [a for a in DEFAULT_ALERTS if a["name"] not in have and a["name"] not in trashed]
        return {"trash": [{"id": i, "alert": t["alert"], "deleted": t["deleted"],
                           "builtin": t["alert"].get("name") in builtin} for i, t in enumerate(self.cfg.get("alerts_trash", []))],
                "missing_builtin": missing, "defaults": DEFAULT_ALERTS}

    def restore_alert(self, ident):
        """ident: an index into the trash, or "builtin:<name>" for a shipped alert that's no longer listed."""
        if isinstance(ident, str) and ident.startswith("builtin:"):
            a = next((x for x in DEFAULT_ALERTS if x["name"] == ident[8:]), None)
            if a is None:
                raise ValueError("No built-in alert by that name")
            alert = json.loads(json.dumps(a))
        else:
            trash = self.cfg.get("alerts_trash", [])
            i = int(ident)
            if not 0 <= i < len(trash):
                raise ValueError("That alert isn't in the deleted list any more")
            alert = trash.pop(i)["alert"]
        names = [a["name"] for a in DEFAULT_ALERTS]
        if alert.get("name") in names:   # built-ins go back to their usual spot
            order = {n: k for k, n in enumerate(names)}
            pos = next((k for k, a in enumerate(self.cfg["alerts"])
                        if order.get(a.get("name"), 10 ** 6) > order[alert["name"]]), len(self.cfg["alerts"]))
            self.cfg["alerts"].insert(pos, alert)
        else:
            self.cfg["alerts"].insert(0, alert)
        self._save_cfg()
        self._compile_alerts()

    def forget_trashed(self, ident):
        trash = self.cfg.get("alerts_trash", [])
        if ident == "all":
            trash.clear()
        else:
            i = int(ident)
            if 0 <= i < len(trash):
                trash.pop(i)
        self._save_cfg()

    def reset_settings(self, group=None, everything=False, alert=None):
        fresh = json.loads(json.dumps(DEFAULT_CONFIG))
        if alert:   # one built-in alert back to how it shipped, in place
            d = next((a for a in fresh["alerts"] if a["name"] == alert), None)
            if d is None:
                raise ValueError("That isn't a built-in alert")
            for k, a in enumerate(self.cfg["alerts"]):
                if a.get("name") == alert:
                    self.cfg["alerts"][k] = d
                    break
            else:
                self.cfg["alerts"].append(d)
        else:
            if everything:
                keys = [k for k in fresh if k not in KEEP_ON_RESET_ALL]
            elif group in RESET_GROUPS:
                keys = RESET_GROUPS[group]
            else:
                raise ValueError("Nothing to reset")
            if "alerts" in keys:   # your own and edited alerts go to the deleted list, not into thin air
                shipped = {json.dumps(a, sort_keys=True) for a in DEFAULT_ALERTS}
                trash_alerts(self.cfg, [a for a in self.cfg.get("alerts", [])
                                        if json.dumps(a, sort_keys=True) not in shipped])
            for k in keys:
                self.cfg[k] = fresh[k]
        self._save_cfg()
        self._compile_alerts()

    def _check_alerts(self, msg):
        now = time.time()
        low = None
        line_spell = False
        for a, rx, text in self.compiled_alerts:
            if rx is not None:
                m = rx.search(msg)
                if not m:
                    continue
                values = m.groupdict()
            else:
                if low is None:
                    low = msg.lower()
                if text not in low:
                    continue
                values = {}
            values = {k: (v or "") for k, v in values.items()}
            src = a.get("spell_from") or "any"
            if src != "any":
                if values.get("spell"):
                    who = values.get("who") or values.get("caster")
                    if who:   # the line names the caster ("Bob begins casting Complete Heal.")
                        mine, ally = who == "You", self.is_ally(who)
                    else:
                        mine, ally = self.cast_by_me(values["spell"]), self.cast_by_ally(values["spell"])
                else:   # no (?P<spell>) in the pattern: work out which recent cast this line is about
                    if line_spell is False:
                        line_spell = self._line_spell(msg)
                    caster = line_spell[1] if line_spell else None
                    mine, ally = caster == "You", bool(caster) and caster != "You"
                if not {"mine": mine, "ally": ally and not mine, "ours": mine or ally,
                        "not_mine": not mine, "not_ours": not mine and not ally}.get(src, True):
                    continue
            values["line"] = msg
            values["zone"] = self.zone
            name = a.get("name", "")
            cd = float(a.get("cooldown") or 0)
            if cd and now - self.alert_last.get(name, 0) < cd:
                continue
            self.alert_last[name] = now
            title = fmt(a.get("title") or name, values)
            body = fmt(a.get("body"), values)
            if self.cfg.get("tts_strip_ranks", True):
                # "Tepid Deeds V" -> "Tepid Deeds": the rank always ends a spell name, so take it off the value
                # itself; a lone V or X can't be told from a word once it's inside a sentence.
                say_vals = {k: (RANK_TAIL.sub("", v) if k not in ("line", "zone") and " " in v else v)
                            for k, v in values.items()}
            else:
                say_vals = values
            speak = fmt(a.get("speak"), say_vals)
            delay = float(a.get("delay") or 0)
            if delay > 0:
                self.timers = [t for t in self.timers if t["label"] != title]
                self.timers.append({"label": title, "body": body, "sound": a.get("sound"), "speak": speak,
                                    "start": now, "fire_at": now + delay, "name": name})
            else:
                self._fire(name, title, body, a.get("sound"), speak)

    def is_ally(self, who):
        """Someone on your side: in your group, or fighting alongside you this session (and their pets)."""
        if not who or who == "You":
            return False
        n = norm_name(who)
        group = {g.lower() for g in self.cfg.get("group_members") or []}
        if n.lower() in group:
            return True
        if n in self.enemies:
            return False
        if n in self.friends:
            return True
        owner = (self.cfg.get("pet_owners") or {}).get(n) or self.charmed.get(n)
        return bool(owner) and (owner == "You" or owner.lower() in group or owner in self.friends)

    def cast_by_ally(self, spell, within=600):
        """Did someone on your side begin casting (or singing) this spell lately? Ranks are ignored."""
        casters = ((getattr(self, "other_casts", None) or {}).get(RANK_TAIL.sub("", spell).lower()) or {}).get("by", {})
        now = self.last_ts or 0
        return any(now - t <= within and self.is_ally(w) for w, t in casters.items())

    def _line_spell(self, msg):
        """(spell, caster) for a line about a spell you or an ally cast in the last 12 s: the line names the
        spell, or it is the spell's landing message ("a gnoll pup's head nods."). None if neither."""
        now = self.last_ts or 0
        cands = [(t, sp, "You") for sp, t in self.last_cast.items() if now - t <= 12]
        for entry in (getattr(self, "other_casts", None) or {}).values():
            for w, t in entry["by"].items():
                if now - t <= 12 and self.is_ally(w):
                    cands.append((t, entry["name"], w))
        if not cands:
            return None
        low = msg.lower()
        for t, sp, who in sorted(cands, reverse=True):
            base = RANK_TAIL.sub("", sp).lower()
            if base and base in low:
                return sp, who
            ws = self.spellbook.get(sp)
            suf = landing_suffix(ws.get("on_other")) if ws else None
            if suf and low.endswith(suf) and len(low) > len(suf):
                return sp, who
        if P_CC_LANDED.match(msg):
            cc = [(t, sp, who) for t, sp, who in cands if CC_SPELL_RE.match(sp)]
            if cc:
                t, sp, who = max(cc)
                return sp, who
        return None

    def cast_by_me(self, spell):
        """Did you cast (or sing) this spell in the last 10 minutes? Weapon procs, clickies and other people's
        spells never show "You begin casting", so they don't count. Ranks are ignored."""
        base = RANK_TAIL.sub("", spell).lower()
        now = self.last_ts or 0
        return any(now - t <= 600 and RANK_TAIL.sub("", sp).lower() == base for sp, t in self.last_cast.items())

    def _fire(self, name, title, body, sound, speak):
        if speak and self.cfg.get("tts_strip_ranks", True):
            speak = strip_ranks(speak)
        self.alert_seq += 1
        self.alerts_fired.append({"id": self.alert_seq, "name": name, "title": title, "body": body,
                                  "sound": sound, "speak": speak, "wall": time.time()})
        self.notifier.fire(self.cfg, title, body, sound, speak)

    def _watch_reader(self):
        """Restart the log reader where it left off if it ever stops."""
        t = self.tailer
        if t is None or t.is_alive() or t._halt.is_set() or not self.log_path:
            return
        self.reader_restarts = getattr(self, "reader_restarts", 0) + 1
        print(f"[reader] restarting at byte {t.pos} ({self.reader_error})", file=sys.stderr)
        self.tailer = Tailer(self, self.log_path, "none", resume_at=t.pos)
        self.tailer.start()

    # ---- gear planner ----------------------------------------------------------------------------------
    def _gear_lookup(self, name, refresh=False):
        if self.wikidata.items is not None:
            # everything the wiki has is in its dataset: an item that isn't there has no card (quest items and
            # the like), and asking the wiki page by page would only be refused
            return self.wikidata.lookup(name)
        return item_wiki().lookup(name, refresh=refresh)

    def _gear_key(self):
        return f"{self.char}_{self.server}" if self.char else "default"

    def gear_settings(self):
        return dict(gearplan.DEFAULTS, **((self.cfg.get("gear_plans") or {}).get(self._gear_key()) or {}))

    def save_gear_settings(self, settings):
        keep = {k: settings[k] for k in gearplan.DEFAULTS if k in settings}
        keep["trio"] = [c for c in keep.get("trio") or [] if c in gearplan.CLASSES][:3]
        keep["weights"] = {k: float(v) for k, v in (keep.get("weights") or {}).items()
                           if k in gearplan.WEIGHT_KEYS and v not in (None, "")}
        keep["minimums"] = {k: float(v) for k, v in (keep.get("minimums") or {}).items()
                            if k in gearplan.WEIGHT_KEYS and v not in (None, "", 0)}
        lv = keep.get("level")
        keep["level"] = int(lv) if str(lv or "").strip().isdigit() else None
        if "race" in keep:
            keep["race"] = keep["race"] if keep["race"] in gearplan.RACE_BASE else ""
        num = lambda v: int(float(str(v).strip())) if re.fullmatch(r"\d+(\.\d+)?", str(v if v is not None else "").strip()) else None
        if "cap" in keep:
            keep["cap"] = num(keep["cap"]) or None
        if "buff_room" in keep:
            keep["buff_room"] = num(keep["buff_room"]) or 0
        if "sources" in keep:
            keep["sources"] = [x for x in (keep.get("sources") or []) if x in gearplan.DAMAGE_SOURCES]
        if "effects" in keep:   # {effect name: {"value": points or None, "must": bool}}
            eff = {}
            for name, v in (keep.get("effects") or {}).items():
                if not isinstance(v, dict) or not str(name).strip():
                    continue
                val = v.get("value")
                val = float(val) if re.fullmatch(r"-?\d+(\.\d+)?", str(val if val is not None else "").strip()) else None
                if val is not None or v.get("must"):
                    eff[str(name).strip()[:100]] = {"value": val, "must": bool(v.get("must"))}
            keep["effects"] = eff
        if "caps" in keep:
            keep["caps"] = {k: num(v) for k, v in (keep.get("caps") or {}).items() if k in gearplan.ATTRS and num(v)}
        if "ranks" in keep:
            keep["ranks"] = {k: max(0, min(int(float(v)), gearplan.CAP_AAS[k][2]))
                             for k, v in (keep.get("ranks") or {}).items()
                             if k in gearplan.CAP_AAS and str(v).strip() not in ("", "None")
                             and re.fullmatch(r"\d+(\.\d+)?", str(v).strip())}
        plans = self.cfg.setdefault("gear_plans", {})
        plans[self._gear_key()] = dict(self.gear_settings(), **keep)
        self._save_cfg()

    def _seen_loot(self):
        """Single items looted in this log (by anyone), newest first: candidates for the upgrades list."""
        if not self.db_path or not os.path.exists(self.db_path):
            return {}
        con = open_db(self.db_path)
        try:
            out = {}
            for item, sources, zones, last in con.execute(
                    "SELECT item, GROUP_CONCAT(DISTINCT source), GROUP_CONCAT(DISTINCT zone), MAX(ts) FROM loot "
                    "GROUP BY item HAVING MAX(qty) <= 1 ORDER BY MAX(ts) DESC LIMIT 300"):
                out[eqfiles.base_item(item)] = {
                    "seen": [x for x in (sources or "").split(",") if x][:4],
                    "zones": [x for x in (zones or "").split(",") if x][:3], "last": last}
            return out
        finally:
            con.close()

    def gear_files(self):
        """How fresh the inventory and spellbook exports are, and why they may be out of date."""
        summ = self.eqfiles.summary()
        now = time.time()
        out = {}
        for kind in ("inventory", "spellbook"):
            f = summ.get(kind) or {}
            mt = f.get("mtime")
            info = {"label": f.get("label"), "command": f.get("command"), "path": f.get("path"), "mtime": mt,
                    "reasons": []}
            if not mt:
                info["reasons"].append("No export found yet.")
            else:
                age = now - mt
                days = age / 86400
                if kind == "inventory" and age > 86400:
                    info["reasons"].append(f"Saved {days:.0f} day{'s' if days >= 1.5 else ''} ago.")
                if kind == "spellbook" and days > 14:
                    info["reasons"].append(f"Saved {days:.0f} days ago.")
                if kind == "inventory" and self.db_path and os.path.exists(self.db_path):
                    con = open_db(self.db_path)
                    try:
                        n = con.execute("SELECT COUNT(*) FROM loot WHERE ts > ? AND (looter = 'You' OR lower(looter) = ?)",
                                        (int(mt), (self.char or "").lower())).fetchone()[0]
                    finally:
                        con.close()
                    if n:
                        info["reasons"].append(f"You've looted {n} item{'s' if n != 1 else ''} since it was saved.")
                ups = [lv for ts, lv in getattr(self, "level_events", []) if ts and ts > mt]
                if ups:
                    info["reasons"].append(f"You've reached level {max(ups)} since it was saved.")
            info["stale"] = bool(info["reasons"])
            out[kind] = info
        return out

    def gearplan_view(self):
        self.refresh_eqfiles()   # a new /outputfile export is noticed here too (at most every 10 s)
        p = self.gearplan
        return {"job": p.job, "result": gearplan.public(p.result), "settings": self.gear_settings(),
                "dataset": self.wikidata.info(),
                "planned_from": getattr(self, "gearplan_from", None),
                "files": self.gear_files(), "char": self.char, "level": getattr(self, "level", None),
                "classes": gearplan.CLASSES, "has_spells": bool(self.spellbook.names()),
                "stances": {n: {"classes": d["classes"].split(), "desc": d["desc"]} for n, d in gearplan.STANCES.items()},
                "invocations": {n: {"classes": d["classes"].split(), "desc": d["desc"]} for n, d in gearplan.INVOCATIONS.items()}}

    def gearplan_start(self, refresh=False):
        """Plan in the background. Returns False if no inventory export is loaded."""
        self.refresh_eqfiles(force=True)
        inv = self.eqfiles.get("inventory")
        if not inv:
            return False
        if self.gearplan_thread and self.gearplan_thread.is_alive():
            # new settings: stop the run in progress at its next item and plan again straight away (its wiki
            # lookups so far are kept)
            self.gearplan_pending = "refresh" if refresh else (getattr(self, "gearplan_pending", False) or True)
            self.gearplan.cancel = True
            return True
        self.gearplan.cancel = False
        self.gearplan_from = (self.eqfiles.summary().get("inventory") or {}).get("mtime")
        scribed = [x["name"] for x in (self.eqfiles.get("spellbook") or {}).get("spells", [])]
        settings, level, seen = self.gear_settings(), getattr(self, "level", None), self._seen_loot()
        balances = {}
        if self.db_path and os.path.exists(self.db_path):   # motes and fragments, for the level-up list
            try:
                balances = {r["name"]: r.get("balance", 0) for r in self.quests.currency_view(self.db_path)}
            except Exception as exc:
                print(f"[gearplan] couldn't read currencies: {exc}", file=sys.stderr)

        log_path = self.log_path

        def work():
            before = self.wikidata.meta.get("version")
            self.gearplan.job = {"state": "looking", "phase": "dataset", "done": 0, "total": None}
            self.wikidata.ensure(progress=lambda size: self.gearplan.job.update(download=size))
            if self.wikidata.meta.get("version") != before or refresh:
                self.gearplan.cards = {}   # a new day's data: read the cards again
                self.gearplan.failed = {}
            self.gearplan.dataset = self.wikidata.info()
            if log_path:   # reincarnation and AA ranks, from the whole log (only new lines after the first time)
                try:
                    self.gearplan.aa_ranks = dict(gearplan.scan_aa_ranks(log_path, self.gearplan_aa_state))
                except OSError as exc:
                    print(f"[gearplan] couldn't read AA ranks: {exc}", file=sys.stderr)
            self.gearplan.run(inv, scribed, settings, level, seen, refresh=refresh, balances=balances)
            again = getattr(self, "gearplan_pending", False)
            self.gearplan_pending = False
            if again:   # settings changed while it ran
                self.gearplan_thread = None
                self.gearplan_start(refresh=again == "refresh")
            elif self.gearplan.cancel:   # new settings came in just as it finished: plan again with them
                self.gearplan_thread = None
                self.gearplan_start()
        self.gearplan.job = {"state": "looking", "done": 0, "total": None}
        self.gearplan_thread = threading.Thread(target=work, daemon=True)
        self.gearplan_thread.start()
        return True

    def refresh_eqfiles(self, force=False):
        """Re-read /outputfile exports that are new or rewritten (checked every 10 s)."""
        now = time.time()
        if not force and now - self.eqfiles_checked < 10:
            return []
        self.eqfiles_checked = now
        changed = self.eqfiles.refresh(self.log_path, self.char)
        if "inventory" in changed:
            path = (self.eqfiles.summary()["inventory"] or {}).get("path")
            if path:
                with self.lock:
                    try:
                        self.quests.sync_inventory(path)   # Plane of Sky item counts start from the export
                    except Exception as exc:
                        print(f"[eqfiles] quest inventory sync failed: {exc}", file=sys.stderr)
        return changed

    def tick(self):
        """Called every second from a background thread."""
        try:
            self._watch_reader()
        except Exception as exc:
            print(f"[reader] watchdog: {exc}", file=sys.stderr)
        try:
            self.refresh_eqfiles()
        except Exception as exc:
            print(f"[eqfiles] {exc}", file=sys.stderr)
        with self.lock:
            now = time.time()
            due = [t for t in self.timers if t["fire_at"] <= now]
            if due:
                self.timers = [t for t in self.timers if t["fire_at"] > now]
                for t in due:
                    self._fire(t["name"], t["label"], t["body"], t["sound"], t["speak"])
            if self.last_ts is not None and not self.replaying:
                est = self.last_ts + int(now - self.last_line_wall)
                self._sweep(est)
                self._check_spell_timers(now)
                # EQ can write lines in delayed bursts; don't judge the pet on seconds the log hasn't shown yet
                self._check_pet_idle(min(est, self.last_ts + 3))

    # ---- spell fade timers & pet idle ----------------------------------
    def spell_duration(self, spell, use_set=True):
        """(seconds, source) for a spell: your own setting wins; then what was learned from the log
        (2+ fades); then the wiki; then a single learned fade, which beats having no timer at all."""
        st = (self.cfg.get("spell_timers") or {}).get(spell) or {}
        if use_set and st.get("duration"):
            return float(st["duration"]), "set"
        lr = (self.cfg.get("spell_learned") or {}).get(spell)
        if lr and lr[1] >= 2:
            return float(lr[0]), "learned"
        ws = self.spellbook.get(spell)
        if ws and ws.get("duration_s"):
            return float(ws["duration_s"]), "wiki"
        if lr and lr[0]:
            return float(lr[0]), "learned"
        return None, None

    def spell_timer_enabled(self, spell):
        st = (self.cfg.get("spell_timers") or {}).get(spell)
        if st and "enabled" in st:
            return bool(st["enabled"])
        # otherwise by effect: every spell whose wiki effects match a chosen group (Mez, Charm, Root by default)
        chosen = set(self.cfg.get("spell_fade_effects", DEFAULT_CONFIG["spell_fade_effects"]) or ())
        ws = self.spellbook.get(spell)
        if ws is not None and "effects" in ws:
            return bool(chosen & set(ws["effects"]))
        legacy = [n for k, names in (("charm", CHARM_SPELLS), ("mez", MEZ_SPELLS)) if k in chosen or
                  (k == "mez" and "root" in chosen) for n in [names]]   # no wiki data yet: the old built-in names
        return bool(legacy) and bool(re.match(rf"^(?:{'|'.join(legacy)})(?: [IVXL]+)?$", spell))

    def _start_spell_timer(self, spell, target=None, cast=None):
        """No target: a cast-time timer (until the spell is seen landing). With a target: that mob's timer.
        Several mobs can share a name (an AE mez on three "a gnoll pup"s): each landing from the same cast
        gets its own timer; each landing from a later cast is a re-mez, which restarts one of the earlier timers."""
        if not self.cfg.get("spell_fade_alert", True) or not self.spell_timer_enabled(spell):
            return
        dur, _ = self.spell_duration(spell)
        if not dur:
            return
        now = time.time()
        if not target:
            self.spell_timers[spell] = {"start": now, "end": now + dur, "warned": False, "spell": spell, "target": None}
            return
        # a re-mez restarts one of the countdowns an earlier cast started (the one due soonest); once every
        # mob with that name has been refreshed by this cast, another landing is one more mob
        older = [kt for kt in self._target_timers(target, spell) if kt[1].get("cast") != cast]
        if older:
            key = older[0][0]
        else:
            key, n = f"{spell} – {target}", 1
            while key in self.spell_timers:
                n += 1
                key = f"{spell} – {target} ({n})"
        self.spell_timers[key] = {"start": now, "end": now + dur, "warned": False, "spell": spell,
                                  "target": target, "cast": cast}

    def _lands_visibly(self, spell):
        """Does the log show this spell landing on a mob? (Then a per-mob countdown replaces the cast one.)"""
        ws = self.spellbook.get(spell) if spell else None
        return bool((ws and landing_suffix(ws.get("on_other"))) or CC_SPELL_RE.match(spell or ""))

    def _target_timers(self, target, spell=None):
        """[(key, timer)] on mobs with this name (and spell), the one due soonest first."""
        low = norm_name(target).lower()
        base = spell_base(spell) if spell else None
        return sorted(((k, t) for k, t in self.spell_timers.items() if t.get("target")
                       and norm_name(t["target"]).lower() == low and (base is None or spell_base(t.get("spell")) == base)),
                      key=lambda kt: kt[1]["end"])

    def _stop_spell_timer(self, spell, target=None, every=False):
        """Without a target: the spell's cast-time timer. With one: one mob's timer (mobs can share a name)."""
        if not target:
            base = spell_base(spell)
            for k, t in list(self.spell_timers.items()):
                if not t.get("target") and spell_base(t.get("spell")) == base:
                    del self.spell_timers[k]
            return
        for k, _ in self._target_timers(target, spell)[: None if every else 1]:
            del self.spell_timers[k]

    def _mob_died(self, victim):
        """A mob died: its CC timer goes (one of them, if several mobs share the name), and so do the timers
        on its pet, since an NPC's pet goes when its master does."""
        hit = self._target_timers(victim)
        if hit:
            del self.spell_timers[hit[0][0]]
        self.cc_landed.pop(norm_name(victim).lower(), None)
        owner = norm_name(victim).lower()
        pets = {}
        for k, t in self.spell_timers.items():
            tgt = t.get("target")
            if tgt and self._pet_owner(tgt) == owner:
                pets.setdefault(norm_name(tgt).lower(), []).append((t["end"], k))
        for name, timers in pets.items():   # one pet per master (several masters can share a name)
            for spell in {self.spell_timers[k]["spell"] for _, k in timers}:
                same = sorted((e, k) for e, k in timers if self.spell_timers.get(k, {}).get("spell") == spell)
                if same:
                    del self.spell_timers[same[0][1]]
            self.cc_landed.pop(name, None)

    def _pet_owner(self, name):
        """Lower-case owner of a pet named like "a goblin shaman`s pet", or one linked to its owner; else None."""
        m = P_PET.match(norm_name(name)) or P_NPC_PET.match(norm_name(name))
        if m:
            return norm_name(m.group(1)).lower()
        owner = (self.cfg.get("pet_owners") or {}).get(norm_name(name))
        return norm_name(owner).lower() if owner else None

    def _landing(self, msg, ts):
        """(target, spell) if this line is one of your recent casts landing on someone. Uses the spell's own
        wiki message ("Someone 's head nods." for Kelin's Lucid Lullaby, "Someone has been mesmerized."),
        falling back to the usual mez/charm wordings for spells without wiki data."""
        if msg.startswith("You") or len(msg) < 6:
            return None
        recent = [(t, sp) for sp, t in self.last_cast.items() if ts - t <= 12]
        if not recent:
            return None
        recent = sorted(((t, sp) for t, sp in recent if self.spell_timer_enabled(sp)), reverse=True)
        if not recent:
            return None
        low = msg.lower()
        generic = None
        for _, sp in recent:
            ws = self.spellbook.get(sp)
            suf = landing_suffix(ws.get("on_other")) if ws else None
            if suf:
                if low.endswith(suf) and len(low) > len(suf):
                    return msg[:-len(suf)].strip(), sp
            elif generic is None and CC_SPELL_RE.match(sp):
                generic = sp
        m = P_CC_LANDED.match(msg)
        if m:
            sp = generic
            if sp is None:   # a mez/charm wording, from a recent spell whose wiki message we couldn't match
                sp = next((sp for _, sp in recent if CC_SPELL_RE.match(sp)), None)
            if sp:
                return m.group(1), sp
        return None

    def _check_spell_timers(self, now):
        """Warn before spells fade. Timers that come due close together (an AE mez on several mobs)
        are announced as one alert; a spell you are re-casting right now is held back until it lands."""
        warn = float(self.cfg.get("spell_fade_warn", 6) or 0)
        for key, t in list(self.spell_timers.items()):
            if now > t["end"] + 3:
                del self.spell_timers[key]
            elif not t.get("target") and now - t["start"] > LAND_WAIT and self._lands_visibly(t.get("spell")):
                del self.spell_timers[key]   # it never landed (interrupted, out of range...): nothing to warn about
        recasting = {sp for sp, t in self.recasting.items() if now - t <= RECAST_HOLD}
        due = [t for t in self.spell_timers.values()
               if not t["warned"] and now >= t["end"] - warn and (t.get("spell") or "") not in recasting]
        if not due:
            return
        # pull in anything else due within the next few seconds, so it's one alert instead of several
        soon = [t for t in self.spell_timers.values() if not t["warned"] and t not in due
                and now >= t["end"] - warn - FADE_GROUP_SECONDS and (t.get("spell") or "") not in recasting]
        group = due + soon
        for t in group:
            t["warned"] = True
        by_spell = {}
        for t in group:
            by_spell.setdefault(t.get("spell") or "", []).append(t)
        left = max(0, round(min(t["end"] for t in group) - now))
        if len(by_spell) == 1:
            name, ts_ = next(iter(by_spell.items()))
            short = re.sub(r" [IVXL]+$", "", name)
            targets = [t["target"] for t in ts_ if t.get("target")]
            seen = {}
            for tg in targets:
                seen[tg] = seen.get(tg, 0) + 1
            named = ", ".join(tg + (f" ×{c}" if c > 1 else "") for tg, c in seen.items())   # "a gnoll pup ×2, Kabanab"
            vals = {"spell": short, "target": targets[0] if targets else "", "targets": named,
                    "count": len(targets) or 1, "seconds": left, "spells": short}
            if len(targets) > 1:
                title, body = f"{name} fading on {len(targets)} mobs", f"{named} · about {left}s left"
                tmpl = self.cfg.get("spell_fade_speak_many", DEFAULT_CONFIG["spell_fade_speak_many"])
            else:
                title = f"{name} fading" + (f" on {targets[0]}" if targets else "")
                body = f"about {left}s left"
                tmpl = self.cfg.get("spell_fade_speak_one", DEFAULT_CONFIG["spell_fade_speak_one"])
        else:
            names = [re.sub(r" [IVXL]+$", "", n) for n in by_spell]
            title = f"{len(group)} spells fading"
            body = ", ".join(f"{n}" + (f" ×{len(v)}" if len(v) > 1 else "") for n, v in zip(names, by_spell.values()))
            vals = {"spells": " and ".join(names[:3]), "spell": names[0], "target": "", "targets": "",
                    "count": len(group), "seconds": left}
            tmpl = self.cfg.get("spell_fade_speak_mixed", DEFAULT_CONFIG["spell_fade_speak_mixed"])
        speak = re.sub(r"\s{2,}", " ", fmt(tmpl or "", vals)).strip()   # an empty template means no speech
        self._fire("Spell fading", title, body, "warning", speak)

    def _wear_off(self, spell, target, ts, live):
        """Hold a wear-off for a moment: if '<target> has been awakened by' follows, it was a break."""
        landed = self.cc_landed.pop(norm_name(target).lower(), None)
        start = landed[0] if landed and landed[1] == spell else self.last_cast.get(spell)
        self.pending_fades.append({"spell": spell, "target": target.lower(), "ts": ts, "start": start})
        if live:
            self._stop_spell_timer(spell, target)

    def _awakened(self, target, ts, live):
        t = target.lower()
        self.pending_fades = [p for p in self.pending_fades if p["target"] != t]
        landed = self.cc_landed.pop(norm_name(target).lower(), None)
        if live and landed:
            self._stop_spell_timer(landed[1], target)

    def _flush_fades(self, ts):
        keep = []
        for p in self.pending_fades:
            if ts - p["ts"] >= 1:
                if p["start"] is not None:
                    self._learn_duration(p["spell"], p["ts"], p["start"])
            else:
                keep.append(p)
        self.pending_fades = keep

    def _cc_landed(self, target, spell, ts, live):
        """Your spell landed on a mob: give it its own countdown, from now."""
        target = self.canon(target)
        self.cc_landed[target.lower()] = (ts, spell)
        if self.is_charm_spell(spell):
            self.charmed[target] = "You"   # a charmed mob, not a summoned pet: forgotten when the charm breaks
            self._new_pet(ts)
        self.recasting.pop(spell, None)  # the cast has landed: warnings for mobs it missed can go ahead
        if live:
            self.spell_timers.pop(spell, None)  # the cast-time timer is replaced by per-mob ones
            self._start_spell_timer(spell, target, cast=self.last_cast.get(spell))

    def _learn_duration(self, spell, ts, start=None):
        """A real wear-off: the time since the spell landed (or was cast) is one duration sample."""
        if start is None:
            start = self.last_cast.get(spell)
        if start is None:
            return
        d = ts - start
        if not 4 <= d <= 7200:
            return
        samples = self.dur_samples.get(spell)
        if samples is None:
            # carry over what was learned before (other sessions, history scans) so one new fade can't replace it
            prev = (self.cfg.get("spell_learned") or {}).get(spell)
            samples = self.dur_samples[spell] = [prev[0]] * min(int(prev[1]), 24) if prev else []
        samples.append(d)
        del samples[:-25]
        ordered = sorted(samples)
        median = ordered[len(ordered) // 2]
        learned = self.cfg.setdefault("spell_learned", {})
        old = learned.get(spell)
        learned[spell] = [median, len(samples)]
        if old != learned[spell]:
            self._learned_dirty = True

    def _stretch_over(self):
        """A stretch of combat ended. If the pet was warned about and never acted in it, it's most likely
        gone (dismissed, suspended, charm broke, died out of sight): stop warning until it shows up again."""
        start = self.combat_since
        if start is not None and getattr(self, "pet_warned_in", None) == start \
                and (self.pet_last_hit or 0) < start:
            self.pet_seen = None
        self.pet_warned_in = None

    def _in_combat(self, ts, enemy=None):
        """You attacked or were attacked: extend (or start) the current stretch of combat."""
        if enemy:
            self.engaged[enemy] = ts
        if self.combat_last is None or ts - self.combat_last > COMBAT_WINDOW:
            if self.combat_last is not None:
                self._stretch_over()
            self.combat_since = ts
        if self.combat_last is None or ts > self.combat_last:
            self.combat_last = ts

    def _end_combat_if_clear(self, ts, gone=None):
        """A mob died (or you died/zoned): combat is over unless something else was fighting you just now."""
        if gone is not None:
            self.engaged.pop(gone, None)
        else:
            self.engaged.clear()
        if not any(ts - t <= COMBAT_WINDOW for t in self.engaged.values()):
            self._stretch_over()
            self.combat_last = self.combat_since = None

    def _note_attack(self, src, src_pet, enemy, ts, kind=None):
        if src == "You" and not src_pet and kind not in ("dot", "ds"):
            self._in_combat(ts, enemy)  # DoT ticks and damage shields keep going after you stop fighting
        if ((src_pet and src == "You") or src.startswith("You (")) and kind not in ("ds", "dot"):
            # (its damage shield or a DoT ticking isn't the pet attacking)
            self.pet_last_hit = self.pet_seen = ts
            self.pet_hit_on[enemy] = ts
            self.pet_holding = False
        elif src == "You" and kind not in ("dot", "ds"):   # DoT ticks and thorns aren't "what you're hitting"
            r = self.you_hit_on.get(enemy)
            if r is None or ts - r[1] > FIGHT_IDLE_SECONDS:
                self.you_hit_on[enemy] = [ts, ts]
            else:
                r[1] = ts

    def _check_pet_idle(self, now_ts):
        if not self.cfg.get("pet_idle_alert", True) or not self.active or getattr(self, "pet_holding", False):
            return   # (a pet you told to hold or back off isn't idle by mistake)
        if self.pet_seen is None or now_ts - self.pet_seen > PET_FORGET:
            return  # no pet seen lately (pets are also cleared when they die or sit out a whole fight)
        if self.combat_last is None or now_ts - self.combat_last > COMBAT_WINDOW:
            return  # you haven't attacked or been attacked in the last few seconds: not in combat
        idle = float(self.cfg.get("pet_idle_seconds", 18) or 18)
        mine = [f for f in self.active.values() if f.dmg_by("You") or f.taken_by("You")] or list(self.active.values())
        start = self.combat_since
        if now_ts - start < idle:
            return
        last = max(start, self.pet_last_hit or 0, self.pet_idle_last_warn or 0)
        if now_ts - last >= idle:
            self.pet_idle_last_warn = now_ts
            self.pet_warned_in = start
            target = max(mine, key=lambda f: f.last).enemy
            self._fire("Pet not attacking", "Pet isn't attacking", f"Fighting {target}", "warning", "Pet isn't attacking")
            return
        if not self.cfg.get("pet_target_alert", False):
            return
        # the mob you are hitting right now
        cur = [(r[1], e) for e, r in self.you_hit_on.items() if e in self.active and now_ts - r[1] <= 6]
        if not cur:
            return
        target = max(cur)[1]
        first = self.you_hit_on[target][0]
        since = max(first, self.pet_hit_on.get(target, 0), self.pet_idle_last_warn or 0)
        if now_ts - first >= idle and now_ts - since >= idle:
            self.pet_idle_last_warn = now_ts
            self._fire("Pet not attacking", "Pet isn't on your target", f"You're on {target}", "warning",
                       "Pet isn't on your target")

    # ---- helpers -----------------------------------------------------
    def _ts(self, m):
        key = m.group(1, 2, 3, 4, 5, 6)
        ts = self._ts_cache.get(key)
        if ts is None:
            if len(self._ts_cache) > 5000:
                self._ts_cache.clear()
            ts = int(time.mktime((int(key[5]), MONTHS.get(key[0], 1), int(key[1]), int(key[2]),
                                  int(key[3]), int(key[4]), 0, 0, -1)))
            self._ts_cache[key] = ts
        return ts

    def canon(self, raw):
        """norm_name, plus one spelling per mob: "Skeletal guardian" at the start of a sentence is the
        "skeletal guardian" seen elsewhere (named mobs, like players, are always capitalised, so they keep theirs)."""
        name = norm_name(raw)
        if not name:
            return name
        seen = self.__dict__.setdefault("_lower_names", set())
        if name[0].islower():
            if len(seen) > 20000:
                seen.clear()
            seen.add(name)
        elif name[0].isupper():
            low = name[0].lower() + name[1:]
            if low in seen:
                return low
        return name

    def who(self, raw):
        """Return (name, is_pet) with self references mapped to 'You'."""
        name = self.canon(raw)
        low = name.lower()
        if low in SELF_WORDS or (self.char and low == self.char.lower()):
            return "You", False
        m = P_PET.match(name)
        if m:
            owner = m.group(1)
            if owner.lower() in SELF_WORDS or owner.lower() == "your" or (self.char and owner.lower() == self.char.lower()):
                owner = "You"
            if self.cfg.get("merge_pets", True):
                return owner, True
            return f"{owner} ({m.group(2)})", False
        if low.startswith("your "):  # "Your pet"
            return ("You", True) if self.cfg.get("merge_pets", True) else ("You (pet)", False)
        owner = self.cfg.get("pet_owners", {}).get(name)
        if owner:
            o = "You" if owner == "You" or owner.lower() in SELF_WORDS or (self.char and owner.lower() == self.char.lower()) else owner
            return (o, True) if self.cfg.get("merge_pets", True) else (f"{o} ({name})", False)
        return name, False

    def _src(self, src_raw, tgt_raw, kind=None, ts=None):
        """Attacker, counting a charmed mob as your pet while it attacks someone other than your side.
        DoT ticks and damage shields aren't the pet turning on you: a DoT it put on your group before you
        charmed it keeps ticking, and thorns fire whoever started the swing."""
        src, pet = self.who(src_raw)
        passive = kind in ("dot", "ds")
        if pet and not passive and src == "You" and self.who(tgt_raw)[0] == "You" and norm_name(src_raw) in (self.cfg.get("pet_owners") or {}) \
                and not P_PET.match(norm_name(src_raw)):
            name = norm_name(src_raw)
            if any(self.is_charm_spell(sp) for sp in self.last_cast):   # a charm you cast turned on you
                self._charm_broke(name)
                return name, False
        if not pet and src in self.charmed:
            tgt = self.who(tgt_raw)[0]
            group = {g.lower() for g in self.cfg.get("group_members") or []}
            owner = self.charmed[src]
            if tgt == "You" or tgt.lower() in group or tgt in self.friends or tgt.lower() == owner.lower():
                # Something with a charmed pet's name hitting your side: usually another mob with the same name,
                # or an old DoT. Your charm ending shows as "worn off"; a groupmate's doesn't show in your log at
                # all. So only take it as the charm breaking when it keeps swinging at your side while the pet
                # does nothing else.
                if not passive:
                    # (with other mobs of that name already being fought, you can't tell them apart: leave it)
                    ts = ts if ts is not None else self._now_ts()
                    # a groupmate's pet: their log has the "worn off" line, yours doesn't, and it's often in a
                    # crowd of same-name mobs, so it takes a longer run of it
                    span, need = (6, 3) if owner == "You" else (12, 4)
                    hits = [t for t in self._charm_hostile.get(src, []) if ts - t <= span]
                    if not hits and src in self.active:
                        return src, False
                    hits.append(ts)
                    self._charm_hostile[src] = hits
                    last = self.pet_last_hit if owner == "You" else self._charm_act.get(src)
                    if len(hits) >= need and (last is None or ts - last > span):
                        self._charm_hostile.pop(src, None)
                        self._charm_broke(src)
                return src, False
            if tgt != "You" and tgt not in self.friends:
                if not passive and ts is not None:
                    self._charm_act[src] = ts   # the pet is fighting for its owner
                return (owner, True) if self.cfg.get("merge_pets", True) else (f"{owner} ({src})", False)
        return src, pet

    def is_charm_spell(self, spell):
        if not spell:
            return False
        if re.match(rf"^(?:{CHARM_SPELLS})(?: [IVXL]+)?$", spell):
            return True
        ws = self.spellbook.get(spell)
        return bool(ws and "charm" in (ws.get("effects") or []))

    def _ally_charm(self, msg, ts):
        """'X has been charmed.' after a groupmate (or another player) began casting a charm: X is their pet
        until it turns on your side, dies or is charmed again. (Your own charms are matched to your cast before
        this.) Returns True when it was taken as someone's charm."""
        m = P_HAS_BEEN_CHARMED.match(msg)
        if not m:
            return False
        target = self.canon(m.group(1))
        if not looks_npc(target):
            return False   # a player charmed by a mob
        best = None
        for entry in self.other_casts.values():
            if not self.is_charm_spell(entry.get("name")):
                continue
            for who, t in entry["by"].items():
                if ts - t <= 15 and not looks_npc(who) and who != "You" and (best is None or t > best[1]):
                    best = (who, t)
        if best is None:
            return False
        owner = best[0]
        self.charmed[target] = owner
        self._charm_hostile.pop(target, None)
        self._charm_act[target] = ts
        self.enemies.discard(target)
        f = self.active.get(target)
        if f is not None:   # the fight with it is over: it's on your side now
            self._close(f)
        return True

    def _charm_broke(self, name):
        """A charm ended (worn off, or the mob turned on you): it's not a pet any more. If it was yours,
        forget your pet too, so there are no 'Pet isn't attacking' warnings about it."""
        owner = self.charmed.pop(name, None)
        linked = (self.cfg.get("pet_owners") or {}).get(name)
        if linked and (linked == "You" or (self.char and linked.lower() == self.char.lower())):
            # it was saved as your summoned pet, but a charm wore off it: it never was one
            self.forget_pets(lambda n, o: n == name)
            owner = "You"
        if owner == "You":
            self.pet_seen = None
            self.pet_last_hit = None
            self.pet_idle_last_warn = None
            self.pet_holding = False
            self.pet_hit_on.clear()

    def is_pet(self, raw):
        name = self.canon(raw)
        if P_PET.match(name) or name in self.charmed or name in self.cfg.get("pet_owners", {}):
            return True
        return name.lower().startswith("your ")

    def forget_pets(self, test):
        """Drop saved pet->owner links (and this session's charms) where test(pet, owner) is true."""
        owners = self.cfg.get("pet_owners", {})
        drop = [p for p, o in owners.items() if test(p, o)]
        if drop:
            self.cfg["pet_owners"] = {p: o for p, o in owners.items() if p not in drop}
            self._save_cfg()
        for p, o in list(self.charmed.items()):
            if test(p, o):
                del self.charmed[p]
        for p in drop:
            self.friends.discard(p)
        return drop

    def _new_pet(self, ts):
        """A pet that just arrived (a charm landing mid-fight) gets the full idle time before 'Pet isn't
        attacking', instead of counting from when the fight started."""
        self.pet_seen = self.pet_last_hit = ts
        self.pet_idle_last_warn = None
        self.pet_holding = False

    def _owner_died(self, owner, ts):
        """A player died: their pet goes with them, and the name will belong to a new pet (theirs or someone
        else's), so forget which pets were theirs (links made before the death). Your own charm ends too."""
        low = owner.lower()
        since = self.cfg.get("pet_since") or {}
        dropped = self.forget_pets(lambda p, o: o.lower() == low and since.get(p, 0) <= ts)
        if owner == "You":
            self.pet_seen = self.pet_last_hit = None
            self.pet_hit_on.clear()
            self.pet_holding = False
        return dropped

    def _group_change(self, msg, ts):
        """Track who is in your group; when someone leaves, their pets' names stop meaning them."""
        group = self.cfg.setdefault("group_members", [])
        m = P_GROUP_JOIN.match(msg)
        if m:
            name = m.group(1)
            if name == "You":
                group.clear()   # a new group: the game lists the others as they're seen joining
            elif name not in group:
                group.append(name)
            self._save_cfg()
            return "group"
        m = P_GROUP_LEAVE.match(msg)
        if m:
            name = m.group(1)
            if name == "You" or name == "Your group":
                gone = set(group)
                group.clear()
                self.forget_pets(lambda p, o: o != "You" and not (self.char and o.lower() == self.char.lower()))
            else:
                gone = {name}
                if name in group:
                    group.remove(name)
                self.forget_pets(lambda p, o: o.lower() == name.lower())
            self._save_cfg()
            return "group"
        return None

    def assign_pet(self, pet, owner, learned=False):
        """Link a pet name to its owner (or remove the link with owner='') and move this session's
        damage from the pet to the owner."""
        pet = norm_name(pet)
        owners = dict(self.cfg.get("pet_owners", {}))
        if not owner:
            owners.pop(pet, None)
            self.cfg["pet_owners"] = owners
            self._save_cfg()
            return
        if self.char and owner.lower() == self.char.lower():
            owner = "You"
        if owners.get(pet) == owner:
            return
        owners[pet] = owner
        self.cfg["pet_owners"] = owners
        # when the link was made (game time for one learned from the log), so re-reading an older death
        # doesn't undo a newer link
        since = dict(self.cfg.get("pet_since") or {})
        since[pet] = int(self.last_ts or time.time()) if learned else int(time.time())
        self.cfg["pet_since"] = {p: t for p, t in since.items() if p in owners}
        self._save_cfg()
        self.friends.discard(pet)
        self.enemies.discard(pet)
        new, is_pet = self.who(pet)
        fights = list(self.fights) + ([self._ooc] if getattr(self, "_ooc", None) else [])
        for f in fights:
            for attr in ("kb", "last_hit"):
                h = getattr(f, attr, None)
                if h and h[0] == pet:
                    ab = ("Pet: " + h[1]) if is_pet and not h[1].startswith("Pet: ") else h[1]
                    setattr(f, attr, (new, ab) + tuple(h[2:]))
            if pet in f.out:
                dst = f.out[new]
                for ability, st in f.out.pop(pet).items():
                    name = ("Pet: " + ability) if is_pet and not ability.startswith("Pet: ") else ability
                    dst.setdefault(name, Stat("pet" if st.kind in ("melee", "pet") else st.kind)).merge(st)
                for t, v in f.timeline.pop(pet, {}).items():
                    f.timeline[new][t] += v
                f.active[new] |= f.active.pop(pet, set())
            if pet in f.heals:
                dst = f.heals[new]
                for (target, spell), st in f.heals.pop(pet).items():
                    dst.setdefault((target, ("Pet: " + spell) if is_pet else spell), Stat(st.kind)).merge(st)

    def _friendly(self, name):
        return name == "You" or name in self.friends

    def _looks_player(self, name, other):
        """One capitalised word (how player names look) that isn't fighting you right now. A groupmate who was
        mind-controlled and hit you is only an enemy until that fight ends, or until a known enemy mob
        fights them (the control broke)."""
        if not (" " not in name and name[:1].isupper() and name.isalpha()):
            return False
        return name not in self.active or (other in self.enemies and other not in self.charmed)

    def _release(self, name):
        """Put a player-style name back on your side, ending a fight left over from a mind control."""
        self.enemies.discard(name)
        self.friends.add(name)
        f = self.active.get(name)
        if f is not None:
            self._close(f)

    def _mark_enemy(self, name):
        # (a charmed pet that turns on your side is handled in _src: one swing can be a same-name mob or an
        # old DoT, so it doesn't end the charm here)
        self.friends.discard(name)
        self.enemies.add(name)

    def _forced_enemy(self, name):
        return name.lower() in {n.lower() for n in self.cfg.get("enemy_names") or []}

    def _forced_ally(self, name):
        return name.lower() in {n.lower() for n in self.cfg.get("ally_names") or []}

    def mark_enemy_name(self, name, on=True, side="enemy_names"):
        """'enemy?' / 'ally?': always count this name as an enemy or an ally (or stop), then read the session
        again so the fights it was in come out right. A name is only ever on one of the two lists."""
        name = norm_name(name)
        other = "ally_names" if side == "enemy_names" else "enemy_names"
        names = [n for n in self.cfg.get(side) or [] if n.lower() != name.lower()]
        if on:
            names.append(name)
            self.cfg[other] = [n for n in self.cfg.get(other) or [] if n.lower() != name.lower()]
        self.cfg[side] = names
        self._save_cfg()
        if self.log_path and not self.view:
            self.open_log(self.log_path, getattr(self.tailer, "replay", None) or "login")

    def _sides(self, src, tgt):
        """Decide which side is the enemy. Returns (enemy, outgoing) or (None, None)."""
        if src == tgt:
            return None, None
        if self.cfg.get("ally_names"):   # names you marked with "ally?"
            if self._forced_ally(src) and not self._forced_ally(tgt) and tgt != "You":
                self.enemies.discard(src); self.friends.add(src); self._mark_enemy(tgt)
                return tgt, True
            if self._forced_ally(tgt) and not self._forced_ally(src) and src != "You":
                self.enemies.discard(tgt); self.friends.add(tgt); self._mark_enemy(src)
                return src, False
        if self.cfg.get("enemy_names"):   # names you marked with "enemy?"
            if self._forced_enemy(tgt) and not self._forced_enemy(src):
                self._mark_enemy(tgt)
                return tgt, True
            if self._forced_enemy(src) and not self._forced_enemy(tgt):
                self._mark_enemy(src)
                return src, False
        if src == "You":
            self.enemies.add(tgt); self.friends.discard(tgt)
            return tgt, True
        if tgt == "You":
            self.enemies.add(src); self.friends.discard(src)
            return src, False
        # A mob ("a rock golem") fighting a player-style name ("Aldwyn") is the enemy, whatever was guessed
        # before. Without this, a charmed mob that broke and hit a groupmate made the groupmate look hostile,
        # and every mob hitting that groupmate then landed in Damage Done.
        if looks_npc(tgt) and self._looks_player(src, tgt):
            self._release(src); self._mark_enemy(tgt)
            return tgt, True
        if looks_npc(src) and self._looks_player(tgt, src):
            self._release(tgt); self._mark_enemy(src)
            return src, False
        if tgt in self.active or (tgt in self.enemies and src not in self.enemies):
            self.friends.add(src)
            return tgt, True
        if src in self.active or (src in self.enemies and tgt not in self.enemies):
            self.friends.add(tgt)
            return src, False
        if src in self.friends:
            self.enemies.add(tgt)
            return tgt, True
        if tgt in self.friends:
            self.enemies.add(src)
            return src, False
        if looks_npc(tgt) and not looks_npc(src):
            self.friends.add(src); self.enemies.add(tgt)
            return tgt, True
        if looks_npc(src) and not looks_npc(tgt):
            self.friends.add(tgt); self.enemies.add(src)
            return src, False
        return None, None

    def _encounter_for(self, ts):
        """Fights that overlap, or start within encounter_gap seconds of the last
        combat activity, belong to the same encounter."""
        gap = float(self.cfg.get("encounter_gap", 5) or 0)
        if self.cur_enc is None or ts - self.enc_last > gap:
            self.enc_seq += 1
            self.cur_enc = self.enc_seq
            self.enc_last = ts
        elif ts > self.enc_last:
            self.enc_last = ts
        return self.cur_enc

    def _fight(self, enemy, ts):
        enc = self._encounter_for(ts)
        f = self.active.get(enemy)
        if f is not None:
            f.enc = enc
        if f is None:
            self.fight_seq += 1
            f = Fight(self.fight_seq, enemy, ts, self.zone)
            f.enc = enc
            self.active[enemy] = f
            self.fights.append(f)
            if len(self.fights) > 5000:
                if self.view and self.fight_archive is not None:   # the log trimmer compares every fight
                    self.fight_archive.extend(_fight_sig(x) for x in self.fights[:-4000])
                self.fights = self.fights[-4000:]
        if ts > f.last:
            f.last = ts
        return f

    def _current_fight(self):
        if self.active:
            return max(self.active.values(), key=lambda f: f.last)
        return None

    def _close(self, f, killed=False, killer=None, off=0):
        if f.closed:
            return
        f.closed = True
        f.killed = killed
        f.killer = killer
        self.active.pop(f.enemy, None)
        self._to_judge.append(f)
        you = f.dmg_by("You")
        if f.duration >= 3 and you:
            dps = you / f.duration
            r = self.records["fight_dps"]
            if r is None or dps > r["value"]:
                self.records["fight_dps"] = {"value": round(dps, 1), "enemy": f.enemy, "ts": f.start}

    def _sweep(self, now_ts):
        if now_ts - self._last_sweep < 1:
            return
        self._last_sweep = now_ts
        for f in list(self.active.values()):
            if now_ts - f.last > FIGHT_IDLE_SECONDS:
                self._close(f)
        if self._to_judge and now_ts - self._to_judge[0].last >= JUDGE_DELAY:
            keep = []
            for f in self._to_judge:
                if now_ts - f.last >= JUDGE_DELAY:
                    self._judge_fight(f)
                else:
                    keep.append(f)
            self._to_judge = keep

    # ---- fights that weren't yours -------------------------------------
    @staticmethod
    def _fight_key(f):
        return f"{f.enemy}|{int(f.start)}"

    def _involved(self, f):
        """You, your pet or your group dealt, took or healed damage in it, or it gave you XP or loot."""
        group = {g.lower() for g in self.cfg.get("group_members") or []}
        ours = lambda names: any(n == "You" or n.lower() in group for n in names)
        return bool(ours(f.out) or ours(f.inc) or ours(f.heals) or f.xp > 0 or f.loot or f.coin
                    or (f.killer and ours([f.killer])))

    def _judge_fight(self, f):
        if f.hidden or f not in self.fights:
            return
        key = self._fight_key(f)
        if key in set(self.cfg.get("not_my_fights") or []):
            self._hide_fight(f, "marked")
        elif key not in set(self.cfg.get("my_fights") or []) and self.cfg.get("hide_bystander_fights", True) \
                and not self._involved(f):
            self._hide_fight(f, "auto")

    def _hide_fight(self, f, why):
        if not f.closed:
            self._close(f)
        if f in self._to_judge:
            self._to_judge.remove(f)
        if f in self.fights:
            self.fights.remove(f)
        f.hidden = why
        f.hidden_kills = [k for k in self.kills if k.get("fight") is f]
        if f.hidden_kills:
            self.kills = [k for k in self.kills if k.get("fight") is not f]
            for k in f.hidden_kills:
                self._db("DELETE FROM kills WHERE ts=? AND off=?", (k["ts"], k["off"]))
        self.hidden_fights.append(f)
        del self.hidden_fights[:-500]

    def hide_fights(self, ids):
        """'Not my fight': hide these fights and remember it, so they stay hidden next time the log is read."""
        want = {int(i) for i in ids}
        keys = list(self.cfg.get("not_my_fights") or [])
        mine = set(self.cfg.get("my_fights") or [])
        n = 0
        for f in [f for f in self.fights if f.id in want]:
            k = self._fight_key(f)
            if k not in keys:
                keys.append(k)
            mine.discard(k)
            self._hide_fight(f, "marked")
            n += 1
        self.cfg["not_my_fights"] = keys[-3000:]
        self.cfg["my_fights"] = sorted(mine)
        self._save_cfg()
        return n

    def restore_fights(self, ids, remember=True):
        """Put hidden fights back (and remember they're yours, so the automatic check leaves them alone)."""
        want = {int(i) for i in ids}
        bad = set(self.cfg.get("not_my_fights") or [])
        mine = list(self.cfg.get("my_fights") or [])
        n = 0
        for f in [f for f in self.hidden_fights if f.id in want]:
            self.hidden_fights.remove(f)
            k = self._fight_key(f)
            bad.discard(k)
            if remember and k not in mine:
                mine.append(k)
            f.hidden = None
            i = len(self.fights)
            while i and self.fights[i - 1].id > f.id:
                i -= 1
            self.fights.insert(i, f)
            for k2 in getattr(f, "hidden_kills", []):
                self.kills.append(k2)
                self._db("INSERT OR IGNORE INTO kills(ts, off, mob, zone, killer, ttk, your_dmg, total_dmg, xp) "
                         "VALUES (?,?,?,?,?,?,?,?,?)", (k2["ts"], k2["off"], k2["mob"], k2["zone"], k2["killer"],
                                                         k2["ttk"], k2["you"], k2["total"], k2["xp"]))
            self.kills.sort(key=lambda k2: (k2["ts"], k2["off"]))
            n += 1
        self.cfg["not_my_fights"] = [k for k in (self.cfg.get("not_my_fights") or []) if k in bad]
        self.cfg["my_fights"] = mine[-3000:]
        self._save_cfg()
        return n

    def hidden_brief(self, limit=100):
        return [dict(f.brief(), hidden=f.hidden) for f in reversed(self.hidden_fights[-limit:])]

    def _record(self, kind, ability, amount, flags, ts, enemy):
        target = "hit"
        r = self.records[target]
        if r is None or amount > r["value"]:
            self.records[target] = {"value": amount, "ability": ability, "enemy": enemy, "ts": ts}
        if flags and "Critical" in flags:
            r = self.records["crit"]
            if r is None or amount > r["value"]:
                self.records["crit"] = {"value": amount, "ability": ability, "enemy": enemy, "ts": ts}

    # ---- event handlers ----------------------------------------------
    def _target(self, raw, src_raw=None):
        """who() for the one being hit: a mob you have charmed counts as your pet (its owner's side), so whoever
        hits it, or burns it with a damage shield, is an enemy. (As the attacker, _src handles charms.)
        You and your group don't hit your own pet: when they hit that name, it's another mob called the same."""
        name, pet = self.who(raw)
        if not pet:
            owner = self.charmed.get(name)
            if owner:
                if src_raw is not None:   # (your pet or a groupmate's)
                    s = self.who(src_raw)[0]
                    group = {g.lower() for g in self.cfg.get("group_members") or []}
                    if s == "You" or s.lower() in group or (s in self.friends and not looks_npc(s)):
                        return name, False
                return owner, True
        return name, pet

    def _same_name_pet(self, src_raw, tgt_raw, ts):
        """"A greater ice bones slashes a greater ice bones" while you've charmed one of them: you can't tell who hit
        whom, but your pet is in the fight. Counts as pet activity (for the idle warning), not as damage."""
        name = norm_name(src_raw)
        if name.lower() != norm_name(tgt_raw).lower() or self.charmed.get(name) != "You":
            return False
        self.pet_last_hit = self.pet_seen = ts
        self.pet_holding = False
        return True

    def _damage(self, ts, src_raw, tgt_raw, amount, ability, kind, flags):
        if self._same_name_pet(src_raw, tgt_raw, ts):
            return True
        if kind in ("dot", "ds") and self.charmed.get(norm_name(src_raw)) == "You":
            tgt = self.who(tgt_raw)[0]
            group = {g.lower() for g in self.cfg.get("group_members") or []}
            if tgt == "You" or tgt in self.friends or tgt.lower() in group:
                # a DoT your pet put on your group before you charmed it, still ticking: count the damage,
                # but don't take it as the charm breaking or the pet becoming an enemy
                f = self._current_fight()
                if f is None:
                    return False
                f.stat(f.inc[tgt], (norm_name(src_raw), ability), kind).hit(amount, flags)
                f.timeline_in[ts] += amount
                return True
        src, src_pet = self._src(src_raw, tgt_raw, kind, ts)
        tgt, tgt_pet = self._target(tgt_raw, src_raw)
        enemy, outgoing = self._sides(src, tgt)
        if enemy is None:
            return False
        f = self._fight(enemy, ts)
        if outgoing:
            self._note_attack(src, src_pet, enemy, ts, kind)
            if src_pet:
                ability = "Pet: " + ability
                kind = "pet"
                f.pet_active[src].add(ts)
                f.pet_names[src].add(pet_label(src_raw))
            f.stat(f.out[src], ability, kind).hit(amount, flags)
            f.timeline[src][ts] += amount
            f.active[src].add(ts)
            f.last_hit = (src, ability, amount, flags, ts)
            if src == "You" and not src_pet:
                self._record(kind, ability, amount, flags, ts, enemy)
        else:
            if tgt == "You" and not tgt_pet and kind not in ("dot",):   # hits on your pet don't count
                self._in_combat(ts, enemy)
            f.stat(f.inc[tgt], (enemy, ability), kind).hit(amount, flags)
            f.timeline_in[ts] += amount
        return True

    def _miss(self, ts, src_raw, verb, tgt_raw, outcome_text):
        if self._same_name_pet(src_raw, tgt_raw, ts):
            return True
        src, src_pet = self._src(src_raw, tgt_raw, None, ts)
        tgt, tgt_pet = self._target(tgt_raw, src_raw)
        enemy, outgoing = self._sides(src, tgt)
        if enemy is None:
            return False
        o = outcome_text.lower()
        outcome = ("miss" if "miss" in o else "block" if "block" in o else "dodge" if "dodge" in o else
                   "parry" if "parr" in o else "riposte" if "ripost" in o else "absorb" if "absorb" in o else "other")
        f = self._fight(enemy, ts)
        ability = VERB_NORMAL.get(verb, verb)
        if outgoing:
            self._note_attack(src, src_pet, enemy, ts)  # a swing that missed still means it's attacking
            if src_pet:
                ability = "Pet: " + ability
                f.pet_names[src].add(pet_label(src_raw))
            f.stat(f.out[src], ability, "pet" if src_pet else "melee").miss(outcome)
        else:
            if tgt == "You" and not tgt_pet:
                self._in_combat(ts, enemy)
            f.stat(f.inc[tgt], (enemy, ability), "melee").miss(outcome)
        return True

    def _ability_miss(self, ts, src_raw, tgt_raw, ability, kind, outcome):
        """A resist or absorb: counts as an attempt that did no damage for that ability."""
        src, pet = self._src(src_raw, tgt_raw, kind, ts)
        tgt, _ = self.who(tgt_raw)
        enemy, outgoing = self._sides(src, tgt)
        if enemy is None:
            return False
        f = self._fight(enemy, ts)
        if outgoing:
            name = ("Pet: " + ability) if pet else ability
            existing = f.out[src].get(name)
            f.stat(f.out[src], name, existing.kind if existing else kind).miss(outcome)
        else:
            f.stat(f.inc[tgt], (enemy, ability), kind).miss(outcome)
        return True

    def _incoming_unknown(self, ts, victim_raw, amount, ability, kind):
        """Damage to us or a groupmate whose source the log doesn't name: credit the current fight."""
        victim, _ = self.who(victim_raw)
        f = self._current_fight()
        if f is None:
            return False
        f.stat(f.inc[victim], ("(unknown source)", ability), kind).hit(amount)
        f.timeline_in[ts] += amount
        if ts > f.last:
            f.last = ts
        return True

    def _heal(self, ts, healer_raw, target_raw, amount, potential, spell, over_time, flags):
        healer, pet = self.who(healer_raw)
        if target_raw.lower() in REFLEXIVE:
            target = healer
        else:
            target, _ = self.who(target_raw)
        hostile = healer in self.enemies or healer in self.active
        # Mobs heal each other ("an elemental harvester healed an elemental crusader"); that says nothing about
        # them being on your side, so only player-style names and known pets/charms are taken as friends here.
        def ally(n):
            return n != "You" and (not looks_npc(n) or n in self.charmed or self._forced_ally(n)) \
                and not self._forced_enemy(n)
        if ally(healer) and not hostile:
            self.friends.add(healer)
        if ally(target) and not hostile and not (looks_npc(healer) and healer not in self.charmed):
            self.friends.add(target)
        f = self._current_fight()
        if f is None:
            # keep heals outside fights in a rolling "out of combat" bucket
            f = self._ooc_fight(ts)
        over = max(0, (potential or amount) - amount)
        name = spell or ("Heal over time" if over_time else "Heal")
        if pet:
            name = "Pet: " + name
        if hostile or (looks_npc(healer) and healer not in self.charmed and not self._friendly(healer)):
            f.hostile_healers.add(healer)
        f.stat(f.heals[healer], (target, name), "heal").hit(amount, flags, over)
        return True

    def _ooc_fight(self, ts):
        f = getattr(self, "_ooc", None)
        if f is None or ts - f.last > 600:
            f = Fight(0, "(out of combat)", ts, self.zone)
            f.closed = True
            self._ooc = f
        f.last = max(f.last, ts)
        return f

    def _slain(self, ts, off, victim_raw, killer_raw):
        if self.spell_timers or self.cc_landed:
            self._mob_died(victim_raw)
        # A charmed pet's name killed by your side (you, your group, its owner) or by the pet itself ("Imperial
        # Crypt Guardian has been slain by Imperial Crypt Guardian!") is another mob with that name, not the pet:
        # it's counted as a normal kill below.
        vname = self.canon(victim_raw)
        owner = self.charmed.get(vname)
        same_name_kill = False
        if owner and killer_raw is not None:
            kname = self.canon(killer_raw)
            k = self.who(killer_raw)[0]
            group = {g.lower() for g in self.cfg.get("group_members") or []}
            same_name_kill = (k == "You" or k.lower() in group or k.lower() == owner.lower()
                              or kname.lower() == vname.lower())
        if self.is_pet(victim_raw) and not same_name_kill:
            pet = self.canon(victim_raw)
            owner = self.charmed.pop(pet, None) or self.who(victim_raw)[0]
            # pet names get reused (by you next summon, or by someone else): forget who this one belonged to
            if pet in self.cfg.get("pet_owners", {}):
                self.forget_pets(lambda name, o: name == pet)
            if owner == "You":
                self.pet_seen = None
                self.pet_hit_on.clear()
            killer = self.who(killer_raw)[0] if killer_raw else None
            if killer is None or not (killer == "You" or killer in self.friends):
                label = "your" if owner == "You" else owner + "'s"
                self.friend_deaths.append({"ts": ts, "who": f"{pet} ({label} pet)", "killer": killer, "zone": self.zone})
                return
            # killed by our side: an enemy's pet (or a charm that broke) - count it as a normal kill
        victim, _ = self.who(victim_raw)
        killer = self.who(killer_raw)[0] if killer_raw else None
        if victim == "You" or not looks_npc(victim):
            self._owner_died(victim, ts)
        if victim == "You":
            self.deaths.append({"ts": ts, "killer": killer, "zone": self.zone})
            self._end_combat_if_clear(ts)
            for f in list(self.active.values()):
                self._close(f)
            return
        killer_friendly = killer is not None and (killer == "You" or killer in self.friends)
        if victim in self.friends and victim not in self.enemies and not killer_friendly:
            self.friend_deaths.append({"ts": ts, "who": victim, "killer": killer, "zone": self.zone})
            return
        if self.last_kill and self.last_kill["mob"] == victim and ts - self.last_kill["ts"] <= 1 \
                and (killer is None or self.last_kill["killer"] in (None, killer)):
            return  # duplicate message for the same death
        f = self.active.get(victim)
        you = total = 0
        ttk = 0
        if f:
            if f.last_hit and 0 <= ts - f.last_hit[4] <= KB_WINDOW:
                f.kb = f.last_hit   # the hit that killed it: cut to the HP it had left
            self._close(f, True, killer, off)
            you, total, ttk = f.dmg_by("You"), f.total_out(), f.duration
        self.killed_names.add(victim)
        self._end_combat_if_clear(ts, victim)
        kill = {"ts": ts, "off": off, "mob": victim, "zone": self.zone, "killer": killer,
                "ttk": ttk, "you": you, "total": total, "xp": 0.0, "fight": f}
        self.kills.append(kill)
        self.quests.on_kill(ts, victim)
        self.last_kill = kill
        px = self.pending_xp
        if px and 0 <= ts - px["ts"] <= XP_ATTRIBUTION_WINDOW and px["pct"]:
            self.pending_xp = None
            px["event"]["mob"] = victim
            self._credit_xp(kill, px["pct"])
        self._db("INSERT OR IGNORE INTO kills(ts, off, mob, zone, killer, ttk, your_dmg, total_dmg) VALUES (?,?,?,?,?,?,?,?)",
                 (ts, off, victim, self.zone, killer, ttk, you, total))

    def _xp(self, ts, pct, party):
        lk = self.last_kill
        kill = lk if lk and not lk["xp"] and 0 <= ts - lk["ts"] <= XP_ATTRIBUTION_WINDOW else None
        event = {"ts": ts, "pct": pct, "party": bool(party), "mob": kill["mob"] if kill else None}
        self.xp_events.append(event)
        if self.level_pct is not None:
            self.level_pct += pct
        if kill and pct:
            self._credit_xp(kill, pct)
        elif pct:
            self.pending_xp = {"ts": ts, "pct": pct, "event": event}

    def _credit_xp(self, kill, pct):
        kill["xp"] += pct
        if kill["fight"] is not None:
            kill["fight"].xp += pct
        self._db("UPDATE kills SET xp=? WHERE ts=? AND off=?", (kill["xp"], kill["ts"], kill["off"]))

    def _loot(self, ts, off, looter_raw, item_raw, source_raw):
        looter, _ = self.who(looter_raw)
        qty, item = split_qty(item_raw)
        source = norm_name(source_raw) if source_raw else ""
        entry = {"ts": ts, "off": off, "looter": looter, "item": item, "qty": qty, "source": source,
                 "zone": self.zone, "dest": "", "value": 0}
        self.loot.append(entry)
        f = self._fight_for_corpse(source, ts) if source else None
        if f is not None:
            f.loot.append(entry)
        if looter == "You":
            self.quests.on_loot(ts, item)
        self._db("INSERT OR IGNORE INTO loot(ts, off, looter, item, qty, source, zone, dest, value_cp) VALUES (?,?,?,?,?,?,?,?,?)",
                 (ts, off, looter, item, qty, source, self.zone, "", 0))
        return entry

    def _fight_for_corpse(self, source, ts):
        """The fight whose corpse this loot came from: the latest fight against a mob of that name
        that had started by then (killed ones first), within half an hour."""
        low = source.lower()
        best = None
        for f in reversed(self.fights[-300:]):
            if f.enemy.lower() != low or f.start > ts + 1 or ts - f.last > 1800:
                continue
            if f.killed:
                return f
            best = best or f
        return best

    def _fight_for_coin(self, ts):
        """Corpse coin doesn't name the mob: give it to the most recently killed fight."""
        best = None
        for f in reversed(self.fights[-300:]):
            if f.killed and f.last <= ts + 1 and ts - f.last <= 1800 and (best is None or f.last > best.last):
                best = f
        return best

    def _loot_result(self, ts, off, m, live):
        qty, item = split_qty(m.group(1))
        source = norm_name(m.group(2))
        if m.group(3):
            dest, value = "sold", coin_to_copper(m.group(4))
        elif m.group(5):
            dest, value = "stored: " + m.group(6), 0
        else:
            dest, value = "created: " + m.group(8), 0
        entry = None
        for e in reversed(self.loot[-10:]):
            if e["item"] == item and not e["dest"] and ts - e["ts"] <= 3:
                entry = e
                break
        if entry is None:
            entry = self._loot(ts, off, "You", m.group(1), m.group(2))
            if live:
                self._loot_alert(entry)
        entry["dest"] = dest
        entry["value"] = value
        if value:
            self.coin["autosell"] += value
        self._db("UPDATE loot SET dest=?, value_cp=? WHERE ts=? AND off=?", (dest, value, entry["ts"], entry["off"]))

    def _loot_alert(self, entry):
        if not self.loot_watch or entry["looter"] != "You":
            return
        low = entry["item"].lower()
        for w in self.loot_watch:
            if w in low:
                self._fire("Loot watch", f"Looted {entry['item']}", f"from {entry['source']}" if entry["source"] else "",
                           "complete", f"Looted {entry['item']}")
                return

    def _db(self, sql, args):
        if self.db is None:
            return
        try:
            self.db.execute(sql, args)
        except sqlite3.Error as exc:
            print(f"[db] {exc}", file=sys.stderr)

    # ---- main dispatch -----------------------------------------------
    def process_lines(self, lines, live):
        """lines: list of (offset, text)."""
        with self.lock:
            self._process(lines, live)
            if getattr(self, "_learned_dirty", False):
                self._learned_dirty = False
                self._save_cfg()

    def spell_timer_rows(self):
        names = set(self.casts) | set(self.cfg.get("spell_learned") or {}) | set(self.cfg.get("spell_timers") or {})
        rows = []
        for n in names:
            lr = (self.cfg.get("spell_learned") or {}).get(n)
            st = (self.cfg.get("spell_timers") or {}).get(n) or {}
            dur, src = self.spell_duration(n)
            auto, auto_src = self.spell_duration(n, use_set=False)   # what a blank box falls back to
            ws = self.spellbook.get(n)
            rows.append({"spell": n, "casts": (self.casts.get(n) or {}).get("casts", 0),
                         "learned": lr[0] if lr else None, "samples": lr[1] if lr else 0,
                         "wiki": ws.get("duration_s") if ws else None,
                         "set": st.get("duration"), "duration": dur, "source": src,
                         "auto": auto, "auto_source": auto_src,
                         "enabled": self.spell_timer_enabled(n)})
        rows.sort(key=lambda r: (r["duration"] is None, -r["samples"], -r["casts"], r["spell"]))
        return rows

    def _process(self, lines, live):
        if True:
            self.replaying = not live
            for off, raw in lines:
                m = LINE_RE.match(raw)
                if not m:
                    continue
                ts = self._ts(m)
                msg = m.group(7)
                if live and self.session_start is not None and ts > self.session_start \
                        and is_login(msg, ts, self.last_ts, getattr(self, "login_gaps", False)):
                    self._new_login(ts, live)   # you logged in again: that starts a new session
                self._cur_ts = ts
                if self.session_start is None:
                    self.session_start = ts
                if not self.runs:   # the first run: the zone you were in when the log picks up
                    ent = getattr(self, "zone_entered", None)
                    self._start_run(ts, self.zone, ent if ent and ent < ts else None)
                if self.last_ts is None or ts >= self.last_ts:
                    self.last_ts = ts
                self.last_line_wall = time.time()
                if self.pending_fades:
                    self._flush_fades(ts)
                try:   # close fights that went idle before this line, whatever lines came (or didn't) in between
                    self._sweep(ts)
                except Exception as exc:
                    self._line_error(exc, msg)
                try:
                    kind = self._dispatch(ts, off, msg, live)
                except Exception as exc:   # one odd line must not stop the reader
                    self._line_error(exc, msg)
                    kind = None
                if kind:
                    self.parsed += 1
                else:
                    self.unparsed += 1
                if self.view and self.line_log is not None:   # the log trimmer wants to know what was used
                    self.line_log.append((kind, self.db.total_changes if self.db is not None else 0))
                if self.spawn_re is not None:
                    try:
                        self._spawn_check(ts, msg, live)
                    except Exception as exc:
                        self._line_error(exc, msg)
                if live:
                    self.lines.append({"ts": ts, "msg": msg, "kind": kind or ""})
                    if self.compiled_alerts:
                        try:
                            self._check_alerts(msg)
                        except Exception as exc:
                            self._line_error(exc, msg)
                try:
                    self._sweep(ts)
                except Exception as exc:
                    self._line_error(exc, msg)
            if self.db is not None:
                try:
                    self.db.commit()
                except sqlite3.Error:
                    pass

    def _line_error(self, exc, msg):
        self.line_errors = getattr(self, "line_errors", 0) + 1
        if self.line_errors <= 20:
            import traceback
            print(f"[parse] {type(exc).__name__}: {exc} on line: {msg}", file=sys.stderr)
            traceback.print_exc()

    def _dispatch(self, ts, off, msg, live):
        # Someone talking (chat, tells, NPC dialogue, pet replies): never read as combat, loot or kills, even
        # when they paste a log line ("X tells General:1, '[...] You hit Lady Vox for 7194 points of damage.'")
        if ", '" in msg and P_CHAT.match(msg):   # (no closing quote needed: long chat lines get cut off)
            return self._dispatch_more(ts, off, msg, live)
        # Cheap substring tests first; regexes only when the shape fits.
        if " damage" in msg:
            if " points of " in msg or " point of " in msg:
                if " by YOUR " in msg:
                    m = P_YOUR_DS.match(msg)
                    if m and self._damage(ts, "You", m.group(1), int(m.group(4)), "DS: " + m.group(3), "ds", m.group(6)):
                        return "ds"
                m = P_DAMAGE.match(msg)
                if m:
                    verb = VERB_NORMAL.get(m.group(2), m.group(2))
                    spell = m.group(6)
                    if spell:
                        ability, kind = spell.strip(), "spell"
                    elif m.group(5) != "damage" and m.group(5) != "non-melee damage":
                        ability, kind = f"{verb} ({m.group(5).split()[0]})", "melee"
                    else:
                        ability, kind = verb, "melee"
                    if self._damage(ts, m.group(1), m.group(3), int(m.group(4)), ability, kind, m.group(7)):
                        return kind
                    if self.who(m.group(1))[0] == self.who(m.group(3))[0] or m.group(3) == "yourself":
                        return "self"  # Cannibalize, mobs hitting themselves
                    return None
                if " by " in msg:
                    m = P_OTHER_DS.match(msg)
                    if m:
                        if self._damage(ts, m.group(3), m.group(1), int(m.group(5)), "DS: " + m.group(4), "ds", m.group(7)):
                            return "ds"
                        if self.who(m.group(1))[0] == self.who(m.group(3))[0]:
                            return "self"
            if " absorbs the damage of YOUR " in msg:
                m = P_DS_ABSORB.match(msg)
                if m and self._ability_miss(ts, "You", m.group(1), "DS: " + m.group(2), "ds", "absorb"):
                    return "ds"
            if msg.startswith("You were hit by non-melee"):
                m = P_NONMELEE_YOU.match(msg)
                if m:
                    return "dot" if self._incoming_unknown(ts, "You", int(m.group(1)), "non-melee", "spell") else "self"
            if " taken " in msg:
                m = P_YOUR_DOT.match(msg)
                if m:
                    return "dot" if self._damage(ts, "You", m.group(1), int(m.group(2)), m.group(3), "dot", m.group(4)) else None
                m = P_OTHER_DOT.match(msg)
                if m:
                    return "dot" if self._damage(ts, m.group(4), m.group(1), int(m.group(2)), m.group(3), "dot", m.group(5)) else None
                m = P_ORPHAN_DOT.match(msg)
                if m:
                    victim = self.who(m.group(1))[0]
                    if victim == "You" or victim in self.friends:
                        return "dot" if self._incoming_unknown(ts, m.group(1), int(m.group(2)), m.group(3), "dot") else None
                    return "dot" if self._damage(ts, "Unknown caster", m.group(1), int(m.group(2)), m.group(3), "dot", m.group(4)) else None
                m = P_DOT_BY.match(msg)
                if m:
                    victim = self.who(m.group(1))[0]
                    if victim == "You" or victim in self.friends:
                        return "dot" if self._incoming_unknown(ts, m.group(1), int(m.group(2)), m.group(3), "dot") else None
                    return "dot" if self._damage(ts, "Unknown caster", m.group(1), int(m.group(2)), m.group(3), "dot", None) else None
            return None
        if ", but " in msg and " to " in msg:
            m = P_MISS.match(msg)
            if m:
                return "miss" if self._miss(ts, m.group(1), m.group(2), m.group(3), m.group(4)) else None
            return None
        if " healed " in msg:
            m = P_HEAL.match(msg)
            if m:
                pot = int(m.group(5)) if m.group(5) else None
                self._heal(ts, m.group(1), m.group(2), int(m.group(4)), pot, m.group(6), bool(m.group(3)), m.group(7))
                return "heal"
            return None
        if msg.startswith("You gain ") and "experience" in msg:
            m = P_XP.match(msg)
            if m:
                self._xp(ts, float(m.group(2)) if m.group(2) else 0.0, m.group(1))
                return "xp"
        if msg.startswith("--") and " looted " in msg:
            m = P_LOOT.match(msg)
            if m:
                entry = self._loot(ts, off, m.group(1), m.group(2), m.group(3))
                if live:
                    self._loot_alert(entry)
                return "loot"
        if msg.startswith("You looted "):
            m = P_LOOT_RESULT.match(msg)
            if m:
                self._loot_result(ts, off, m, live)
                return "loot"
        if "slain" in msg:
            m = P_YOU_SLAIN.match(msg)
            if m:
                self._slain(ts, off, m.group(1), "You")
                return "kill"
            m = P_SLAIN_BY.match(msg)
            if m:
                self._slain(ts, off, m.group(1), m.group(2))
                return "kill"
        if msg.endswith(" died."):
            m = P_DIED.match(msg)
            if m:
                self._slain(ts, off, m.group(1), None)
                return "kill"
        if msg.startswith("You receive "):
            m = P_COIN_CORPSE.match(msg)
            if m:
                cp = coin_to_copper(m.group(1))
                self.coin["corpse"] += cp
                f = self._fight_for_coin(ts)
                if f is not None:
                    f.coin += cp
                return "coin"
            m = P_COIN_SPLIT.match(msg)
            if m:
                self.coin["split"] += coin_to_copper(m.group(1))
                return "coin"
            m = P_MERCHANT.match(msg)
            if m:
                self.coin["merchant"] += coin_to_copper(m.group(1))
                return "coin"
        if msg.startswith("You have gained a level"):
            m = P_LEVEL.match(msg)
            if m:
                self.level = int(m.group(1))
                self.level_pct = 0.0
                self.level_events.append((ts, self.level))
                return "level"
        if msg.startswith("You have entered ") and not msg.startswith("You have entered an area"):
            m = P_ZONE.match(msg)
            if m:
                for f in list(self.active.values()):
                    self._close(f)
                self.zone = m.group(1)
                self._start_run(ts, self.zone)
                self.quests.on_zone(ts, self.zone)
                self._end_combat_if_clear(ts)
                return "zone"
        return self._dispatch_more(ts, off, msg, live)

    def _dispatch_more(self, ts, off, msg, live):
        """Line types found in the 15-day EQL log review: casting, resists, coin, faction, trades, quests."""
        c0 = msg[:4]
        if c0 == "You ":
            if msg.startswith("You begin "):
                m = P_CAST.match(msg)
                if m:
                    c = self.casts.setdefault(m.group(1), {"casts": 0, "interrupts": 0})
                    c["casts"] += 1
                    self.last_cast[m.group(1)] = ts
                    if live:
                        self.recasting[m.group(1)] = time.time()
                        self._start_spell_timer(m.group(1))
                    if msg.startswith("You begin singing"):
                        self.last_song = m.group(1)
                    return "cast"
            elif msg.startswith("You resist "):
                m = P_YOU_RESIST.match(msg)
                if m:
                    return "miss" if self._ability_miss(ts, m.group(1), "You", m.group(2), "spell", "resist") else "resist"
            elif msg.startswith("You receive"):
                m = P_COIN_ITEM.match(msg)
                if m:
                    self.coin["items"] += coin_to_copper(m.group(1))
                    return "coin"
                m = P_COIN_FROM.match(msg)
                if m:
                    key = "merchant" if " for the contents of your bag" in msg or " for the " in msg else "rewards"
                    self.coin[key] += coin_to_copper(m.group(1))
                    return "coin"
            elif msg.startswith("You purchased "):
                m = P_PURCHASE.match(msg)
                if m:
                    self.spent += coin_to_copper(m.group(4))
                    self.spent_events.append((ts, coin_to_copper(m.group(4))))
                    return "coin"
            elif msg.startswith("You offered "):
                m = P_OFFER.match(msg)
                if m:
                    qty, npc = int(m.group(1).replace(",", "")), m.group(3)
                    if not self.trade or self.trade["npc"].lower() != npc.lower():
                        self.trade = {"npc": npc, "given": {}, "rejected": False}
                    item = quests.norm_item(m.group(2))
                    self.trade["given"][item] = self.trade["given"].get(item, 0) + qty
                    return "trade"
            elif msg.startswith("You complete the trade"):
                m = P_TRADE_DONE.match(msg)
                if m:
                    npc = m.group(1)
                    t = self.trade
                    given = t["given"] if t and t["npc"].lower() == npc.lower() and not t["rejected"] else {}
                    if not (t and t["rejected"] and t["npc"].lower() == npc.lower()):
                        self.quests.on_trade(ts, off, npc, given)
                    self.trade = None
                    return "trade"
            elif msg.startswith("You successfully destroyed"):
                m = P_DESTROYED.match(msg)
                if m:
                    self.quests.on_destroyed(ts, off, int(m.group(1).replace(",", "")), m.group(2))
                    return "item"
            elif msg.startswith("You have become better"):
                m = P_SKILL.match(msg)
                if m:
                    sk = self.skills.setdefault(m.group(1), {"value": 0, "ups": 0})
                    sk["value"] = int(m.group(2))
                    sk["ups"] += 1
                    return "skill"
            elif msg.startswith("You have gained") and "ability point" in msg:
                m = P_AA.match(msg)
                if m:
                    got = 1 if m.group(1) == "an" else int(m.group(1))
                    self.aa["earned"] += got
                    self.aa["now"] = int(m.group(2))
                    self.aa_events.append((ts, got))
                    return "aa"
            elif msg == CRAWL_DONE:
                self.crawls.append({"ts": ts, "zone": self.zone})
                self._db("INSERT OR IGNORE INTO crawls(ts, off, zone) VALUES (?,?,?)", (ts, off, self.zone))
                return "crawl"
            elif msg.startswith("You say, '"):
                m = P_SAY.match(msg)
                if m:
                    self.quests.on_say(ts, off, m.group(1))
                    return "chat"
        elif msg.startswith("Your "):
            if msg.startswith("Your faction standing"):
                m = P_FACTION.match(msg)
                if m:
                    name, d = m.group(1), int(m.group(2))
                    fa = self.factions.setdefault(name, {"delta": 0, "changes": 0, "maxed": ""})
                    fa["delta"] += d
                    fa["changes"] += 1
                    self._db("INSERT OR IGNORE INTO faction(ts, off, faction, delta) VALUES (?,?,?,?)", (ts, off, name, d))
                    return "faction"
                m = P_FACTION_MAX.match(msg)
                if m:
                    fa = self.factions.setdefault(m.group(1), {"delta": 0, "changes": 0, "maxed": ""})
                    if fa["maxed"] != m.group(2):
                        fa["maxed"] = m.group(2)
                        self._db("INSERT OR IGNORE INTO faction(ts, off, faction, delta, maxed) VALUES (?,?,?,?,?)",
                                 (ts, off, m.group(1), 0, m.group(2)))
                    return "faction"
            if msg.endswith(" spell is interrupted."):
                m = P_INTERRUPTED.match(msg)
                if m:
                    c = self.casts.setdefault(m.group(1), {"casts": 0, "interrupts": 0})
                    c["interrupts"] += 1
                    self.last_cast.pop(m.group(1), None)
                    self.recasting.pop(m.group(1), None)
                    self._stop_spell_timer(m.group(1))
                    return "cast"
            if msg == "Your melody has been interrupted!":
                if self.last_song:
                    self.casts.setdefault(self.last_song, {"casts": 0, "interrupts": 0})["interrupts"] += 1
                return "cast"
        elif msg.startswith("Outputfile Complete"):
            m = P_OUTPUTFILE.match(msg)
            if live:
                self.eqfiles_checked = 0   # look for the new export on the next tick
            if m and live:
                path = self.quests.find_inventory_export(m.group(1))
                if path:
                    try:
                        self.quests.sync_inventory(path)
                    except Exception as exc:
                        print(f"[quests] inventory sync failed: {exc}", file=sys.stderr)
            return "item"
        if " resisted your " in msg:
            m = P_RESISTED.match(msg)
            if m:
                self.recasting.pop(m.group(2), None)
                self._stop_spell_timer(m.group(2))
                return "miss" if self._ability_miss(ts, "You", m.group(1), m.group(2), "spell", "resist") else "resist"
        if " cancelled the trade" in msg and P_TRADE_CANCEL.match(msg):
            self.trade = None
            return "trade"
        if msg.endswith(".") and " spell has worn off of " in msg:
            m = P_WORN_OFF.match(msg)
            if m:
                if self.is_charm_spell(m.group(1)):
                    self._charm_broke(norm_name(m.group(2)))
                self._wear_off(m.group(1), m.group(2), ts, live)   # every spell: timers, learned durations
                return "fade"
        if " has been awakened by " in msg:
            m = P_AWAKENED.match(msg)
            if m:
                self._awakened(m.group(1), ts, live)
                return "cc"
        if " begins " in msg and not msg.startswith("You"):
            m = P_OTHER_CAST.match(msg)
            if m:
                who = norm_name(m.group(1))
                if self.charmed.get(who) == "You" or (self.cfg.get("pet_owners") or {}).get(who) == "You":
                    self.pet_seen = self.pet_last_hit = ts   # your (caster) pet is casting: it's in the fight
                entry = self.other_casts.setdefault(RANK_TAIL.sub("", m.group(2)).lower(), {"name": m.group(2), "by": {}})
                entry["name"] = m.group(2)
                oc = entry["by"]
                oc[who] = ts
                if len(oc) > 40:   # keep it small: drop the oldest casters
                    for w in sorted(oc, key=oc.get)[:-40]:
                        del oc[w]
        if msg.endswith(".") and self.last_cast:
            land = self._landing(msg, ts)
            if land:
                self._cc_landed(land[0], land[1], ts, live)
                return "cc"
        if msg.endswith(" has been charmed."):
            if self._ally_charm(msg, ts):
                return "cc"
        if msg.endswith(" group.") or msg.endswith(" disbanded."):
            kind = self._group_change(msg, ts)
            if kind:
                return kind
        if (" says, '" in msg or " told you, '" in msg) and ("leader" in msg or "Master" in msg or "master" in msg or "serve" in msg
                                                         or "belong" in msg):
            m = P_PET_LEADER.match(msg) or P_PET_MASTER.match(msg)
            if m:
                pet = self.canon(m.group(1))
                owner = m.group(2) if m.re is P_PET_LEADER else "You"
                if m.re is P_PET_MASTER:
                    if self.pet_seen is None:
                        self._new_pet(ts)
                    self.pet_seen = ts
                if self.char and owner.lower() == self.char.lower():
                    owner = "You"
                charming = owner == "You" and any(self.is_charm_spell(sp) and ts - t <= 60 for sp, t in self.last_cast.items())
                if looks_npc(pet) or pet[:1].islower() or pet in self.enemies or pet in self.killed_names \
                        or pet in self.charmed or charming:
                    # a mob that has fought or died before is a charmed mob, not a summoned pet:
                    # remember it only this session, until the charm breaks
                    self.charmed[pet] = owner
                    self.friends.discard(pet)
                else:
                    self.assign_pet(pet, owner, learned=True)
                if owner == "You":
                    a = re.search(r"'Attacking (.+?),? Master", msg)
                    if a:   # the pet acknowledged an attack order: it's engaging that mob now
                        mob = self.who(a.group(1))[0]
                        self.pet_hit_on[mob] = ts
                        self.pet_last_hit = self.pet_seen = ts
                        self.pet_holding = False
                    elif re.search(r"'(?:Now (?:greater )?holding|Sorry, Master)", msg):
                        self.pet_holding = True   # you told it to hold or back off: not attacking is on purpose
                    elif re.search(r"'No longer (?:greater )?holding", msg):
                        self.pet_holding = False
                return "pet"
        if ", '" in msg:
            if " no need for this" in msg:
                m = P_REJECT.match(msg)
                if m and self.trade and self.trade["npc"].lower() == m.group(1).lower():
                    self.trade["rejected"] = True
            if " tells you, " in msg:
                return "tell"
            if P_CHAT.match(msg):
                return "chat"
        if msg.startswith("You have scrounged up"):   # foraging: counts like looting for quest steps
            m = P_FORAGED.match(msg)
            if m:
                self.quests.on_loot(ts, m.group(1))
                return "forage"
        if self.quests.has_text_steps:
            self.quests.on_line(ts, msg)
        return None

    # ---- views ---------------------------------------------------------
    def status(self):
        return {"app": APP, "version": VERSION, "log": self.log_path, "char": self.char, "server": self.server,
                "zone": self.zone, "level": self.level, "replaying": self.replaying,
                "history_note": getattr(self, "history_note", None),
                "reader_restarts": getattr(self, "reader_restarts", 0), "reader_error": self.reader_error,
                "line_errors": getattr(self, "line_errors", 0),
                "parsed": self.parsed, "unparsed": self.unparsed, "last_ts": self.last_ts,
                "db": self.db_path,
                "tools": {"notify": bool(self.notifier.notify_send), "sound": self.notifier.player,
                          "tts": self.notifier.tts, "piper": bool(Notifier.piper_exe()),
                          "piper_kind": Notifier.piper_kind(),
                          "piper_voices": sorted(f[:-5] for f in os.listdir(VOICES_DIR) if f.endswith(".onnx"))
                          if os.path.isdir(VOICES_DIR) else [],
                          "piper_download": getattr(self, "piper_download", None)}}

    def fights_brief(self, limit=200):
        return [f.brief() for f in reversed(self.fights[-limit:])]

    def current_breakdown(self):
        """The most recent encounter - stays on screen after it ends."""
        if self.cur_enc is None:
            return None
        fights = [f for f in self.fights if f.enc == self.cur_enc]
        if self.cfg.get("hide_bystander_fights", True) and not any(map(self._counts_as_mine, fights)):
            # someone else's fight nearby (so far): keep showing your last encounter
            recent = self.fights[-300:]
            mine = [f.enc for f in recent if self._counts_as_mine(f)]
            fights = [f for f in recent if mine and f.enc == mine[-1]] or fights
        if not fights:
            return None
        b = breakdown(fights)
        # Loot from an earlier fight's corpse, taken after this encounter began (you were still in the loot
        # window when the next pull started): show it here too, so Live doesn't lose it.
        start, ids = min(f.start for f in fights), {f.id for f in fights}
        late = [dict({k: v for k, v in e.items() if k != "off"}, from_fight=f.enemy, late=True)
                for f in self.fights[-60:] if f.id not in ids and f.loot and not f.hidden
                for e in f.loot if e["ts"] >= start - 1 and 0 <= e["ts"] - f.last <= LATE_LOOT_WINDOW]
        if late:
            b["loot"] = sorted(b["loot"] + late, key=lambda e: e["ts"])
            b["late_loot"] = len(late)
        return b

    def _counts_as_mine(self, f):
        return self._involved(f) or self._fight_key(f) in set(self.cfg.get("my_fights") or [])

    def encounters_brief(self, limit=200):
        groups = {}
        for f in self.fights:
            groups.setdefault(f.enc, []).append(f)
        out = []
        for enc in sorted(groups, reverse=True)[:limit]:
            fs = groups[enc]
            dur = max(1, union_seconds([(f.start, f.last + 1) for f in fs]))
            you = sum(f.dmg_by("You") for f in fs)
            total = sum(f.total_out() for f in fs)
            out.append({
                "enc": enc, "ids": [f.id for f in fs], "title": encounter_title(fs),
                "mobs": len(fs), "zone": fs[0].zone, "start": min(f.start for f in fs), "duration": dur,
                "killed": sum(1 for f in fs if f.killed), "active": any(not f.closed for f in fs),
                "you": you, "you_dps": round(you / dur, 1), "total": total, "total_dps": round(total / dur, 1),
                "taken": sum(f.taken_by("You") for f in fs), "xp": round(sum(f.xp for f in fs), 3),
            })
        return out

    def live(self, since):
        with self.lock:
            now = time.time()
            return {
                "status": self.status(),
                "fight": self.current_breakdown(),
                "recent": self.encounters_brief(12),
                "timers": sorted([{"label": t["label"], "remaining": round(t["fire_at"] - now, 1),
                                   "total": round(t["fire_at"] - t["start"], 1)} for t in self.timers] +
                                 [{"label": sp, "remaining": round(t["end"] - now, 1), "total": round(t["end"] - t["start"], 1),
                                   "spell": True} for sp, t in self.spell_timers.items()], key=lambda t: t["remaining"]),
                "alerts": [a for a in self.alerts_fired if a["id"] > since],
                "alert_seq": self.alert_seq,
                "browser_sound": self.cfg.get("browser_sound", False),
                "spawn_watch": self.spawn_watch_rows(),
                "spawn_repeat": self.cfg.get("spawn_watch_repeat", 30),
            }

    def breakdown_for(self, ids):
        with self.lock:
            if ids == "current":
                return self.current_breakdown()
            if ids == "session":
                return breakdown([f for f in self.fights], include_timeline=True)
            if ids == "ooc":
                f = getattr(self, "_ooc", None)
                return breakdown([f]) if f else None
            want = {int(x) for x in ids.split(",") if x.strip().isdigit()}
            return breakdown([f for f in self.fights if f.id in want])

    def session(self):
        with self.lock:
            s = self._session()
            if not s.get("empty") and self.session_start is not None:
                w = self.window_summary([(self.session_start, s["end"] + 1)], with_breakdown=False)
                s.update({k: w[k] for k in ("loot_items", "tracked", "track_words", "group_loot")})
                s["hours"] = max(1, s["elapsed"]) / 3600.0
            return s

    def _session(self):
        if True:
            if self.session_start is None:
                return {"empty": True, "status": self.status()}
            end = self.last_ts if self.replaying else max(self.last_ts, self.last_ts + int(time.time() - self.last_line_wall))
            elapsed = max(1, end - self.session_start)
            hours = elapsed / 3600.0
            combat = union_seconds([(f.start, f.last + 1) for f in self.fights])
            you_total = sum(f.dmg_by("You") for f in self.fights)
            taken = sum(f.taken_by("You") for f in self.fights)
            xp_total = sum(e["pct"] for e in self.xp_events)
            xp_hr = xp_total / hours
            heal_out = heal_in = 0
            fights_h = list(self.fights) + ([self._ooc] if getattr(self, "_ooc", None) else [])
            for f in fights_h:
                for healer, abil in f.heals.items():
                    for (target, _), s in abil.items():
                        if healer == "You":
                            heal_out += s.total
                        if target == "You":
                            heal_in += s.total
            mob_rows = mob_table(self.kills)
            income = sum(self.coin.values())
            abil = {a["name"]: a for a in (you_row_abilities(self.fights))}
            cast_rows = []
            for name, c in self.casts.items():
                a = abil.get(name) or {}
                cast_rows.append({"name": name, "casts": c["casts"], "interrupts": c["interrupts"],
                                  "resists": (a.get("avoids") or {}).get("resist", 0), "hits": a.get("hits", 0),
                                  "damage": a.get("total", 0)})
            for name, a in abil.items():  # resisted spells we never saw a cast line for (procs, songs)
                if name not in self.casts and (a.get("avoids") or {}).get("resist"):
                    cast_rows.append({"name": name, "casts": None, "interrupts": 0, "resists": a["avoids"]["resist"],
                                      "hits": a["hits"], "damage": a["total"]})
            cast_rows.sort(key=lambda r: -(r["casts"] or 0))
            ttl = None
            if self.level_pct is not None and xp_hr > 0:
                ttl = max(0.0, (100.0 - self.level_pct) / xp_hr * 3600)
            your_breakdown = breakdown(self.fights, include_timeline=False) if self.fights else None
            you_row = None
            if your_breakdown:
                you_row = next((c for c in your_breakdown["combatants"] if c["name"] == "You"), None)
            # XP over time (cumulative, 1 point per event, capped)
            xp_curve = []
            acc = 0.0
            for e in self.xp_events[-2000:]:
                acc += e["pct"]
                xp_curve.append([e["ts"], round(acc, 3)])
            fight_dps = [[e["start"], e["you_dps"]] for e in reversed(self.encounters_brief(300)) if e["you"]]
            return {
                "status": self.status(),
                "start": self.session_start, "end": end, "elapsed": elapsed, "combat": combat,
                "uptime": round(100.0 * combat / elapsed, 1),
                "kills": len(self.kills), "kph": round(len(self.kills) / hours, 1),
                "fights": len(self.fights),
                "xp": round(xp_total, 3), "xp_hr": round(xp_hr, 2), "level": self.level,
                "level_pct": round(self.level_pct, 2) if self.level_pct is not None else None,
                "ttl": ttl,
                "deaths": self.deaths, "friend_deaths": self.friend_deaths[-50:],
                "coin": self.coin, "income": income, "income_hr": round(income / hours),
                "loot_count": sum(e["qty"] for e in self.loot if e["looter"] == "You"),
                "spent": self.spent, "casts": cast_rows[:200],
                "factions": sorted(({"name": k, **v} for k, v in self.factions.items()), key=lambda r: -abs(r["delta"])),
                "skills": sorted(({"name": k, **v} for k, v in self.skills.items()), key=lambda r: -r["ups"]),
                "aa": self.aa, "crawls": self.crawls[-100:],
                "you_total": you_total, "you_dps_combat": round(you_total / combat, 1) if combat else 0,
                "you_dps_session": round(you_total / elapsed, 1),
                "taken": taken, "heal_out": heal_out, "heal_in": heal_in,
                "records": self.records, "mobs": mob_rows, "you": you_row,
                "kb": {"left_out": SKIP_KB, "count": sum(1 for f in self.fights if f.kb),
                       "damage": sum(f.kb[2] for f in self.fights if f.kb),
                       "yours": sum(1 for f in self.fights if f.kb and f.kb[0] == "You")},
                "xp_curve": xp_curve, "fight_dps": fight_dps,
                "zone": self.zone,
            }

    # ---- trimming the log ------------------------------------------------
    def start_trim(self, drop, dry_run):
        """Run trim_log in the background. Reading the log pauses while it runs, then picks up from your login."""
        if getattr(self, "trim_job", {}).get("state") == "running":
            return
        self.trim_job = {"state": "running", "pct": 0, "dry_run": dry_run}
        path = self.log_path

        def work():
            reader_stopped = False
            try:
                if not dry_run and self.tailer:
                    self.tailer.stop()
                    self.tailer.join(timeout=5)
                    reader_stopped = True
                rep = trim_log(path, self.cfg, self.spellbook, drop, dry_run=dry_run, db_path=self.db_path,
                               progress=lambda pct: self.trim_job.update(pct=pct))
                self.trim_job = {"state": "done", "pct": 100, "dry_run": dry_run, "report": rep}
            except Exception as exc:
                self.trim_job = {"state": "error", "error": str(exc), "dry_run": dry_run}
            finally:
                if reader_stopped:
                    self.sindex = None
                    self._past_cache = {}
                    self.open_log(path, "login")

        threading.Thread(target=work, daemon=True).start()

    # ---- past sessions (logins found in the log) -------------------------
    def _session_index(self):
        if not self.log_path:
            return None
        si = getattr(self, "sindex", None)
        if si is None or si.path != self.log_path:
            si = self.sindex = SessionIndex(self.log_path)
        return si

    def sessions_view(self, refresh=False):
        si = self._session_index()
        if si is None:
            return {"sessions": [], "job": {"state": "idle"}}
        stale = refresh or getattr(self, "sessions_dirty", False) or si.data.get("size", 0) < os.path.getsize(self.log_path)
        if stale and si.job.get("state") != "running":
            self.sessions_dirty = False
            threading.Thread(target=si.update, daemon=True).start()
        rows = []
        cur_start = self.session_login or self.session_start
        for x in reversed(si.list()):
            rows.append({k: x[k] for k in ("id", "start_ts", "end_ts", "zone", "lines", "login")} |
                        {"length": max(0, x["end_ts"] - x["start_ts"]), "open": x.get("end_off") is None,
                         "current": bool(cur_start and abs(x["start_ts"] - cur_start) <= 2) or
                         (x.get("end_off") is None and cur_start is not None and x["start_ts"] <= cur_start)})
        return {"sessions": rows, "job": si.job, "current_start": cur_start}

    def past_session(self, sid):
        si = self._session_index()
        if si is None:
            return {"empty": True}
        pick = next((x for x in si.list() if x["id"] == sid), None)
        if pick is None:
            return {"empty": True, "error": "That session isn't in the log any more"}
        cache = getattr(self, "_past_cache", None)
        if cache is None:
            cache = self._past_cache = {}
        key = (sid, pick["start_off"], pick.get("end_off"), tuple(self.tracked_words()))
        if key not in cache:
            if len(cache) >= 4:
                cache.pop(next(iter(cache)))
            cache[key] = view_session(self, pick)
            cache[key].update({"session_id": sid, "login": pick.get("login")})
        return cache[key]

    # ---- runs: time spent in one zone ---------------------------------
    def _start_run(self, ts, zone, entered=None):
        """You entered a zone (or the log picked up inside one): close the run you were on, start a new one."""
        if self.runs and self.runs[-1]["end"] is None:
            if self.runs[-1]["zone"] == zone and ts - self.runs[-1]["start"] <= 1:
                return   # the same zone line twice
            if ts - self.runs[-1]["start"] <= 3:   # a run with (almost) no time in it: a login, or the log starts here
                self.runs.pop()
            else:
                self.runs[-1]["end"] = ts
        self.runs.append({"id": len(self.runs) + 1, "zone": zone or "Unknown", "start": ts, "end": None,
                          "entered": entered or ts, "partial": bool(entered and entered < ts)})

    def set_start_zone(self, zone, ts):
        """The zone you were in where the log picks up (from the last 'You have entered' line before it)."""
        with self.lock:
            if zone:
                self.zone = zone
                self.zone_entered = ts

    def _now_ts(self):
        if self.last_ts is None:
            return int(time.time())
        return self.last_ts if self.replaying else max(self.last_ts, self.last_ts + int(time.time() - self.last_line_wall))

    def tracked_words(self):
        return [w.strip().lower() for w in self.cfg.get("track_items", DEFAULT_CONFIG["track_items"]) if w.strip()]

    def window_summary(self, windows, with_breakdown=True):
        """Everything that happened inside these time windows [(start, end)]: damage, kills, XP, levels,
        ability points, coin, loot and tracked items (Potential...). Used by the Runs tab and the Session loot."""
        def inside(ts):
            return any(a <= ts < b for a, b in windows)
        elapsed = max(1, sum(b - a for a, b in windows))
        hours = elapsed / 3600.0
        fights = [f for f in self.fights if inside(f.start)]
        kills = [k for k in self.kills if inside(k["ts"])]
        xp = sum(e["pct"] for e in self.xp_events if inside(e["ts"]))
        levels = [lv for t, lv in self.level_events if inside(t)]
        aa = sum(n for t, n in self.aa_events if inside(t))
        coin = defaultdict(int)
        for t, src, cp in self.coin_events:
            if inside(t):
                coin[src] += cp
        spent = sum(cp for t, cp in self.spent_events if inside(t))
        loot = [e for e in self.loot if inside(e["ts"])]
        mine = [e for e in loot if e["looter"] == "You"]
        items = {}
        for e in mine:
            a = items.setdefault(e["item"], {"item": e["item"], "qty": 0, "drops": 0, "value": 0, "sources": set(),
                                             "dest": set(), "first": e["ts"], "last": e["ts"]})
            a["qty"] += e["qty"]
            a["drops"] += 1
            a["value"] += e["value"]
            if e["source"]:
                a["sources"].add(e["source"])
            if e["dest"]:
                a["dest"].add(e["dest"].split(":")[0])
            a["last"] = max(a["last"], e["ts"])
        words = self.tracked_words()
        item_rows = []
        for a in items.values():
            a["sources"], a["dest"] = sorted(a["sources"]), sorted(a["dest"])
            a["per_hour"] = round(a["qty"] / hours, 1) if elapsed >= 600 else None   # a rate needs some time
            a["tracked"] = any(w in a["item"].lower() for w in words)
            item_rows.append(a)
        item_rows.sort(key=lambda a: (-a["qty"], a["item"]))
        tracked = [a for a in item_rows if a["tracked"]]
        combat = union_seconds([(f.start, f.last + 1) for f in fights])
        you_total = sum(f.dmg_by("You") for f in fights)
        income = sum(coin.values())
        out = {
            "elapsed": elapsed, "combat": combat, "uptime": round(100.0 * combat / elapsed, 1),
            "fights": len(fights), "kills": len(kills), "kph": round(len(kills) / hours, 1),
            "xp": round(xp, 3), "xp_hr": round(xp / hours, 2), "levels": levels, "aa": aa,
            "coin": dict(coin), "income": income, "income_hr": round(income / hours), "spent": spent,
            "you_total": you_total, "you_dps": round(you_total / combat, 1) if combat else 0,
            "deaths": [d for d in self.deaths if inside(d["ts"])],
            "crawls": [c for c in self.crawls if inside(c["ts"])],
            "loot_items": item_rows, "loot_count": sum(e["qty"] for e in mine),
            "group_loot": sum(e["qty"] for e in loot if e["looter"] != "You"),
            "loot_log": [dict((k, v) for k, v in e.items() if k != "off") for e in reversed(loot[-500:])],
            "tracked": tracked, "track_words": self.cfg.get("track_items", DEFAULT_CONFIG["track_items"]),
            "mobs": mob_table(kills),
        }
        if with_breakdown:
            out["fight"] = breakdown(fights, include_timeline=True) if fights else None
        return out

    def runs_view(self):
        with self.lock:
            now = self._now_ts()
            rows = []
            for r in self.runs:
                end = r["end"] if r["end"] is not None else now
                w = self.window_summary([(r["start"], max(end, r["start"] + 1))], with_breakdown=False)
                rows.append({**r, "end": end, "open": r["end"] is None, "elapsed": w["elapsed"], "kills": w["kills"],
                             "xp": w["xp"], "aa": w["aa"], "levels": len(w["levels"]), "income": w["income"],
                             "loot": w["loot_count"], "tracked": sum(a["qty"] for a in w["tracked"]),
                             "deaths": len(w["deaths"]), "crawls": len(w["crawls"])})
            return {"runs": list(reversed(rows)), "zone": self.zone, "status": self.status()}

    def run_view(self, ids):
        with self.lock:
            now = self._now_ts()
            pick = [r for r in self.runs if r["id"] in ids]
            if not pick:
                return None
            windows = [(r["start"], max(r["end"] if r["end"] is not None else now, r["start"] + 1)) for r in pick]
            out = self.window_summary(windows)
            zones = sorted({r["zone"] for r in pick})
            out.update({"ids": [r["id"] for r in pick], "zones": zones, "start": min(a for a, _ in windows),
                        "end": max(b for _, b in windows), "open": any(r["end"] is None for r in pick),
                        "partial": [r for r in pick if r["partial"]]})
            return out

    def loot_view(self, scope, q, mob):
        q = (q or "").lower().strip()
        if scope == "session":
            with self.lock:
                rows = [dict((k, v) for k, v in e.items() if k != "off") for e in reversed(self.loot)]
                kills = defaultdict(int)
                for k in self.kills:
                    kills[k["mob"]] += 1
            if q:
                rows = [r for r in rows if q in r["item"].lower() or q in r["source"].lower()]
            if mob:
                rows = [r for r in rows if r["source"] == mob]
            agg = {}
            for r in rows:
                a = agg.setdefault(r["item"], {"item": r["item"], "qty": 0, "drops": 0, "value": 0, "sources": set(), "last": 0})
                a["qty"] += r["qty"]
                a["drops"] += 1
                a["value"] += r["value"]
                if r["source"]:
                    a["sources"].add(r["source"])
                a["last"] = max(a["last"], r["ts"])
            items = []
            for a in agg.values():
                a["sources"] = sorted(a["sources"])
                items.append(a)
            items.sort(key=lambda a: -a["qty"])
            drop = self._drop_table(rows, kills, mob) if mob else None
            mobs = sorted({r["source"] for r in rows if r["source"]})
            return {"scope": scope, "rows": rows[:1000], "items": items, "drop": drop, "mobs": mobs,
                    "kills": dict(kills)}
        # all-time from the database
        if not self.db_path or not os.path.exists(self.db_path):
            return {"scope": scope, "rows": [], "items": [], "drop": None, "mobs": [], "kills": {}}
        con = open_db(self.db_path)
        try:
            where, args = [], []
            if q:
                where.append("(lower(item) LIKE ? OR lower(source) LIKE ?)")
                args += [f"%{q}%", f"%{q}%"]
            if mob:
                where.append("source = ?")
                args.append(mob)
            w = (" WHERE " + " AND ".join(where)) if where else ""
            rows = [dict(zip(("ts", "looter", "item", "qty", "source", "zone", "dest", "value"), r)) for r in con.execute(
                f"SELECT ts, looter, item, qty, source, zone, dest, value_cp FROM loot{w} ORDER BY ts DESC LIMIT 1000", args)]
            items = []
            for r in con.execute(
                    f"SELECT item, SUM(qty), COUNT(*), SUM(value_cp), MAX(ts), GROUP_CONCAT(DISTINCT source) FROM loot{w} "
                    f"GROUP BY item ORDER BY SUM(qty) DESC LIMIT 500", args):
                items.append({"item": r[0], "qty": r[1], "drops": r[2], "value": r[3] or 0, "last": r[4],
                              "sources": sorted(s for s in (r[5] or "").split(",") if s)})
            kills = {r[0]: r[1] for r in con.execute("SELECT mob, COUNT(*) FROM kills GROUP BY mob")}
            mobs = [r[0] for r in con.execute("SELECT DISTINCT source FROM loot WHERE source != '' ORDER BY source")]
            drop = None
            if mob:
                all_rows = [dict(zip(("item", "qty", "ts"), r)) for r in con.execute(
                    "SELECT item, qty, ts FROM loot WHERE source = ?", (mob,))]
                drop = self._drop_table(all_rows, kills, mob)
            return {"scope": scope, "rows": rows, "items": items, "drop": drop, "mobs": mobs, "kills": kills}
        finally:
            con.close()

    @staticmethod
    def _drop_table(rows, kills, mob):
        n_kills = kills.get(mob, 0)
        per = {}
        for r in rows:
            d = per.setdefault(r["item"], {"item": r["item"], "drops": 0, "qty": 0})
            d["drops"] += 1
            d["qty"] += r["qty"]
        out = []
        for d in per.values():
            d["rate"] = round(100.0 * d["drops"] / n_kills, 1) if n_kills else None
            out.append(d)
        out.sort(key=lambda d: -d["drops"])
        return {"mob": mob, "kills": n_kills, "items": out}

    def recent_lines(self, only_unparsed):
        with self.lock:
            rows = list(self.lines)
        if only_unparsed:
            rows = [r for r in rows if not r["kind"]]
        return rows[-300:]


# --------------------------------------------------------------------------
# Log tailing
# --------------------------------------------------------------------------

def _decode(b):
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("cp1252", errors="replace")


LAND_WAIT = 12          # seconds a cast may take to show landing before its cast-time countdown is dropped
LOGIN_GAP = 15 * 60   # no log lines for this long, then "You have entered", is taken as a login


def is_login(msg, ts, prev_ts, gaps=True):
    """EverQuest writes 'Welcome to EverQuest!' when you enter the world. Only for a log that never has that
    line (gaps=True): a zone line after a long silence (camped out, came back later) counts as a login."""
    if msg.startswith("Welcome to EverQuest"):
        return True
    return (gaps and prev_ts is not None and ts - prev_ts >= LOGIN_GAP and msg.startswith("You have entered ")
            and not msg.startswith("You have entered an area"))


def file_has_welcome(path, limit=2 * 1024 ** 3):
    """Does this log ever show 'Welcome to EverQuest'? (Then logins are only taken from that line.)"""
    with open(path, "rb") as fh:
        tail, read = b"", 0
        while read < limit:
            chunk = fh.read(8 * 1024 * 1024)
            if not chunk:
                return False
            if b"Welcome to EverQuest" in tail + chunk:
                return True
            tail, read = chunk[-32:], read + len(chunk)
    return False


def scan_sessions(fh, start, end, state=None):
    """Find logins between byte offsets start..end. Returns (sessions, state): each session is
    {start_off, start_ts, end_off, end_ts, lines, zone}; the last one is still open (it may continue).
    `state` carries the open session and last timestamp from an earlier scan, so the index grows in steps."""
    sessions = []
    gaps = not (state or {}).get("welcome", False)
    cur = state.get("open") if state else None
    last_ts = state.get("last_ts") if state else None
    pending_welcome = False
    fh.seek(start)
    if start:
        fh.readline() if not state else None
    pos = fh.tell()
    prefix, pts = None, None
    while pos < end:
        raw = fh.readline()
        if not raw or not raw.endswith(b"\n"):
            break
        here = pos
        pos += len(raw)
        if raw[:1] != b"[" or len(raw) < 27:
            continue
        pre = raw[1:25]
        if pre != prefix:
            m = LINE_RE.match(_decode(raw[:40]) + "x")
            if not m:
                continue
            prefix = pre
            pts = int(time.mktime((int(m.group(6)), MONTHS.get(m.group(1), 1), int(m.group(2)), int(m.group(3)),
                                   int(m.group(4)), int(m.group(5)), 0, 0, -1)))
        ts = pts
        msg = raw[27:].decode("utf-8", "replace").rstrip("\r\n")
        login = is_login(msg, ts, last_ts, gaps) and not (pending_welcome and msg.startswith("You have entered "))
        if login:
            if cur is not None:
                cur["end_off"], cur["end_ts"] = here, last_ts or ts
                sessions.append(cur)
            cur = {"start_off": here, "start_ts": ts, "end_off": None, "end_ts": ts, "lines": 0, "zone": None,
                   "login": True}
        elif cur is None:
            cur = {"start_off": here, "start_ts": ts, "end_off": None, "end_ts": ts, "lines": 0, "zone": None,
                   "login": False}   # the log starts mid-session
        pending_welcome = msg.startswith("Welcome to EverQuest")
        if cur["zone"] is None and msg.startswith("You have entered ") and not msg.startswith("You have entered an area"):
            z = P_ZONE.match(msg)
            if z:
                cur["zone"] = z.group(1)
        cur["lines"] += 1
        cur["end_ts"] = ts
        last_ts = ts
    return sessions, {"open": cur, "last_ts": last_ts, "pos": pos, "welcome": not gaps}


def last_login_offset(path, window=64 * 1024 * 1024, welcome=None):
    """Byte offset of your last login (searched in the last `window` bytes)."""
    if welcome is None:
        welcome = file_has_welcome(path)
    with open(path, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        start = max(0, size - window)
        done, state = scan_sessions(fh, start, size, {"welcome": welcome} if welcome else None)
        cur = state["open"]
        if cur and cur.get("login"):
            return cur["start_off"]
        return start if start else 0


class SessionIndex:
    """All the sessions (logins) in a log, found once and then kept up to date as the log grows.
    Saved next to the loot database so a restart doesn't rescan the whole file."""
    def __init__(self, path):
        self.path = path
        self.file = os.path.join(DATA_DIR, "sessions", re.sub(r"[^\w.-]", "_", os.path.basename(path)) + ".json")
        self.lock = threading.Lock()
        self.data = {"size": 0, "sessions": [], "state": None}
        self.job = {"state": "idle", "pct": 0}
        try:
            with open(self.file, encoding="utf-8") as f:
                d = json.load(f)
            if d.get("version") == 1:
                self.data = d
        except (OSError, ValueError):
            pass

    def update(self, progress=None):
        with self.lock:
            size = os.path.getsize(self.path)
            d = self.data
            if size < d.get("size", 0):   # the log was cut or replaced: start over
                d = self.data = {"size": 0, "sessions": [], "state": None}
            start = d["state"]["pos"] if d.get("state") else 0
            self.job = {"state": "running", "pct": 0}
            if not d.get("state"):
                d["state"] = {"open": None, "last_ts": None, "pos": 0, "welcome": file_has_welcome(self.path)}
            with open(self.path, "rb") as fh:
                step = 32 * 1024 * 1024
                pos, state = start, d.get("state")
                while pos < size:
                    found, state = scan_sessions(fh, pos, min(size, pos + step), state)
                    d["sessions"].extend(found)
                    if state["pos"] <= pos:
                        break
                    pos = state["pos"]
                    self.job["pct"] = int(100 * pos / max(1, size))
            d["state"], d["size"], d["version"] = state, size, 1
            self.job = {"state": "done", "pct": 100}
            try:
                os.makedirs(os.path.dirname(self.file), exist_ok=True)
                with open(self.file, "w", encoding="utf-8") as f:
                    json.dump(d, f)
            except OSError:
                pass
            return self.list()

    def list(self):
        d = self.data
        out = list(d["sessions"])
        if d.get("state") and d["state"].get("open"):
            out.append(dict(d["state"]["open"], end_off=None))
        return [dict(x, id=i + 1) for i, x in enumerate(out)]


# --------------------------------------------------------------------------
# Trimming a log: drop chat and spell/item emotes, keep everything Lorekeeper uses
# --------------------------------------------------------------------------

TRIM_CATEGORIES = {
    "chat": "Channel chat (General, auctions, shouts, out of character)",
    "guild": "Guild chat",
    "casts": "Other people and mobs beginning to cast or sing, and their interrupted spells",
    "emotes": "Spell, song and item emotes and other flavour lines Lorekeeper doesn't use",
}
TRIM_DEFAULT = ["chat", "casts", "emotes"]
P_TRIM_CHAT = re.compile(r"^\S.* (?:tells [A-Za-z][\w ]*:\d+, '|auctions, '|shouts, '|says out of character, ')")
P_TRIM_GUILD = re.compile(r"^\S.* tells the guild, '|^You say to your guild, '")
P_TRIM_CAST = re.compile(r"^(?!You )\S.* (?:begins (?:casting|singing) .+\.|spell is interrupted\.|casting is interrupted!?)$")
TRIM_KEEP_PREFIX = ("Welcome to EverQuest", "You have", "You've", "You are", "You receive", "You gain", "You lost",
                    "You died", "You were", "Your faction", "LOADING", "Channels:", "GUILD MOTD", "MESSAGE OF THE DAY",
                    "You can now", "You can't", "You cannot", "Your target", "You must")
TRIM_TABLES = ("loot", "kills", "q_removed", "q_turnins", "faction", "crawls", "trades", "says")


def _trim_category(msg, drop):
    """Which droppable category a line looks like (or None). Emotes are only candidates: the line is
    still kept if Lorekeeper used it (a mez landing after your cast, a faction change...)."""
    if "chat" in drop and P_TRIM_CHAT.match(msg):
        return "chat"
    if "guild" in drop and P_TRIM_GUILD.match(msg):
        return "guild"
    if "casts" in drop and P_TRIM_CAST.match(msg):
        return "casts"
    if "emotes" in drop and "'" not in msg.replace("'s ", "").replace("`s ", "") and not any(c.isdigit() for c in msg) \
            and not msg.startswith(TRIM_KEEP_PREFIX):
        return "emotes"
    return None


def _trim_engine(cfg, path, spellbook):
    """A read-only engine with a throwaway in-memory database, so quests and history run but nothing is saved."""
    import types
    m = re.match(r"eqlog_(.+?)_(.+?)\.txt", os.path.basename(path), re.I)
    stub = types.SimpleNamespace(log_path=path, char=m.group(1) if m else None, server=m.group(2) if m else None,
                                 spellbook=spellbook)
    e = Engine(json.loads(json.dumps(cfg)), view_of=stub)
    e.db = sqlite3.connect(":memory:", check_same_thread=False)
    e.db.executescript(SCHEMA)
    e.db.executescript(quests.SCHEMA)
    e.quests = quests.QuestEngine(e)
    e.line_log = []
    e.fight_archive = []
    return e


def _fight_sig(f):
    return (f.enemy, f.start, f.last, f.killed,
            tuple(sorted((a, sum(st.total for st in ab.values())) for a, ab in f.out.items())),
            tuple(sorted((h, sum(st.total for st in ab.values())) for h, ab in f.heals.items())),
            len(f.loot), f.coin)


def _trim_signature(e):
    """Everything a trim must not change, without file positions."""
    def r(x):
        return round(x, 3) if isinstance(x, float) else x
    tables = {}
    for t in TRIM_TABLES:
        cols = [c[1] for c in e.db.execute(f"PRAGMA table_info({t})") if c[1] not in ("off", "id")]
        cols.sort(key=lambda c: c != "ts")   # time first: it says where in the log a difference is
        tables[t] = sorted(e.db.execute(f"SELECT {', '.join(cols)} FROM {t}").fetchall(), key=repr)
    return {
        "fights": list(e.fight_archive) + [_fight_sig(f) for f in e.fights],
        "loot": [(x["ts"], x["looter"], x["item"], x["qty"], x["source"], x["dest"], x["value"]) for x in e.loot],
        "kills": [(k["ts"], k["mob"], k["killer"], r(k["xp"])) for k in e.kills],
        "xp": [(x["ts"], r(x["pct"])) for x in e.xp_events],
        "coin": list(e.coin_events), "spent": list(e.spent_events), "aa": list(e.aa_events),
        "levels": list(e.level_events), "deaths": [(d["ts"], d.get("killer")) for d in e.deaths],
        "runs": [(x["start"], x["zone"]) for x in e.runs], "tables": tables,
    }


def _sig_mismatch(a, b):
    """[(kind, item, 'original'/'trimmed')] for everything only one side has, and the times they cover."""
    from collections import Counter
    out = []
    def one(kind, xs, ys):
        ca, cb = Counter(map(repr, xs)), Counter(map(repr, ys))
        by = {repr(x): x for x in list(xs) + list(ys)}
        for k, n in (ca - cb).items():
            out.append((kind, by[k], "original"))
        for k, n in (cb - ca).items():
            out.append((kind, by[k], "trimmed"))
    for k in a:
        if k == "tables":
            for t in a[k]:
                one(t, a[k][t], b[k][t])
        else:
            one(k, a[k], b[k])
    return out


def _times_in(x):
    return [v for v in (x if isinstance(x, (tuple, list)) else [x]) if isinstance(v, int) and v > 10 ** 9]


def _trim_pass(path, cfg, spellbook, drop, protected, windows, size, progress, tmp):
    """One pass: classify every line with a read-only engine, write the kept ones, and read them with a
    second engine. Lines inside `windows` (time ranges) are all kept."""
    full, kept = _trim_engine(cfg, path, spellbook), _trim_engine(cfg, path, spellbook)
    counts = defaultdict(int)
    samples = defaultdict(list)
    moved = {}
    stats = {"lines_in": 0, "lines_out": 0, "held": 0}
    from array import array
    drop_ts, drop_off = array("q"), array("q")   # every removed line's time and position: small, even for big logs
    win = sorted(windows)
    with open(path, "rb") as fh, open(tmp, "wb") as out:
        pos, new_pos = 0, 0
        batch = []   # (off, raw bytes, text)
        log_prev = [0]
        first = [True]

        def held(ts):
            return any(a <= ts <= b for a, b in win)

        def flush():
            nonlocal new_pos
            if not batch:
                return
            full.line_log.clear()
            full.process_lines([(o, t) for o, _, t in batch], live=False)
            log = full.line_log
            keep_batch = []
            changes_before = log_prev[0]
            i = 0
            for o, raw, text in batch:
                m = LINE_RE.match(text.rstrip("\r\n"))
                cat = None
                if m:
                    kind, changes = log[i] if i < len(log) else (None, changes_before)
                    i += 1
                    db_changed = changes != changes_before
                    used = bool(kind) or db_changed
                    changes_before = changes
                    if not (o in protected or first[0]):
                        cat = _trim_category(m.group(7), drop)
                        # emotes and casts only go if Lorekeeper didn't use the line; chat is only read for
                        # alerts and the chat view, so it goes unless it fed the history (quest dialogue)
                        if cat in ("emotes", "casts") and used:
                            cat = None
                        elif cat in ("chat", "guild") and db_changed:
                            cat = None
                        if cat and win and held(full._ts(m)):
                            stats["held"] += 1
                            cat = None
                    first[0] = False
                if cat:
                    counts[cat] += 1
                    if len(samples[cat]) < 6:
                        samples[cat].append(m.group(7)[:100])
                    t = full._ts(m)
                    if not drop_ts or t >= drop_ts[-1]:   # the log's clock can jump back; keep the list sorted
                        drop_ts.append(t)
                        drop_off.append(o)
                    continue
                if o in protected:
                    moved[o] = new_pos
                keep_batch.append((new_pos, text))
                out.write(raw)
                new_pos += len(raw)
                stats["lines_out"] += 1
            log_prev[0] = changes_before
            kept.process_lines(keep_batch, live=False)
            batch.clear()

        while True:
            raw = fh.readline()
            if not raw:
                break
            batch.append((pos, raw, _decode(raw)))
            pos += len(raw)
            stats["lines_in"] += 1
            if len(batch) >= 5000:
                flush()
                if progress:
                    progress(pos / max(1, size))
        flush()
    return full, kept, counts, samples, moved, stats, (drop_ts, drop_off)


def _removed_near(path, drop_ts, drop_off, times, pad=10, most=15):
    """For each list of times: the lines the pass actually removed within `pad` seconds (for the report)."""
    import bisect
    out = []
    with open(path, "rb") as fh:
        for t in times:
            lines = []
            if t:
                i = bisect.bisect_left(drop_ts, min(t) - pad)
                while i < len(drop_ts) and drop_ts[i] <= max(t) + pad and len(lines) < most:
                    fh.seek(drop_off[i])
                    lines.append(_decode(fh.readline())[27:].rstrip("\r\n")[:140])
                    i += 1
            out.append(lines)
    return out


HISTORY_KEY = {"loot": "item", "kills": "mob", "says": "text", "faction": "faction", "q_removed": "item"}


def _line_ts(raw):
    """Epoch seconds of a raw log line's [timestamp], or None."""
    m = LINE_RE.match(_decode(raw[:40]) + "x") if raw[:1] == b"[" else None
    if not m:
        return None
    return int(time.mktime((int(m.group(6)), MONTHS.get(m.group(1), 1), int(m.group(2)), int(m.group(3)),
                            int(m.group(4)), int(m.group(5)), 0, 0, -1)))


def _align_offsets(backup_gz, log_path, wanted):
    """{old offset: new offset} for the lines at `wanted` offsets of the original (gzip backup), found again in
    the trimmed log. The trimmed log is the original with lines left out, so one pass through both does it."""
    import gzip
    out = {}
    with gzip.open(backup_gz, "rb") as old, open(log_path, "rb") as new:
        o_pos = n_pos = 0
        n_line = new.readline()
        for o_line in old:
            if not n_line:
                break
            if o_line == n_line:
                if o_pos in wanted:
                    out[o_pos] = n_pos
                n_pos += len(n_line)
                n_line = new.readline()
            o_pos += len(o_line)
    return out


def fix_history_offsets(db_path, log_path, old_to_new=None, backup=None):
    """Make every saved history row (loot, kills, quests...) point at its line in the log again. Rows that
    already match their line (right time, and the right item or mob) stay. The rest are moved using
    old_to_new, or by matching the backup against the trimmed log. A row that would land on an identical
    row is a duplicate and is removed. Returns counts."""
    con = sqlite3.connect(db_path, timeout=30)
    res = {"ok": 0, "moved": 0, "duplicates": 0, "unmatched": 0}
    try:
        con.executescript(SCHEMA)
        con.executescript(quests.SCHEMA)
        con.execute("CREATE TABLE IF NOT EXISTS lk_meta(key TEXT PRIMARY KEY, value TEXT)")
        size = os.path.getsize(log_path)
        fh = open(log_path, "rb")

        def matches(off, ts, key):
            if off is None or off < 0 or off >= size:
                return False
            fh.seek(off)
            raw = fh.readline()
            if _line_ts(raw) != ts:
                return False
            return not key or str(key).lower()[:40] in _decode(raw).lower()

        todo = {}
        for t in TRIM_TABLES:
            k = HISTORY_KEY.get(t)
            rows = con.execute(f"SELECT rowid, ts, off{', ' + k if k else ''} FROM {t}").fetchall()
            bad = []
            for r in rows:
                if matches(r[2], r[1], r[3] if k else None):
                    res["ok"] += 1
                else:
                    bad.append(r)
            todo[t] = bad
        wanted = {r[2] for bad in todo.values() for r in bad}
        mapping = dict(old_to_new or {})
        missing = wanted - set(mapping)
        if missing and backup and os.path.isfile(backup):
            mapping.update(_align_offsets(backup, log_path, missing))
        with con:
            for t, bad in todo.items():
                k = HISTORY_KEY.get(t)
                for r in bad:   # out of the way first: no two rows can clash while they move
                    con.execute(f"UPDATE {t} SET off = ? WHERE rowid = ?", (-r[0] - 10, r[0]))
                cols = [c[1] for c in con.execute(f"PRAGMA table_info({t})") if c[1] not in ("off", "id")]
                for r in bad:
                    new = mapping.get(r[2])
                    if new is None or not matches(new, r[1], r[3] if k else None):
                        # a stray copy of a record that is in its right place: remove it
                        same = " AND ".join(f"a.{c} IS b.{c}" for c in cols)
                        if con.execute(f"SELECT 1 FROM {t} a, {t} b WHERE a.rowid = ? AND b.rowid != a.rowid AND b.off >= 0 AND {same}",
                                       (r[0],)).fetchone():
                            con.execute(f"DELETE FROM {t} WHERE rowid = ?", (r[0],))
                            res["duplicates"] += 1
                        else:
                            res["unmatched"] += 1   # stays out of the way: it can't be duplicated by re-reading
                        continue
                    try:
                        con.execute(f"UPDATE {t} SET off = ? WHERE rowid = ?", (new, r[0]))
                        res["moved"] += 1
                    except sqlite3.IntegrityError:   # the same record is already there (read again after the trim)
                        con.execute(f"DELETE FROM {t} WHERE rowid = ?", (r[0],))
                        res["duplicates"] += 1
            if backup:
                con.execute("INSERT OR REPLACE INTO lk_meta(key, value) VALUES (?, ?)",
                            ("history_fixed:" + os.path.basename(backup), json.dumps(res)))
        fh.close()
    finally:
        con.close()
    return res


def history_needs_fix(db_path, log_path):
    """Trim backups for this log whose history repair hasn't been recorded (e.g. a trim that stopped part-way)."""
    if not db_path or not os.path.isfile(db_path):
        return []
    backups = sorted(glob.glob(glob.escape(log_path) + ".before-trim-*.gz"))
    if not backups:
        return []
    con = sqlite3.connect(db_path, timeout=30)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS lk_meta(key TEXT PRIMARY KEY, value TEXT)")
        done = {k for (k,) in con.execute("SELECT key FROM lk_meta")}
    finally:
        con.close()
    return [b for b in backups if "history_fixed:" + os.path.basename(b) not in done]


def trim_log(path, cfg, spellbook, drop=None, dry_run=False, progress=None, db_path=None, passes=3):
    """Copy the log without the chosen kinds of noise, check that Lorekeeper reads the copy exactly like the
    original, then (unless dry_run) keep a compressed backup, replace the log, and move the file positions
    saved in Lorekeeper's history so they point at the same lines in the trimmed file.
    If the check finds a difference, the minute around it is kept whole and the trim runs again."""
    import gzip
    drop = set(drop or TRIM_DEFAULT)
    size = os.path.getsize(path)
    protected = set()   # file positions Lorekeeper's history refers to: those lines always stay
    if db_path and os.path.isfile(db_path):
        con = sqlite3.connect(db_path)
        try:
            con.executescript(quests.SCHEMA)
            for t in TRIM_TABLES:
                protected.update(o for (o,) in con.execute(f"SELECT off FROM {t}"))
        finally:
            con.close()
    tmp = path + ".trimming"
    windows, kept_back = [], []
    try:
        for attempt in range(passes):
            span = 90.0 / passes
            prog = (lambda f, base=attempt * span: progress(int(base + span * f))) if progress else None
            full, kept, counts, samples, moved, stats, dropped = _trim_pass(
                path, cfg, spellbook, drop, protected, windows, size, prog, tmp)
            a, b = _trim_signature(full), _trim_signature(kept)
            diffs = [k for k in a if a[k] != b[k]]
            if not diffs:
                break
            mism = _sig_mismatch(a, b)
            new = []
            for kind, item, side in mism:
                ts = _times_in(item)
                if ts:
                    new.append((min(ts) - 30, max(ts) + 30))
            new = [w for w in new if not any(x[0] <= w[0] and w[1] <= x[1] for x in windows)]
            near_all = _removed_near(path, dropped[0], dropped[1], [_times_in(item) for _, item, _ in mism[:12]])
            for (kind, item, side), near in zip(mism[:12], near_all):   # what differed, and what was removed near it
                ts = _times_in(item)
                kept_back.append({"what": kind, "only_in": side, "item": str(item)[:200],
                                  "when": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(min(ts))) if ts else "?",
                                  "dropped_nearby": near})
            if not new:
                break
            merged = []   # overlapping time ranges are one spot
            for w in sorted(windows + new):
                if merged and w[0] <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], w[1]))
                else:
                    merged.append(w)
            windows = merged
        report = {"lines_before": stats["lines_in"], "lines_after": stats["lines_out"], "removed": dict(counts),
                  "samples": dict(samples), "bytes_before": size, "bytes_after": os.path.getsize(tmp),
                  "verified": not diffs, "differences": diffs, "dry_run": dry_run, "passes": attempt + 1,
                  "kept_back": kept_back, "held_lines": stats["held"], "windows": len(windows)}
        report["detail"] = [f"{k['when']} {k['what']} only in the {k['only_in']}: {k['item'][:140]}" for k in kept_back[:6]]
        if diffs or dry_run:
            return report
        if progress:
            progress(92)
        backup = path + time.strftime(".before-trim-%Y%m%d-%H%M.gz")
        with open(path, "rb") as src, gzip.open(backup, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        if os.path.getsize(path) != size:   # the game wrote to it meanwhile: don't lose those lines
            os.unlink(backup)
            raise RuntimeError("The log changed while trimming (is EverQuest running?). Nothing was changed.")
        os.replace(tmp, path)
        report["backup"] = backup
        if db_path and os.path.isfile(db_path):   # history points at the same lines in the new file
            report["history"] = fix_history_offsets(db_path, path, old_to_new=moved, backup=backup)
        idx = os.path.join(DATA_DIR, "sessions", re.sub(r"[^\w.-]", "_", os.path.basename(path)) + ".json")
        try:
            os.unlink(idx)   # logins are found again in the trimmed file
        except OSError:
            pass
        if progress:
            progress(100)
        return report
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)   # replaced, or a dry run / failed check / error: never leave the copy behind


def view_session(engine, sess):
    """Re-read one past session from the log into a read-only engine and summarise it like the Session tab."""
    view = Engine(json.loads(json.dumps(engine.cfg)), view_of=engine)
    with open(engine.log_path, "rb") as fh:
        fh.seek(sess["start_off"])
        end = sess["end_off"] if sess.get("end_off") is not None else os.path.getsize(engine.log_path)
        batch, pos = [], sess["start_off"]
        while pos < end:
            line = fh.readline()
            if not line:
                break
            batch.append((pos, _decode(line)))
            pos += len(line)
            if len(batch) >= 5000:
                view.process_lines(batch, live=False)
                batch = []
        if batch:
            view.process_lines(batch, live=False)
    view.replaying = True   # times come from the log, not the clock
    out = view.session()
    out["runs"] = view.runs_view()["runs"]
    out["past"] = True
    return out


def last_zone_entry(fh, before, cutoff=None, limit=256 * 1024 * 1024):
    """(zone, ts) from the last 'You have entered <zone>.' line before byte offset `before` (and before the
    cutoff time, when replaying from a time). Reads backwards in 1 MB steps, at most `limit` bytes."""
    step = 1024 * 1024
    end = before
    tail = b""
    stop = max(0, before - limit)
    while end > stop:
        begin = max(stop, end - step)
        fh.seek(begin)
        chunk = fh.read(end - begin) + tail
        lines = chunk.split(b"\n")
        tail = lines[0] if begin > stop else b""   # a partial first line: finish it with the next chunk
        for raw in reversed(lines[1:] if begin > stop else lines):
            if b"] You have entered " not in raw or b"You have entered an area" in raw:
                continue
            m = LINE_RE.match(_decode(raw).rstrip("\r\n"))
            if not m:
                continue
            z = P_ZONE.match(m.group(7))
            if not z:
                continue
            ts = int(time.mktime((int(m.group(6)), MONTHS.get(m.group(1), 1), int(m.group(2)), int(m.group(3)),
                                  int(m.group(4)), int(m.group(5)), 0, 0, -1)))
            if cutoff is not None and ts >= cutoff:
                continue
            return z.group(1), ts
        end = begin
    return None, None


def find_replay_offset(fh, size, cutoff_ts):
    """Find a byte offset whose following lines are at or after cutoff_ts."""
    step = 4 * 1024 * 1024
    pos = size
    while pos > 0:
        pos = max(0, pos - step)
        fh.seek(pos)
        if pos:
            fh.readline()
        line = fh.readline()
        m = LINE_RE.match(_decode(line)) if line else None
        if m:
            ts = time.mktime((int(m.group(6)), MONTHS.get(m.group(1), 1), int(m.group(2)), int(m.group(3)),
                              int(m.group(4)), int(m.group(5)), 0, 0, -1))
            if ts <= cutoff_ts:
                return pos
    return 0


class Tailer(threading.Thread):
    def __init__(self, engine, path, replay, resume_at=None):
        super().__init__(daemon=True)
        self.engine = engine
        self.path = path
        self.replay = replay
        self.resume_at = resume_at   # byte offset to continue from after a restart
        self.pos = None
        self._halt = threading.Event()

    def stop(self):
        self._halt.set()

    def run(self):
        try:
            self._run()
        except Exception as exc:   # never die quietly: the engine's watchdog restarts us from self.pos
            import traceback
            traceback.print_exc()
            self.engine.reader_error = f"{type(exc).__name__}: {exc}"

    def _open(self):
        for attempt in range(50):   # Windows can lock the file for a moment (antivirus, the game itself)
            try:
                return open(self.path, "rb")
            except PermissionError:
                if self._halt.wait(0.2):
                    raise
        return open(self.path, "rb")

    def _run(self):
        fh = self._open()
        if self.resume_at is not None:
            size = os.fstat(fh.fileno()).st_size
            self.pos = pos = self.resume_at if self.resume_at <= size else 0
            fh.seek(pos)
            with self.engine.lock:
                self.engine.replaying = False
            return self._live(fh, pos)
        try:   # a trim that stopped before its last step: put the saved history right before reading
            for b in history_needs_fix(self.engine.db_path, self.path):
                self.engine.history_note = "Matching your loot history to the trimmed log…"
                res = fix_history_offsets(self.engine.db_path, self.path, backup=b)
                print(f"[trim] history matched to the trimmed log: {res}", file=sys.stderr)
        except Exception as exc:
            print(f"[trim] couldn't match the history: {exc}", file=sys.stderr)
        finally:
            self.engine.history_note = None
        st = os.fstat(fh.fileno())
        size = st.st_size
        ino = st.st_ino
        start = size
        cutoff = None
        if self.replay == "all":
            start = 0
        elif self.replay == "login":   # from your last login, so a restart or update keeps the session
            try:
                welcome = file_has_welcome(self.path)
                self.engine.login_gaps = not welcome
                start = last_login_offset(self.path, welcome=welcome)
            except OSError:
                start = size
            start = min(start, size)
        elif self.replay and str(self.replay).startswith("since:"):
            cutoff = float(self.replay[6:])
            start = find_replay_offset(fh, size, cutoff)
        elif self.replay and self.replay != "none":
            hours = {"1h": 1, "2h": 2, "4h": 4, "8h": 8, "today": None, "24h": 24}.get(self.replay)
            if self.replay == "today":
                lt = time.localtime()
                cutoff = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
            else:
                cutoff = time.time() - (hours or 1) * 3600
            start = find_replay_offset(fh, size, cutoff)
        if self.replay != "login":
            try:
                self.engine.login_gaps = not file_has_welcome(self.path)
            except OSError:
                pass
        try:   # which zone you were in where reading starts, so an update/restart doesn't forget it
            zone, zts = last_zone_entry(fh, start, cutoff)
            self.engine.set_start_zone(zone, zts)
        except Exception as exc:
            print(f"[zone] couldn't find the starting zone: {exc}", file=sys.stderr)
        fh.seek(start)
        if start and self.replay != "login":   # a login offset is already the start of a line
            fh.readline()
        pos = fh.tell()
        # replay phase
        if pos < size:
            batch = []
            while pos < size and not self._halt.is_set():
                line = fh.readline()
                if not line:
                    break
                if not line.endswith(b"\n"):
                    fh.seek(pos)
                    break
                text = _decode(line)
                if cutoff is not None:
                    m = LINE_RE.match(text)
                    if m and self.engine._ts(m) < cutoff:
                        pos = fh.tell()
                        continue
                batch.append((pos, text))
                pos = fh.tell()
                if len(batch) >= 5000:
                    self.engine.process_lines(batch, live=False)
                    batch = []
            if batch:
                self.engine.process_lines(batch, live=False)
            with self.engine.lock:
                self.engine.replaying = False
                self.engine.last_line_wall = time.time()
        self._live(fh, pos)

    def _live(self, fh, pos):
        ino = os.fstat(fh.fileno()).st_ino
        partial = b""
        while not self._halt.is_set():
            self.pos = pos
            chunk = fh.read(256 * 1024)
            if chunk:
                data = partial + chunk
                parts = data.split(b"\n")
                partial = parts.pop()
                batch = []
                base = pos
                for p in parts:
                    batch.append((base, _decode(p + b"\n")))
                    base += len(p) + 1
                pos = base
                if batch:
                    self.engine.process_lines(batch, live=True)
                continue
            if self._halt.wait(0.1):
                break
            # Truncation is judged from our own open handle: on Windows a by-path stat can return stale,
            # cached size/ID for a file another program is writing, which used to send us back to byte 0.
            try:
                truncated = os.fstat(fh.fileno()).st_size < pos + len(partial)
            except OSError:
                truncated = False
            replaced = False
            if not IS_WIN:   # Windows won't let the log be deleted/renamed while we hold it open
                try:
                    replaced = os.stat(self.path).st_ino != ino
                except OSError:
                    replaced = False
            if truncated or replaced:
                try:
                    nfh = self._open()
                except OSError:
                    continue
                fh.close()
                fh = nfh
                ino = os.fstat(fh.fileno()).st_ino
                pos = 0
                partial = b""
        fh.close()


# --------------------------------------------------------------------------
# Log discovery
# --------------------------------------------------------------------------

SKIP_DIRS = {"windows", "dosdevices", "proc", "sys", "node_modules", ".cache", "__pycache__", "shadercache",
             "system32", "syswow64", ".git", "appdata", "$recycle.bin", "resources", "maps", "uifiles", "sounds"}


def windows_log_roots():
    env = os.environ
    roots = [
        os.path.join(env.get("PUBLIC", r"C:\Users\Public"), "Daybreak Game Company"),   # EQL default install
        os.path.join(env.get("LOCALAPPDATA", ""), "VirtualStore"),                         # Program Files redirect
        os.path.join(env.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Daybreak Game Company"),
        os.path.join(env.get("ProgramFiles", r"C:\Program Files"), "Daybreak Game Company"),
        os.path.join(env.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Sony"),
        os.path.join(env.get("ProgramFiles", r"C:\Program Files"), "Sony"),
        os.path.join(os.path.expanduser("~"), "Games"),
        os.path.join(os.path.expanduser("~"), "Documents"),
        os.path.join(os.path.expanduser("~"), "Desktop"),
    ]
    for letter in "CDEFG":  # game folders on other drives
        for sub in ("Daybreak Game Company", "Games", "EverQuest Legends", "EverQuest", "Program Files (x86)\\Daybreak Game Company"):
            roots.append(f"{letter}:\\{sub}")
    return roots


def discover_logs(max_results=40):
    home = os.path.expanduser("~")
    if IS_WIN:
        roots = windows_log_roots()
    else:
        roots = [os.path.join(home, p) for p in (
            "Games", ".wine", ".local/share/lutris", ".local/share/Steam/steamapps/compatdata",
            ".steam/steam/steamapps/compatdata", ".var/app", "Heroic", ".local/share/bottles",
            ".var/app/com.usebottles.bottles/data/bottles", "Documents", "Desktop", ".local/share/heroic")]
    found = {}
    deadline = time.time() + 8
    for root in roots:
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip(os.sep).count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            if time.time() > deadline:
                break
            depth = dirpath.count(os.sep) - base_depth
            dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIRS and depth < 12]
            for fn in filenames:
                if fn.lower().startswith("eqlog_") and fn.lower().endswith(".txt"):
                    p = os.path.join(dirpath, fn)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    found[os.path.realpath(p)] = {"path": p, "size": st.st_size, "mtime": int(st.st_mtime)}
    return sorted(found.values(), key=lambda r: -r["mtime"])[:max_results]


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    engine = None
    server_version = f"{APP}/{VERSION}"

    def log_message(self, fmt_, *args):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)) or body is None:
            body = json.dumps(body, default=lambda o: sorted(o) if isinstance(o, set) else str(o)).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _static(self, name):
        path = os.path.join(WEB_DIR, name)
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except FileNotFoundError:
            return self._send(404, {"error": "not found"})
        ctype = "text/html; charset=utf-8" if name.endswith(".html") else "application/octet-stream"
        self._send(200, data, ctype)

    def _check_origin(self):
        # Only accept state-changing requests from our own pages.
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if origin and not origin.endswith("//" + host):
            self._send(403, {"error": "bad origin"})
            return False
        return True

    def do_GET(self):
        e = self.engine
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        if p in ("/api/live", "/api/status"):
            e.last_client = time.time()   # a dashboard window is open and polling
        try:
            if p in ("/", "/index.html"):
                return self._static("index.html")
            if p == "/overlay":
                return self._static("overlay.html")
            if p == "/api/status":
                with e.lock:
                    return self._send(200, e.status())
            if p == "/api/live":
                return self._send(200, e.live(int(q.get("since", 0))))
            if p == "/api/encounters":
                with e.lock:
                    return self._send(200, e.encounters_brief(int(q.get("limit", 500))))
            if p == "/api/currency":
                return self._send(200, {"rows": e.quests.currency_view(e.db_path),
                                        "set_at": e.cfg.get("currency_baseline_at")})
            if p == "/api/item-tags":
                w = item_wiki()
                threading.Thread(target=w.refresh_tags, daemon=True).start()   # weekly, in the background
                return self._send(200, w.tags())
            if p == "/api/item":
                info = item_wiki().lookup(q.get("name", ""), refresh=q.get("refresh") == "1")
                if info.get("error") or info.get("found") is False:   # refused (HTTP 403 too), unreachable, or a saved "no page"
                    # the wiki refused a live lookup (it needs apps to identify themselves since 31 Dec 2026):
                    # show the item from the wiki's daily data instead, without quests and recipes
                    if e.wikidata.ensure():
                        d = e.wikidata.lookup(q.get("name", ""))
                        if d.get("found"):
                            info = dict(d, quests=[], recipes=[], crafted=[], sold_by=[], value=None,
                                        notes=([d["wiki_notes"]] if d.get("wiki_notes") else []) +
                                              ["From the wiki's daily item data: the wiki now refuses live lookups "
                                               "from apps that don't identify themselves, so quests, recipes and "
                                               "merchants aren't shown. Open the wiki page for those."])
                return self._send(200, info)
            if p == "/api/fights/hidden":
                with e.lock:
                    return self._send(200, e.hidden_brief(int(q.get("limit", 100))))
            if p == "/api/fights":
                with e.lock:
                    return self._send(200, e.fights_brief(int(q.get("limit", 500))))
            if p == "/api/breakdown":
                return self._send(200, e.breakdown_for(q.get("ids", "current")))
            if p == "/api/session":
                return self._send(200, e.session())
            if p == "/api/trim-log":
                return self._send(200, getattr(e, "trim_job", None) or {"state": "idle"})
            if p == "/api/changelog":
                return self._send(200, {"current": VERSION, "since": e.cfg.get("notes_since"),
                                        "notes": [{"version": v, "date": d, "notes": n} for v, d, n in CHANGELOG]})
            if p == "/api/sessions":
                return self._send(200, e.sessions_view(refresh=q.get("refresh") == "1"))
            if p == "/api/sessions/view":
                return self._send(200, e.past_session(int(q.get("id") or 0)))
            if p == "/api/runs":
                return self._send(200, e.runs_view())
            if p == "/api/run":
                ids = {int(x) for x in (q.get("ids") or "").split(",") if x.strip().isdigit()}
                return self._send(200, e.run_view(ids) or {"empty": True})
            if p == "/api/loot":
                return self._send(200, e.loot_view(q.get("scope", "session"), q.get("q"), q.get("mob")))
            if p == "/api/config":
                return self._send(200, e.cfg)
            if p == "/api/spells":
                return self._send(200, e.spellbook.view())
            if p == "/api/update-check":
                info = update_check()
                if e.cfg.get("update_online", True):
                    ch = "beta" if e.cfg.get("update_channel") == "beta" else "stable"
                    if q.get("online") == "1" or ch != ONLINE.channel:
                        ONLINE.check(force=True, channel=ch, every=update_every(e.cfg))
                    else:
                        ONLINE.every = update_every(e.cfg)   # so "next check" reflects a changed setting
                info["online"] = ONLINE.view() if e.cfg.get("update_online", True) else {"enabled": False}
                info["project"], info["support"] = PROJECT_URL, SUPPORT_URL
                return self._send(200, info)
            if p == "/api/update-log":
                return self._send(200, {"log": update_log_tail(int(q.get("n", 12))), "job": ONLINE.job})
            if p == "/api/eqfiles":
                e.refresh_eqfiles(force=q.get("refresh") == "1")
                return self._send(200, {"files": e.eqfiles.summary(), "char": e.char})
            if p == "/api/gearplan":
                try:
                    return self._send(200, e.gearplan_view())
                except Exception as exc:   # say what broke instead of a blank page
                    import traceback
                    traceback.print_exc()
                    return self._send(500, {"error": f"The Gear planner hit a problem: {type(exc).__name__}: {exc}"})
            if p == "/api/eqfiles/data":
                return self._send(200, {"kind": q.get("kind"), "data": e.eqfiles.get(q.get("kind", ""))})
            if p == "/api/window":
                found = find_app_browser()
                return self._send(200, {"browser": found[0] if found else None, "linux": not IS_WIN})
            if p == "/api/alerts-trash":
                with e.lock:
                    return self._send(200, e.alerts_trash_view())
            if p == "/api/spell-timers":
                with e.lock:
                    return self._send(200, {"rows": e.spell_timer_rows(), "job": getattr(e, "learn_job", None)})
            if p == "/api/pets":
                with e.lock:
                    return self._send(200, {"owners": e.cfg.get("pet_owners", {}), "charmed": dict(e.charmed),
                                            "group": list(e.cfg.get("group_members", []))})
            if p == "/api/quests/sky":
                if not e.db_path:
                    return self._send(200, {"classes": [], "runes": [], "all_classes": [], "nolog": True})
                classes = [c for c in (q.get("classes") or "").split(",") if c] or e.cfg.get("sky_classes") or []
                return self._send(200, e.quests.sky_view(e.db_path, classes))
            if p == "/api/quests/log":
                if not e.db_path:
                    return self._send(200, {"quests": [], "nolog": True})
                return self._send(200, e.quests.checklist_view(e.db_path))
            if p == "/api/logs":
                return self._send(200, discover_logs())
            if p == "/api/lines":
                return self._send(200, e.recent_lines(q.get("unparsed") == "1"))
            if p == "/api/export/loot.csv":
                data = e.loot_view(q.get("scope", "all"), q.get("q"), q.get("mob"))
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["time", "looter", "item", "qty", "source", "zone", "destination", "value_copper"])
                for r in data["rows"]:
                    w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"])), r["looter"], r["item"],
                                r["qty"], r["source"], r["zone"], r["dest"], r["value"]])
                return self._send(200, buf.getvalue(), "text/csv",
                                  {"Content-Disposition": "attachment; filename=lorekeeper-loot.csv"})
            if p == "/api/export/breakdown.csv":
                b = e.breakdown_for(q.get("ids", "current"))
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["combatant", "ability", "type", "total", "pct", "dps", "hits", "misses", "acc",
                            "avg", "min", "max", "crits", "crit_pct", "avg_crit"])
                for c in (b or {}).get("combatants", []):
                    for a in c["abilities"]:
                        w.writerow([c["name"], a["name"], a["kind"], a["total"], a["pct"], a["dps"], a["hits"],
                                    a["misses"], a["acc"], a["avg"], a["min"], a["max"], a["crits"], a["critpct"],
                                    a["avgcrit"]])
                return self._send(200, buf.getvalue(), "text/csv",
                                  {"Content-Disposition": "attachment; filename=lorekeeper-breakdown.csv"})
            return self._send(404, {"error": "not found"})
        except BrokenPipeError:
            pass
        except Exception as exc:
            import traceback
            traceback.print_exc()
            return self._send(500, {"error": str(exc)})

    def do_POST(self):
        if not self._check_origin():
            return
        e = self.engine
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})
        p = urlparse(self.path).path
        try:
            if p == "/api/config":
                e.update_config(body)
                return self._send(200, {"ok": True})
            if p == "/api/eqfiles/path":
                if body.get("path"):
                    e.eqfiles.use_path(body.get("kind"), body["path"])
                else:
                    e.eqfiles.manual.pop(body.get("kind"), None)   # back to finding it automatically
                e.refresh_eqfiles(force=True)
                return self._send(200, {"ok": True, "files": e.eqfiles.summary()})
            if p == "/api/gearplan":
                if "settings" in body:
                    e.save_gear_settings(body["settings"] or {})
                if not e.gearplan_start(refresh=bool(body.get("refresh"))):
                    return self._send(400, {"error": "No inventory export yet: type /outputfile inventory in game."})
                return self._send(200, {"ok": True})
            if p == "/api/eqfiles/upload":
                e.eqfiles.upload(body.get("kind"), body.get("name"), body.get("text") or "")
                e.refresh_eqfiles(force=True)
                return self._send(200, {"ok": True, "files": e.eqfiles.summary()})
            if p == "/api/open-window":
                port = self.server.server_address[1]
                ok = open_app_window(f"http://127.0.0.1:{port}/")
                if not ok:
                    return self._send(400, {"error": "No Chromium-type browser found to open a window with"})
                return self._send(200, {"ok": True})
            if p == "/api/update-install" and body.get("online"):
                err = ONLINE.start_install()
                if err:
                    return self._send(400, {"error": err})
                return self._send(200, {"ok": True, "version": ONLINE.job.get("version"), "online": True})
            if p == "/api/update-install":
                info = update_check()
                if not info.get("file"):
                    return self._send(400, {"error": "No Lorekeeper download found in your Downloads folder"})
                if info.get("kind") == "windows":
                    windows_update_install(info["file"])
                    return self._send(200, {"ok": True, "version": info["version"]})
                os.makedirs(DATA_DIR, exist_ok=True)   # a fresh install may not have opened a log yet
                log = open(UPDATE_LOG, "w")
                # its own session, so it outlives this process when the installer stops us
                subprocess.Popen([info["helper"], "--quiet"], stdout=log, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
                return self._send(200, {"ok": True, "version": info["version"]})
            if p == "/api/spells/update":
                started = e.spellbook.start_update()
                return self._send(200, {"ok": True, "started": started})
            if p == "/api/alerts/restore":
                if "alerts" in body:   # keep unsaved edits on the page
                    e.update_config({"alerts": body["alerts"]})
                with e.lock:
                    e.restore_alert(body.get("id"))
                    return self._send(200, {"ok": True, "alerts": e.cfg["alerts"], **e.alerts_trash_view()})
            if p == "/api/alerts/forget":
                with e.lock:
                    e.forget_trashed(body.get("id"))
                    return self._send(200, {"ok": True, **e.alerts_trash_view()})
            if p == "/api/reset-settings":
                if "alerts" in body:
                    e.update_config({"alerts": body["alerts"]})
                with e.lock:
                    e.reset_settings(group=body.get("group"), everything=bool(body.get("all")),
                                     alert=body.get("alert"))
                    return self._send(200, {"ok": True, "cfg": e.cfg})
            if p == "/api/piper-delete":
                name = os.path.basename(str(body.get("voice") or ""))
                path = os.path.join(VOICES_DIR, name + ".onnx")
                if not name or not os.path.isfile(path):
                    return self._send(400, {"error": "That voice isn't downloaded"})
                for f in (path, path + ".json"):
                    try:
                        os.remove(f)
                    except FileNotFoundError:
                        pass
                with e.lock:
                    if e.cfg.get("piper_voice") == name:
                        left = sorted(f[:-5] for f in os.listdir(VOICES_DIR) if f.endswith(".onnx"))
                        e.cfg["piper_voice"] = left[0] if left else DEFAULT_CONFIG["piper_voice"]
                        save_config(e.cfg)
                return self._send(200, {"ok": True, "piper_voice": e.cfg.get("piper_voice")})
            if p == "/api/learn-spells":
                if not e.log_path:
                    return self._send(400, {"error": "Open a log file first (Settings)"})
                if (getattr(e, "learn_job", None) or {}).get("state") == "running":
                    return self._send(400, {"error": "Already learning"})
                days = body.get("days")
                days = None if days in (None, "", "all") else max(0.1, float(days))
                start_learn_job(e, days)
                return self._send(200, {"ok": True})
            if p == "/api/quit":
                self._send(200, {"ok": True})

                def bye(everything=bool(body.get("all"))):
                    if everything:   # the Quit button: every other copy and its voices too
                        try:
                            stop_other_copies(include_helpers=True, wait=2.0)
                        except Exception as exc:
                            print(f"[quit] {exc}", file=sys.stderr)
                    os._exit(0)
                threading.Timer(0.3, bye).start()
                return
            if p == "/api/trim-log":
                if not e.log_path:
                    return self._send(400, {"error": "No log is open"})
                drop = [d for d in (body.get("drop") or TRIM_DEFAULT) if d in TRIM_CATEGORIES]
                dry = bool(body.get("dry_run"))
                age = time.time() - os.path.getmtime(e.log_path)
                if not dry and age < 120 and not body.get("force"):
                    return self._send(409, {"error": "Your log was written to %d seconds ago. Close EverQuest first, "
                                                      "so no lines are lost while the log is rewritten." % age, "busy": True})
                e.start_trim(drop, dry)
                return self._send(200, {"ok": True})
            if p == "/api/changelog/seen":
                e.cfg["notes_since"] = None
                save_config(e.cfg)
                return self._send(200, {"ok": True})
            if p == "/api/runs/load":
                # read the log again from when you entered this zone, so a run Lorekeeper joined late is complete
                since = float(body.get("since") or 0)
                if not e.log_path or since <= 0:
                    return self._send(400, {"error": "Nothing to load"})
                e.open_log(e.log_path, f"since:{int(since) - 1}")
                return self._send(200, {"ok": True})
            if p == "/api/reset":
                e.reset_session()
                return self._send(200, {"ok": True})
            if p == "/api/open-log":
                e.open_log(body["path"], body.get("replay", "login"))
                return self._send(200, {"ok": True})
            if p == "/api/test-alert":
                a = body
                vals = SafeDict(who="Testname", msg="This is a test", target="a test mob", spell="Mesmerize",
                                killer="a test mob", level="51", line="(test)")
                with e.lock:
                    e._fire(a.get("name", "Test"), fmt(a.get("title") or a.get("name"), vals), fmt(a.get("body"), vals),
                            a.get("sound"), fmt(a.get("speak"), vals))
                return self._send(200, {"ok": True})
            if p == "/api/test-voice":
                cfg = {**e.cfg, **{k: v for k, v in body.items() if k.startswith("tts_") or k in ("piper_voice", "voice_volume")}}
                err = e.notifier._speak(cfg, body.get("text") or "Ding! Level 9. Charm broke.", fallback=False)
                return self._send(200, {"ok": not err, "error": err})
            if p == "/api/piper-install":
                start_piper_job(e, "piper")
                return self._send(200, {"ok": True})
            if p == "/api/piper-download":
                voice = (body.get("voice") or "").strip()
                if not re.fullmatch(r"[a-z]{2,3}_[A-Z]{2}-[A-Za-z0-9_]+-(x_low|low|medium|high)", voice):
                    return self._send(400, {"error": "Voice names look like en_US-lessac-medium"})
                start_piper_job(e, voice)
                return self._send(200, {"ok": True})
            if p == "/api/quests/wiki-preview":
                title, text = quests.fetch_wiki(quests.wiki_title_from_url(body.get("url", "")))
                url = "https://eqlwiki.com/" + title.replace(" ", "_")
                return self._send(200, quests.parse_wiki_quest(title, text, url))
            if p.startswith("/api/quests/"):
                if e.db is None:
                    return self._send(400, {"error": "Open a log file first"})
                with e.lock:
                    if p == "/api/quests/step":
                        e.quests.set_step(body["quest"], body["step"], bool(body.get("done")))
                    elif p == "/api/quests/reset":
                        e.quests.reset_quest(body["quest"])
                    elif p == "/api/quests/sky-done":
                        e.quests.set_sky_done(body["quest"], bool(body.get("done")))
                    elif p == "/api/quests/adjust":
                        e.quests.adjust_item(body["item"], int(body["delta"]))
                    elif p == "/api/quests/sync-inventory":
                        path = e.quests.find_inventory_export()
                        if not path:
                            return self._send(400, {"error": "No *-Inventory.txt found next to your Logs folder. "
                                                              "Type /outputfile inventory in game first."})
                        return self._send(200, e.quests.sync_inventory(path))
                    elif p == "/api/quests/track":
                        q = body.get("quest") or {}
                        if not q.get("id") or not isinstance(q.get("steps"), list):
                            return self._send(400, {"error": "Quest needs an id and steps"})
                        qs = [x for x in e.cfg.get("custom_quests", []) if x.get("id") != q["id"]] + [q]
                        e.update_config({"custom_quests": qs})
                        return self._send(200, {"ok": True, "backfilled": e.quests.backfill(q["id"])})
                    elif p == "/api/quests/untrack":
                        qs = [x for x in e.cfg.get("custom_quests", []) if x.get("id") != body["quest"]]
                        e.update_config({"custom_quests": qs})
                        e.quests.reset_quest(body["quest"])
                    elif p == "/api/quests/custom":
                        qs = body.get("quests")
                        if not isinstance(qs, list):
                            return self._send(400, {"error": "Expected a list of quests"})
                        for q in qs:
                            if not isinstance(q, dict) or not q.get("id") or not isinstance(q.get("steps"), list):
                                return self._send(400, {"error": "Each quest needs an id and a steps list"})
                            for st in q["steps"]:
                                if not isinstance(st, dict) or not st.get("id"):
                                    return self._send(400, {"error": f"Every step in {q['id']} needs an id"})
                                a = st.get("auto") or {}
                                if a.get("type") == "text":
                                    re.compile(a.get("pattern", ""))
                        e.update_config({"custom_quests": qs})
                    else:
                        return self._send(404, {"error": "not found"})
                return self._send(200, {"ok": True})
            if p == "/api/currency/baseline":
                # {"counts": {name: count or null}}: what the currency tab shows now (null clears one)
                base = dict(e.cfg.get("currency_baseline") or {})
                now = int(time.time())
                for name, count in (body.get("counts") or {}).items():
                    key = quests.norm_item(name).lower()
                    if count is None or count == "":
                        base.pop(key, None)
                    else:
                        base[key] = {"name": quests.norm_item(name), "count": max(0, int(count)), "ts": now}
                e.update_config({"currency_baseline": base, "currency_baseline_at": now})
                return self._send(200, {"ok": True})
            if p == "/api/spawn-watch":
                # {"name": "...", "on": true/false} to add or remove; {"repeat": seconds} between reminders
                if "repeat" in body:   # 0: alert once, no reminders
                    r = int(body.get("repeat") or 0)
                    e.update_config({"spawn_watch_repeat": 0 if r <= 0 else max(10, min(3600, r))})
                if body.get("name"):
                    with e.lock:
                        e.set_spawn_watch(body["name"], body.get("on", True))
                return self._send(200, {"ok": True})
            if p == "/api/enemy-name":
                name = (body.get("name") or "").strip()
                if not name:
                    return self._send(400, {"error": "Which name?"})
                side = "ally_names" if body.get("side") == "ally" else "enemy_names"
                threading.Thread(target=e.mark_enemy_name, args=(name, body.get("on", True), side), daemon=True).start()
                return self._send(200, {"ok": True})
            if p == "/api/fights/hide":
                with e.lock:
                    return self._send(200, {"ok": True, "hidden": e.hide_fights(body.get("ids") or [])})
            if p == "/api/fights/restore":
                with e.lock:
                    return self._send(200, {"ok": True, "restored": e.restore_fights(body.get("ids") or [])})
            if p == "/api/pets" and body.get("forget") == "others":
                with e.lock:
                    n = len(e.forget_pets(lambda pt, o: o != "You"))
                return self._send(200, {"ok": True, "removed": n})
            if p == "/api/pets":
                pet = (body.get("pet") or "").strip()
                if not pet:
                    return self._send(400, {"error": "Which pet?"})
                with e.lock:
                    e.assign_pet(pet, (body.get("owner") or "").strip())
                return self._send(200, {"ok": True})
            if p == "/api/set-level":
                with e.lock:
                    e.level = int(body["level"]) if body.get("level") not in (None, "") else e.level
                    e.level_pct = float(body["pct"]) if body.get("pct") not in (None, "") else None
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "not found"})
        except re.error as exc:
            return self._send(400, {"error": f"Regex error: {exc}"})
        except ValueError as exc:
            return self._send(400, {"error": str(exc)})
        except FileNotFoundError as exc:
            return self._send(400, {"error": f"File not found: {exc}"})
        except Exception as exc:
            return self._send(500, {"error": str(exc)})


CC_SPELL_RE = re.compile(rf"^(?:{CHARM_SPELLS}|{MEZ_SPELLS})(?: [IVXL]+)?$")


def landing_suffix(text):
    """A spell's 'cast on other' message without its 'Someone': "Someone 's head nods." -> "'s head nods.",
    "Someone  has been mesmerized." -> " has been mesmerized." (lower case). None if it doesn't name the target."""
    if not text or not text[:7].lower() == "someone":
        return None
    rest = re.sub(r"\s+", " ", text[7:])
    rest = re.sub(r"^ '", "'", rest)
    return rest.lower() if len(rest.strip()) >= 4 else None


def learn_spell_durations(path, days, progress, lands=None):
    """Scan a log (the last `days` days, or all of it when days is None) and return
    {spell: [median seconds, samples]}. Same rules as live learning: timed from the cast or, for
    mez/charm, from '<mob> has been mesmerized'; wear-offs followed by 'awakened by' are breaks."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        start = 0
        cutoff = None
        if days:
            cutoff = time.time() - float(days) * 86400
            start = find_replay_offset(fh, size, cutoff)
        fh.seek(start)
        if start:
            fh.readline()
        last_cast, landed, pending, samples = {}, {}, [], {}
        months = MONTHS
        n = 0
        cast_n = -10 ** 9
        def flush(ts, force=False):
            keep = []
            for p in pending:
                if force or ts - p[2] >= 1:
                    if p[3] is not None and 4 <= p[2] - p[3] <= 7200:
                        samples.setdefault(p[0], []).append(p[2] - p[3])
                else:
                    keep.append(p)
            pending[:] = keep
        for raw in fh:
            n += 1
            if n % 200000 == 0:
                progress(min(99, int(100 * (fh.tell() - start) / max(1, size - start))))
            if b"casting" in raw or b"singing" in raw:
                cast_n = n      # landing texts vary by spell ("'s head nods."): read every line shortly after a cast
            elif n - cast_n > 400 and b"worn off" not in raw and b"has been" not in raw \
                    and b" is " not in raw and b"interrupted" not in raw and b"awakened" not in raw:
                continue
            m = LINE_RE.match(_decode(raw))
            if not m:
                continue
            ts = int(time.mktime((int(m.group(6)), months.get(m.group(1), 1), int(m.group(2)), int(m.group(3)),
                                  int(m.group(4)), int(m.group(5)), 0, 0, -1)))
            if cutoff and ts < cutoff:
                continue
            msg = m.group(7)
            if pending:
                flush(ts)
            c = P_CAST.match(msg) if msg.startswith("You begin ") else None
            if c:
                last_cast[c.group(1)] = ts
                continue
            c = P_INTERRUPTED.match(msg) if msg.endswith(" spell is interrupted.") else None
            if c:
                last_cast.pop(c.group(1), None)
                continue
            w = P_WORN_OFF.match(msg) if " spell has worn off of " in msg else None
            if w:
                sp, tgt = w.group(1), norm_name(w.group(2)).lower()
                l = landed.pop(tgt, None)
                pending.append((sp, tgt, ts, l[0] if l and l[1] == sp else last_cast.get(sp)))
                continue
            a = P_AWAKENED.match(msg) if " has been awakened by " in msg else None
            if a:
                tgt = norm_name(a.group(1)).lower()
                pending[:] = [p for p in pending if p[1] != tgt]
                landed.pop(tgt, None)
                continue
            recent = [(t, sp) for sp, t in last_cast.items() if ts - t <= 12] if msg.endswith(".") else None
            if recent:
                low = msg.lower()
                for t, sp in sorted(recent, reverse=True):   # the spell's own wiki landing text
                    suf = (lands or {}).get(re.sub(r" [IVXL]+$", "", sp).lower())
                    if suf and low.endswith(suf) and len(low) > len(suf):
                        landed[norm_name(msg[:-len(suf)].strip()).lower()] = (ts, sp)
                        break
                else:
                    l = P_CC_LANDED.match(msg) if msg.endswith("ed.") else None
                    cc = [(t, sp) for t, sp in recent if CC_SPELL_RE.match(sp)]
                    if l and cc:
                        landed[norm_name(l.group(1)).lower()] = (ts, max(cc)[1])
        flush(0, force=True)
    out = {}
    for sp, v in samples.items():
        v.sort()
        out[sp] = [v[len(v) // 2], len(v)]
    return out


def start_learn_job(engine, days):
    def run():
        engine.learn_job = {"state": "running", "pct": 0, "msg": ""}
        try:
            lands = {}
            for sp in getattr(engine.spellbook, "spells", None) or []:
                suf = landing_suffix(sp.get("on_other"))
                if suf:
                    lands[sp["name"].lower()] = suf
            res = learn_spell_durations(engine.log_path, days,
                                        lambda pct: engine.learn_job.update(pct=pct), lands)
            with engine.lock:
                learned = engine.cfg.setdefault("spell_learned", {})
                for sp, v in res.items():   # don't let a scan with fewer fades replace a better-backed value
                    old = learned.get(sp)
                    if not old or v[1] >= old[1]:
                        learned[sp] = v
                save_config(engine.cfg)
            engine.learn_job = {"state": "done", "pct": 100, "msg": f"Learned {len(res)} spell durations"}
        except Exception as exc:
            engine.learn_job = {"state": "error", "pct": 0, "msg": str(exc)}
    threading.Thread(target=run, daemon=True).start()


def _fetch(url, dest):
    """Download url to dest atomically."""
    import urllib.request
    tmp = dest + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": f"{APP}/{VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as fh:
            shutil.copyfileobj(r, fh, 1024 * 256)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _install_piper_windows():
    import zipfile
    os.makedirs(PIPER_DIR, exist_ok=True)
    zpath = os.path.join(PIPER_DIR, "piper.zip")
    _fetch(PIPER_RELEASE_WIN, zpath)
    root = os.path.realpath(PIPER_DIR)
    with zipfile.ZipFile(zpath) as zf:
        for name in zf.namelist():
            target = os.path.realpath(os.path.join(root, name))
            if not (target == root or target.startswith(root + os.sep)):
                raise RuntimeError(f"Unexpected path in archive: {name}")
        zf.extractall(root)
    os.unlink(zpath)
    if not os.path.isfile(os.path.join(PIPER_DIR, "piper", "piper.exe")):
        raise RuntimeError("Piper archive did not contain piper/piper.exe")


def _install_piper():
    if IS_WIN:
        return _install_piper_windows()
    import platform
    import tarfile
    arch = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(platform.machine().lower())
    if not arch:
        raise RuntimeError(f"No Piper build for {platform.machine()}")
    os.makedirs(PIPER_DIR, exist_ok=True)
    tgz = os.path.join(PIPER_DIR, "piper.tar.gz")
    _fetch(PIPER_RELEASE.format(arch=arch), tgz)
    root = os.path.realpath(PIPER_DIR)
    with tarfile.open(tgz) as tf:
        for m in tf.getmembers():  # refuse anything that would land outside PIPER_DIR
            target = os.path.realpath(os.path.join(root, m.name))
            if not (target == root or target.startswith(root + os.sep)) or m.isdev():
                raise RuntimeError(f"Unexpected path in archive: {m.name}")
            if (m.issym() or m.islnk()):
                link = os.path.realpath(os.path.join(os.path.dirname(target), m.linkname))
                if not link.startswith(root + os.sep):
                    raise RuntimeError(f"Unexpected link in archive: {m.name}")
        tf.extractall(root)
    os.unlink(tgz)
    exe = os.path.join(PIPER_DIR, "piper", "piper")
    if not os.path.isfile(exe):
        raise RuntimeError("Piper archive did not contain piper/piper")
    os.chmod(exe, 0o755)


def _download_voice(name):
    m = re.fullmatch(r"(([a-z]{2,3})_[A-Z]{2})-([A-Za-z0-9_]+)-(x_low|low|medium|high)", name)
    if not m:
        raise ValueError("Voice names look like en_US-lessac-medium")
    locale, lang, speaker, quality = m.group(1), m.group(2), m.group(3), m.group(4)
    os.makedirs(VOICES_DIR, exist_ok=True)
    for ext in (".onnx.json", ".onnx"):
        url = PIPER_VOICE_URL.format(lang=lang, locale=locale, speaker=speaker, quality=quality, name=name, ext=ext)
        try:
            _fetch(url, os.path.join(VOICES_DIR, name + ext))
        except Exception as exc:
            if "404" in str(exc):
                raise RuntimeError(f"No voice called {name} - check the name on rhasspy.github.io/piper-samples")
            raise


def _install_modern_piper(progress):
    """Install current Piper (piper-tts from PyPI) into Lorekeeper's own virtual environment."""
    py = os.path.join(PIPER_VENV, VENV_BIN, "python" + EXE)
    if not os.path.isfile(py):
        progress("Creating Piper environment…")
        base = sys.executable
        if IS_WIN and os.path.basename(base).lower() == "pythonw.exe":  # use the console twin for venv/pip
            base = os.path.join(os.path.dirname(base), "python.exe")
        r = subprocess.run([base, "-m", "venv", PIPER_VENV], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=300, **NOWIN)
        if r.returncode != 0:
            shutil.rmtree(PIPER_VENV, ignore_errors=True)
            raise RuntimeError("could not create a Python environment: " + r.stdout.decode(errors="replace")[-300:])
    progress("Downloading Piper and its speech engine (about 60 MB, can take a few minutes)…")
    r = subprocess.run([py, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "piper-tts"],
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1800, **NOWIN)
    exe = os.path.join(PIPER_VENV, VENV_BIN, "piper" + EXE)
    if r.returncode != 0 or not os.path.isfile(exe):
        raise RuntimeError("pip could not install piper-tts: " + r.stdout.decode(errors="replace")[-400:])


def install_best_piper(progress):
    """Prefer current Piper; fall back to the 2023 standalone build if that can't be installed."""
    try:
        _install_modern_piper(progress)
        return "modern", ""
    except Exception as exc:
        progress("Newer Piper failed to install; using the standalone build instead…")
        _install_piper()
        return "standalone", str(exc)


def start_piper_job(engine, what):
    """Background job: what == 'piper' installs Piper itself, otherwise it's a voice name."""
    def run():
        label = "Piper" if what == "piper" else what
        def progress(msg):
            engine.piper_download = {"voice": label, "state": "downloading", "msg": msg}
        progress("")
        note = ""
        try:
            if what == "piper":
                kind, why = install_best_piper(progress)
                if kind == "standalone":
                    note = "Installed the older standalone Piper (newer voices may mispronounce some sounds). Reason: " + why[-200:]
            else:
                if not Notifier.piper_exe():
                    install_best_piper(progress)
                progress("Downloading voice…")
                _download_voice(what)
            engine.piper_download = {"voice": label, "state": "done", "msg": note}
            return
            engine.piper_download = {"voice": label, "state": "done", "msg": ""}
        except Exception as exc:
            engine.piper_download = {"voice": label, "state": "error", "msg": str(exc)}
    threading.Thread(target=run, daemon=True).start()


def windows_app_browser():
    env = os.environ
    for base in (env.get("ProgramFiles(x86)"), env.get("ProgramFiles"), env.get("LOCALAPPDATA")):
        if not base:
            continue
        for rel in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe",
                    r"BraveSoftware\Brave-Browser\Application\brave.exe"):
            p = os.path.join(base, rel)
            if os.path.isfile(p):
                return p
    return None


LINUX_APP_BROWSERS = [  # (label, command) for browsers with an "--app" window mode
    ("Chromium", "chromium-browser"), ("Chromium", "chromium"), ("Google Chrome", "google-chrome-stable"),
    ("Google Chrome", "google-chrome"), ("Brave", "brave-browser"), ("Brave", "brave"),
    ("Microsoft Edge", "microsoft-edge-stable"), ("Microsoft Edge", "microsoft-edge"),
    ("Vivaldi", "vivaldi-stable"), ("Vivaldi", "vivaldi"),
]
FLATPAK_APP_BROWSERS = [
    ("Chromium", "org.chromium.Chromium"), ("Google Chrome", "com.google.Chrome"), ("Brave", "com.brave.Browser"),
    ("Microsoft Edge", "com.microsoft.Edge"), ("Ungoogled Chromium", "io.github.ungoogled_software.ungoogled_chromium"),
    ("Vivaldi", "com.vivaldi.Vivaldi"),
]


def find_app_browser():
    """A browser that can open the dashboard as its own window: (label, command list, is_flatpak) or None."""
    if IS_WIN:
        exe = windows_app_browser()
        return (os.path.basename(exe).split(".")[0].title(), [exe], False) if exe else None
    for label, b in LINUX_APP_BROWSERS:
        exe = shutil.which(b)
        if exe:
            return label, [exe], False
    if shutil.which("flatpak"):
        for label, app_id in FLATPAK_APP_BROWSERS:
            for root in ("/var/lib/flatpak/app", os.path.expanduser("~/.local/share/flatpak/app")):
                if os.path.isdir(os.path.join(root, app_id)):
                    return f"{label} (Flatpak)", ["flatpak", "run", app_id], True
    return None


def open_app_window(url):
    """Open the dashboard as a window with no tabs or address bar. Returns False if no suitable browser."""
    found = find_app_browser()
    if not found:
        return False
    label, cmd, flatpak = found
    args = cmd + [f"--app={url}", "--window-size=1440,920"]
    if not IS_WIN and not flatpak:
        # its own profile: a separate taskbar entry (matched to the menu icon) and a remembered window size
        args += [f"--user-data-dir={os.path.join(DATA_DIR, 'window')}", "--class=Lorekeeper",
                 "--no-first-run", "--no-default-browser-check"]
    try:
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                         start_new_session=not IS_WIN)
        return True
    except OSError:
        return False


def open_ui(url, app_mode):
    if app_mode and open_app_window(url):
        return
    if IS_WIN:
        webbrowser.open(url)
        return
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    else:
        webbrowser.open(url)


_item_wiki = None


def item_wiki():
    """Item lookups on the EverQuest Legends Wiki, cached in the data folder."""
    global _item_wiki
    if _item_wiki is None:
        os.makedirs(DATA_DIR, exist_ok=True)
        _item_wiki = itemwiki.ItemWiki(DATA_DIR, f"Lorekeeper/{VERSION} (EverQuest Legends log parser)")
    return _item_wiki


class AppServer(ThreadingHTTPServer):
    """The dashboard server. On Windows, SO_REUSEADDR (which http.server turns on) lets a second copy bind the
    same port as a running one, so both stay up and every alert fires twice: ask for the port to ourselves."""
    daemon_threads = True
    if IS_WIN:
        allow_reuse_address = False

        def server_bind(self):
            import socket
            excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if excl is not None:
                self.socket.setsockopt(socket.SOL_SOCKET, excl, 1)
            super().server_bind()


_instance_lock = None


def take_instance_lock():
    """Only one Lorekeeper at a time: hold a lock on a file in the data folder for as long as we run (the OS
    lets go of it when the process ends, even if it crashes). False if another copy holds it."""
    global _instance_lock
    os.makedirs(DATA_DIR, exist_ok=True)
    f = open(os.path.join(DATA_DIR, "lorekeeper.lock"), "a+")
    try:
        if IS_WIN:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _instance_lock = f
    return True


def stop_stray_copies(port):
    """Copies started by older versions (before the lock) may still be running and sharing the port: ask each
    one that answers to quit. Returns how many were stopped."""
    import urllib.request
    stopped = 0
    for _ in range(10):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1) as r:
                if r.status != 200:
                    break
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/quit", data=b"{}",
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=2).read()
            stopped += 1
            time.sleep(0.8)
        except OSError:
            break
    return stopped


def notify_desktop(title, msg):
    """A desktop notification before the dashboard is up (startup problems). Best effort."""
    try:
        if not IS_WIN and shutil.which("notify-send"):
            subprocess.Popen(["notify-send", "-a", title, title, msg], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    except OSError:
        pass


def _process_list():
    """[(pid, [argv...])] for this user's processes, without extra tools where possible."""
    out = []
    if IS_WIN:
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe' OR Name='piper.exe'\" | "
              "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }")
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                               timeout=20, **NOWIN)
            for line in r.stdout.splitlines():
                pid, _, cmd = line.partition("\t")
                if pid.strip().isdigit():
                    out.append((int(pid), shlex.split(cmd, posix=False) if cmd else []))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        return out
    if os.path.isdir("/proc"):
        uid = os.getuid()
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                if os.stat(f"/proc/{d}").st_uid != uid:
                    continue
                with open(f"/proc/{d}/cmdline", "rb") as fh:
                    argv = [a.decode("utf-8", "replace") for a in fh.read().split(b"\0") if a]
            except OSError:
                continue
            out.append((int(d), argv))
        return out
    try:   # macOS and other systems without /proc
        r = subprocess.run(["ps", "-xo", "pid=,command="], capture_output=True, text=True, timeout=10)
        for line in r.stdout.splitlines():
            pid, _, cmd = line.strip().partition(" ")
            if pid.isdigit():
                out.append((int(pid), cmd.split()))
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def other_copies(include_helpers=False):
    """Other Lorekeeper processes: any Python running lorekeeper.py (whatever folder or port it uses), and with
    include_helpers the Piper voice processes from Lorekeeper's own Piper. Never this process, its parent, or a
    running installer."""
    me, parent = os.getpid(), os.getppid()
    venv = os.path.normcase(PIPER_VENV)
    found = []
    for pid, argv in _process_list():
        if pid in (me, parent) or not argv:
            continue
        exe = os.path.basename(argv[0].strip('"')).lower()
        args = [a.strip('"') for a in argv[1:]]
        if exe.startswith("python") and any(os.path.basename(a).lower() == "lorekeeper.py" for a in args) \
                and "--trim-log" not in args:
            found.append(pid)
        elif include_helpers and any(os.path.normcase(a.strip('"')).startswith(venv) for a in argv[:2]):
            found.append(pid)
    return found


def stop_other_copies(include_helpers=False, wait=4.0):
    """Stop every other Lorekeeper (and with include_helpers its Piper voices): politely, then for good.
    Returns how many were stopped."""
    pids = other_copies(include_helpers)
    if not pids:
        return 0
    if IS_WIN:
        for pid in pids:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, **NOWIN)
        return len(pids)
    import signal
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    end = time.time() + wait
    left = list(pids)
    while left and time.time() < end:
        time.sleep(0.2)
        left = [p for p in left if _alive(p)]
    for pid in left:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return len(pids)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:   # a process that has ended but not been collected yet counts as gone
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def clean_update_temp():
    """Windows updates unpack to %TEMP%\\lorekeeper-update-*; remove ones older than a day."""
    for d in glob.glob(os.path.join(tempfile.gettempdir(), "lorekeeper-update-*")):
        try:
            if time.time() - os.path.getmtime(d) > 86400:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def main():
    if IS_WIN:
        clean_update_temp()
    if sys.stdout is None or sys.stderr is None:  # started with pythonw.exe (no console)
        os.makedirs(DATA_DIR, exist_ok=True)
        logf = open(os.path.join(DATA_DIR, "lorekeeper.log"), "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = logf
    ap = argparse.ArgumentParser(description=f"{APP} - EverQuest Legends log parser")
    ap.add_argument("log", nargs="?", help="path to eqlog_<Character>_<server>.txt (default: last used / newest found)")
    ap.add_argument("--replay", default=None, choices=["login", "none", "1h", "2h", "4h", "8h", "today", "24h", "all"],
                    help="parse this much existing history before following live (default: from your last login)")
    ap.add_argument("--port", type=int, help="dashboard port (default 8765)")
    ap.add_argument("--no-browser", action="store_true", help="don't open the dashboard automatically")
    ap.add_argument("--app", action="store_true", help="open the dashboard as its own window (Chromium-based browsers)")
    ap.add_argument("--tab", action="store_true", help="open the dashboard in a normal browser tab")
    ap.add_argument("--list-logs", action="store_true", help="list EverQuest logs found on this computer and exit")
    ap.add_argument("--trim-log", action="store_true",
                    help="remove chat and spell/item emotes from the log (with EverQuest and Lorekeeper closed), then exit")
    ap.add_argument("--drop", default=",".join(TRIM_DEFAULT),
                    help="with --trim-log: what to remove, from " + ", ".join(TRIM_CATEGORIES) + " (default: %(default)s)")
    ap.add_argument("--dry-run", action="store_true", help="with --trim-log: only report what would be removed")
    args = ap.parse_args()

    if args.trim_log:
        cfg = load_config()
        log = os.path.expanduser(args.log or cfg.get("log_path") or "")
        if not os.path.isfile(log):
            sys.exit("Which log? Give its path: lorekeeper.py --trim-log /path/to/eqlog_Name_server.txt")
        try:
            import urllib.request
            urllib.request.urlopen(f"http://127.0.0.1:{args.port or cfg.get('port', 8765)}/api/status", timeout=1)
            sys.exit("Lorekeeper is running: use Settings > Trim log file there, or quit Lorekeeper first.")
        except OSError:
            pass
        drop = [d.strip() for d in args.drop.split(",") if d.strip() in TRIM_CATEGORIES]
        print(f"Trimming {log} (removing: {', '.join(drop)}){' - dry run' if args.dry_run else ''}...")
        last = [-1]

        def prog(pct):
            if pct // 10 != last[0]:
                last[0] = pct // 10
                print(f"  {pct}%", flush=True)
        rep = trim_log(log, cfg, spells.SpellBook(os.path.join(DATA_DIR, "spells.json")), drop,
                       dry_run=args.dry_run, progress=prog, db_path=db_path_for(log))
        print(f"Lines: {rep['lines_before']:,} -> {rep['lines_after']:,}   size: {rep['bytes_before'] / 1e6:.1f} MB -> "
              f"{rep['bytes_after'] / 1e6:.1f} MB")
        for k, n in rep["removed"].items():
            print(f"  removed {n:,} {TRIM_CATEGORIES[k].lower()}")
        for k in rep.get("kept_back", []):
            print(f"  {k['when']}  {k['what']} only in the {k['only_in']}: {k['item']}")
            print(f"      removed nearby: {' | '.join(k['dropped_nearby']) or '(nothing)'}")
        if rep.get("kept_back") and rep["verified"]:
            print(f"  ({rep['held_lines']:,} lines around those spots were kept as they are.)")
        if not rep["verified"]:
            sys.exit("Stopped: Lorekeeper read the trimmed copy differently (" + ", ".join(rep["differences"]) +
                     "). Your log was not changed.")
        print("Dry run: nothing was changed." if args.dry_run else f"Done. The original is saved as {rep['backup']}")
        return

    if args.list_logs:
        for r in discover_logs():
            print(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(r['mtime']))}  {r['size'] / 1e6:8.1f} MB  {r['path']}")
        return

    cfg = load_config()
    port = args.port or cfg.get("port", 8765)
    args.app = not args.tab and (args.app or cfg.get("app_window", True))
    for _ in range(12):   # a copy that was just quit may take a moment to let go
        if take_instance_lock():
            break
        time.sleep(0.25)
    else:
        # already running: bring up its dashboard instead of starting a second copy (and second alerts)
        url = f"http://127.0.0.1:{port}/"
        print(f"[{APP}] Lorekeeper is already running. Opening {url}")
        if not args.no_browser:
            open_ui(url, args.app)
        return
    n = stop_stray_copies(port)
    n += stop_other_copies(include_helpers=True)   # any other copy: another folder, port or an old version
    if n:
        print(f"[{APP}] stopped {n} other running Lorekeeper process{'' if n == 1 else 'es'}")
    if cfg.get("app_version") != VERSION:
        prev = cfg.get("app_version")
        if prev is None and cfg.get("log_path"):
            prev = "1.18.5"   # an install from before patch notes: show what's new since then
        cfg["notes_since"] = prev   # None on a fresh install: nothing to show
        cfg["app_version"] = VERSION
        save_config(cfg)
    engine = Engine(cfg)
    log = args.log or cfg.get("log_path")
    if not log or not os.path.isfile(os.path.expanduser(log)):
        found = discover_logs(1)
        log = found[0]["path"] if found else None
    if log:
        engine.open_log(log, args.replay or cfg.get("startup_replay") or "login")
        print(f"[{APP}] following {log}")
    else:
        print(f"[{APP}] no log file found yet - pick one in the dashboard (Settings tab).")

    def ticker():
        while True:
            time.sleep(1)
            try:
                engine.tick()
            except Exception as exc:
                print(f"[tick] {exc}", file=sys.stderr)

    threading.Thread(target=ticker, daemon=True).start()

    def update_watch():   # GitHub: a minute after starting, then every 1-24 hours as set (Settings can turn it off)
        time.sleep(60)
        while True:
            try:
                if engine.cfg.get("update_online", True):
                    ONLINE.check(channel="beta" if engine.cfg.get("update_channel") == "beta" else "stable",
                                 every=update_every(engine.cfg))
            except Exception as exc:
                print(f"[update] {exc}", file=sys.stderr)
            time.sleep(300)

    threading.Thread(target=update_watch, daemon=True).start()

    Handler.engine = engine
    httpd = None
    for attempt in range(3):
        try:
            httpd = AppServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            # another Lorekeeper may still be letting go of the port: stop it (we hold the lock, so it isn't a
            # copy that should keep running) and try again; anything else on the port is another program
            if stop_stray_copies(port) + stop_other_copies(include_helpers=True):
                time.sleep(1)
            else:
                time.sleep(1.5)
    if httpd is None:
        msg = (f"Port {port} is being used by another program, so Lorekeeper can't start its dashboard. "
               f"Close that program, or pick another port in Lorekeeper's config.json (\"port\").")
        print(f"[{APP}] {msg}", file=sys.stderr)
        notify_desktop(APP, msg)
        return
    url = f"http://127.0.0.1:{port}/"
    print(f"[{APP}] dashboard: {url}   overlay: {url}overlay")
    if not args.no_browser:
        # After an update, a dashboard that was already open reconnects within a second or two and reloads
        # itself; don't open a second window on top of it.
        started = time.time()

        def maybe_open():
            if getattr(engine, "last_client", 0) >= started:
                print(f"[{APP}] a dashboard is already open; not opening another window")
            else:
                open_ui(url, args.app)
        threading.Timer(2.5, maybe_open).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
