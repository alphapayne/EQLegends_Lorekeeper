# Third-party software and data

Lorekeeper itself is licensed under the GNU General Public License v3.0 (see `LICENSE`).
It includes or uses the following, each under its own license.

## Included in the downloads

- **Python** (Windows package only, in the `python` folder): Python Software Foundation License.
  The build comes from [python-build-standalone](https://github.com/astral-sh/python-build-standalone);
  the full license texts for Python and the libraries built into it (OpenSSL, SQLite, zlib, libffi and
  others) are in `python/LICENSE.txt`.
- **Plane of Sky quest data** (`data/plane_of_sky_quests.json`): from
  [eqdps](https://github.com/uija/eqdps) by uija, MIT License, Copyright (c) 2026 Jens Kirchheimer.
  The full text is in `data/LICENSE-eqdps.txt`; see also `data/CREDITS.md`.
- **Item level scaling rules** (used by the Gear planner, in `gearplan.py`): ported to Python from the
  EverQuest Legends Wiki's item-scaling engine as shipped in [Eye of Zomm](https://github.com/Maergoth/EQL-EOZ),
  MIT License, Copyright (c) 2026 Maergoth. The full text is in `data/LICENSE-eql-item-scaling.txt`.

## Downloaded on your computer when you choose to use them (not included in the downloads)

- **Piper** text-to-speech ([piper1-gpl](https://github.com/OHF-Voice/piper1-gpl)), GPL-3.0, installed
  into Lorekeeper's own Python environment when you pick Piper as the voice engine.
- **Piper voices**, downloaded from the Piper voices collection on Hugging Face. Each voice has its own
  license, listed on its model card.
- **EverQuest Legends Wiki** (eqlwiki.com) pages: read when you look up an item, quest or spell. The
  wiki's content belongs to its authors; Lorekeeper keeps a local cache only for your own use.
- **EverQuest Legends Wiki daily item data** (the wiki's dataset, published at
  [github.com/Maergoth/EQL-EOZ](https://github.com/Maergoth/EQL-EOZ/tree/dataset)): downloaded for the Gear planner
  and item pop-ups. New contributions to the wiki are under
  [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/); see eqlwiki.com/EQLWiki:Copyrights.

## Trademarks

EverQuest is a registered trademark of Daybreak Game Company LLC. Lorekeeper is a fan-made tool. It is
not affiliated with or endorsed by Daybreak Game Company or the EverQuest Legends team, and it only
reads the log and export files the game writes on your own computer.
