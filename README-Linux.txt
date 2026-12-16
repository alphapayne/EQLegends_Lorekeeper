LOREKEEPER FOR LINUX
EverQuest Legends log parser, loot and quest tracker, and alerts.
Made for Nobara / Fedora; works on other distributions with Python 3.


INSTALLING (THE FIRST TIME)

1. Download Lorekeeper-Linux-<version>.zip, for example
   Lorekeeper-Linux-1.19.0.zip (your browser saves it to Downloads).
   It holds Lorekeeper-Install.sh and these readme files.

2. Extract it: in Dolphin, right-click the zip > Extract > "Extract
   archive here". That makes a Lorekeeper-Linux folder.

3. Open a terminal (Konsole on Nobara), type this and press Enter:

       bash ~/Downloads/Lorekeeper-Linux/Lorekeeper-Install.sh

   Tip: type  bash ~/Downloads/Lore  and press Tab to fill in the rest.
   From the file manager instead: open the Lorekeeper-Linux folder in
   Dolphin, right-click an empty spot, choose "Open Terminal Here", then
   type:  bash Lorekeeper-Install.sh

4. The installer:
   - stops Lorekeeper if it's running,
   - installs it for your user only (no root / sudo needed),
   - adds "Lorekeeper" and "Update Lorekeeper" to your app menu and a
     "lorekeeper" command,
   - starts it.

   When it's done you'll see "Installed 1.x.x". You can close the
   terminal, and delete the zip and the extracted folder if you like.

   To install without starting it, add  --no-start  to the command.


UPDATING (no terminal, no extracting)

Download the new Lorekeeper-Linux-<version>.zip to your Downloads folder
and leave it zipped. The version in the name tells you which one you have;
older ones can stay there, the newest download is used. Then either:

  - in Lorekeeper, click the "Update 1.x → 1.y" button that appears at
    the top within a few seconds of the download, and confirm. Lorekeeper
    updates, restarts and the window reloads by itself; or
  - open "Update Lorekeeper" from your app menu. A terminal window shows
    the progress; press Enter to close it when it's done.

Both take the installer straight out of the newest Lorekeeper-Linux*.zip
in Downloads (a loose Lorekeeper-Install.sh works too) and run it for you.
Running the installer in a terminal, as above, still works as well.

Your settings, alerts, loot history, quest progress and voices are kept.


FIRST TIME SETUP

1. In EverQuest Legends, type  /log on

2. Lorekeeper looks for your newest log (eqlog_<Character>_<server>.txt)
   under ~/Games, Wine, Lutris, Steam/Proton, Bottles and Heroic. If it
   picks the wrong one, open the Settings tab and press "Scan for logs",
   or paste the path.

3. Want stats for time you already played? Choose "+ today" or
   "+ entire file" before pressing Open.


EVERQUEST FILES (OPTIONAL)

In game, these commands save files Lorekeeper reads:

    /outputfile inventory      /outputfile achievements
    /outputfile faction        /outputfile spellbook

Lorekeeper finds them next to your Logs folder and re-reads them each time
you run the command again (Settings > EverQuest files shows what it found,
and can load a file from somewhere else; its Copy buttons copy each
command so you can paste it in game with Ctrl+V). They fill the Character tab,
mark Plane of Sky quests and quest-log steps you've already finished, set
your Plane of Sky item counts, and mark scribed spells on the Spells tab.


STARTING AND STOPPING

Start it from the app menu (Lorekeeper), or run  lorekeeper  in a terminal.
The dashboard is at http://127.0.0.1:8765

Lorekeeper runs in the background. To stop it, press "Quit" at the top of
the dashboard (or in Settings); that also closes its window.


ITS OWN WINDOW

Lorekeeper opens as its own window, without tabs, an address bar or
menus, with its own taskbar entry. This needs a Chromium-based browser
(Chromium, Google Chrome, Brave, Edge or Vivaldi, normal or Flatpak);
Firefox can't do it. If you only have Firefox, install Chromium from
Discover, or run:

    flatpak install flathub org.chromium.Chromium

then restart Lorekeeper. Until then it opens in your normal browser.
If you're looking at it in a normal browser tab, the "Open in own window"
button at the top opens the window. To use browser tabs instead, untick
"Open Lorekeeper in its own window" in Settings > Options.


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


OPTIONAL EXTRAS FOR ALERTS

Desktop notifications, sounds and speech use standard tools. If the
installer lists any as missing, you can add them with:

    sudo dnf install libnotify pipewire-utils espeak-ng

For a more natural voice, open Alerts > Voice, choose Piper and press
"Download voice". Lorekeeper sets Piper up in its own folder (about 60 MB
the first time) and doesn't touch your system Python.


WHERE THINGS ARE KEPT

Program:   ~/.local/share/lorekeeper-app
Settings:  ~/.config/lorekeeper/config.json
History, spell list, voices:  ~/.local/share/lorekeeper

To uninstall, delete those three folders plus ~/.local/bin/lorekeeper,
~/.local/bin/lorekeeper-update, and in ~/.local/share/applications the
files lorekeeper.desktop and lorekeeper-update.desktop


IF SOMETHING GOES WRONG

Run  lorekeeper  in a terminal; any errors are printed there. Copy them
along if you need help.


CREDITS

Plane of Sky quest data: eqdps (MIT), see data/CREDITS.md.
Spell data is downloaded from eqlwiki.com when you press "Update from wiki".
