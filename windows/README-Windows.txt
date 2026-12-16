LOREKEEPER FOR WINDOWS
EverQuest Legends log parser, loot and quest tracker, and alerts.

Python is included in the "python" folder, so there is nothing else to install.


GETTING STARTED (and every update)

1. Extract this zip (right-click it > Extract All). Anywhere is fine,
   e.g. your Downloads folder.
   Tip: right-click the downloaded zip > Properties > tick "Unblock" > OK
   before extracting, so Windows doesn't warn about each file.

2. Double-click "Install or Update Lorekeeper.bat".
   It stops Lorekeeper if it's running, installs it to
   %LOCALAPPDATA%\Programs\Lorekeeper, adds Desktop and Start menu
   shortcuts, and starts it. No admin rights are needed.
   If Windows SmartScreen says "Windows protected your PC", click
   "More info" > "Run anyway". It appears because the included Python
   was downloaded from the internet.
   Afterwards you can delete the extracted folder.

3. In EverQuest Legends, type  /log on
   Lorekeeper looks for your log automatically. EQL normally keeps it in
   C:\Users\Public\Daybreak Game Company\Installed Games\EverQuest Legends\Logs
   If it picks the wrong one, open the Settings tab and press "Scan for logs",
   or paste the path.

Updates: Lorekeeper checks GitHub for a new release a minute after it
starts and every 6 hours (1, 3, 12 or 24 in Settings > About). When one is out, an "Update 1.x -> 1.y" button
appears at the top; click it and confirm, and Lorekeeper downloads it,
checks it against its published SHA-256 checksum, installs it, restarts
and reloads its window by itself. (Settings > About has "Check now" and a
switch to turn checking off.) Updating by hand works too: put the new
Lorekeeper-Windows-<version>.zip in your Downloads folder and the same
button appears, or extract it and run "Install or Update Lorekeeper.bat". If the update doesn't finish,
Settings shows each step the installer got through and why it stopped
(also saved in %LOCALAPPDATA%\Lorekeeper\update.log). Your settings,
alerts, loot history, quest progress and voices are kept in
%APPDATA%\Lorekeeper and %LOCALAPPDATA%\Lorekeeper, so they carry over.
If you used an older version from a folder of your own, the installer
replaces its shortcuts; that old folder can be deleted.

"Start Lorekeeper.bat" still runs Lorekeeper straight from this folder
without installing, if you prefer that.


STOPPING

Lorekeeper runs in the background. To stop it, press "Quit" at the top
of the dashboard (or in Settings); that also closes its window.


EVERQUEST FILES (OPTIONAL)

In game, these commands save files Lorekeeper reads:
  /outputfile inventory      /outputfile achievements
  /outputfile faction        /outputfile spellbook
Lorekeeper finds them in your EverQuest Legends folder and re-reads them
each time you run the command again (Settings > EverQuest files shows what
it found; its Copy buttons copy each command so you can paste it in game
with Ctrl+V). They fill the Character tab, mark Plane of Sky quests and
quest-log steps you've already finished, set your Plane of Sky item counts,
and mark scribed spells on the Spells tab.


ITS OWN WINDOW

Lorekeeper opens as its own window (no tabs or address bar) using
Microsoft Edge, which comes with Windows, or Chrome or Brave. To use a
normal browser tab instead, untick "Open Lorekeeper in its own window"
in Settings > Options. In a normal tab, the "Open in own window" button
at the top opens the window.


ALERTS ON WINDOWS

Alerts use Windows notifications, Windows sounds (custom sounds must be .wav)
and the voices built into Windows. For a more natural voice, open
Alerts > Voice, choose Piper and press "Download voice"; Lorekeeper sets
Piper up for you (about 60 MB the first time).


WHAT'S IN IT

Live, Fights, Session  damage, healing and DPS per fight and per session;
                       Session also has loot and tracked items (Potential...).
                       A session starts at your last login (also after an
                       update); "Previous sessions" shows earlier logins.
Patch notes            (Settings) what changed in each version; after an
                       update a "What's new" window shows what's new.
Trim log file          (Settings) shrinks your log: removes chat and emotes
                       Lorekeeper doesn't use, checks the result, keeps a
                       compressed backup. Close EverQuest first.
Runs                   your time in each zone (a Dungeon Crawl, a camp): kills,
                       XP, levels, ability points, coin, loot, tracked items,
                       deaths and damage. Lorekeeper also remembers your zone
                       after an update or restart.
Loot                   loot history, sale values, drop rates, loot watch
Quests                 Quest log (any eqlwiki.com quest) and Plane of Sky
Spells                 every spell from eqlwiki.com; pick up to 3 classes,
                       filter by effect, sort by level, name, mana and more
Character              your inventory, key ring, achievements, factions and
                       spellbook from the EverQuest files above
Alerts                 Custom Alerts (with spell lists, a "spells I cast /
                       allies cast / procs" choice on every alert, an
                       optional ability point alert, deleted-alert
                       restore), pet and spell fade warnings per mob (pick
                       spells or every Mez, Root, Charm, Snare... spell,
                       bard songs included), editable speech, voices
Settings               log file, options, Accessibility (zoom, light/dark
                       and high-contrast themes, colorblind-friendly colors,
                       reduce motion), EverQuest files, updates, resets

Every card has "Reset to defaults", and Settings has "Reset all settings".
Other players' level-ups aren't in the game log; the optional "Groupmate
dinged" alert catches "ding" in group or guild chat instead.


IF SOMETHING GOES WRONG

Lorekeeper writes messages to %LOCALAPPDATA%\Lorekeeper\lorekeeper.log
Send that file along if you need help.


CREDITS

Python: python-build-standalone by Astral (https://github.com/astral-sh/python-build-standalone),
CPython is licensed under the PSF License (python\LICENSE.txt).
Plane of Sky quest data: eqdps (MIT), see app\data\CREDITS.md.
Spell data is downloaded from eqlwiki.com when you press "Update from wiki".
