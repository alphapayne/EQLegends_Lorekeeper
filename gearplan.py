"""Gear planner: the best gear and exaltations for a trio, from what the character owns.

Inputs are the /outputfile inventory export (worn gear, bags, bank, and the key ring's exaltation collection),
the spellbook export, item cards from the EverQuest Legends Wiki (Lorekeeper's item lookup, cached), the spell
list, and the player's choices: the trio of classes, a stance, an invocation, nudged weights and minimums.

Item levels ("+6") scale an item's stats. The rules are the wiki's own item-scaling engine as shipped in
Eye of Zomm (github.com/Maergoth/EQL-EOZ, MIT licence, Copyright (c) 2026 Maergoth), ported to Python and
checked against the wiki's item-level slider: +10% per level, small stats (10 or less) +1 per level, regen and
haste +1 per level, range +10 per level, weapon damage +10% per level, SV Void +1 per level on items with two or
more qualifying stats.

Exaltation sub-slots in the export: 1-2 Ornamentation, 7 Focus, 8 Click, 9 Worn, 10 Proc, 11 Amplification.
A slot opens at an item level: Focus +1, Click +2, Worn +3, Proc +4, Amplification +11.
"""
import itertools
import math
import re

# ---- classes --------------------------------------------------------------------------------------------------
CLASSES = {"BRD": "Bard", "BST": "Beastlord", "BER": "Berserker", "CLR": "Cleric", "DRU": "Druid",
           "ENC": "Enchanter", "MAG": "Magician", "MNK": "Monk", "NEC": "Necromancer", "PAL": "Paladin",
           "RNG": "Ranger", "ROG": "Rogue", "SHD": "Shadow Knight", "SHM": "Shaman", "WAR": "Warrior",
           "WIZ": "Wizard"}
NAME_TO_CODE = {v.lower(): k for k, v in CLASSES.items()}
INT_CASTERS = {"ENC", "MAG", "NEC", "WIZ"}          # the wiki's "Intelligence Classes"
WIS_CASTERS = {"CLR", "DRU", "SHM"}                 # "Wisdom Classes"
HYBRIDS = {"BST", "BRD", "RNG", "PAL", "SHD"}       # "Hybrid Classes"
PURE_MELEE = {"BER", "MNK", "ROG", "WAR"}
TANKS = {"WAR", "PAL", "SHD"}
WIS_HYBRIDS = {"PAL", "RNG", "BST"}
INT_HYBRIDS = {"SHD", "BRD"}
DUAL_WIELD = {"WAR", "MNK", "ROG", "RNG", "BRD", "BST", "BER"}
ARCHERS = {"RNG", "ROG", "WAR", "BER", "MNK"}

# ---- stances and invocations (eqlwiki.com/Stances_&_Invocations) ---------------------------------------------
# "mult" nudges the automatic weights; the descriptions are the wiki's, shortened.
STANCES = {
    "Balanced": {"classes": "BER BRD BST MNK PAL RNG ROG SHD WAR",
                 "desc": "-10% damage taken, +10% to hit, double endurance regen, no upkeep.", "mult": {"END": 0.8}},
    "Berserker": {"classes": "BER", "desc": "Attack speed more than doubled, +25% to hit and skill damage; damage dealt costs endurance.",
                  "mult": {"HASTE": 0.6, "STR": 1.2, "ATK": 1.2, "END": 1.8, "weapon": 1.2}},
    "Channeler": {"classes": "CLR DRU ENC MAG NEC SHM WIZ", "desc": "-40% damage taken, better channeling; half the mitigated damage is charged to mana and endurance.",
                  "mult": {"MP": 1.2, "END": 1.4, "HP": 0.9}},
    "Defensive": {"classes": "PAL SHD WAR", "desc": "-50% melee and -20% magic damage taken; reduced damage costs endurance.",
                  "mult": {"AC": 1.3, "END": 1.6, "HP": 1.1}},
    "Evasive": {"classes": "BRD MNK RNG BST ROG", "desc": "95% chance to evade attacks; each point evaded costs 2 endurance.",
                "mult": {"END": 2.2, "AC": 0.6, "HP": 0.8}},
    "Mage Hunter": {"classes": "BER PAL SHD", "desc": "-50% spell and -20% physical damage taken; reduced damage costs endurance.",
                    "mult": {"resist": 0.7, "END": 1.5}},
    "Offensive": {"classes": "BER BRD BST MNK PAL RNG ROG SHD WAR", "desc": "+100% melee damage, +25% to hit; bonus damage costs endurance.",
                  "mult": {"STR": 1.3, "ATK": 1.3, "weapon": 1.5, "END": 1.5, "AC": 0.85}},
    "Ranged": {"classes": "BER MNK RNG ROG", "desc": "+100% ranged damage, +25% to hit; bonus damage costs endurance.",
               "mult": {"range_weapon": 2.0, "DEX": 1.3, "END": 1.5}},
    "Striker": {"classes": "BER MNK ROG WAR", "desc": "Weapon skills deal 3x, other skills 5x, +25% to hit; damage costs endurance.",
                "mult": {"STR": 1.2, "ATK": 1.2, "END": 1.6}},
    "Weapon Affinity": {"classes": "BER BRD BST MNK PAL RNG ROG SHD WAR", "desc": "Weapon proc rate doubled, Spellblade procs included.",
                        "mult": {"proc": 2.0, "lifetap_focus": 1.5}},
}
INVOCATIONS = {
    "Anchored": {"classes": "CLR DRU ENC MAG NEC SHM WIZ", "desc": "Casting can't be interrupted or moved.", "mult": {}},
    "Arcane Mastery": {"classes": "ENC MAG NEC SHD WIZ", "desc": "Cast and recovery times -20% (+10% per extra Intelligence class); detrimental spells cost less.",
                       "mult": {"haste_focus": 0.8, "INT": 1.1}},
    "Bifurcation": {"classes": "ENC MAG NEC BST", "desc": "Two pets; pets are free to summon; maximum mana -1/3.",
                    "mult": {"pet_focus": 1.5, "MP": 0.8}},
    "Divine": {"classes": "BST CLR DRU PAL RNG SHM", "desc": "Mana spent heals the lowest group member by that amount.",
               "mult": {"MP": 1.2, "MANA_REGEN": 1.2}},
    "Empower": {"classes": "CLR DRU ENC MAG NEC SHM WIZ", "desc": "+20% damage (+10% per extra pure caster), +10% healing, at more mana cost.",
                "mult": {"damage_focus": 1.2, "heal_focus": 1.1, "mana_focus": 1.2, "MP": 1.1}},
    "Inversion": {"classes": "BRD BST PAL CLR DRU ENC MAG NEC RNG SHD SHM WIZ", "desc": "Two-thirds of cast time moves to recovery time; some mana cost becomes endurance.",
                  "mult": {"haste_focus": 0.7, "END": 1.2}},
    "Inviolable": {"classes": "BRD WIZ", "desc": "Uninterruptible casting at double mana cost, plus endurance.",
                   "mult": {"MP": 1.3, "mana_focus": 1.3, "END": 1.3}},
    "Over Channel": {"classes": "BRD BST PAL CLR DRU ENC MAG NEC RNG SHD SHM WIZ", "desc": "-150 resist adjust on your spells; costs endurance.",
                     "mult": {"END": 1.1}},
    "Recovery": {"classes": "BRD BST PAL CLR DRU ENC MAG NEC RNG SHD SHM WIZ", "desc": "Mana regen doubled, -5% mana cost.",
                 "mult": {"MANA_REGEN": 1.6}},
    "Spellblade": {"classes": "BST PAL RNG SHD", "desc": "Your first spell gem procs on melee hits; costs endurance.",
                   "mult": {"proc": 1.2, "END": 1.3, "weapon": 1.1, "lifetap_focus": 1.5, "damage_focus": 1.3}},
    "Unyielding": {"classes": "BER MNK ROG WAR", "desc": "Health regen doubled; resists fear, mez and charm better.",
                   "mult": {"HP_REGEN": 2.0}},
}


def allowed(table, trio):
    return [n for n, d in table.items() if set(d["classes"].split()) & set(trio)]


# ---- character stats and caps (eqlwiki.com/Statistics and /Alternate_Advancement) ------------------------------
ATTRS = ["STR", "STA", "AGI", "DEX", "WIS", "INT", "CHA"]
RESIST5 = ["SV_MAGIC", "SV_FIRE", "SV_COLD", "SV_POISON", "SV_DISEASE"]
RACE_BASE = {   # STR STA AGI DEX WIS INT CHA
    "Barbarian": (103, 95, 82, 70, 70, 60, 55), "Dark Elf": (60, 65, 90, 75, 83, 99, 60),
    "Dwarf": (90, 90, 70, 90, 83, 60, 45), "Erudite": (60, 70, 70, 70, 83, 107, 70),
    "Froglok": (70, 80, 100, 100, 75, 75, 50), "Gnome": (60, 70, 85, 85, 67, 98, 60),
    "Half Dark Elf": (75, 75, 80, 80, 55, 95, 70), "Half Elf": (70, 70, 90, 85, 60, 75, 75),
    "Halfling": (70, 75, 95, 90, 80, 67, 50), "High Elf": (55, 65, 85, 70, 95, 92, 80),
    "Human": (75, 75, 75, 75, 75, 75, 75), "Iksar": (70, 70, 90, 85, 80, 75, 55),
    "Kerra": (90, 75, 90, 70, 70, 65, 65), "Ogre": (130, 127, 70, 70, 67, 60, 37),
    "Troll": (108, 114, 83, 75, 60, 52, 40), "Wood Elf": (65, 65, 95, 80, 80, 75, 75)}
