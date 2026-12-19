# SteamGameImporter

A Windows desktop utility built with **wxPython** that scans your Epic Games library (both installed and uninstalled owned games) and imports selected titles into Steam as non-Steam shortcuts (`shortcuts.vdf`).

## What It Does

- **Side-by-Side Library View:** Displays your current Steam non-Steam shortcuts alongside your Epic Games library (read from Epic Games Launcher v2 local cache, with legacy v1 `*.item` manifest fallback).
- **Selective Import & Filtering:** Check all or any subset of Epic games to import, with search, column sorting, duplicate detection against existing Steam shortcuts, and persistent filters (hide DLC/extras, hide already imported, installed only).
- **Three Launch Modes** (selectable via radio dialog before importing):
  1. **Indirect (`Epic (Indirect)`)** — Launches via `EpicGamesLauncher.exe` with Epic's `com.epicgames.launcher://apps/...` URI so games can be installed and launched on demand.
  2. **Direct (`Epic (Direct)`)** *(default)* — Identifies each installed game's executable (and any Epic launch arguments) and links to it directly, with an optional fallback to Indirect launch for uninstalled games.
  3. **Stream (`Epic (Launcher)`)** — Launches via the included [EpicGameLauncher.py](EpicGameLauncher.py) wrapper, which invokes Epic's indirect launch and monitors processes launched from the game's installation directory until the game exits so Steam Streaming / Remote Play stays active for the full session.
- **Cover Art & Safety:** Optionally copies locally cached Epic cover art into Steam's `userdata/<id>/config/grid` folder, warns if Steam is currently running, and automatically creates timestamped backups of `shortcuts.vdf` (with a built-in restore option).

## Requirements

- **Windows** with **Python 3**
- **Common support library:** [https://github.com/nazarine666/Common](https://github.com/nazarine666/Common) (used for `ConfigFile`, `ConfigItem`, `ConfigBookDialog`, and `ExtendedDialogs`)
- **wxPython** (`pip install wxpython`)

> **Note:** You do **not** need to install any of the other optional `pip` dependencies listed in `Common` (`requests`, `beautifulsoup4`, `numpy`, `lz4`, or `unrar.exe`). Only `wxpython` is required; all Steam VDF parsing, Epic library scanning, and Windows process monitoring use the Python standard library.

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

- Paths for Steam, your Steam account, `EpicGamesLauncher.exe`, Epic Launcher v2 data, Python (`pythonw.exe`), and `EpicGameLauncher.py` are auto-detected on first run and saved in `SteamGameImporter.xml`. You can adjust them anytime via **Configuration...** (`Ctrl+,`).
- **Tip:** Close Steam before importing (or restart Steam afterward) so Steam loads the updated `shortcuts.vdf` and does not overwrite your changes on exit.

## Project Files

- `SteamGameImporter.py` — Main wxPython GUI application and configuration management.
- `epic_library.py` — Epic Games Launcher v2 / legacy manifest scanner, indirect URI builder, and Steam shortcut matcher.
- `steam_shortcuts.py` — Pure-Python binary VDF (`shortcuts.vdf`) reader/writer, Steam account discovery, backup helper, and Steam grid cover art copier.
- `EpicGameLauncher.py` — Standalone generic launcher wrapper for Steam Streaming (`Epic (Launcher)` mode) that tracks processes in the game's installation directory and exits when the game closes.

## License

This project is licensed under the **MIT License** — see [LICENSE](LICENSE) for details.
