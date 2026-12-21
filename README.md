# SteamGameImporter

A Windows desktop utility built with **wxPython** that scans your **Epic Games**, **Ubisoft Connect**, and **EA** libraries and imports selected titles into Steam as non-Steam shortcuts (`shortcuts.vdf`).

## What It Does

- **Multi-Store Support:** Switch between **Epic Games**, **Ubisoft Connect**, and **EA** from the toolbar to browse and import games from each store.
  - **Epic Games:** Reads your full owned library (installed and uninstalled) from Epic Games Launcher v2 local cache, with legacy v1 `*.item` manifest fallback.
  - **Ubisoft Connect:** Discovers installed games from Windows Registry (`Ubisoft\Launcher\Installs` and `Uninstall\Uplay Install <id>`), plus legacy unencrypted `configurations` caches, optional `.url` shortcut folders, and Ubisoft Connect's owned library cache.
  - **EA (EALauncher):** Discovers installed and uninstalled owned EA/Origin games from `C:\ProgramData\Origin\LocalContent\*.dat`, Windows Registry + `__Installer\installerdata.xml`, configurable EA Games install folders, EA Desktop catalog logs (`EABackgroundServiceVerbose.log` / `EADesktopVerbose.log`), optional `.url` shortcut folders, and local EA Desktop `SplashArtwork` hero/logo assets.
- **Side-by-Side Library View:** Displays your current Steam non-Steam shortcuts alongside the selected store's library, with search, column sorting, duplicate detection, and persistent filters (hide DLC/extras, hide already imported, installed only).
- **Three Launch Modes** (selectable via radio dialog before importing):
  1. **Indirect (`Epic (Indirect)` / `Ubisoft (Indirect)` / `EA (Indirect)`)** — Launches via `EpicGamesLauncher.exe` (`com.epicgames.launcher://apps/...`), `UbisoftConnect.exe` (`uplay://launch/<game_id>/0`), or `EALauncher.exe` (`origin2://game/launch?offerIds=<offer_id>`) so games can be installed and launched on demand.
  2. **Direct (`Epic (Direct)` / `Ubisoft (Direct)` / `EA (Direct)`)** *(default)* — Identifies each installed game's executable (and any store launch arguments) and links to it directly, with an optional fallback to Indirect launch for uninstalled games.
  3. **Stream (`Epic (Launcher)` / `Ubisoft (Launcher)` / `EA (Launcher)`)** — Launches via [EpicGameLauncher.py](EpicGameLauncher.py), [UbisoftGameLauncher.py](UbisoftGameLauncher.py), or [EAGameLauncher.py](EAGameLauncher.py), which invoke the store's indirect launch and monitor processes launched from the game's installation directory until the game exits so Steam Streaming / Remote Play stays active for the full session.
- **Store Collections, Cover Art & Safety:** Automatically creates/reuses per-store Steam Collections (`Epic Games`, `Ubisoft Connect`, `EA`) in Steam's `cloud-storage-namespace-1.json` and `localconfig.vdf` (plus a **Sync Collections** button to organize already-imported shortcuts), optionally copies locally cached cover/hero/logo art into Steam's `userdata/<id>/config/grid` folder, warns if Steam is currently running, and automatically creates timestamped backups before saving.

## Requirements

- **Windows** with **Python 3**
- **Common support library:** [https://github.com/nazarine666/Common](https://github.com/nazarine666/Common) (used for `ConfigFile`, `ConfigItem`, `ConfigBookDialog`, and `ExtendedDialogs`)
- **wxPython** (`pip install wxpython`)

> **Note:** You do **not** need to install any of the other optional `pip` dependencies listed in `Common` (`requests`, `beautifulsoup4`, `numpy`, `lz4`, or `unrar.exe`). Only `wxpython` is required; all Steam VDF parsing, store library scanning, and Windows process monitoring use the Python standard library.

## Installation

1. **Clone this repository:**
   ```bash
   git clone https://github.com/nazarine666/SteamGameImporter.git
   cd SteamGameImporter
   ```

2. **Install the `Common` library and configure `PYTHONPATH`:**

   Clone or download [https://github.com/nazarine666/Common](https://github.com/nazarine666/Common) to a local folder (for example, `C:\PythonDev\Common`), then add that folder to your `PYTHONPATH` environment variable so Python can import `ConfigFile`, `ConfigItem`, `ConfigBookDialog`, and `ExtendedDialogs`:

   - **Windows (System Environment Variables — persistent):**
     Open *Edit the system environment variables* → *Environment Variables...*, then create or edit `PYTHONPATH` and add the full path to your `Common` folder (e.g., `C:\PythonDev\Common`).
   - **Windows (PowerShell — current session):**
     ```powershell
     $env:PYTHONPATH = "C:\PythonDev\Common;$env:PYTHONPATH"
     ```
   - **Windows (Command Prompt — current session):**
     ```cmd
     set PYTHONPATH=C:\PythonDev\Common;%PYTHONPATH%
     ```

3. **Install `wxPython`:**
   ```bash
   pip install wxpython
   ```

## Usage

Run the application from the repository folder:

```bash
python SteamGameImporter.py
```

- Paths for Steam, your Steam account, `EpicGamesLauncher.exe`, `UbisoftConnect.exe`, `EALauncher.exe`, store data directories, Python (`pythonw.exe`), and the streaming launcher scripts are auto-detected on first run and saved in `SteamGameImporter.xml`. You can adjust them anytime via **Configuration...** (`Ctrl+,`).
- **Ubisoft Connect note:** Newer Ubisoft Connect versions encrypt their local `configurations.vdat` cache. Installed Ubisoft games are detected automatically with their numeric Uplay Game ID from Windows Registry; for uninstalled games discovered from Ubisoft Connect's cache, you can supply the numeric Game ID via **Set Game ID...** (saved in `SteamGameImporter.xml`) or point **Ubisoft .url Shortcuts Dir** at a folder of Ubisoft desktop `.url` shortcuts.
- **Tip:** Close Steam before importing or syncing collections (or restart Steam afterward) so Steam loads the updated `shortcuts.vdf` / `localconfig.vdf` and does not overwrite your changes on exit.

## Project Files

- `SteamGameImporter.py` — Main wxPython GUI application and configuration management.
- `epic_library.py` — Epic Games Launcher v2 / legacy manifest scanner, indirect URI builder, and Steam shortcut matcher.
- `ubisoft_library.py` — Ubisoft Connect scanner (Registry, legacy configurations, `.url` shortcuts, owned IndexedDB cache), indirect URI builder, and Steam shortcut matcher.
- `ea_library.py` — EA App / Origin scanner (`LocalContent\*.dat`, Registry, `installerdata.xml`, EA Desktop catalog logs, `.url` shortcuts, `SplashArtwork`), indirect URI builder, and Steam shortcut matcher.
- `steam_shortcuts.py` — Pure-Python binary VDF (`shortcuts.vdf`) reader/writer, Steam account discovery, Steam Collections (`cloud-storage-namespace-1.json` + `localconfig.vdf`), backup helper, and Steam grid artwork copier.
- `EpicGameLauncher.py` — Standalone generic launcher wrapper for Epic Games Steam Streaming (`Epic (Launcher)` mode).
- `UbisoftGameLauncher.py` — Standalone generic launcher wrapper for Ubisoft Connect Steam Streaming (`Ubisoft (Launcher)` mode).
- `EAGameLauncher.py` — Standalone generic launcher wrapper for EA App Steam Streaming (`EA (Launcher)` mode).

## License

This project is licensed under the **MIT License** — see [LICENSE](LICENSE) for details.