CLASS_MODS = {   # added for each of the trio's classes
    "BRD": {"STR": 5, "DEX": 10, "CHA": 15}, "BST": {"STA": 10, "AGI": 5, "WIS": 10, "CHA": 5},
    "BER": {"STR": 15, "STA": 5, "DEX": 10}, "CLR": {"STR": 5, "STA": 10, "WIS": 15},
    "DRU": {"STA": 15, "WIS": 15}, "ENC": {"INT": 15, "CHA": 15}, "MAG": {"STA": 15, "INT": 15},
    "MNK": {"STR": 5, "STA": 5, "AGI": 10, "DEX": 10}, "NEC": {"DEX": 15, "INT": 15},
    "PAL": {"STR": 10, "STA": 5, "WIS": 5, "CHA": 10}, "RNG": {"STR": 5, "STA": 10, "AGI": 10, "WIS": 5},
    "ROG": {"AGI": 15, "DEX": 15}, "SHD": {"STR": 10, "STA": 5, "INT": 10, "CHA": 5},
    "SHM": {"STA": 10, "WIS": 15, "CHA": 5}, "WAR": {"STR": 10, "STA": 15, "AGI": 5}, "WIZ": {"STA": 15, "INT": 15}}
# AAs that add to stats or resists: (what, per rank, max rank, description). Caps aren't worked out from AAs:
# several AAs raise them, so the player types the cap the game shows.
CAP_AAS = {
    "Innate Eminence": ("attr", 2, 15, "+2 to the seven attributes per rank (+30 at 15)"),
    "Innate Spell Resistance": ("resist", 2, 15, "+2 to cold, disease, fire, magic and poison per rank (+30 at 15)"),
    "Race Reincarnation: Half Elf": ("resist", 3, 3, "+3 to all resists per rank"),
}
P_AA_GAIN = re.compile(rb'\] You have gained the ability "([^"]+)" at a cost')
P_AA_UP = re.compile(rb"\] You have improved (.+?) (\d+) at a cost")


def scan_aa_ranks(path, state):
    """Highest rank of each AA named in the log ("You have gained the ability ..." is rank 1, "You have improved
    X 3" rank 3). state {"path", "pos", "ranks"} makes later scans read only what's new."""
    import os
    if state.get("path") != path:
        state.update(path=path, pos=0, ranks={})
    try:
        size = os.path.getsize(path)
    except OSError:
        return state["ranks"]
    if size < state["pos"]:   # trimmed or replaced: start over
        state.update(pos=0, ranks={})
    with open(path, "rb") as fh:
        fh.seek(state["pos"])
        for line in fh:
            if b"ability" not in line or b" at a cost" not in line:
                continue
            m = P_AA_UP.search(line)
            name, rank = (m.group(1), int(m.group(2))) if m else (None, 0)
            if not m:
                m = P_AA_GAIN.search(line)
                if m:
                    name, rank = m.group(1), 1
            if name:
                n = name.decode("utf-8", "replace")
                state["ranks"][n] = max(state["ranks"].get(n, 0), rank)
        state["pos"] = fh.tell()
    return state["ranks"]


def character_stats(race, trio, ranks, cap=None, caps=None, buff_room=0):
    """Base attributes (race + the trio's class modifiers + AAs), the attribute caps the player typed (None: no cap
    for that attribute), and AA resist bonuses."""
    r = lambda n: int(ranks.get(n) or 0)
    base = None
    if race in RACE_BASE:
        base = dict(zip(ATTRS, RACE_BASE[race]))
        for c in trio:
            for k, v in CLASS_MODS.get(c, {}).items():
                base[k] += v
        for k in ATTRS:
            base[k] += 2 * r("Innate Eminence")
    out = {}
    for k in ATTRS:
        v = (caps or {}).get(k) or cap
        out[k] = v - (buff_room or 0) if v else None
    resist = {k: 2 * r("Innate Spell Resistance") + 3 * r("Race Reincarnation: Half Elf") for k in RESIST5}
    return base, out, resist


# ---- item level scaling (Eye of Zomm / wiki engine, whole levels) ---------------------------------------------
PRIMARY = ["AC", "HP", "MP", "END", "STR", "STA", "AGI", "DEX", "WIS", "INT", "CHA",
           "SV_MAGIC", "SV_FIRE", "SV_COLD", "SV_POISON", "SV_DISEASE"]
FLAT = ["HP_REGEN", "MANA_REGEN", "END_REGEN", "HASTE", "SV_VOID"]
DONOR_STATS = ["HP", "STR", "STA", "AGI", "DEX", "WIS", "INT", "CHA",
               "SV_MAGIC", "SV_FIRE", "SV_COLD", "SV_POISON", "SV_DISEASE"]
VOID_QUALIFIERS = set(PRIMARY) | {"HP_REGEN", "MANA_REGEN", "END_REGEN"}
MAX_TIER, MERGE_MAX_TIER = 11, 10


def _round_half_down(num, den):
    q, r = divmod(num, den)
    return q + (1 if r * 2 > den else 0)


def scale_stat(key, base, tier, amplified=False, weapon=False):
    if base is None or tier <= 0:
        return base
    tier = min(MAX_TIER, int(tier))
    if key in PRIMARY:
        if base == 0:
            return 0
        mag, small = abs(base), abs(base) <= 10
        if base < 0:
            return min(0, base + (tier if small else int(mag * tier // 10)))
        v = mag + tier if small else int(math.floor(mag + mag * tier / 10 + 1e-9))
        if tier == MAX_TIER and amplified:
            if weapon and key in DONOR_STATS:
                v += int(scale_stat(key, base, MERGE_MAX_TIER) * 10 // 100)
            else:
                v += int(mag * 20 // 100)
        return v
    if key == "DMG":
        if base <= 0:
            return base
        v = base + int(base * tier // 10)
        if tier == MAX_TIER and amplified:
            v += _round_half_down(scale_stat("DMG", base, MERGE_MAX_TIER) * 10, 100)
        return v
    if key == "RANGE":
        return base + 10 * tier if base > 0 else base
    if key in FLAT:
        return base + tier if base > 0 else base
    return base


def scaled_stats(card, tier, amplified=False):
    stats = card.get("stats") or {}
    weapon = bool(stats.get("DMG")) and bool(set(card.get("slots", ())) & {"PRIMARY", "SECONDARY", "RANGE"})
    out = {k: scale_stat(k, v, tier, amplified, weapon) for k, v in stats.items()}
    if tier > 0:
        if weapon and "ACCURACY" not in stats:
            out["ACCURACY"] = math.floor(10 * 2.5 * min(tier, MAX_TIER) + 1e-9) / 10
        qualifiers = [k for k, v in stats.items() if k in VOID_QUALIFIERS and v and v > 0]
        if "SV_VOID" not in stats and len(qualifiers) >= 2:
            out["SV_VOID"] = min(tier, MAX_TIER) + (2 if tier >= MAX_TIER and amplified else 0)
    return out


# ---- item cards -----------------------------------------------------------------------------------------------
LABELS = {"AC": "AC", "HP": "HP", "MANA": "MP", "END": "END", "ENDURANCE": "END", "STR": "STR", "STA": "STA",
          "AGI": "AGI", "DEX": "DEX", "WIS": "WIS", "INT": "INT", "CHA": "CHA",
          "SV MAGIC": "SV_MAGIC", "SV FIRE": "SV_FIRE", "SV COLD": "SV_COLD", "SV POISON": "SV_POISON",
          "SV DISEASE": "SV_DISEASE", "SV VOID": "SV_VOID", "SV CORRUPTION": "SV_VOID",
          "DMG": "DMG", "ATK DELAY": "DELAY", "RANGE": "RANGE", "HP REGEN": "HP_REGEN", "MANA REGEN": "MANA_REGEN",
          "END REGEN": "END_REGEN", "ENDURANCE REGEN": "END_REGEN", "HASTE": "HASTE", "ATTACK": "ATK",
          "ATK": "ATK", "ACCURACY": "ACCURACY", "AVOIDANCE": "AVOIDANCE", "DMG BON": "DMG_BONUS",
          "DMG BONUS": "DMG_BONUS", "BACKSTAB": "BACKSTAB"}
PAIR = re.compile(r"([A-Za-z][A-Za-z ]*?)\s*:\s*([+-]?\d+(?:\.\d+)?)\s*%?")
SLOT_NAMES = {"EAR": "Ear", "HEAD": "Head", "FACE": "Face", "NECK": "Neck", "SHOULDER": "Shoulders",
              "SHOULDERS": "Shoulders", "ARMS": "Arms", "BACK": "Back", "WRIST": "Wrist", "RANGE": "Range",
              "HANDS": "Hands", "PRIMARY": "Primary", "SECONDARY": "Secondary", "FINGER": "Fingers",
              "FINGERS": "Fingers", "CHEST": "Chest", "LEGS": "Legs", "FEET": "Feet", "WAIST": "Waist",
              "AMMO": "Ammo", "CHARM": "Any Slot"}
ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10}


def parse_classes(text):
    toks = re.findall(r"[A-Za-z]+", text or "")
    up = [t.upper() for t in toks]
    if not up or up[0] == "NONE":
        return set()
    if up[0] == "ALL":
        rest = {t for t in up[1:] if t in CLASSES}
        return set(CLASSES) - rest if "EXCEPT" in up else set(CLASSES)
    return {t for t in up if t in CLASSES}


def parse_card(lines):
    """Item card lines (from the wiki lookup) -> slots, classes, base stats and effects."""
    card = {"slots": [], "classes": set(CLASSES), "stats": {}, "flags": "", "skill": "", "effects": [],
            "req_level": None, "lore": False, "two_hand": False}
    seen_class = False
    for raw in lines or ():
        line = raw.strip()
        low = line.lower()
        if not line:
            continue
        if low.startswith("slot:"):
            for t in line[5:].upper().split():
                s = SLOT_NAMES.get(t)
                if s and s not in card["slots"]:
                    card["slots"].append(s)
            continue
        if low.startswith("class:"):
            card["classes"] = parse_classes(line[6:])
            seen_class = True
            continue
        if low.startswith("race:") or low.startswith("deity:"):
            continue
        m = re.match(r"(focus effect|focus|worn effect|click effect|effect)\s*:\s*(.+)$", line, re.I)
        if m:
            kind, rest = m.group(1).lower(), m.group(2).strip()
            mm = re.match(r"(.+?)\s*\((.*)\)\s*(?:at level\s*(\d+))?\s*$", rest, re.I)
            name, detail = (mm.group(1).strip(), mm.group(2)) if mm else (re.sub(r"\s+at level\s*\d+$", "", rest, flags=re.I).strip(), "")
            req = re.search(r"req(?:uired)? level:?\s*(\d+)", rest, re.I) or re.search(r"at level\s*(\d+)", rest, re.I)
            d = detail.lower()
            etype = ("focus" if kind.startswith("focus") else "worn" if kind.startswith("worn") or d.startswith("worn")
                     else "proc" if d.startswith("combat") else "click")
            card["effects"].append({"type": etype, "name": name, "req": int(req.group(1)) if req else None})
            continue
        m = re.match(r"required level of (\d+)", low)
        if m:
            card["req_level"] = int(m.group(1))
            continue
        if low.startswith("skill:"):
            sk = re.match(r"skill:\s*(.+?)\s+(?:atk\s+)?delay:\s*(\d+)", line, re.I)
            if sk:
                card["skill"] = sk.group(1).strip()
                card["stats"]["DELAY"] = int(sk.group(2))
                card["two_hand"] = card["skill"].upper().startswith("2H")
            continue
        if not PAIR.search(line) or ("," in line and not re.search(r"\d", line)):
            if "lore" in low or "no trade" in low or "magic item" in low or "attunable" in low:
                card["flags"] = line
                card["lore"] = "lore" in low
            continue
        for label, val in PAIR.findall(line):
            key = LABELS.get(re.sub(r"\s+", " ", label.strip().upper()))
            if key and key not in ("DMG_BONUS",) and key not in card["stats"]:
                n = float(val)
                card["stats"][key] = int(n) if n == int(n) else n
    if not seen_class and not card["slots"]:
        card["classes"] = set()
    return card


def effect_rank(name):
    m = re.search(r"\b([IVX]+)$", (name or "").strip())
    return ROMAN.get(m.group(1), 1) if m else 1


FOCUS_KINDS = [   # (kind, pattern) first match wins
    ("lifetap", r"vampir|lifetap|life tap|corruption of life"),
    ("heal", r"heal"),
    ("pet", r"\bpet|summon"),
    ("damage", r"damage|fury|burning|conflagra|destruct|anger|wrath|vengeance|potency"),
    ("det_haste", r"affliction haste|quickening|quick (?:cast|evocation)"),
    ("ben_haste", r"enhancement haste"),
    ("haste", r"spell haste|haste"),
    ("det_dur", r"extended affliction|affliction extension"),
    ("ben_dur", r"extended enhancement|enhancement extension|extended"),
    ("mana", r"preservation|efficiency|conservation|mana|frugal|economy"),
    ("reagent", r"reagent"),
    ("range", r"range|reach"),
]


def focus_kind(name):
    n = (name or "").lower()
    for kind, rx in FOCUS_KINDS:
        if re.search(rx, n):
            return kind
    return "other"


WORN_VALUES = [(r"vampir|lifetap|life tap|corruption of life", "lifetap", 100), (r"haste", "worn_haste", 40), (r"regenerat|regrowth", "worn_regen", 25),
               (r"clarity|flowing thought|mana", "worn_mana", 25), (r"see invis", "worn_vision", 6),
               (r"ultravision|infravision", "worn_vision", 4), (r"", "worn_other", 8)]


# ---- inventory ------------------------------------------------------------------------------------------------
UPGRADE = re.compile(r"\s+\+(\d+)$")
SUB = re.compile(r"^(.*)-Slot(\d+)$")
EX_SUFFIX = " (Exaltation)"
ORN_SUFFIX = " (Ornamentation)"
SUBSLOT_KIND = {7: "focus", 8: "click", 9: "worn", 10: "proc", 11: "amp", 1: "orn", 2: "orn"}
UNLOCK = {"orn": 0, "focus": 1, "click": 2, "worn": 3, "proc": 4, "amp": 11}
POSITIONS = [("Any Slot", 2), ("Ear", 2), ("Head", 1), ("Face", 1), ("Neck", 1), ("Shoulders", 1),
             ("Arms", 1), ("Back", 1), ("Wrist", 2), ("Range", 1), ("Hands", 1), ("Primary", 1),
             ("Secondary", 1), ("Fingers", 2), ("Chest", 1), ("Legs", 1), ("Feet", 1), ("Waist", 1), ("Ammo", 1)]
POS_LIST = [(s, i) for s, n in POSITIONS for i in range(n)]
WHERE = [("Bank", "Bank"), ("SharedBank", "Shared bank"), ("Personal-Depot", "Depot"), ("General", "Bags"),
         ("Held", "Held")]


def split_name(name):
    m = UPGRADE.search(name or "")
    return (UPGRADE.sub("", name).strip(), int(m.group(1))) if m else ((name or "").strip(), 0)


def where_of(loc):
    for pre, lbl in WHERE:
        if loc.startswith(pre):
            return lbl
    return "Worn"


def build_inventory(inv):
    """Owned items with their exaltation sub-slots, plus the key ring's exaltation collection."""
    items, by_loc = [], {}
    for it in (inv or {}).get("items", []):
        loc, name = it.get("loc", ""), it.get("name", "")
        m = SUB.match(loc)
        is_ex = name.endswith(EX_SUFFIX) or name.endswith(ORN_SUFFIX)
        if m and is_ex:
            parent = by_loc.get(m.group(1))
            if parent is not None:
                kind = SUBSLOT_KIND.get(int(m.group(2)), "other")
                donor = name[:-len(EX_SUFFIX)] if name.endswith(EX_SUFFIX) else name[:-len(ORN_SUFFIX)]
                parent["subs"].append({"slot": int(m.group(2)), "kind": kind, "donor": donor})
            continue
        if is_ex:
            continue
        base, tier = split_name(name)
        rec = {"uid": len(items), "loc": loc, "where": where_of(loc), "name": name, "base": base, "tier": tier,
               "count": it.get("count", 1), "subs": [], "worn_at": None}
        if rec["where"] == "Worn" and not m:
            rec["worn_at"] = loc
        items.append(rec)
        by_loc[loc] = rec   # a later duplicate location (two Ear lines) takes over: sub-slots follow their item
    library = []
    for k in (inv or {}).get("keyring", []):
        n = k.get("name", "")
        if n.endswith(EX_SUFFIX):
            library.append({"donor": n[:-len(EX_SUFFIX)], "orn": False})
        elif n.endswith(ORN_SUFFIX):
            library.append({"donor": n[:-len(ORN_SUFFIX)], "orn": True})
    return items, library


def lookup_names(items, library):
    """Base names worth a wiki lookup: possible gear (single, not spells or bags) and every exaltation donor."""
    names = []
    for it in items:
        b = it["base"]
        if it["count"] > 1 and it["where"] != "Worn":
            continue
        if b.lower().startswith(("spell:", "song:", "tome of", "rune of")) or re.search(r"\b(bag|backpack|rucksack|satchel|crate|quiver|box|pack|key|token|potion|ration|bandages)\b", b, re.I):
            continue
        names.append(b)
        for s in it["subs"]:
            names.append(s["donor"])
    names += [l["donor"] for l in library]
    seen, out = set(), []
    for n in names:
        if n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


# ---- spells -> what the trio casts ----------------------------------------------------------------------------
def spell_profile(trio, level, scribed, spelldb):
    """Share of nukes, DoTs, heals, buffs, pets and detrimental utility among the spells the trio has."""
    names = set(n.lower() for n in scribed or ())
    full = {CLASSES[c].lower() for c in trio}
    picked = []
    if names:
        for n in names:
            s = spelldb(n)
            if s:
                picked.append(s)
        source = "spellbook"
    else:
        source = "class lists"
        for s in spelldb(None) or ():
            lv = [l for c, l in (s.get("classes") or {}).items() if c.lower() in full]
            if lv and (level is None or min(lv) <= level):
                picked.append(s)
    counts = {"nuke": 0, "dot": 0, "lifetap": 0, "heal": 0, "buff": 0, "pet": 0, "debuff": 0}
    for s in picked:
        text = (" ".join(s.get("slots") or ()) + " " + (s.get("desc") or "")).lower()
        det = not (s.get("type") or "").lower().startswith("benef")
        dur = s.get("duration_s") or 0
        if "summon" in text and "pet" in text or re.search(r"summon (?:a |an )?(?:elemental|skeleton|companion|warder|animation)", text):
            counts["pet"] += 1
        elif det and re.search(r"lifetap|life tap|drains? .*(?:life|health)|siphon|leech|vampir|heals? (?:you|the caster)", text + " " + s.get("name", "").lower()):
            counts["lifetap"] += 1
        elif det and re.search(r"decrease hit ?points", text):
            counts["dot" if ("per tick" in text or dur > 6) else "nuke"] += 1
        elif det:
            counts["debuff"] += 1
        elif re.search(r"increase hit ?points", text) and dur <= 6:
            counts["heal"] += 1
        else:
            counts["buff"] += 1
    total = sum(counts.values()) or 1
    share = {k: v / total for k, v in counts.items()}
    return {"source": source, "count": len(picked), "counts": counts, "share": share}


# ---- weights --------------------------------------------------------------------------------------------------
WEIGHT_KEYS = ["HP", "MP", "END", "AC", "STR", "STA", "AGI", "DEX", "WIS", "INT", "CHA", "ATK", "HASTE",
               "ACCURACY", "HP_REGEN", "MANA_REGEN", "END_REGEN", "SV_MAGIC", "SV_FIRE", "SV_COLD", "SV_POISON",
               "SV_DISEASE", "SV_VOID", "weapon", "range_weapon", "proc", "lifetap_focus", "damage_focus", "heal_focus",
               "haste_focus", "duration_focus", "mana_focus", "pet_focus", "other_focus", "worn", "click"]
WEIGHT_LABELS = {"MP": "Mana", "END": "Endurance", "HP_REGEN": "HP regen", "MANA_REGEN": "Mana regen",
                 "END_REGEN": "Endurance regen", "HASTE": "Haste %", "ACCURACY": "Accuracy %",
                 "SV_MAGIC": "Sv Magic", "SV_FIRE": "Sv Fire", "SV_COLD": "Sv Cold", "SV_POISON": "Sv Poison",
                 "SV_DISEASE": "Sv Disease", "SV_VOID": "Sv Void", "weapon": "Melee weapon (dmg/delay)",
                 "range_weapon": "Ranged weapon (dmg/delay)", "proc": "Weapon procs",
                 "lifetap_focus": "Lifetap effects", "damage_focus": "Damage focus", "heal_focus": "Healing focus", "haste_focus": "Cast-time focus",
                 "duration_focus": "Duration focus", "mana_focus": "Mana focus", "pet_focus": "Pet focus",
                 "other_focus": "Other focus", "worn": "Worn effects", "click": "Click effects"}
RESISTS = ["SV_MAGIC", "SV_FIRE", "SV_COLD", "SV_POISON", "SV_DISEASE", "SV_VOID"]


DAMAGE_SOURCES = {   # what the player says their damage mostly comes from -> the weights that follow it
    "melee": ("Melee", ["weapon", "STR", "ATK", "HASTE", "ACCURACY"]),
    "ranged": ("Ranged", ["range_weapon", "DEX"]),
    "nukes": ("Direct damage", ["damage_focus", "haste_focus"]),
    "dots": ("DoTs", ["damage_focus", "duration_focus"]),
    "lifetaps": ("Lifetaps", ["lifetap_focus"]),
    "pets": ("Pets", ["pet_focus"]),
    "procs": ("Procs / Spellblade", ["proc", "DEX"]),
    "healing": ("Healing", ["heal_focus", "mana_focus"]),
}
SOURCE_BOOST = 2.5


def auto_weights(trio, stance, invocation, profile, sources=()):
    t = set(trio)
    melee = bool(t & (PURE_MELEE | HYBRIDS))
    tank = bool(t & TANKS)
    int_c, wis_c = len(t & INT_CASTERS), len(t & WIS_CASTERS)
    pure_caster = int_c + wis_c
    mana_user = bool(pure_caster or t & HYBRIDS)
    sh = (profile or {}).get("share") or {}
    w = {k: 0.0 for k in WEIGHT_KEYS}
    w["HP"] = 1.5 if tank else 1.0
    w["AC"] = 1.6 if tank else 0.8 if melee else 0.5
    w["MP"] = (1.0 + 0.15 * (pure_caster - 1) if pure_caster else 0.6) if mana_user else 0.0
    w["END"] = 0.3 if melee else 0.05
    w["STR"] = 1.0 if melee else 0.05
    w["ATK"] = 1.0 if melee else 0.0
    w["STA"] = 1.0 if tank else 0.7 if melee else 0.45
    w["AGI"] = 0.5 if tank or melee else 0.2
    w["DEX"] = (0.7 if melee else 0.1) + (0.4 if t & {"RNG", "ROG"} else 0)
    w["WIS"] = 1.8 if wis_c else 0.8 if t & WIS_HYBRIDS else 0.05
    w["INT"] = 1.8 if int_c else 0.8 if t & INT_HYBRIDS else 0.05
    w["CHA"] = 1.0 if "ENC" in t else 0.5 if "BRD" in t else 0.05
    for r in RESISTS:
        w[r] = 0.5 if tank else 0.35
    w["HASTE"] = 7.0 if melee else 0.0
    w["ACCURACY"] = 3.0 if melee else 0.0
    w["HP_REGEN"] = 6.0
    w["MANA_REGEN"] = 10.0 if mana_user else 0.0
    w["END_REGEN"] = 3.0 if melee else 0.0
    w["weapon"] = 1.5 if melee else 0.0
    w["range_weapon"] = 2.0 if "RNG" in t else 0.6 if t & ARCHERS else 0.0
    w["proc"] = 1.0 if melee else 0.2
    dmg = sh.get("nuke", 0) + sh.get("dot", 0)
    w["damage_focus"] = round(1.0 * (0.2 + dmg * 1.6), 2) if pure_caster or t & HYBRIDS else 0.0
    # lifetaps: Necromancers and Shadow Knights have them; how many you have decides how much they matter
    w["lifetap_focus"] = round(0.3 + sh.get("lifetap", 0) * 4, 2) if t & {"NEC", "SHD"} else 0.0
    w["heal_focus"] = round(0.2 + sh.get("heal", 0) * 2.5, 2) if t & (WIS_CASTERS | {"PAL", "RNG", "BST"}) else 0.0
    w["haste_focus"] = 1.0 if mana_user else 0.0
    w["duration_focus"] = round(0.2 + (sh.get("buff", 0) + sh.get("dot", 0)) * 1.2, 2) if mana_user else 0.0
    w["mana_focus"] = 1.0 if mana_user else 0.0
    w["pet_focus"] = round(sh.get("pet", 0) * 4, 2) if t & {"MAG", "NEC", "BST", "ENC", "SHM", "DRU"} else 0.0
    w["other_focus"] = 0.3
    w["worn"] = 1.0
    w["click"] = 0.5
    why = {}
    for table, pick in ((STANCES, stance), (INVOCATIONS, invocation)):
        for k, m in ((table.get(pick) or {}).get("mult") or {}).items():
            keys = RESISTS if k == "resist" else [k]
            for kk in keys:
                if kk in w:
                    w[kk] = w[kk] * m
                    why.setdefault(kk, []).append(f"{pick} ×{m:g}")
    for src in sources or ():
        label, keys = DAMAGE_SOURCES.get(src, ("", []))
        for k in keys:
            if k in w:   # a source you rely on counts even if the trio alone wouldn't weigh it much
                w[k] = max(w[k], 0.5) * SOURCE_BOOST
                why.setdefault(k, []).append(f"{label} ×{SOURCE_BOOST:g}")
    return {k: round(v, 3) for k, v in w.items()}, why


# ---- scoring --------------------------------------------------------------------------------------------------
FOCUS_BASE = {"lifetap": 100, "damage": 100, "heal": 100, "det_haste": 60, "ben_haste": 50, "haste": 80, "det_dur": 40,
              "ben_dur": 40, "mana": 70, "reagent": 10, "range": 12, "pet": 90, "other": 20}
FOCUS_WEIGHT = {"lifetap": "lifetap_focus", "damage": "damage_focus", "heal": "heal_focus", "det_haste": "haste_focus",
                "ben_haste": "haste_focus", "haste": "haste_focus", "det_dur": "duration_focus",
                "ben_dur": "duration_focus", "mana": "mana_focus", "pet": "pet_focus"}


class Model:
    """Cards (by lower-case base name) plus the player's settings; scores items and whole gear sets."""

    def __init__(self, cards, trio, level, weights, minimums, any_slot_all=False, spelldb=None, char=None,
                 effect_prefs=None):
        self.cards, self.trio, self.level = cards, set(trio), level
        # {lower-case effect name: {"value": points or None, "must": bool}} set by the player
        self.prefs = {k.lower(): v for k, v in (effect_prefs or {}).items()}
        self.must = {k for k, v in self.prefs.items() if v.get("must")}
        # char: (base attributes or None, caps, AA resist bonus) from character_stats
        self.base, self.cap, self.resist_bonus = char or (None, None, {})
        self.w, self.mins = weights, {k: v for k, v in (minimums or {}).items() if v}
        self.any_slot_all = any_slot_all
        self.spelldb = spelldb
        self._eff_cache, self._stat_cache, self._effects_cache = {}, {}, {}

    def card(self, name):
        return self.cards.get((name or "").lower())

    def expected(self, k, gear):
        """What the character sheet would show for a stat from this much gear (no buffs)."""
        if self.base and k in ATTRS:
            c = (self.cap or {}).get(k)
            return min(self.base[k] + gear, c) if c else self.base[k] + gear
        return gear + (self.resist_bonus or {}).get(k, 0)

    def usable(self, card):
        return bool(card and card["classes"] & self.trio and card["slots"]
                    and (self.level is None or not card["req_level"] or card["req_level"] <= self.level))

    def fits(self, card, slot):
        if slot == "Any Slot":
            if "Any Slot" in card["slots"]:
                return True
            return bool(set(card["slots"]) - {"Ammo"}) if self.any_slot_all else bool(
                set(card["slots"]) & {"Primary", "Secondary"})
        return slot in card["slots"]

    # an item's effects: its sub-slot exaltations where it has them, else its own card's effects
    def effects(self, it, override=None):
        key = (it["base"].lower(), tuple(sorted((s["kind"], s["donor"]) for s in it.get("subs", ()))),
               tuple(sorted((override or {}).items())))
        hit = self._effects_cache.get(key)
        if hit is None:
            hit = self._effects_cache[key] = self._effects(it, override)
        return hit

    def _effects(self, it, override=None):
        card = self.card(it["base"])
        subs = {s["kind"]: s["donor"] for s in it.get("subs", ())}
        if override:
            subs.update(override)
        out = []
        for kind in ("focus", "click", "worn", "proc"):
            donor = subs.get(kind)
            if donor:
                dc = self.card(donor)
                eff = next((e for e in (dc or {}).get("effects", ()) if e["type"] == kind), None)
                out.append({"type": kind, "name": eff["name"] if eff else f"{donor}'s {kind}", "req": eff and eff["req"],
                            "from": donor, "known": eff is not None})
            else:
                eff = next((e for e in (card or {}).get("effects", ()) if e["type"] == kind), None)
                if eff:
                    out.append(dict(eff, **{"from": it["base"], "known": True}))
        return out

    def item_classes(self, it, override=None):
        card = self.card(it["base"])
        cls = set(card["classes"]) if card else set()
        subs = {s["kind"]: s["donor"] for s in it.get("subs", ())}
        if override:
            subs.update(override)
        for d in subs.values():
            dc = self.card(d)
            if dc and dc["classes"]:
                cls &= dc["classes"]
        return cls

    def amplified(self, it, override=None):
        return it["tier"] >= MAX_TIER and (any(s["kind"] == "amp" for s in it.get("subs", ()))
                                           or bool(override and override.get("amp")))

    def stats_of(self, it, slot, tier=None, override=None):
        card = self.card(it["base"])
        if not card:
            return {}
        t = it["tier"] if tier is None else tier
        amp = self.amplified(dict(it, tier=t), override)
        key = (it["base"].lower(), t, amp)
        hit = self._stat_cache.get(key)
        if hit is None:
            hit = self._stat_cache[key] = scaled_stats(card, t, amp)
        return hit

    def effect_value(self, eff, slot):
        kind, name = eff["type"], eff["name"]
        low_level = self.level is not None and eff.get("req") and eff["req"] > self.level
        if low_level and kind != "proc":
            return 0.0, None
        pref = self.prefs.get((name or "").lower()) or {}
        if pref.get("value") not in (None, ""):
            if kind == "proc" and slot not in ("Primary", "Secondary", "Range"):
                return 0.0, None
            return float(pref["value"]) * (0.5 if low_level else 1), ("own", (name or "").lower())
        key = (kind, name, slot)
        hit = self._eff_cache.get(key)
        if hit is None:
            hit = self._effect_value(kind, name, slot)
            self._eff_cache[key] = hit
        return (hit[0] * 0.5, hit[1]) if low_level else hit

    def effect_text(self, name):
        """What an effect does, from the spell list (its effect lines and description), or ""."""
        sp = self.spelldb(name) if self.spelldb else None
        if not sp:
            return ""
        return (" ".join(sp.get("slots") or ()) + " " + (sp.get("desc") or "")).strip()

    def _effect_value(self, kind, name, slot):
        if kind in ("worn", "focus"):
            text = self.effect_text(name).lower()
            m = re.search(r"(\d+)\s*%", text)
            boost = max(1.0, int(m.group(1)) / 20) if m else 1.0   # +50% counts 2.5 times an ordinary focus
            if re.search(r"lifetap|life tap", text):
                return FOCUS_BASE["lifetap"] * boost * self.w.get("lifetap_focus", 0), ("focus", "lifetap:" + name.lower())
            if kind == "worn" and re.search(r"increase (?:spell )?damage|damage of .* spells? by", text):
                return FOCUS_BASE["damage"] * boost * self.w.get("damage_focus", 0), ("focus", "dmg:" + name.lower())
        if kind == "focus":
            fk = focus_kind(name)
            wk = FOCUS_WEIGHT.get(fk, "other_focus")
            return FOCUS_BASE[fk] * (1 + 0.35 * (effect_rank(name) - 1)) * self.w.get(wk, 0), ("focus", fk)
        if kind == "worn":
            low = name.lower()
            for rx, group, val in WORN_VALUES:
                if re.search(rx, low):
                    if group == "lifetap":
                        return val * self.w.get("lifetap_focus", 0), ("worn", low)
                    return val * self.w.get("worn", 0), ("worn", low)
        if kind == "proc":
            if slot not in ("Primary", "Secondary", "Range"):
                return 0.0, None
            dmg = self.proc_damage(name)
            return (dmg / 4 if dmg else 30) * self.w.get("proc", 0), ("proc", slot)
        if kind == "click":
            return 6 * self.w.get("click", 0), ("click", name.lower())
        return 0.0, None

    def proc_damage(self, name):
        s = self.spelldb(name) if self.spelldb else None
        if not s:
            return None
        m = re.search(r"decrease hit ?points by (\d+)", " ".join(s.get("slots") or ()).lower())
        return int(m.group(1)) if m else None

    def weapon_value(self, stats, slot):
        dmg, delay = stats.get("DMG") or 0, stats.get("DELAY") or 0
        if slot == "Ammo" and dmg:
            # arrows add their damage to each bow shot: value them like bow damage at a typical bow delay
            return dmg / 60 * 100 * self.w.get("range_weapon", 0) * 0.5
        if not dmg or not delay:
            return 0.0
        ratio = dmg / delay * 100
        if slot == "Range":
            return ratio * self.w.get("range_weapon", 0)
        if slot == "Primary" or (slot == "Secondary" and self.trio & DUAL_WIELD):
            return ratio * self.w.get("weapon", 0) * (1.0 if slot == "Primary" else 0.6)
        return 0.0

    def set_score(self, assign, overrides=None, detail=False):
        """assign: {(slot, i): item or None}. Returns (score, totals, parts)."""
        overrides = overrides or {}
        totals, score = {}, 0.0
        best_focus, worn_seen, click_seen = {}, set(), set()
        names, have_effects = [], set()
        for pos, it in assign.items():
            if it is None:
                continue
            slot = pos[0]
            ov = overrides.get(it["uid"])
            st = self.stats_of(it, slot, override=ov)
            for k, v in st.items():
                if k in ("DMG", "DELAY", "RANGE", "BACKSTAB") or not isinstance(v, (int, float)):
                    continue
                totals[k] = totals.get(k, 0) + v
            score += self.weapon_value(st, slot)
            for eff in self.effects(it, ov):
                val, key = self.effect_value(eff, slot)
                if not key:
                    continue
                if key[0] == "focus":
                    if val > best_focus.get(key[1], (0, None))[0]:
                        best_focus[key[1]] = (val, eff["name"])
                elif key[0] in ("worn", "own"):
                    if key[1] not in worn_seen:
                        worn_seen.add(key[1])
                        score += val
                elif key[0] == "click":
                    if key[1] not in click_seen:
                        click_seen.add(key[1])
                        score += val
                else:
                    score += val
            card = self.card(it["base"])
            if card and card["lore"]:
                names.append(it["base"].lower())
            if self.must:
                for eff in self.effects(it, ov):
                    if eff["type"] != "proc" or slot in ("Primary", "Secondary", "Range"):
                        have_effects.add(eff["name"].lower())
        if len(names) != len(set(names)):
            return -1e9, totals, {}
        prim = assign.get(("Primary", 0))
        if prim is not None and assign.get(("Secondary", 0)) is not None:
            pc = self.card(prim["base"])
            if pc and pc["two_hand"]:
                return -1e9, totals, {}
        # attribute points past the cap do nothing: only count gear up to (cap - base)
        useful = dict(totals)
        if self.base and self.cap:
            for k in ATTRS:
                if k in useful and self.cap.get(k):
                    useful[k] = max(0, min(useful[k], self.cap[k] - self.base[k]))
        stat_score = sum(v * self.w.get(k, 0) for k, v in useful.items())
        score += stat_score + sum(v for v, _ in best_focus.values())
        missing_must = sorted(self.must - have_effects)
        score -= 5000 * len(missing_must)   # a must-have effect outweighs any stats
        short = {}
        for k, need in self.mins.items():
            have = self.expected(k, totals.get(k, 0))
            if have < need:
                short[k] = need - have
                score -= (need - have) * max(self.w.get(k, 0), 1.0) * 25
        return score, totals, {"focus": {k: n for k, (v, n) in best_focus.items()}, "short": short,
                               "missing_must": missing_must}


# ---- the optimiser ------------------------------------------------------------------------------------------
def optimise(model, items, fixed=None):
    """Local search over owned items, starting from what's worn. fixed: {(slot,i): uid or None} the player pinned."""
    fixed = fixed or {}
    pool = [it for it in items if model.usable(model.card(it["base"]))]
    cand = {pos: [it for it in pool if model.fits(model.card(it["base"]), pos[0])] for pos in POS_LIST}
    by_uid = {it["uid"]: it for it in items}
    assign = {pos: None for pos in POS_LIST}
    current = dict(assign)   # what's worn now, usable or not (for display and the "now" score)
    # start: current worn gear where it's usable, in order of the export's slot lines
    worn_slots = {}
    for it in items:
        if it["worn_at"]:
            s = it["worn_at"]
            i = worn_slots.get(s, 0)
            worn_slots[s] = i + 1
            if (s, i) in assign:
                current[(s, i)] = it
                if model.usable(model.card(it["base"])):
                    assign[(s, i)] = it
    for pos, uid in fixed.items():
        assign[pos] = by_uid.get(uid) if uid is not None else None
    best, _, _ = model.set_score(assign)
    used = lambda a: {it["uid"] for it in a.values() if it is not None}
    for _pass in range(8):
        improved = False
        for pos in POS_LIST:
            if pos in fixed:
                continue
            u = used(assign)
            options = [None] + [c for c in cand[pos] if c["uid"] not in u or (assign[pos] and c["uid"] == assign[pos]["uid"])]
            # an item worn elsewhere can move here (swap with what's here)
            for c in options:
                trial = dict(assign)
                if c is not None and c["uid"] in u and not (assign[pos] and c["uid"] == assign[pos]["uid"]):
                    continue
                trial[pos] = c
                if pos == ("Primary", 0) and c is not None:
                    cc = model.card(c["base"])
                    if cc and cc["two_hand"] and ("Secondary", 0) not in fixed:
                        trial[("Secondary", 0)] = None
                s, _, _ = model.set_score(trial)
                if s > best + 1e-6:
                    best, assign, improved = s, trial, True
                    u = used(assign)
            # swaps between two filled positions (e.g. a Primary/Secondary item moving across)
        for a, b in itertools.combinations(POS_LIST, 2):
            if a in fixed or b in fixed or assign[a] is None and assign[b] is None:
                continue
            ia, ib = assign[a], assign[b]
            if (ia is None or model.fits(model.card(ia["base"]), b[0])) and (ib is None or model.fits(model.card(ib["base"]), a[0])):
                trial = dict(assign)
                trial[a], trial[b] = ib, ia
                s, _, _ = model.set_score(trial)
                if s > best + 1e-6:
                    best, assign, improved = s, trial, True
        if not improved:
            break
    return current, assign


def plan_exaltations(model, assign, library):
    """Greedy: put collection exaltations into open slots of the chosen gear while the set's score goes up.
    Each collection entry is used once."""
    overrides = {}
    avail = []
    for lib in library:
        if lib["orn"]:
            continue
        dc = model.card(lib["donor"])
        for e in (dc or {}).get("effects", ()):
            avail.append({"donor": lib["donor"], "kind": e["type"], "name": e["name"], "classes": dc["classes"],
                          "slots": dc["slots"]})
    moves = []
    base_score, _, _ = model.set_score(assign, overrides)
    for _round in range(24):
        best = None
        for pos, it in assign.items():
            if it is None:
                continue
            for a in avail:
                if a.get("used") or UNLOCK[a["kind"]] > it["tier"]:
                    continue
                ov = dict(overrides.get(it["uid"], {}))
                if ov.get(a["kind"]):
                    continue   # already planned a change for this slot
                cur = next((s["donor"] for s in it["subs"] if s["kind"] == a["kind"]), None)
                if cur and cur.lower() == a["donor"].lower():
                    continue
                ov[a["kind"]] = a["donor"]
                if not (model.item_classes(it, ov) & model.trio):
                    continue
                host = model.card(it["base"])
                if not host or not (set(a["slots"]) & set(host["slots"])):
                    continue   # the game only takes an exaltation from an item that shares a slot with this one
                trial = dict(overrides)
                trial[it["uid"]] = ov
                s, _, _ = model.set_score(assign, trial)
                if s > base_score + 1e-6 and (best is None or s > best[0]):
                    best = (s, pos, it, a, cur)
        if best is None:
            break
        s, pos, it, a, cur = best
        overrides.setdefault(it["uid"], {})[a["kind"]] = a["donor"]
        a["used"] = True
        moves.append({"slot": pos[0], "item": it["name"], "kind": a["kind"], "donor": a["donor"], "effect": a["name"],
                      "replaces": cur, "gain": round(s - base_score, 1),
                      "classes_after": sorted(model.item_classes(it, overrides[it["uid"]]))})
        base_score = s
    return overrides, moves, base_score


# Item upgrades (eqlwiki.com/Item_Upgrade_System): an item at +n needs 2^n exp for the next tier; merging a +t copy
# of the same item gives 2^t exp; a mote or fragment gives its card's "Item Upgrade" exp, on items below its
# "Item Max Tier"; Void-Touched Potential raises any item one full level. Values from each currency's wiki card.
MOTES = {   # name: (exp, works on items below this tier)
    "Mote of Infinitesimal Potential": (1, 1), "Mote of Minor Potential": (1, 2), "Mote of Lesser Potential": (2, 3),
    "Mote of Potential": (4, 4), "Mote of Major Potential": (5, 5), "Mote of Greater Potential": (6, 6),
    "Mote of Superior Potential": (7, 7), "Mote of Grand Potential": (8, 8), "Mote of Ascendant Potential": (9, 9),
    "Mote of Infinite Potential": (10, 10),
    "Fragment of Infinitesimal Potential": (2, 1), "Fragment of Minor Potential": (3, 2),
    "Fragment of Lesser Potential": (4, 3), "Fragment of Potential": (6, 4), "Fragment of Major Potential": (8, 5),
    "Fragment of Greater Potential": (11, 6), "Fragment of Superior Potential": (16, 7),
    "Fragment of Grand Potential": (22, 8), "Fragment of Ascendant Potential": (32, 9),
    "Fragment of Infinite Potential": (45, 10),
}
VOID_TOUCHED = "Void-Touched Potential"


def upgrade_cost(tier, spare_tiers, balances):
    """What the next level of an item at +tier takes, and whether what you have covers it."""
    need = 2 ** tier
    spare_exp = sum(2 ** t for t in spare_tiers)
    usable = sorted(((name, exp, int(balances.get(name.lower(), 0) or 0)) for name, (exp, top) in MOTES.items()
                     if tier < top), key=lambda x: -x[1])
    mote_exp = sum(exp * n for _, exp, n in usable if n > 0)
    best = next(((name, exp) for name, exp, n in usable if n > 0), None) or (usable[0][:2] if usable else None)
    void = int(balances.get(VOID_TOUCHED.lower(), 0) or 0)
    out = {"exp": need, "spare_exp": spare_exp, "mote_exp": mote_exp, "void": void,
           "ready": spare_exp + mote_exp >= need}   # Void-Touched Potential is scarce: an option, not "ready"
    left = max(0, need - spare_exp)
    if best and left:
        out["motes"] = {"name": best[0], "each": best[1], "count": -(-left // best[1])}
    return out


def level_ups(model, assign, overrides, items, library, balances=None):
    """Each chosen item one level higher: how much the set gains, what it costs, and what opens up. Items the
    wiki says can't be upgraded are listed apart."""
    balances = {k.lower(): v for k, v in (balances or {}).items()}
    base, _, _ = model.set_score(assign, overrides)
    chosen = {it["uid"] for it in assign.values() if it is not None}
    spares = {}   # lower-case name -> tiers of copies you own that aren't in the plan
    for it in items:
        if it["uid"] not in chosen:
            spares.setdefault(it["base"].lower(), []).append(it["tier"])
    out, locked = [], []
    for pos, it in assign.items():
        if it is None:
            continue
        card = model.card(it["base"])
        if card and card.get("no_upgrade"):
            locked.append({"item": it["name"], "slot": pos[0], "why": card.get("upgrade_note") or "can't be upgraded"})
            continue
        if it["tier"] >= MAX_TIER:
            continue
        up = dict(it, tier=it["tier"] + 1)
        trial = dict(assign)
        trial[pos] = up
        s, _, _ = model.set_score(trial, overrides)
        opens = [k for k, t in UNLOCK.items() if t == it["tier"] + 1 and k != "orn"]
        extra = 0.0
        if opens:
            _, _, s2 = plan_exaltations(model, trial, [dict(l) for l in library])
            extra = max(0.0, s2 - max(s, base))
        gain = (s - base) + extra
        spare = spares.get(it["base"].lower(), [])
        if it["tier"] >= MERGE_MAX_TIER:   # +10 to +11 only with Void-Touched Potential
            void = int(balances.get(VOID_TOUCHED.lower(), 0) or 0)
            cost = {"exp": None, "spare_exp": 0, "mote_exp": 0, "void": void, "ready": void > 0, "void_only": True}
        else:
            cost = upgrade_cost(it["tier"], spare, balances)
        out.append({"slot": pos[0], "item": it["name"], "from": it["tier"], "to": it["tier"] + 1,
                    "gain": round(gain, 1), "stat_gain": round(s - base, 1), "unlock_gain": round(extra, 1),
                    "opens": opens, "spares": len(spare), "cost": cost,
                    "per_exp": round(gain / (cost["exp"] or 1024), 3)})
    out.sort(key=lambda r: (not r["cost"]["ready"], -r["per_exp"], -r["gain"]))
    return out, locked


def upgrades(model, assign, overrides, seen):
    """Items seen in the logs but not owned: the best position each would take and the gain there (at +0)."""
    base, _, _ = model.set_score(assign, overrides)
    out = []
    for name, info in seen.items():
        card = model.card(name)
        if not model.usable(card):
            continue
        it = {"uid": -1 - len(out), "base": name, "name": name, "tier": 0, "subs": [], "worn_at": None,
              "where": "Not owned", "loc": ""}
        best = None
        for pos in POS_LIST:
            if not model.fits(card, pos[0]):
                continue
            trial = dict(assign)
            trial[pos] = it
            if pos == ("Primary", 0) and card["two_hand"]:
                trial[("Secondary", 0)] = None
            s, _, _ = model.set_score(trial, overrides)
            if s > base + 0.5 and (best is None or s > best[0]):
                best = (s, pos)
        if best:
            cur = assign.get(best[1])
            out.append({"item": name, "slot": best[1][0], "gain": round(best[0] - base, 1),
                        "replaces": cur["name"] if cur else None, "replaces_nocard": bool(cur) and not model.card(cur["base"]), "drops": info.get("drops") or [],
                        "seen": info.get("seen") or [], "url": info.get("url")})
    out.sort(key=lambda r: -r["gain"])
    return out[:25]


def effect_table(model, items, library, assign, overrides, prefs):
    """Every effect on gear the trio can use and in the exaltation collection: where it comes from, what the
    planner thinks it's worth, the player's own value or must-have, and whether the plan has it."""
    rows = {}

    def add(eff, source, how):
        k = eff["name"].lower()
        r = rows.setdefault(k, {"name": eff["name"], "type": eff["type"], "sources": [], "in_plan": False})
        if len(r["sources"]) < 4 and source not in [x["item"] for x in r["sources"]]:
            r["sources"].append({"item": source, "how": how})
    for it in items:
        card = model.card(it["base"])
        if not model.usable(card):
            continue
        for eff in model.effects(it):
            add(eff, it["base"], it["where"])
    for lib in library:
        dc = model.card(lib["donor"])
        for e in (dc or {}).get("effects", ()):
            add(dict(e), lib["donor"], "collection")
    for pos, it in assign.items():
        if it is None:
            continue
        for eff in model.effects(it, overrides.get(it["uid"])):
            if eff["name"].lower() in rows and (eff["type"] != "proc" or pos[0] in ("Primary", "Secondary", "Range")):
                rows[eff["name"].lower()]["in_plan"] = True
    lower = {k.lower(): v for k, v in (prefs or {}).items()}
    out = []
    for k, r in rows.items():
        slot = "Primary" if r["type"] == "proc" else "Head"
        saved = model.prefs
        model.prefs = {}                         # the planner's own value, not the player's
        model._eff_cache.clear()
        val, key = model.effect_value({"type": r["type"], "name": r["name"], "req": None}, slot)
        model.prefs = saved
        model._eff_cache.clear()
        p = lower.get(k) or {}
        r.update(auto=round(val, 1), kind=focus_kind(r["name"]) if r["type"] == "focus" else r["type"],
                 yours=p.get("value"), must=bool(p.get("must")), text=model.effect_text(r["name"])[:220])
        out.append(r)
    out.sort(key=lambda r: (not r["must"], r["yours"] in (None, ""), not r["in_plan"], -r["auto"], r["name"]))
    return out


def guess_trio(model_cards, items, hint=None):
    """Three classes that can use the most of what's worn (the export doesn't say which trio is active)."""
    worn = [model_cards.get(it["base"].lower()) for it in items if it["worn_at"]]
    worn = [c for c in worn if c and c["classes"] and c["classes"] != set(CLASSES)]
    if not worn:
        return None
    best = None
    for combo in itertools.combinations(sorted(CLASSES), 3):
        if hint and hint not in combo:
            continue
        s = set(combo)
        n = sum(1 for c in worn if c["classes"] & s)
        if best is None or n > best[0]:
            best = (n, combo)
    return list(best[1]) if best else None


# ---- running it -----------------------------------------------------------------------------------------------
DEFAULTS = {"trio": [], "stance": "", "invocation": "", "level": None, "weights": {}, "minimums": {},
            "any_slot_all": False, "keep": [], "race": "", "cap": None, "caps": {}, "buff_room": 0, "ranks": {},
            "effects": {}, "sources": []}
POLITE = 0.3    # seconds between wiki requests that weren't already cached
RETRY_AFTER = 900   # a lookup the wiki didn't answer isn't asked again for 15 minutes


def pos_key(pos):
    return f"{pos[0]}#{pos[1]}"


def pos_label(pos):
    n = dict(POSITIONS)[pos[0]]
    return f"{pos[0]} {pos[1] + 1}" if n > 1 else pos[0]


def card_from_info(info):
    if not info or not info.get("found") or info.get("kind", "item") != "item" or not info.get("stats"):
        return None
    c = parse_card(info["stats"])
    note = info.get("upgrade_note") or ""
    c["no_upgrade"] = bool(re.search(r"cannot be upgraded|can't be upgraded|can not be upgraded", note, re.I))
    c["upgrade_note"] = note if c["no_upgrade"] else ""
    c["url"] = info.get("url")
    c["drops"] = info.get("drops") or []
    return c


class Planner:
    """One background job at a time; the dashboard polls view()."""

    def __init__(self, lookup, spell_get, spell_all, sleep):
        self.lookup, self.spell_get, self.spell_all, self.sleep = lookup, spell_get, spell_all, sleep
        self.cards = {}          # lower-case base name -> card (or None: no wiki card)
        self.job = {"state": "idle"}
        self.result = None
        self.key = None
        self.aa_ranks = {}       # from the log (set by the caller before a run)
        self.cancel = False      # set to stop a run early (new settings): it ends at its next item
        self.failed = {}         # lower-case name -> time to try the wiki again
        self.dataset = {}        # the wiki dataset's version and state (set by the caller)
        self.errors_in_a_row = 0

    def _card(self, name, force=False):
        """The card for an item: from memory, from the saved lookups (a week), or from the wiki. A lookup the
        wiki didn't answer is remembered for RETRY_AFTER seconds so replanning doesn't ask again and again,
        and a run of them slows the requests down."""
        import time
        k = name.lower()
        if k in self.cards and not force:
            self.job["saved"] = self.job.get("saved", 0) + 1
            return self.cards[k]
        if not force and self.failed.get(k, 0) > time.time():
            self.job["failed"] = self.job.get("failed", 0) + 1
            return None
        info = self.lookup(name, refresh=True) if force else self.lookup(name)
        if info.get("cached") and not info.get("stale"):
            self.job["saved"] = self.job.get("saved", 0) + 1
        else:
            self.job["fetched"] = self.job.get("fetched", 0) + 1
        if info.get("error") and not info.get("stats"):
            self.failed[k] = time.time() + RETRY_AFTER
            self.job["failed"] = self.job.get("failed", 0) + 1
            self.errors_in_a_row += 1
            self.sleep(min(30, 2 ** min(self.errors_in_a_row, 5)))   # the wiki is busy or refusing: ease off
            return None
        self.errors_in_a_row = 0
        self.failed.pop(k, None)
        if not info.get("cached"):
            self.sleep(POLITE)
        self.cards[k] = card_from_info(info)
        return self.cards[k]

    def run(self, inv, scribed, settings, level_now, seen_loot, refresh=False, balances=None):
        """Blocking; call from a thread. inv: parsed inventory; seen_loot: {name: {"seen": [...]}} from the logs."""
        try:
            items, library = build_inventory(inv)
            names = lookup_names(items, library)
            self.job = {"state": "looking", "done": 0, "total": len(names), "phase": "your items",
                        "saved": 0, "fetched": 0, "failed": 0}
            for i, n in enumerate(names):
                if self.cancel:
                    return
                self._card(n, force=refresh)
                self.job["done"] = i + 1
            failed_mine = sorted(n for n in names if n.lower() in self.failed)
            self.job = {"state": "planning"}
            res = self.plan(items, library, scribed, settings, level_now, balances)
            res["unanswered"] = failed_mine
            res["upgrades"], res["upgrades_state"] = [], "looking"
            self.result = res
            # phase 2: things seen drop that aren't owned
            owned = {it["base"].lower() for it in items}
            todo = [n for n in seen_loot if n.lower() not in owned][:200]
            self.job = {"state": "upgrades", "done": 0, "total": len(todo), "phase": "items seen in your logs",
                        "saved": 0, "fetched": 0, "failed": 0}
            seen = {}
            for i, n in enumerate(todo):
                if self.cancel:
                    return
                c = self._card(n)
                if c:
                    seen[n] = dict(seen_loot[n], drops=c.get("drops"), url=c.get("url"))
                self.job["done"] = i + 1
            m = self._model(res["_trio"], res["_level"], res["weights"], settings, res["_char"])
            res["upgrades"] = upgrades(m, res["_assign"], res["_over"], seen)
            res["upgrades_state"] = "done"
            self.job = {"state": "done"}
        except Exception as exc:   # show it rather than spin forever
            import traceback
            traceback.print_exc()
            tb = traceback.extract_tb(exc.__traceback__)[-1]
            self.job = {"state": "error", "error": f"{type(exc).__name__}: {exc} (gearplan.py line {tb.lineno}, {tb.name})"}

    def _model(self, trio, level, weights, settings, char=None):
        return Model({k: v for k, v in self.cards.items() if v}, trio, level, weights, settings.get("minimums"),
                     settings.get("any_slot_all"), spelldb=self.spell_get, char=char,
                     effect_prefs=settings.get("effects"))

    def plan(self, items, library, scribed, settings, level_now, balances=None):
        s = dict(DEFAULTS, **(settings or {}))
        cards = {k: v for k, v in self.cards.items() if v}
        level = s.get("level") or level_now
        trio = [c for c in s.get("trio") or [] if c in CLASSES][:3]
        guess = guess_trio(cards, items)
        notes = []
        if len(trio) < 3:
            trio = (trio + [c for c in (guess or []) if c not in trio])[:3]
        stances, invs = allowed(STANCES, trio), allowed(INVOCATIONS, trio)
        stance = s["stance"] if s["stance"] in stances else ""
        inv_ = s["invocation"] if s["invocation"] in invs else ""
        profile = spell_profile(trio, level, scribed, lambda n: self.spell_get(n) if n else self.spell_all())
        sources = [x for x in (s.get("sources") or []) if x in DAMAGE_SOURCES]
        auto, why = auto_weights(trio, stance, inv_, profile, sources)
        weights = dict(auto)
        for k, v in (s.get("weights") or {}).items():
            if k in weights and v is not None and v != "":
                weights[k] = float(v)
        ranks = dict(self.aa_ranks or {})
        for k, v in (s.get("ranks") or {}).items():
            if k in CAP_AAS and v not in (None, ""):
                ranks[k] = int(v)
        char = character_stats(s.get("race"), trio, ranks, s.get("cap"), s.get("caps"), s.get("buff_room") or 0)
        m = Model(cards, trio, level, weights, s.get("minimums"), s.get("any_slot_all"), spelldb=self.spell_get, char=char,
                  effect_prefs=s.get("effects"))
        keep = {}
        worn_idx = {}
        for it in items:
            if it["worn_at"]:
                i = worn_idx.get(it["worn_at"], 0)
                worn_idx[it["worn_at"]] = i + 1
                if pos_key((it["worn_at"], i)) in (s.get("keep") or []):
                    keep[(it["worn_at"], i)] = it["uid"]
        for k in s.get("keep") or []:
            slot, _, i = k.partition("#")
            if (slot, int(i or 0)) not in keep and (slot, int(i or 0)) in POS_LIST:
                keep[(slot, int(i or 0))] = None
        # worn items the wiki has no card for stay where they are: there's nothing to judge them by
        worn_idx = {}
        for it in items:
            if it["worn_at"]:
                i = worn_idx.get(it["worn_at"], 0)
                worn_idx[it["worn_at"]] = i + 1
                if not m.card(it["base"]) and (it["worn_at"], i) in POS_LIST:
                    keep.setdefault((it["worn_at"], i), it["uid"])
        current, assign = optimise(m, items, keep)
        over, moves, _ = plan_exaltations(m, assign, [dict(l) for l in library])
        cur_score, cur_tot, _ = m.set_score({p: (it if it and m.usable(m.card(it["base"])) else None)
                                             for p, it in current.items()})
        plan_score, plan_tot, parts = m.set_score(assign, over)
        rows = []
        for pos in POS_LIST:
            c, p = current.get(pos), assign.get(pos)
            diff = []
            if p is not None or c is not None:
                sp = m.stats_of(p, pos[0]) if p else {}
                sc = m.stats_of(c, pos[0]) if c else {}
                for k in set(sp) | set(sc):
                    if k in ("DELAY", "RANGE") or not isinstance(sp.get(k, 0), (int, float)):
                        continue
                    d = (sp.get(k, 0) or 0) - (sc.get(k, 0) or 0)
                    if d:
                        diff.append((abs(d) * m.w.get(k, 0), k, d))
            diff.sort(reverse=True)
            rows.append({"pos": pos_key(pos), "label": pos_label(pos), "kept": pos in keep,
                         "current": _item_view(c, m), "plan": _item_view(p, m),
                         "changed": (c and c["uid"]) != (p and p["uid"]),
                         "diff": [{"stat": k, "delta": d} for _, k, d in diff[:4]]})
        missing = sorted({it["base"] for it in items if it["where"] == "Worn" and it["base"].lower() in self.cards
                          and self.cards[it["base"].lower()] is None})
        if missing:
            notes.append(f"{len(missing)} worn item(s) have no wiki card, so they score nothing: " + ", ".join(missing[:8]))
        lv, locked = level_ups(m, assign, over, items, library, balances)
        effects = effect_table(m, items, library, assign, over, s.get("effects") or {})
        base, cap, rbonus = char
        expect = {}
        for k in ATTRS + RESIST5 + ["SV_VOID", "HP", "MP", "END", "AC"]:
            gn, gp = cur_tot.get(k, 0), plan_tot.get(k, 0)
            row = {"gear_now": gn, "gear_plan": gp, "now": m.expected(k, gn), "plan": m.expected(k, gp)}
            if base and k in ATTRS:
                c = cap.get(k)
                row.update(base=base[k], cap=c, cap_yours=(s.get("caps") or {}).get(k),
                           over_now=max(0, base[k] + gn - c) if c else 0, over_plan=max(0, base[k] + gp - c) if c else 0)
            elif k in rbonus and rbonus[k]:
                row["base"] = rbonus[k]
            expect[k] = row
        character = {"race": s.get("race") or "", "races": sorted(RACE_BASE), "cap": s.get("cap"),
                     "buff_room": s.get("buff_room") or 0, "expected": expect, "has_base": base is not None,
                     "aas": [{"name": n, "what": d[0], "per": d[1], "max": d[2], "desc": d[3],
                              "log": (self.aa_ranks or {}).get(n), "yours": (s.get("ranks") or {}).get(n),
                              "used": ranks.get(n, 0)} for n, d in CAP_AAS.items()],
                     "reincarnations": sorted([{"name": n, "rank": v} for n, v in (self.aa_ranks or {}).items()
                                               if n.startswith(("Race Reincarnation", "Class Reincarnation"))],
                                              key=lambda x: x["name"])}
        if not base:
            notes.append("Pick your race under Character stats and caps to see expected stats, and type your stat "
                         "cap there to stop counting attribute points past it.")
        return {"trio": trio, "trio_guess": guess, "stance": stance, "invocation": inv_, "level": level,
                "stances": [{"name": n, "desc": STANCES[n]["desc"]} for n in stances],
                "invocations": [{"name": n, "desc": INVOCATIONS[n]["desc"]} for n in invs],
                "auto_weights": auto, "weights": weights, "why": why, "weight_keys": WEIGHT_KEYS,
                "weight_labels": WEIGHT_LABELS, "minimums": s.get("minimums") or {},
                "profile": {"source": profile["source"], "count": profile["count"], "counts": profile["counts"]},
                "current": {"score": round(cur_score, 1), "totals": _round(cur_tot)},
                "plan": {"score": round(plan_score, 1), "totals": _round(plan_tot), "short": parts.get("short", {}),
                         "focus": parts.get("focus", {})},
                "character": character, "effects": effects, "missing_must": parts.get("missing_must", []),
                "sources": sources, "source_labels": {k: v[0] for k, v in DAMAGE_SOURCES.items()},
                "positions": rows, "moves": moves, "levelups": lv[:20], "locked": locked, "missing": missing, "notes": notes,
                "library": len(library), "any_slot_all": bool(s.get("any_slot_all")), "keep": s.get("keep") or [],
                "_assign": assign, "_over": over, "_trio": trio, "_level": level, "_char": char}


def _round(t):
    return {k: (round(v, 1) if isinstance(v, float) else v) for k, v in t.items()}


def _item_view(it, m):
    if it is None:
        return None
    card = m.card(it["base"])
    return {"name": it["name"], "base": it["base"], "tier": it["tier"], "where": it["where"], "loc": it["loc"],
            "card": card is not None, "usable": m.usable(card),
            "classes": sorted(m.item_classes(it)) if card else [],
            "subs": [{"kind": s["kind"], "donor": s["donor"]} for s in it["subs"]],
            "effects": [{"type": e["type"], "name": e["name"]} for e in m.effects(it)],
            "url": card.get("url") if card else None}


def public(result):
    return {k: v for k, v in result.items() if not k.startswith("_")} if result else None
