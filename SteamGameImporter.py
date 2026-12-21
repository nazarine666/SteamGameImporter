"""
SteamGameImporter - wxPython utility to scan Epic Games and Ubisoft Connect libraries
and import selected games into Steam as non-Steam shortcuts using Direct, Indirect,
or Streaming Launcher modes.

Uses ConfigFile, ConfigItem, ConfigBookDialog, and ExtendedDialogs for configuration
and UI persistence.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
from typing import Dict, List, Optional, Set, Tuple, Union

import wx

import ConfigBookDialog
import ConfigFile
import ConfigItem
import ExtendedDialogs

from ea_library import (
    DEFAULT_EA_URI_TEMPLATE,
    EAGame,
    build_ea_stream_launch_options,
    detect_ea_data_dir,
    detect_ea_games_dir,
    detect_ea_launcher_exe,
    detect_ea_stream_launcher_script,
    find_matching_ea_shortcut,
    scan_ea_library,
)
from epic_library import (
    DEFAULT_LAUNCH_URI_TEMPLATE,
    EpicGame,
    build_stream_launch_options,
    detect_eglv2_data_dir,
    detect_epic_launcher_exe,
    detect_legacy_manifests_dir,
    detect_python_executable,
    detect_stream_launcher_script,
    find_matching_steam_shortcut,
    normalize_title,
    scan_epic_library,
)
from steam_shortcuts import (
    SteamAccount,
    SteamShortcut,
    add_appids_to_steam_collection,
    copy_steam_grid_art,
    create_steam_shortcut,
    detect_steam_path,
    discover_steam_accounts,
    get_grid_dir,
    get_shortcuts_path,
    is_steam_running,
    load_shortcuts,
    quote_steam_path,
    remove_appids_from_steam_collections,
    save_shortcuts,
    sync_shortcuts_to_steam_collections,
)
from ubisoft_library import (
    DEFAULT_UBISOFT_URI_TEMPLATE,
    UbisoftGame,
    build_ubisoft_stream_launch_options,
    detect_ubisoft_data_dir,
    detect_ubisoft_install_dir,
    detect_ubisoft_launcher_exe,
    detect_ubisoft_stream_launcher_script,
    find_matching_ubisoft_shortcut,
    scan_ubisoft_library,
)


APP_TITLE = "Steam Game Importer"

STORE_EPIC = "Epic Games"
STORE_UBISOFT = "Ubisoft Connect"
STORE_EA = "EA"
STORES = [STORE_EPIC, STORE_UBISOFT, STORE_EA]

IMPORT_MODE_INDIRECT = 0
IMPORT_MODE_DIRECT = 1
IMPORT_MODE_STREAM = 2

StoreGame = Union[EpicGame, UbisoftGame, EAGame]


class ImportModeDialog(wx.Dialog):
    """Radio-box dialog for selecting the import launch mode (defaults to Direct)."""

    def __init__(
        self,
        parent: wx.Window,
        store_name: str,
        total_selected: int,
        installed_with_exe: int,
        default_mode: int = IMPORT_MODE_DIRECT,
    ):
        style = wx.DEFAULT_DIALOG_STYLE
        super().__init__(parent, wx.ID_ANY, title=f"Select {store_name} Import Mode", style=style)

        self.store_name = store_name
        self.uninstalled_count = max(0, total_selected - installed_with_exe)

        if store_name == STORE_UBISOFT:
            self._mode_choices = [
                "Indirect — Launch via Ubisoft Connect  [Ubisoft (Indirect)]",
                "Direct — Launch the game executable directly  [Ubisoft (Direct)]",
                "Stream — Launch via UbisoftGameLauncher.py for Steam Streaming  [Ubisoft (Launcher)]",
            ]
            self._mode_descriptions = {
                IMPORT_MODE_INDIRECT: (
                    "Launches UbisoftConnect.exe with the game's indirect URI "
                    "(uplay://launch/<game_id>/0). Supports install on demand."
                ),
                IMPORT_MODE_DIRECT: (
                    "Identifies each installed game's executable and uses it directly as the "
                    "Steam shortcut target (plus any launch arguments)."
                ),
                IMPORT_MODE_STREAM: (
                    "Launches UbisoftGameLauncher.py, which triggers Ubisoft Connect's indirect "
                    "launch and monitors processes from the game's installation directory until "
                    "the game exits so Steam Streaming stays active."
                ),
            }
        elif store_name == STORE_EA:
            self._mode_choices = [
                "Indirect — Launch via EALauncher.exe  [EA (Indirect)]",
                "Direct — Launch the game executable directly  [EA (Direct)]",
                "Stream — Launch via EAGameLauncher.py for Steam Streaming  [EA (Launcher)]",
            ]
            self._mode_descriptions = {
                IMPORT_MODE_INDIRECT: (
                    "Launches EALauncher.exe with the game's indirect URI "
                    "(origin2://game/launch?offerIds=<offer_id>). Supports install on demand."
                ),
                IMPORT_MODE_DIRECT: (
                    "Identifies each installed game's executable and uses it directly as the "
                    "Steam shortcut target (plus any launch arguments from installerdata.xml)."
                ),
                IMPORT_MODE_STREAM: (
                    "Launches EAGameLauncher.py, which triggers EALauncher.exe's indirect "
                    "launch and monitors processes from the game's installation directory until "
                    "the game exits so Steam Streaming stays active."
                ),
            }
        else:
            self._mode_choices = [
                "Indirect — Launch via Epic Games Launcher  [Epic (Indirect)]",
                "Direct — Launch the game executable directly  [Epic (Direct)]",
                "Stream — Launch via EpicGameLauncher.py for Steam Streaming  [Epic (Launcher)]",
            ]
            self._mode_descriptions = {
                IMPORT_MODE_INDIRECT: (
                    "Launches EpicGamesLauncher.exe with the game's indirect URI "
                    "(com.epicgames.launcher://apps/...). Supports install on demand."
                ),
                IMPORT_MODE_DIRECT: (
                    "Identifies each installed game's executable and uses it directly as the "
                    "Steam shortcut target (plus any launch arguments from Epic)."
                ),
                IMPORT_MODE_STREAM: (
                    "Launches EpicGameLauncher.py, which triggers Epic's indirect launch and "
                    "monitors processes from the game's installation directory until the game "
                    "exits so Steam Streaming stays active."
                ),
            }

        main_sizer = wx.BoxSizer(wx.VERTICAL)

        summary = wx.StaticText(
            self,
            label=(
                f"Choose how to import {total_selected} selected {store_name} game(s) into Steam "
                f"({installed_with_exe} with local executable, {self.uninstalled_count} uninstalled):"
            ),
        )
        main_sizer.Add(summary, 0, wx.ALL | wx.EXPAND, 12)

        self.radioBox = wx.RadioBox(
            self,
            label=f"{store_name} Import Option",
            choices=self._mode_choices,
            majorDimension=1,
            style=wx.RA_SPECIFY_COLS,
        )
        self.radioBox.SetSelection(default_mode)
        self.radioBox.Bind(wx.EVT_RADIOBOX, self._on_mode_changed)
        main_sizer.Add(self.radioBox, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)

        self.lblDescription = wx.StaticText(self, label="")
        self.lblDescription.Wrap(540)
        main_sizer.Add(self.lblDescription, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)

        self.chkFallbackIndirect = wx.CheckBox(
            self,
            label=(
                f"Fall back to Indirect launch for {self.uninstalled_count} uninstalled game(s) "
                "without a local executable"
            ),
        )
        self.chkFallbackIndirect.SetValue(True)
        if self.uninstalled_count > 0:
            main_sizer.Add(self.chkFallbackIndirect, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        else:
            self.chkFallbackIndirect.Hide()

        btn_sizer = self.CreateButtonSizer(wx.OK | wx.CANCEL)
        if btn_sizer:
            main_sizer.Add(btn_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)

        ok_btn = self.FindWindowById(wx.ID_OK)
        if ok_btn:
            ok_btn.SetDefault()

        self._update_mode_ui()
        self.SetSizerAndFit(main_sizer)
        self.CentreOnParent()

    def _on_mode_changed(self, event: wx.CommandEvent) -> None:
        self._update_mode_ui()
        self.Layout()
        self.Fit()

    def _update_mode_ui(self) -> None:
        mode = self.GetSelectedMode()
        self.lblDescription.SetLabel(self._mode_descriptions.get(mode, ""))
        self.lblDescription.Wrap(540)
        self.chkFallbackIndirect.Enable(mode == IMPORT_MODE_DIRECT and self.uninstalled_count > 0)

    def GetSelectedMode(self) -> int:
        return self.radioBox.GetSelection()

    def GetFallbackToIndirect(self) -> bool:
        return self.chkFallbackIndirect.GetValue()


class ShortcutDetailsDialog(wx.Dialog):
    """Read-only modal dialog showing full properties of a Steam shortcut or store game."""

    def __init__(self, parent: wx.Window, title: str, fields: List[Tuple[str, str]]):
        style = wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER
        super().__init__(parent, wx.ID_ANY, title=title, style=style, size=(720, 440))

        main_sizer = wx.BoxSizer(wx.VERTICAL)
        grid_panel = ExtendedDialogs.LabelledCtrlGrid(self)

        for label, value in fields:
            ctrl = wx.TextCtrl(
                grid_panel,
                value=str(value),
                style=wx.TE_READONLY,
            )
            grid_panel.AddCtrl(f"{label}:  ", ctrl)

        main_sizer.Add(grid_panel, 1, wx.EXPAND | wx.ALL, 10)
        btn_sizer = self.CreateButtonSizer(wx.OK)
        if btn_sizer:
            main_sizer.Add(btn_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)

        self.SetSizer(main_sizer)
        self.Layout()
        self.CentreOnParent()


class SteamGameImporterFrame(wx.Frame):
    def __init__(self):
        super().__init__(None, wx.ID_ANY, APP_TITLE, size=(1280, 760))

        # Configuration backed by ConfigFile (auto-commits to SteamGameImporter.xml)
        self.config = ConfigFile.ConfigFile()
        self._init_config_items()

        # Runtime state
        self.steam_accounts: List[SteamAccount] = []
        self.steam_shortcuts: List[SteamShortcut] = []
        self.filtered_steam_indices: List[int] = []

        self.store_games: List[StoreGame] = []
        self.filtered_store_games: List[StoreGame] = []
        self.store_match_map: Dict[str, Tuple[int, SteamShortcut]] = {}
        self.checked_store_keys: Set[str] = set()

        self.steam_sort_col: int = 0
        self.steam_sort_asc: bool = True
        self.store_sort_col: int = 0
        self.store_sort_asc: bool = True
        self._populating_store_list: bool = False

        # Build UI
        self._build_menu_bar()
        self._build_ui()
        self._restore_window_geometry()

        self.Bind(wx.EVT_CLOSE, self.OnClose)

        # Initial library scan after UI is ready
        wx.CallAfter(self.RefreshAll)

    # ------------------------------------------------------------------
    # Active Store Helpers
    # ------------------------------------------------------------------
    @property
    def active_store(self) -> str:
        val = (self.cfgSelectedStore.ReadStringValue() or STORE_EPIC).strip()
        return val if val in STORES else STORE_EPIC

    def _is_ubisoft(self) -> bool:
        return self.active_store == STORE_UBISOFT

    def _is_ea(self) -> bool:
        return self.active_store == STORE_EA

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------
    def _init_config_items(self) -> None:
        default_steam_path = detect_steam_path()
        default_accounts = discover_steam_accounts(default_steam_path)
        default_account_id = default_accounts[0].account_id if default_accounts else ""

        default_epic_exe = detect_epic_launcher_exe()
        default_eglv2_dir = detect_eglv2_data_dir()
        default_legacy_dir = detect_legacy_manifests_dir()
        default_python_exe = detect_python_executable(prefer_windowless=True)
        default_epic_stream_script = detect_stream_launcher_script()

        default_ubi_exe = detect_ubisoft_launcher_exe()
        default_ubi_data_dir = detect_ubisoft_data_dir()
        default_ubi_stream_script = detect_ubisoft_stream_launcher_script()

        default_ea_exe = detect_ea_launcher_exe()
        default_ea_games_dir = detect_ea_games_dir()
        default_ea_data_dir = detect_ea_data_dir()
        default_ea_stream_script = detect_ea_stream_launcher_script()

        # Steam & general paths
        self.cfgSteamPath = ConfigItem.ConfigItem(
            self.config,
            "/Paths/SteamPath",
            "Steam Install Directory",
            defaultValue=default_steam_path,
            variableType=ConfigItem.TYPE_DIRECTORY,
        )
        self.cfgSteamAccountId = ConfigItem.ConfigItem(
            self.config,
            "/Paths/SteamAccountId",
            "Steam User Account ID",
            defaultValue=default_account_id,
            variableType=ConfigItem.TYPE_STRING,
        )
        self.cfgPythonExe = ConfigItem.ConfigItem(
            self.config,
            "/Paths/PythonExecutable",
            "Python Executable (for Streaming)",
            defaultValue=default_python_exe,
            variableType=ConfigItem.TYPE_FILE,
        )

        # Epic Games paths & options (XML keys kept backwards-compatible)
        self.cfgEpicLauncherExe = ConfigItem.ConfigItem(
            self.config,
            "/Paths/EpicLauncherExe",
            "Epic Games Launcher Exe",
            defaultValue=default_epic_exe,
            variableType=ConfigItem.TYPE_FILE,
        )
        self.cfgEpicDataDir = ConfigItem.ConfigItem(
            self.config,
            "/Paths/EpicDataDir",
            "Epic Launcher v2 Data Dir",
            defaultValue=default_eglv2_dir,
            variableType=ConfigItem.TYPE_DIRECTORY,
        )
        self.cfgEpicLegacyDir = ConfigItem.ConfigItem(
            self.config,
            "/Paths/EpicLegacyManifestsDir",
            "Epic Legacy Manifests Dir",
            defaultValue=default_legacy_dir,
            variableType=ConfigItem.TYPE_DIRECTORY,
        )
        self.cfgStreamLauncherScript = ConfigItem.ConfigItem(
            self.config,
            "/Paths/StreamLauncherScript",
            "EpicGameLauncher.py Script",
            defaultValue=default_epic_stream_script,
            variableType=ConfigItem.TYPE_FILE,
        )
        self.cfgSteamTag = ConfigItem.ConfigItem(
            self.config,
            "/Import/SteamTag",
            "Epic Steam Collection / Tag",
            defaultValue="Epic Games",
            variableType=ConfigItem.TYPE_STRING,
        )
        self.cfgSilentLaunch = ConfigItem.ConfigItem(
            self.config,
            "/Import/SilentLaunch",
            "Silent Epic Launch (&silent=true)",
            defaultValue=True,
            variableType=ConfigItem.TYPE_BOOLEAN,
        )
        self.cfgLaunchUriTemplate = ConfigItem.ConfigItem(
            self.config,
            "/Import/LaunchUriTemplate",
            "Epic Indirect Launch URI Template",
            defaultValue=DEFAULT_LAUNCH_URI_TEMPLATE,
            variableType=ConfigItem.TYPE_STRING,
        )

        # Ubisoft Connect paths & options
        self.cfgUbisoftLauncherExe = ConfigItem.ConfigItem(
            self.config,
            "/Ubisoft/LauncherExe",
            "Ubisoft Connect Exe",
            defaultValue=default_ubi_exe,
            variableType=ConfigItem.TYPE_FILE,
        )
        self.cfgUbisoftDataDir = ConfigItem.ConfigItem(
            self.config,
            "/Ubisoft/DataDir",
            "Ubisoft Connect Data Dir",
            defaultValue=default_ubi_data_dir,
            variableType=ConfigItem.TYPE_DIRECTORY,
        )
        self.cfgUbisoftShortcutsDir = ConfigItem.ConfigItem(
            self.config,
            "/Ubisoft/ShortcutsDir",
            "Ubisoft .url Shortcuts Dir (Optional)",
            defaultValue="",
            variableType=ConfigItem.TYPE_DIRECTORY,
        )
        self.cfgUbisoftStreamScript = ConfigItem.ConfigItem(
            self.config,
            "/Ubisoft/StreamLauncherScript",
            "UbisoftGameLauncher.py Script",
            defaultValue=default_ubi_stream_script,
            variableType=ConfigItem.TYPE_FILE,
        )
        self.cfgUbisoftSteamTag = ConfigItem.ConfigItem(
            self.config,
            "/Ubisoft/SteamTag",
            "Ubisoft Steam Collection / Tag",
            defaultValue="Ubisoft Connect",
            variableType=ConfigItem.TYPE_STRING,
        )
        self.cfgUbisoftLaunchUriTemplate = ConfigItem.ConfigItem(
            self.config,
            "/Ubisoft/LaunchUriTemplate",
            "Ubisoft Indirect Launch URI Template",
            defaultValue=DEFAULT_UBISOFT_URI_TEMPLATE,
            variableType=ConfigItem.TYPE_STRING,
        )

        # EA (EALauncher) paths & options
        self.cfgEaLauncherExe = ConfigItem.ConfigItem(
            self.config,
            "/EA/LauncherExe",
            "EA Launcher Exe (EALauncher.exe)",
            defaultValue=default_ea_exe,
            variableType=ConfigItem.TYPE_FILE,
        )
        self.cfgEaGamesDir = ConfigItem.ConfigItem(
            self.config,
            "/EA/GamesDir",
            "EA Games Install Dir",
            defaultValue=default_ea_games_dir,
            variableType=ConfigItem.TYPE_DIRECTORY,
        )
        self.cfgEaDataDir = ConfigItem.ConfigItem(
            self.config,
            "/EA/DataDir",
            "EA Desktop Data Dir",
            defaultValue=default_ea_data_dir,
            variableType=ConfigItem.TYPE_DIRECTORY,
        )
        self.cfgEaShortcutsDir = ConfigItem.ConfigItem(
            self.config,
            "/EA/ShortcutsDir",
            "EA .url Shortcuts Dir (Optional)",
            defaultValue="",
            variableType=ConfigItem.TYPE_DIRECTORY,
        )
        self.cfgEaStreamScript = ConfigItem.ConfigItem(
            self.config,
            "/EA/StreamLauncherScript",
            "EAGameLauncher.py Script",
            defaultValue=default_ea_stream_script,
            variableType=ConfigItem.TYPE_FILE,
        )
        self.cfgEaSteamTag = ConfigItem.ConfigItem(
            self.config,
            "/EA/SteamTag",
            "EA Steam Collection / Tag",
            defaultValue="EA",
            variableType=ConfigItem.TYPE_STRING,
        )
        self.cfgEaLaunchUriTemplate = ConfigItem.ConfigItem(
            self.config,
            "/EA/LaunchUriTemplate",
            "EA Indirect Launch URI Template",
            defaultValue=DEFAULT_EA_URI_TEMPLATE,
            variableType=ConfigItem.TYPE_STRING,
        )

        # Shared import options
        self.cfgAssignCollections = ConfigItem.ConfigItem(
            self.config,
            "/Import/AssignSteamCollections",
            "Assign Imported Games to Steam Collections",
            defaultValue=True,
            variableType=ConfigItem.TYPE_BOOLEAN,
        )
        self.cfgImportCoverArt = ConfigItem.ConfigItem(
            self.config,
            "/Import/ImportCoverArt",
            "Copy Cached Cover Art to Steam Grid",
            defaultValue=True,
            variableType=ConfigItem.TYPE_BOOLEAN,
        )
        self.cfgUpdateExisting = ConfigItem.ConfigItem(
            self.config,
            "/Import/UpdateExisting",
            "Update Existing Matching Steam Shortcuts",
            defaultValue=False,
            variableType=ConfigItem.TYPE_BOOLEAN,
        )
        self.cfgBackupShortcuts = ConfigItem.ConfigItem(
            self.config,
            "/Import/BackupShortcuts",
            "Backup shortcuts.vdf Before Saving",
            defaultValue=True,
            variableType=ConfigItem.TYPE_BOOLEAN,
        )

        # View filters (bound directly to ExtendedDialogs.ConfigCheckBox)
        self.cfgHideDlc = ConfigItem.ConfigItem(
            self.config,
            "/Filters/HideDlcAndExtras",
            "Hide DLC / Add-ons / Extras",
            defaultValue=True,
            variableType=ConfigItem.TYPE_BOOLEAN,
        )
        self.cfgHideImported = ConfigItem.ConfigItem(
            self.config,
            "/Filters/HideAlreadyImported",
            "Hide Already in Steam",
            defaultValue=False,
            variableType=ConfigItem.TYPE_BOOLEAN,
        )
        self.cfgInstalledOnly = ConfigItem.ConfigItem(
            self.config,
            "/Filters/InstalledOnly",
            "Installed Only",
            defaultValue=False,
            variableType=ConfigItem.TYPE_BOOLEAN,
        )

        # UI state
        self.cfgSelectedStore = ConfigItem.ConfigItem(
            self.config,
            "/UI/SelectedStore",
            "Selected Store",
            defaultValue=STORE_EPIC,
            variableType=ConfigItem.TYPE_STRING,
        )
        self.cfgSplitterPos = ConfigItem.ConfigItem(
            self.config,
            "/UI/SplitterPos",
            "Splitter Position",
            defaultValue=500,
            variableType=ConfigItem.TYPE_INTEGER,
        )

    def _load_custom_ubisoft_game_ids(self) -> Dict[str, str]:
        """Read saved custom Ubisoft numeric game IDs from ConfigFile."""
        raw_map = self.config.ReadArrayWithTags("/UbisoftGameIds")
        result: Dict[str, str] = {}
        for k, v in raw_map.items():
            if v and str(v).strip().isdigit():
                result[k] = str(v).strip()
        return result

    def _save_custom_ubisoft_game_id(self, game: UbisoftGame, numeric_id: str) -> None:
        gid = numeric_id.strip()
        if not gid.isdigit():
            return
        if game.space_id:
            tag = self.config.SafeTag(game.space_id)
            self.config.WriteStringValue(f"/UbisoftGameIds/{tag}", gid)
        norm_title = normalize_title(game.title)
        if norm_title:
            tag = self.config.SafeTag(norm_title)
            self.config.WriteStringValue(f"/UbisoftGameIds/{tag}", gid)

    def _resolve_custom_ubisoft_ids_lookup(self) -> Dict[str, str]:
        """Map both raw SafeTag keys and normalized keys back for scan_ubisoft_library."""
        raw_map = self._load_custom_ubisoft_game_ids()
        return raw_map

    def _restore_window_geometry(self) -> None:
        x = self.config.ReadIntegerValue("/UI/WindowX", default=None, readOnly=True)
        y = self.config.ReadIntegerValue("/UI/WindowY", default=None, readOnly=True)
        w = self.config.ReadIntegerValue("/UI/WindowWidth", default=1280, readOnly=True)
        h = self.config.ReadIntegerValue("/UI/WindowHeight", default=760, readOnly=True)
        maximized = self.config.ReadBooleanValue("/UI/WindowMaximized", default=False, readOnly=True)

        if w and h and w >= 640 and h >= 420:
            self.SetSize(wx.Size(w, h))

        if x is not None and y is not None:
            if wx.Display.GetFromPoint(wx.Point(x + 40, y + 40)) != wx.NOT_FOUND:
                self.SetPosition(wx.Point(x, y))
            else:
                self.Centre()
        else:
            self.Centre()

        if maximized:
            self.Maximize(True)

    def _save_window_geometry(self) -> None:
        is_max = self.IsMaximized()
        self.config.WriteStringValue("/UI/WindowMaximized", str(is_max))
        if not is_max and not self.IsIconized():
            pos = self.GetPosition()
            size = self.GetSize()
            self.config.WriteIntegerValue("/UI/WindowX", pos.x)
            self.config.WriteIntegerValue("/UI/WindowY", pos.y)
            self.config.WriteIntegerValue("/UI/WindowWidth", size.GetWidth())
            self.config.WriteIntegerValue("/UI/WindowHeight", size.GetHeight())

    # ------------------------------------------------------------------
    # Menu & Layout Construction
    # ------------------------------------------------------------------
    def _build_menu_bar(self) -> None:
        menu_bar = wx.MenuBar()

        # File menu
        file_menu = wx.Menu()
        mi_refresh = file_menu.Append(wx.ID_REFRESH, "&Rescan Libraries\tF5", "Rescan Steam and store libraries")
        mi_settings = file_menu.Append(wx.ID_PREFERENCES, "&Configuration...\tCtrl+,", "Open Configuration Dialog")
        file_menu.AppendSeparator()
        mi_open_folder = file_menu.Append(wx.ID_ANY, "Open Steam &Config Folder", "Open Steam userdata config folder")
        mi_restore_bak = file_menu.Append(wx.ID_ANY, "Restore shortcuts.vdf &Backup...", "Restore a previous backup")
        file_menu.AppendSeparator()
        mi_exit = file_menu.Append(wx.ID_EXIT, "E&xit\tAlt+F4", "Exit application")

        # Selection menu
        sel_menu = wx.Menu()
        mi_sel_all = sel_menu.Append(wx.ID_ANY, "Select &All Visible Games\tCtrl+A")
        mi_sel_unimported = sel_menu.Append(wx.ID_ANY, "Select All &Not Yet in Steam")
        mi_sel_installed = sel_menu.Append(wx.ID_ANY, "Select &Installed Only")
        mi_sel_none = sel_menu.Append(wx.ID_ANY, "&Clear Selection\tCtrl+D")
        mi_sel_invert = sel_menu.Append(wx.ID_ANY, "In&vert Visible Selection")

        # Actions menu
        act_menu = wx.Menu()
        mi_import = act_menu.Append(wx.ID_ANY, "&Import Selected Games to Steam\tCtrl+I")
        mi_sync_cols = act_menu.Append(wx.ID_ANY, "&Sync Existing Shortcuts to Steam Collections")
        mi_remove = act_menu.Append(wx.ID_ANY, "&Remove Selected Steam Shortcuts")

        # Help menu
        help_menu = wx.Menu()
        mi_about = help_menu.Append(wx.ID_ABOUT, "&About")

        menu_bar.Append(file_menu, "&File")
        menu_bar.Append(sel_menu, "&Selection")
        menu_bar.Append(act_menu, "&Actions")
        menu_bar.Append(help_menu, "&Help")
        self.SetMenuBar(menu_bar)

        self.Bind(wx.EVT_MENU, lambda e: self.RefreshAll(), mi_refresh)
        self.Bind(wx.EVT_MENU, self.OnOpenSettings, mi_settings)
        self.Bind(wx.EVT_MENU, self.OnOpenSteamConfigFolder, mi_open_folder)
        self.Bind(wx.EVT_MENU, self.OnRestoreBackup, mi_restore_bak)
        self.Bind(wx.EVT_MENU, lambda e: self.Close(), mi_exit)

        self.Bind(wx.EVT_MENU, lambda e: self.SelectAllVisibleStoreGames(), mi_sel_all)
        self.Bind(wx.EVT_MENU, lambda e: self.SelectNotImportedStoreGames(), mi_sel_unimported)
        self.Bind(wx.EVT_MENU, lambda e: self.SelectInstalledStoreGames(), mi_sel_installed)
        self.Bind(wx.EVT_MENU, lambda e: self.ClearStoreSelection(), mi_sel_none)
        self.Bind(wx.EVT_MENU, lambda e: self.InvertStoreSelection(), mi_sel_invert)

        self.Bind(wx.EVT_MENU, self.OnImportSelected, mi_import)
        self.Bind(wx.EVT_MENU, self.OnSyncSteamCollections, mi_sync_cols)
        self.Bind(wx.EVT_MENU, self.OnRemoveSteamShortcuts, mi_remove)
        self.Bind(wx.EVT_MENU, self.OnAbout, mi_about)

    def _build_ui(self) -> None:
        root_panel = wx.Panel(self)
        root_sizer = wx.BoxSizer(wx.VERTICAL)

        # Top control bar
        top_bar = wx.BoxSizer(wx.HORIZONTAL)
        top_bar.Add(
            wx.StaticText(root_panel, label="Steam Account:"),
            0,
            wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            6,
        )
        self.choiceSteamAccount = wx.Choice(root_panel, choices=[])
        self.choiceSteamAccount.SetMinSize((210, -1))
        self.choiceSteamAccount.Bind(wx.EVT_CHOICE, self.OnSteamAccountChanged)
        top_bar.Add(self.choiceSteamAccount, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 14)

        top_bar.Add(
            wx.StaticText(root_panel, label="Store:"),
            0,
            wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            6,
        )
        self.choiceStore = ExtendedDialogs.ConfigChoice(
            self.cfgSelectedStore,
            root_panel,
            choices=STORES,
        )
        self.choiceStore.SetMinSize((150, -1))
        if self.choiceStore.GetSelection() == wx.NOT_FOUND:
            self.choiceStore.SetSelection(0)
        # ExtendedDialogs.ConfigChoice propagates EVT_CHOICE to its parent panel
        root_panel.Bind(wx.EVT_CHOICE, self.OnStoreChanged, self.choiceStore)
        top_bar.Add(self.choiceStore, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 14)

        self.btnRescan = wx.Button(root_panel, label="Rescan Libraries")
        self.btnRescan.Bind(wx.EVT_BUTTON, lambda e: self.RefreshAll())
        top_bar.Add(self.btnRescan, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)

        self.btnSettings = wx.Button(root_panel, label="Configuration...")
        self.btnSettings.Bind(wx.EVT_BUTTON, self.OnOpenSettings)
        top_bar.Add(self.btnSettings, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)

        top_bar.AddStretchSpacer(1)

        self.btnImportTop = wx.Button(root_panel, label="Import Selected to Steam (0)")
        bold_font = self.btnImportTop.GetFont()
        bold_font.SetWeight(wx.FONTWEIGHT_BOLD)
        self.btnImportTop.SetFont(bold_font)
        self.btnImportTop.Bind(wx.EVT_BUTTON, self.OnImportSelected)
        top_bar.Add(self.btnImportTop, 0, wx.ALIGN_CENTER_VERTICAL)

        root_sizer.Add(top_bar, 0, wx.EXPAND | wx.ALL, 8)

        # Steam running warning banner (shown conditionally)
        self.steamWarningPanel = wx.Panel(root_panel)
        self.steamWarningPanel.SetBackgroundColour(wx.Colour(255, 243, 205))
        warn_sizer = wx.BoxSizer(wx.HORIZONTAL)
        self.lblSteamWarning = wx.StaticText(
            self.steamWarningPanel,
            label=(
                "Steam is currently running. Steam reads shortcuts.vdf on startup and may overwrite "
                "external edits when it exits. Close Steam before importing, or restart Steam after."
            ),
        )
        self.lblSteamWarning.SetForegroundColour(wx.Colour(102, 77, 3))
        warn_sizer.Add(self.lblSteamWarning, 1, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 6)
        self.steamWarningPanel.SetSizer(warn_sizer)
        root_sizer.Add(self.steamWarningPanel, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        self.steamWarningPanel.Hide()

        # Main ConfigSplitterWindow (persists sash position automatically via ConfigFile)
        self.splitter = ExtendedDialogs.ConfigSplitterWindow(self.cfgSplitterPos, root_panel)
        self.splitter.SetMinimumPaneSize(280)

        self.steamPanel = self._build_steam_panel(self.splitter)
        self.storePanel = self._build_store_panel(self.splitter)
        self.splitter.SetSubWindowsVerticalSplit(self.steamPanel, self.storePanel)

        root_sizer.Add(self.splitter, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)

        # Progress bar (ExtendedDialogs.ProgressBar) - hidden until an import runs
        self.progressBar = ExtendedDialogs.ProgressBar(root_panel, maxRange=100, useCancelButton=True)
        self.progressBar.ConstructFormat(
            [
                ExtendedDialogs.PROGRESSBAR_CONTEXT,
                f"({ExtendedDialogs.PROGRESSBAR_VALUE}/{ExtendedDialogs.PROGRESSBAR_TOTAL})",
                f"Elapsed: {ExtendedDialogs.PROGRESSBAR_TIME_ELAPSED}",
            ]
        )
        root_sizer.Add(self.progressBar, 0, wx.EXPAND | wx.ALL, 8)
        self.progressBar.Hide()

        root_panel.SetSizer(root_sizer)
        self.rootPanel = root_panel

        # Status bar
        self.CreateStatusBar(2)
        self.SetStatusWidths([-2, -1])
        self.SetStatusText("Ready.", 0)

    def _build_steam_panel(self, parent: wx.Window) -> wx.Panel:
        panel = wx.Panel(parent)
        sizer = wx.BoxSizer(wx.VERTICAL)

        header_row = wx.BoxSizer(wx.HORIZONTAL)
        self.lblSteamHeader = wx.StaticText(panel, label="Current Steam Imported Games (0)")
        hfont = self.lblSteamHeader.GetFont()
        hfont.SetWeight(wx.FONTWEIGHT_BOLD)
        self.lblSteamHeader.SetFont(hfont)
        header_row.Add(self.lblSteamHeader, 1, wx.ALIGN_CENTER_VERTICAL)
        sizer.Add(header_row, 0, wx.EXPAND | wx.BOTTOM, 4)

        search_row = wx.BoxSizer(wx.HORIZONTAL)
        search_row.Add(wx.StaticText(panel, label="Filter:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.txtSteamSearch = wx.SearchCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.txtSteamSearch.ShowCancelButton(True)
        self.txtSteamSearch.SetDescriptiveText("Search Steam shortcuts...")
        self.txtSteamSearch.Bind(wx.EVT_TEXT, lambda e: self.PopulateSteamList())
        self.txtSteamSearch.Bind(wx.EVT_SEARCHCTRL_CANCEL_BTN, self._on_clear_steam_search)
        search_row.Add(self.txtSteamSearch, 1, wx.EXPAND)
        sizer.Add(search_row, 0, wx.EXPAND | wx.BOTTOM, 6)

        self.steamList = wx.ListCtrl(
            panel,
            style=wx.LC_REPORT | wx.LC_HRULES | wx.LC_VRULES,
        )
        self.steamList.InsertColumn(0, "Game Name", width=200)
        self.steamList.InsertColumn(1, "Launch Type", width=125)
        self.steamList.InsertColumn(2, "Tags", width=110)
        self.steamList.InsertColumn(3, "Target / Launch Options", width=260)
        self.steamList.Bind(wx.EVT_LIST_COL_CLICK, self.OnSteamColClick)
        self.steamList.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.OnInspectSteamShortcut)
        sizer.Add(self.steamList, 1, wx.EXPAND | wx.BOTTOM, 6)

        btn_row = wx.BoxSizer(wx.HORIZONTAL)
        self.btnInspectSteam = wx.Button(panel, label="Details...")
        self.btnInspectSteam.Bind(wx.EVT_BUTTON, self.OnInspectSteamShortcut)
        btn_row.Add(self.btnInspectSteam, 0, wx.RIGHT, 6)

        self.btnRemoveSteam = wx.Button(panel, label="Remove Selected")
        self.btnRemoveSteam.Bind(wx.EVT_BUTTON, self.OnRemoveSteamShortcuts)
        btn_row.Add(self.btnRemoveSteam, 0, wx.RIGHT, 6)

        btn_row.AddStretchSpacer(1)

        self.btnSyncCollections = wx.Button(panel, label="Sync Collections")
        self.btnSyncCollections.SetToolTip(
            "Ensure Epic Games, Ubisoft Connect, and EA collections exist in Steam and assign existing shortcuts to them"
        )
        self.btnSyncCollections.Bind(wx.EVT_BUTTON, self.OnSyncSteamCollections)
        btn_row.Add(self.btnSyncCollections, 0, wx.RIGHT, 6)

        self.btnRestoreBackup = wx.Button(panel, label="Restore Backup...")
        self.btnRestoreBackup.Bind(wx.EVT_BUTTON, self.OnRestoreBackup)
        btn_row.Add(self.btnRestoreBackup, 0)

        sizer.Add(btn_row, 0, wx.EXPAND)

        panel.SetSizer(sizer)
        return panel

    def _build_store_panel(self, parent: wx.Window) -> wx.Panel:
        panel = wx.Panel(parent)
        sizer = wx.BoxSizer(wx.VERTICAL)

        header_row = wx.BoxSizer(wx.HORIZONTAL)
        self.lblStoreHeader = wx.StaticText(panel, label="Store Library (0)")
        hfont = self.lblStoreHeader.GetFont()
        hfont.SetWeight(wx.FONTWEIGHT_BOLD)
        self.lblStoreHeader.SetFont(hfont)
        header_row.Add(self.lblStoreHeader, 1, wx.ALIGN_CENTER_VERTICAL)
        sizer.Add(header_row, 0, wx.EXPAND | wx.BOTTOM, 4)

        search_row = wx.BoxSizer(wx.HORIZONTAL)
        search_row.Add(wx.StaticText(panel, label="Filter:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.txtStoreSearch = wx.SearchCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.txtStoreSearch.ShowCancelButton(True)
        self.txtStoreSearch.SetDescriptiveText("Search store library...")
        self.txtStoreSearch.Bind(wx.EVT_TEXT, lambda e: self.PopulateStoreList())
        self.txtStoreSearch.Bind(wx.EVT_SEARCHCTRL_CANCEL_BTN, self._on_clear_store_search)
        search_row.Add(self.txtStoreSearch, 1, wx.EXPAND)
        sizer.Add(search_row, 0, wx.EXPAND | wx.BOTTOM, 6)

        # Persistent filter checkboxes using ExtendedDialogs.ConfigCheckBox
        filter_row = wx.BoxSizer(wx.HORIZONTAL)
        self.chkHideDlc = ExtendedDialogs.ConfigCheckBox(
            self.cfgHideDlc, panel, label="Hide DLC / Extras"
        )
        self.chkHideImported = ExtendedDialogs.ConfigCheckBox(
            self.cfgHideImported, panel, label="Hide Already in Steam"
        )
        self.chkInstalledOnly = ExtendedDialogs.ConfigCheckBox(
            self.cfgInstalledOnly, panel, label="Installed Only"
        )
        filter_row.Add(self.chkHideDlc, 0, wx.RIGHT | wx.ALIGN_CENTER_VERTICAL, 12)
        filter_row.Add(self.chkHideImported, 0, wx.RIGHT | wx.ALIGN_CENTER_VERTICAL, 12)
        filter_row.Add(self.chkInstalledOnly, 0, wx.ALIGN_CENTER_VERTICAL)
        sizer.Add(filter_row, 0, wx.EXPAND | wx.BOTTOM, 6)

        # ExtendedDialogs.ConfigCheckBox propagates EVT_CHECKBOX to its parent panel
        panel.Bind(wx.EVT_CHECKBOX, self.OnStoreFilterCheckbox, self.chkHideDlc)
        panel.Bind(wx.EVT_CHECKBOX, self.OnStoreFilterCheckbox, self.chkHideImported)
        panel.Bind(wx.EVT_CHECKBOX, self.OnStoreFilterCheckbox, self.chkInstalledOnly)

        # Selection helper buttons
        sel_row = wx.BoxSizer(wx.HORIZONTAL)
        btn_all = wx.Button(panel, label="Select All")
        btn_unimp = wx.Button(panel, label="Select Not in Steam")
        btn_inst = wx.Button(panel, label="Select Installed")
        btn_none = wx.Button(panel, label="Select None")
        btn_inv = wx.Button(panel, label="Invert")

        btn_all.Bind(wx.EVT_BUTTON, lambda e: self.SelectAllVisibleStoreGames())
        btn_unimp.Bind(wx.EVT_BUTTON, lambda e: self.SelectNotImportedStoreGames())
        btn_inst.Bind(wx.EVT_BUTTON, lambda e: self.SelectInstalledStoreGames())
        btn_none.Bind(wx.EVT_BUTTON, lambda e: self.ClearStoreSelection())
        btn_inv.Bind(wx.EVT_BUTTON, lambda e: self.InvertStoreSelection())

        for b in (btn_all, btn_unimp, btn_inst, btn_none, btn_inv):
            sel_row.Add(b, 0, wx.RIGHT, 5)
        sizer.Add(sel_row, 0, wx.EXPAND | wx.BOTTOM, 6)

        # Store games ListCtrl with native checkboxes
        self.storeList = wx.ListCtrl(
            panel,
            style=wx.LC_REPORT | wx.LC_HRULES | wx.LC_VRULES,
        )
        self.storeList.EnableCheckBoxes(True)
        self.storeList.InsertColumn(0, "Game Title", width=250)
        self.storeList.InsertColumn(1, "Install State", width=95)
        self.storeList.InsertColumn(2, "Steam Status", width=105)
        self.storeList.InsertColumn(3, "Cover Art", width=70)
        self.storeList.InsertColumn(4, "Indirect Launch URI", width=260)

        self.storeList.Bind(wx.EVT_LIST_ITEM_CHECKED, self.OnStoreItemCheckToggled)
        self.storeList.Bind(wx.EVT_LIST_ITEM_UNCHECKED, self.OnStoreItemCheckToggled)
        self.storeList.Bind(wx.EVT_LIST_COL_CLICK, self.OnStoreColClick)
        self.storeList.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.OnInspectStoreGame)
        self.storeList.Bind(wx.EVT_KEY_DOWN, self.OnStoreListKeyDown)

        sizer.Add(self.storeList, 1, wx.EXPAND | wx.BOTTOM, 6)

        # Bottom action row
        bottom_row = wx.BoxSizer(wx.HORIZONTAL)
        self.btnInspectStore = wx.Button(panel, label="Details...")
        self.btnInspectStore.Bind(wx.EVT_BUTTON, self.OnInspectStoreGame)
        bottom_row.Add(self.btnInspectStore, 0, wx.RIGHT, 6)

        self.btnSetUbisoftId = wx.Button(panel, label="Set Game ID...")
        self.btnSetUbisoftId.Bind(wx.EVT_BUTTON, self.OnSetUbisoftGameId)
        bottom_row.Add(self.btnSetUbisoftId, 0, wx.RIGHT, 8)
        self.btnSetUbisoftId.Hide()

        self.lblSelectedSummary = wx.StaticText(panel, label="Selected for import: 0")
        bottom_row.Add(self.lblSelectedSummary, 1, wx.ALIGN_CENTER_VERTICAL)

        self.btnImportBottom = wx.Button(panel, label="Import Selected into Steam")
        bfont = self.btnImportBottom.GetFont()
        bfont.SetWeight(wx.FONTWEIGHT_BOLD)
        self.btnImportBottom.SetFont(bfont)
        self.btnImportBottom.Bind(wx.EVT_BUTTON, self.OnImportSelected)
        bottom_row.Add(self.btnImportBottom, 0)

        sizer.Add(bottom_row, 0, wx.EXPAND)

        panel.SetSizer(sizer)
        return panel

    # ------------------------------------------------------------------
    # Refresh & Scanning
    # ------------------------------------------------------------------
    def _update_steam_running_banner(self) -> None:
        running = is_steam_running()
        if running and not self.steamWarningPanel.IsShown():
            self.steamWarningPanel.Show()
            self.rootPanel.Layout()
        elif not running and self.steamWarningPanel.IsShown():
            self.steamWarningPanel.Hide()
            self.rootPanel.Layout()

    def _refresh_steam_accounts(self) -> None:
        steam_path = self.cfgSteamPath.ReadStringValue() or ""
        self.steam_accounts = discover_steam_accounts(steam_path)

        saved_id = (self.cfgSteamAccountId.ReadStringValue() or "").strip()
        self.choiceSteamAccount.Clear()

        selected_idx = wx.NOT_FOUND
        for idx, acct in enumerate(self.steam_accounts):
            self.choiceSteamAccount.Append(acct.display_label, acct.account_id)
            if acct.account_id == saved_id:
                selected_idx = idx

        if selected_idx == wx.NOT_FOUND and self.steam_accounts:
            selected_idx = 0
            self.cfgSteamAccountId.WriteStringValue(self.steam_accounts[0].account_id)

        if selected_idx != wx.NOT_FOUND:
            self.choiceSteamAccount.SetSelection(selected_idx)

    def _current_shortcuts_path(self) -> str:
        steam_path = (self.cfgSteamPath.ReadStringValue() or "").strip()
        acct_id = (self.cfgSteamAccountId.ReadStringValue() or "").strip()
        return get_shortcuts_path(steam_path, acct_id)

    def _current_grid_dir(self) -> str:
        steam_path = (self.cfgSteamPath.ReadStringValue() or "").strip()
        acct_id = (self.cfgSteamAccountId.ReadStringValue() or "").strip()
        return get_grid_dir(steam_path, acct_id)

    def _sync_store_ui_chrome(self) -> None:
        store = self.active_store
        self.SetTitle(f"{APP_TITLE} ({store} -> Steam)")
        self.txtStoreSearch.SetDescriptiveText(f"Search {store} library...")
        self.storeList.SetColumnWidth(0, self.storeList.GetColumnWidth(0))
        if self._is_ubisoft():
            if not self.btnSetUbisoftId.IsShown():
                self.btnSetUbisoftId.Show()
                self.storePanel.Layout()
        else:
            if self.btnSetUbisoftId.IsShown():
                self.btnSetUbisoftId.Hide()
                self.storePanel.Layout()

    def RefreshAll(self) -> None:
        wx.BeginBusyCursor()
        try:
            self._sync_store_ui_chrome()
            self._update_steam_running_banner()
            self._refresh_steam_accounts()

            shortcuts_path = self._current_shortcuts_path()
            self.SetStatusText(shortcuts_path or "No Steam account selected", 1)

            try:
                self.steam_shortcuts = load_shortcuts(shortcuts_path)
            except Exception as exc:
                self.steam_shortcuts = []
                wx.MessageBox(
                    f"Failed to read Steam shortcuts file:\n{shortcuts_path}\n\n{exc}",
                    "Error Reading shortcuts.vdf",
                    wx.OK | wx.ICON_ERROR,
                    self,
                )

            if self._is_ubisoft():
                ubi_data_dir = (self.cfgUbisoftDataDir.ReadStringValue() or "").strip()
                ubi_shortcuts_dir = (self.cfgUbisoftShortcutsDir.ReadStringValue() or "").strip()
                ubi_exe = (self.cfgUbisoftLauncherExe.ReadStringValue() or "").strip()
                ubi_install_dir = os.path.dirname(ubi_exe) if ubi_exe else detect_ubisoft_install_dir()
                custom_ids = self._resolve_custom_ubisoft_ids_lookup()
                games = scan_ubisoft_library(
                    ubisoft_data_dir=ubi_data_dir,
                    ubisoft_install_dir=ubi_install_dir,
                    shortcuts_dir=ubi_shortcuts_dir,
                    custom_game_ids=custom_ids,
                )
                # Also check SafeTag keys for any games still missing a numeric game_id
                if custom_ids:
                    for g in games:
                        if not g.game_id:
                            cand = ""
                            if g.space_id:
                                cand = custom_ids.get(self.config.SafeTag(g.space_id), "")
                            if not cand:
                                norm_t = normalize_title(g.title)
                                if norm_t:
                                    cand = custom_ids.get(self.config.SafeTag(norm_t), "")
                            if cand and cand.isdigit():
                                g.game_id = cand
                self.store_games = list(games)
            elif self._is_ea():
                ea_data_dir = (self.cfgEaDataDir.ReadStringValue() or "").strip()
                ea_games_dir = (self.cfgEaGamesDir.ReadStringValue() or "").strip()
                ea_shortcuts_dir = (self.cfgEaShortcutsDir.ReadStringValue() or "").strip()
                self.store_games = list(
                    scan_ea_library(
                        ea_data_dir=ea_data_dir,
                        ea_games_dir=ea_games_dir,
                        shortcuts_dir=ea_shortcuts_dir,
                    )
                )
            else:
                eglv2_dir = (self.cfgEpicDataDir.ReadStringValue() or "").strip()
                legacy_dir = (self.cfgEpicLegacyDir.ReadStringValue() or "").strip()
                self.store_games = list(
                    scan_epic_library(eglv2_dir=eglv2_dir, legacy_manifests_dir=legacy_dir)
                )

            valid_keys = {g.relationship_id for g in self.store_games}
            self.checked_store_keys.intersection_update(valid_keys)

            self._rebuild_match_map()
            self.PopulateSteamList()
            self.PopulateStoreList()

            base_games = sum(1 for g in self.store_games if not g.is_dlc_or_extra)
            installed_count = sum(1 for g in self.store_games if g.is_installed and not g.is_dlc_or_extra)
            in_steam_count = sum(
                1 for g in self.store_games if not g.is_dlc_or_extra and g.relationship_id in self.store_match_map
            )
            self.SetStatusText(
                f"Loaded {len(self.steam_shortcuts)} Steam shortcuts | "
                f"{base_games} {self.active_store} games ({installed_count} installed, "
                f"{in_steam_count} already in Steam, {len(self.store_games) - base_games} DLC/extras).",
                0,
            )
        finally:
            if wx.IsBusy():
                wx.EndBusyCursor()

    def _rebuild_match_map(self) -> None:
        self.store_match_map = {}
        for g in self.store_games:
            if isinstance(g, UbisoftGame):
                match = find_matching_ubisoft_shortcut(g, self.steam_shortcuts)
            elif isinstance(g, EAGame):
                match = find_matching_ea_shortcut(g, self.steam_shortcuts)
            else:
                match = find_matching_steam_shortcut(g, self.steam_shortcuts)
            if match is not None:
                self.store_match_map[g.relationship_id] = match

    def _format_game_uri(self, game: StoreGame) -> str:
        if isinstance(game, UbisoftGame):
            tpl = (self.cfgUbisoftLaunchUriTemplate.ReadStringValue() or "").strip()
            return game.build_launch_uri(template=tpl)
        if isinstance(game, EAGame):
            tpl = (self.cfgEaLaunchUriTemplate.ReadStringValue() or "").strip()
            return game.build_launch_uri(template=tpl)
        silent = self.cfgSilentLaunch.ReadBooleanValue()
        tpl = (self.cfgLaunchUriTemplate.ReadStringValue() or "").strip()
        return game.build_launch_uri(silent=silent, template=tpl)

    # ------------------------------------------------------------------
    # Steam List Population & Sorting
    # ------------------------------------------------------------------
    def PopulateSteamList(self) -> None:
        query = self.txtSteamSearch.GetValue().strip().lower()
        indices: List[int] = []
        for idx, sc in enumerate(self.steam_shortcuts):
            if query:
                haystack = f"{sc.appname} {sc.launch_type} {' '.join(sc.tags)} {sc.exe} {sc.launch_options}".lower()
                if query not in haystack:
                    continue
            indices.append(idx)

        def sort_key(i: int):
            sc = self.steam_shortcuts[i]
            if self.steam_sort_col == 0:
                return sc.appname.lower()
            if self.steam_sort_col == 1:
                return (sc.launch_type.lower(), sc.appname.lower())
            if self.steam_sort_col == 2:
                return (", ".join(sc.tags).lower(), sc.appname.lower())
            return ((sc.launch_options or sc.exe).lower(), sc.appname.lower())

        indices.sort(key=sort_key, reverse=not self.steam_sort_asc)
        self.filtered_steam_indices = indices

        self.steamList.Freeze()
        try:
            self.steamList.DeleteAllItems()
            for row, sc_idx in enumerate(indices):
                sc = self.steam_shortcuts[sc_idx]
                item_idx = self.steamList.InsertItem(row, sc.appname)
                self.steamList.SetItem(item_idx, 1, sc.launch_type)
                self.steamList.SetItem(item_idx, 2, ", ".join(sc.tags))
                target_preview = sc.launch_options if sc.launch_options else sc.exe
                self.steamList.SetItem(item_idx, 3, target_preview)
                self.steamList.SetItemData(item_idx, sc_idx)
        finally:
            self.steamList.Thaw()

        total = len(self.steam_shortcuts)
        shown = len(indices)
        if shown == total:
            self.lblSteamHeader.SetLabel(f"Current Steam Imported Games ({total})")
        else:
            self.lblSteamHeader.SetLabel(f"Current Steam Imported Games ({shown} / {total})")

    def OnSteamColClick(self, event: wx.ListEvent) -> None:
        col = event.GetColumn()
        if col == self.steam_sort_col:
            self.steam_sort_asc = not self.steam_sort_asc
        else:
            self.steam_sort_col = col
            self.steam_sort_asc = True
        self.PopulateSteamList()

    def _on_clear_steam_search(self, event: wx.CommandEvent) -> None:
        self.txtSteamSearch.SetValue("")
        self.PopulateSteamList()

    # ------------------------------------------------------------------
    # Store List Population, Filtering, Sorting & Selection
    # ------------------------------------------------------------------
    def PopulateStoreList(self) -> None:
        query = self.txtStoreSearch.GetValue().strip().lower()
        hide_dlc = self.cfgHideDlc.ReadBooleanValue()
        hide_imported = self.cfgHideImported.ReadBooleanValue()
        installed_only = self.cfgInstalledOnly.ReadBooleanValue()

        filtered: List[StoreGame] = []
        for g in self.store_games:
            if hide_dlc and g.is_dlc_or_extra:
                continue
            in_steam = g.relationship_id in self.store_match_map
            if hide_imported and in_steam:
                continue
            if installed_only and not g.is_installed:
                continue
            if query:
                if isinstance(g, EpicGame):
                    extra = g.app_name
                elif isinstance(g, UbisoftGame):
                    extra = f"{g.game_id} {g.space_id} {g.source}"
                else:
                    extra = f"{g.offer_id} {g.content_id} {g.source}"
                haystack = f"{g.title} {extra} {' '.join(g.categories)}".lower()
                if query not in haystack:
                    continue
            filtered.append(g)

        def _has_art(g: StoreGame) -> bool:
            if isinstance(g, EAGame):
                return bool(g.portrait_image or g.wide_image or g.hero_image or g.logo_image)
            return bool(g.portrait_image or g.wide_image)

        def sort_key(g: StoreGame):
            in_steam = g.relationship_id in self.store_match_map
            if self.store_sort_col == 0:
                return g.title.lower()
            if self.store_sort_col == 1:
                return (0 if g.is_installed else 1, g.title.lower())
            if self.store_sort_col == 2:
                return (0 if in_steam else 1, g.title.lower())
            if self.store_sort_col == 3:
                return (0 if _has_art(g) else 1, g.title.lower())
            return (self._format_game_uri(g).lower(), g.title.lower())

        filtered.sort(key=sort_key, reverse=not self.store_sort_asc)
        self.filtered_store_games = filtered

        muted_colour = wx.Colour(110, 110, 110)

        self._populating_store_list = True
        self.storeList.Freeze()
        try:
            self.storeList.DeleteAllItems()
            for row, g in enumerate(filtered):
                in_steam = g.relationship_id in self.store_match_map
                install_label = "Installed" if g.is_installed else "On-Demand"
                steam_label = "In Steam" if in_steam else "Not Imported"
                art_label = "Yes" if _has_art(g) else "No"
                uri = self._format_game_uri(g)
                if not uri and isinstance(g, UbisoftGame):
                    uri = "(Numeric Game ID needed)"
                elif not uri and isinstance(g, EAGame):
                    uri = "(Offer ID unavailable — Direct only)"

                item_idx = self.storeList.InsertItem(row, g.title)
                self.storeList.SetItem(item_idx, 1, install_label)
                self.storeList.SetItem(item_idx, 2, steam_label)
                self.storeList.SetItem(item_idx, 3, art_label)
                self.storeList.SetItem(item_idx, 4, uri)
                self.storeList.SetItemData(item_idx, row)

                if g.relationship_id in self.checked_store_keys:
                    self.storeList.CheckItem(item_idx, True)

                if in_steam:
                    self.storeList.SetItemTextColour(item_idx, muted_colour)
        finally:
            self.storeList.Thaw()
            self._populating_store_list = False

        self._update_store_selection_labels()

    def _update_store_selection_labels(self) -> None:
        total = len(self.store_games)
        shown = len(self.filtered_store_games)
        selected_count = len(self.checked_store_keys)
        visible_selected = sum(
            1 for g in self.filtered_store_games if g.relationship_id in self.checked_store_keys
        )

        self.lblStoreHeader.SetLabel(
            f"{self.active_store} Library ({shown} shown / {total} total | {selected_count} selected)"
        )
        if selected_count == visible_selected:
            self.lblSelectedSummary.SetLabel(f"Selected for import: {selected_count}")
        else:
            self.lblSelectedSummary.SetLabel(
                f"Selected for import: {selected_count} ({visible_selected} visible)"
            )
        self.btnImportTop.SetLabel(f"Import Selected to Steam ({selected_count})")
        self.btnImportBottom.SetLabel(f"Import Selected into Steam ({selected_count})")
        self.btnImportTop.Enable(selected_count > 0)
        self.btnImportBottom.Enable(selected_count > 0)

    def OnStoreFilterCheckbox(self, event: wx.CommandEvent) -> None:
        self.PopulateStoreList()

    def OnStoreColClick(self, event: wx.ListEvent) -> None:
        col = event.GetColumn()
        if col == self.store_sort_col:
            self.store_sort_asc = not self.store_sort_asc
        else:
            self.store_sort_col = col
            self.store_sort_asc = True
        self.PopulateStoreList()

    def _on_clear_store_search(self, event: wx.CommandEvent) -> None:
        self.txtStoreSearch.SetValue("")
        self.PopulateStoreList()

    def OnStoreItemCheckToggled(self, event: wx.ListEvent) -> None:
        if self._populating_store_list:
            return
        idx = event.GetIndex()
        if 0 <= idx < len(self.filtered_store_games):
            key = self.filtered_store_games[idx].relationship_id
            if self.storeList.IsItemChecked(idx):
                self.checked_store_keys.add(key)
            else:
                self.checked_store_keys.discard(key)
            self._update_store_selection_labels()

    def OnStoreListKeyDown(self, event: wx.KeyEvent) -> None:
        if event.GetKeyCode() == wx.WXK_SPACE:
            selected_rows = []
            idx = self.storeList.GetFirstSelected()
            while idx != -1:
                selected_rows.append(idx)
                idx = self.storeList.GetNextSelected(idx)

            if len(selected_rows) > 1:
                any_unchecked = any(not self.storeList.IsItemChecked(r) for r in selected_rows)
                self._populating_store_list = True
                try:
                    for r in selected_rows:
                        self.storeList.CheckItem(r, any_unchecked)
                        key = self.filtered_store_games[r].relationship_id
                        if any_unchecked:
                            self.checked_store_keys.add(key)
                        else:
                            self.checked_store_keys.discard(key)
                finally:
                    self._populating_store_list = False
                self._update_store_selection_labels()
                return
        event.Skip()

    def SelectAllVisibleStoreGames(self) -> None:
        self._populating_store_list = True
        try:
            for row, g in enumerate(self.filtered_store_games):
                self.checked_store_keys.add(g.relationship_id)
                self.storeList.CheckItem(row, True)
        finally:
            self._populating_store_list = False
        self._update_store_selection_labels()

    def SelectNotImportedStoreGames(self) -> None:
        self._populating_store_list = True
        try:
            for row, g in enumerate(self.filtered_store_games):
                should_check = g.relationship_id not in self.store_match_map
                if should_check:
                    self.checked_store_keys.add(g.relationship_id)
                else:
                    self.checked_store_keys.discard(g.relationship_id)
                self.storeList.CheckItem(row, should_check)
        finally:
            self._populating_store_list = False
        self._update_store_selection_labels()

    def SelectInstalledStoreGames(self) -> None:
        self._populating_store_list = True
        try:
            for row, g in enumerate(self.filtered_store_games):
                should_check = g.is_installed
                if should_check:
                    self.checked_store_keys.add(g.relationship_id)
                else:
                    self.checked_store_keys.discard(g.relationship_id)
                self.storeList.CheckItem(row, should_check)
        finally:
            self._populating_store_list = False
        self._update_store_selection_labels()

    def ClearStoreSelection(self) -> None:
        self.checked_store_keys.clear()
        self._populating_store_list = True
        try:
            for row in range(self.storeList.GetItemCount()):
                self.storeList.CheckItem(row, False)
        finally:
            self._populating_store_list = False
        self._update_store_selection_labels()

    def InvertStoreSelection(self) -> None:
        self._populating_store_list = True
        try:
            for row, g in enumerate(self.filtered_store_games):
                if g.relationship_id in self.checked_store_keys:
                    self.checked_store_keys.discard(g.relationship_id)
                    self.storeList.CheckItem(row, False)
                else:
                    self.checked_store_keys.add(g.relationship_id)
                    self.storeList.CheckItem(row, True)
        finally:
            self._populating_store_list = False
        self._update_store_selection_labels()

    def OnSetUbisoftGameId(self, event: wx.CommandEvent) -> None:
        if not self._is_ubisoft():
            return
        row = self.storeList.GetFirstSelected()
        if row == -1 or row >= len(self.filtered_store_games):
            wx.MessageBox(
                "Select a Ubisoft Connect game in the list first.",
                "No Game Selected",
                wx.OK | wx.ICON_INFORMATION,
                self,
            )
            return
        g = self.filtered_store_games[row]
        if not isinstance(g, UbisoftGame):
            return
        val = wx.GetTextFromUser(
            f"Enter the numeric Ubisoft / Uplay Game ID for '{g.title}'\n"
            "(used for uplay://launch/<GameID>/0 — can be found in a Ubisoft desktop shortcut "
            "or your Ubisoft savegames folder):",
            "Set Ubisoft Game ID",
            default_value=g.game_id,
            parent=self,
        ).strip()
        if not val:
            return
        if not val.isdigit():
            wx.MessageBox(
                "Ubisoft Game ID must be numeric (e.g. 1803).",
                "Invalid Game ID",
                wx.OK | wx.ICON_ERROR,
                self,
            )
            return
        old_key = g.relationship_id
        was_checked = old_key in self.checked_store_keys
        g.game_id = val
        self._save_custom_ubisoft_game_id(g, val)
        if was_checked:
            self.checked_store_keys.discard(old_key)
            self.checked_store_keys.add(g.relationship_id)
        self._rebuild_match_map()
        self.PopulateStoreList()

    # ------------------------------------------------------------------
    # Import / Remove / Restore / Inspect Actions
    # ------------------------------------------------------------------
    def _warn_if_steam_running(self) -> bool:
        """Returns True if it is OK to proceed, False if user cancelled."""
        self._update_steam_running_banner()
        if not is_steam_running():
            return True
        res = wx.MessageBox(
            "Steam is currently running.\n\n"
            "If Steam is open when shortcuts.vdf is modified, Steam will not show the new "
            "shortcuts until restarted—and may overwrite shortcuts.vdf when it closes.\n\n"
            "It is recommended to exit Steam first. Proceed anyway?",
            "Steam Is Currently Running",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
            self,
        )
        return res == wx.YES

    def OnImportSelected(self, event: wx.CommandEvent) -> None:
        store_name = self.active_store
        is_ubisoft = self._is_ubisoft()
        is_ea = self._is_ea()

        selected_games = [g for g in self.store_games if g.relationship_id in self.checked_store_keys]
        if not selected_games:
            wx.MessageBox(
                f"Please check one or more {store_name} games to import.",
                "No Games Selected",
                wx.OK | wx.ICON_INFORMATION,
                self,
            )
            return

        shortcuts_path = self._current_shortcuts_path()
        if not shortcuts_path:
            wx.MessageBox(
                "Steam installation path or Steam Account ID is not configured.\n\n"
                "Please configure them in Configuration.",
                "Steam Not Configured",
                wx.OK | wx.ICON_ERROR,
                self,
            )
            self.OnOpenSettings(None)
            return

        if not self._warn_if_steam_running():
            return

        installed_with_exe = sum(1 for g in selected_games if g.full_exe_path)
        uninstalled_count = len(selected_games) - installed_with_exe

        mode_dlg = ImportModeDialog(
            self,
            store_name=store_name,
            total_selected=len(selected_games),
            installed_with_exe=installed_with_exe,
            default_mode=IMPORT_MODE_DIRECT,
        )
        try:
            if mode_dlg.ShowModal() != wx.ID_OK:
                return
            import_mode = mode_dlg.GetSelectedMode()
            fallback_to_indirect = mode_dlg.GetFallbackToIndirect()
        finally:
            mode_dlg.Destroy()

        if is_ubisoft:
            launcher_exe = (self.cfgUbisoftLauncherExe.ReadStringValue() or "").strip()
            launcher_label = "UbisoftConnect.exe"
            stream_script = (self.cfgUbisoftStreamScript.ReadStringValue() or "").strip()
            stream_script_label = "UbisoftGameLauncher.py"
            steam_tag = (self.cfgUbisoftSteamTag.ReadStringValue() or "").strip()
            store_short = "Ubisoft"
        elif is_ea:
            launcher_exe = (self.cfgEaLauncherExe.ReadStringValue() or "").strip()
            launcher_label = "EALauncher.exe"
            stream_script = (self.cfgEaStreamScript.ReadStringValue() or "").strip()
            stream_script_label = "EAGameLauncher.py"
            steam_tag = (self.cfgEaSteamTag.ReadStringValue() or "").strip()
            store_short = "EA"
        else:
            launcher_exe = (self.cfgEpicLauncherExe.ReadStringValue() or "").strip()
            launcher_label = "EpicGamesLauncher.exe"
            stream_script = (self.cfgStreamLauncherScript.ReadStringValue() or "").strip()
            stream_script_label = "EpicGameLauncher.py"
            steam_tag = (self.cfgSteamTag.ReadStringValue() or "").strip()
            store_short = "Epic"

        needs_launcher_exe = (
            import_mode in (IMPORT_MODE_INDIRECT, IMPORT_MODE_STREAM)
            or (import_mode == IMPORT_MODE_DIRECT and fallback_to_indirect and uninstalled_count > 0)
        )
        if needs_launcher_exe and (not launcher_exe or not os.path.isfile(launcher_exe)):
            wx.MessageBox(
                f"{store_name} launcher executable not found:\n{launcher_exe or '(not configured)'}\n\n"
                f"Please set the path to {launcher_label} in Configuration.",
                "Store Launcher Not Found",
                wx.OK | wx.ICON_ERROR,
                self,
            )
            self.OnOpenSettings(None)
            return

        python_exe = (self.cfgPythonExe.ReadStringValue() or "").strip()
        if import_mode == IMPORT_MODE_STREAM:
            if not python_exe or not os.path.isfile(python_exe):
                wx.MessageBox(
                    f"Python executable for streaming not found:\n{python_exe or '(not configured)'}\n\n"
                    "Please set Python Executable (for Streaming) in Configuration.",
                    "Python Executable Not Found",
                    wx.OK | wx.ICON_ERROR,
                    self,
                )
                self.OnOpenSettings(None)
                return
            if not stream_script or not os.path.isfile(stream_script):
                wx.MessageBox(
                    f"{stream_script_label} script not found:\n{stream_script or '(not configured)'}\n\n"
                    f"Please set {stream_script_label} Script in Configuration.",
                    "Stream Launcher Script Not Found",
                    wx.OK | wx.ICON_ERROR,
                    self,
                )
                self.OnOpenSettings(None)
                return

        if import_mode == IMPORT_MODE_DIRECT and installed_with_exe == 0 and not fallback_to_indirect:
            wx.MessageBox(
                "None of the selected games have a local executable installed on disk.\n\n"
                "Install the game(s) first, enable 'Fall back to Indirect launch', or choose "
                "Indirect / Stream mode.",
                "No Installed Executables Found",
                wx.OK | wx.ICON_INFORMATION,
                self,
            )
            return

        # For Ubisoft games needing an indirect URI without a numeric Game ID, offer to enter IDs now
        if is_ubisoft and needs_launcher_exe:
            for g in selected_games:
                if not isinstance(g, UbisoftGame):
                    continue
                needs_uri_for_game = (
                    import_mode in (IMPORT_MODE_INDIRECT, IMPORT_MODE_STREAM)
                    or (import_mode == IMPORT_MODE_DIRECT and not g.full_exe_path and fallback_to_indirect)
                )
                if needs_uri_for_game and not g.has_numeric_id:
                    entered = wx.GetTextFromUser(
                        f"'{g.title}' was discovered from Ubisoft Connect's cache without a numeric Game ID.\n"
                        "Ubisoft's uplay://launch/<GameID>/0 protocol requires the numeric ID.\n\n"
                        "Enter the numeric Game ID (or leave blank to skip this game):",
                        f"Ubisoft Game ID Needed: {g.title}",
                        default_value="",
                        parent=self,
                    ).strip()
                    if entered.isdigit():
                        old_key = g.relationship_id
                        g.game_id = entered
                        self._save_custom_ubisoft_game_id(g, entered)
                        if old_key in self.checked_store_keys:
                            self.checked_store_keys.discard(old_key)
                            self.checked_store_keys.add(g.relationship_id)

        update_existing = self.cfgUpdateExisting.ReadBooleanValue()
        assign_collections = self.cfgAssignCollections.ReadBooleanValue()
        import_art = self.cfgImportCoverArt.ReadBooleanValue()
        do_backup = self.cfgBackupShortcuts.ReadBooleanValue()
        eglv2_dir = (self.cfgEpicDataDir.ReadStringValue() or "").strip()
        legacy_dir = (self.cfgEpicLegacyDir.ReadStringValue() or "").strip()

        new_count = sum(1 for g in selected_games if g.relationship_id not in self.store_match_map)
        existing_count = len(selected_games) - new_count

        mode_label_map = {
            IMPORT_MODE_INDIRECT: f"{store_short} (Indirect) via {os.path.basename(launcher_exe) if launcher_exe else launcher_label}",
            IMPORT_MODE_DIRECT: f"{store_short} (Direct) via each game's executable",
            IMPORT_MODE_STREAM: f"{store_short} (Launcher) via {os.path.basename(python_exe)} -> {os.path.basename(stream_script)}",
        }
        mode_short_map = {
            IMPORT_MODE_INDIRECT: f"{store_short} (Indirect)",
            IMPORT_MODE_DIRECT: f"{store_short} (Direct)",
            IMPORT_MODE_STREAM: f"{store_short} (Launcher)",
        }
        existing_action = f"update to {mode_short_map[import_mode]}" if update_existing else "skip"

        confirm_lines = [
            f"Import {len(selected_games)} selected {store_name} game(s) into Steam?\n",
            f"  Launch Mode: {mode_label_map[import_mode]}",
            f"  New shortcuts to add: {new_count}",
            f"  Already in Steam (will {existing_action}): {existing_count}",
        ]
        if import_mode == IMPORT_MODE_DIRECT and uninstalled_count > 0:
            uninst_action = (
                f"fall back to {store_short} (Indirect)"
                if fallback_to_indirect
                else "skip (no local executable)"
            )
            confirm_lines.append(f"  Uninstalled games ({uninstalled_count}): will {uninst_action}")
        if needs_launcher_exe:
            confirm_lines.append(f"  Store Launcher Exe: {launcher_exe}")
        confirm_lines.extend(
            [
                f"  Steam Collection / Tag: {steam_tag or '(none)'}"
                + (" (create/assign in Steam)" if (assign_collections and steam_tag) else ""),
                f"  Copy cached cover art to Steam grid: {'Yes' if import_art else 'No'}",
                f"  Target file: {shortcuts_path}",
            ]
        )
        if wx.MessageBox("\n".join(confirm_lines), "Confirm Import", wx.YES_NO | wx.ICON_QUESTION, self) != wx.YES:
            return

        launcher_start_dir = os.path.dirname(launcher_exe) if launcher_exe else ""
        if launcher_start_dir and not launcher_start_dir.endswith(os.sep):
            launcher_start_dir += os.sep
        stream_start_dir = os.path.dirname(stream_script) if stream_script else ""
        if stream_start_dir and not stream_start_dir.endswith(os.sep):
            stream_start_dir += os.sep
        grid_dir = self._current_grid_dir()

        try:
            shortcuts = load_shortcuts(shortcuts_path)
        except Exception as exc:
            wx.MessageBox(
                f"Failed to read {shortcuts_path}:\n{exc}",
                "Read Error",
                wx.OK | wx.ICON_ERROR,
                self,
            )
            return

        added = 0
        updated = 0
        skipped = 0
        skipped_no_exe = 0
        skipped_no_id = 0
        fallback_indirect_count = 0
        art_copied = 0
        imported_appids: List[int] = []
        cancelled = False

        self.progressBar.SetRange(max(len(selected_games), 1))
        self.progressBar.SetContext(f"Importing {store_name} games...")
        self.progressBar.SetFinishText("Import complete")
        self.progressBar.Show()
        self.rootPanel.Layout()
        self.progressBar.Start()

        try:
            for idx, game in enumerate(selected_games, start=1):
                if self.progressBar.IsCancelled():
                    cancelled = True
                    break

                self.progressBar.SetContext(f"Importing: {game.title}")
                launch_uri = self._format_game_uri(game)

                if import_mode == IMPORT_MODE_DIRECT:
                    if game.full_exe_path:
                        target_exe = game.full_exe_path
                        target_start_dir = os.path.dirname(game.full_exe_path)
                        if target_start_dir and not target_start_dir.endswith(os.sep):
                            target_start_dir += os.sep
                        launch_options = game.launch_command
                        icon_path = game.full_exe_path
                    elif fallback_to_indirect:
                        if not launch_uri:
                            skipped_no_id += 1
                            self.progressBar.SetValue(idx, checkDelta=False)
                            continue
                        target_exe = launcher_exe
                        target_start_dir = launcher_start_dir
                        launch_options = launch_uri
                        icon_path = game.best_icon_path
                        fallback_indirect_count += 1
                    else:
                        skipped_no_exe += 1
                        self.progressBar.SetValue(idx, checkDelta=False)
                        continue
                elif import_mode == IMPORT_MODE_STREAM:
                    if not launch_uri:
                        skipped_no_id += 1
                        self.progressBar.SetValue(idx, checkDelta=False)
                        continue
                    target_exe = python_exe
                    target_start_dir = stream_start_dir
                    if isinstance(game, UbisoftGame):
                        launch_options = build_ubisoft_stream_launch_options(
                            launcher_script=stream_script,
                            ubisoft_launcher_exe=launcher_exe,
                            game=game,
                            launch_uri=launch_uri,
                        )
                    elif isinstance(game, EAGame):
                        launch_options = build_ea_stream_launch_options(
                            launcher_script=stream_script,
                            ea_launcher_exe=launcher_exe,
                            game=game,
                            launch_uri=launch_uri,
                        )
                    else:
                        launch_options = build_stream_launch_options(
                            launcher_script=stream_script,
                            epic_launcher_exe=launcher_exe,
                            game=game,
                            launch_uri=launch_uri,
                            epic_data_dir=eglv2_dir,
                            legacy_manifests_dir=legacy_dir,
                        )
                    icon_path = game.best_icon_path
                else:
                    # IMPORT_MODE_INDIRECT
                    if not launch_uri:
                        skipped_no_id += 1
                        self.progressBar.SetValue(idx, checkDelta=False)
                        continue
                    target_exe = launcher_exe
                    target_start_dir = launcher_start_dir
                    launch_options = launch_uri
                    icon_path = game.best_icon_path

                if isinstance(game, UbisoftGame):
                    match = find_matching_ubisoft_shortcut(game, shortcuts)
                elif isinstance(game, EAGame):
                    match = find_matching_ea_shortcut(game, shortcuts)
                else:
                    match = find_matching_steam_shortcut(game, shortcuts)

                hero_img = game.hero_image if isinstance(game, EAGame) else ""
                logo_img = game.logo_image if isinstance(game, EAGame) else ""

                if match is not None:
                    if not update_existing:
                        skipped += 1
                    else:
                        _, sc = match
                        sc.set_str("appname", game.title)
                        sc.set_str("exe", quote_steam_path(target_exe))
                        sc.set_str("StartDir", quote_steam_path(target_start_dir))
                        sc.set_str("LaunchOptions", launch_options)
                        if icon_path:
                            sc.set_str("icon", icon_path)
                        if steam_tag:
                            tags = sc.tags
                            if steam_tag not in tags:
                                tags.append(steam_tag)
                                sc.set_tags(tags)
                        if import_art:
                            copied = copy_steam_grid_art(
                                grid_dir,
                                sc.unsigned_appid,
                                portrait_image_path=game.portrait_image,
                                wide_image_path=game.wide_image,
                                hero_image_path=hero_img,
                                logo_image_path=logo_img,
                                overwrite=False,
                            )
                            art_copied += len(copied)
                        updated += 1
                        imported_appids.append(sc.unsigned_appid)
                        self.checked_store_keys.discard(game.relationship_id)
                else:
                    sc = create_steam_shortcut(
                        appname=game.title,
                        exe=target_exe,
                        start_dir=target_start_dir,
                        launch_options=launch_options,
                        icon=icon_path,
                        tags=[steam_tag] if steam_tag else [],
                        index_key=str(len(shortcuts)),
                    )
                    shortcuts.append(sc)
                    if import_art:
                        copied = copy_steam_grid_art(
                            grid_dir,
                            sc.unsigned_appid,
                            portrait_image_path=game.portrait_image,
                            wide_image_path=game.wide_image,
                            hero_image_path=hero_img,
                            logo_image_path=logo_img,
                            overwrite=False,
                        )
                        art_copied += len(copied)
                    added += 1
                    imported_appids.append(sc.unsigned_appid)
                    self.checked_store_keys.discard(game.relationship_id)

                self.progressBar.SetValue(idx, checkDelta=False)
        finally:
            self.progressBar.Hide()
            self.rootPanel.Layout()

        if cancelled and (added == 0 and updated == 0):
            self.SetStatusText("Import cancelled. No changes were written.", 0)
            return

        if added == 0 and updated == 0:
            reason_parts = []
            if skipped:
                reason_parts.append(f"{skipped} already in Steam")
            if skipped_no_exe:
                reason_parts.append(f"{skipped_no_exe} uninstalled with no local executable")
            if skipped_no_id:
                reason_parts.append(f"{skipped_no_id} missing numeric Ubisoft Game ID")
            reason_text = ", ".join(reason_parts) or "no eligible games"
            wx.MessageBox(
                f"No changes needed ({reason_text}).\n\n"
                "Tip: Enable 'Update Existing Matching Steam Shortcuts' in Configuration if you want "
                "to switch existing Steam shortcuts to another launch mode.",
                "Nothing to Import",
                wx.OK | wx.ICON_INFORMATION,
                self,
            )
            return

        try:
            backup_path = save_shortcuts(shortcuts_path, shortcuts, create_backup=do_backup)
        except Exception as exc:
            wx.MessageBox(
                f"Failed to save Steam shortcuts:\n{shortcuts_path}\n\n{exc}",
                "Save Error",
                wx.OK | wx.ICON_ERROR,
                self,
            )
            return

        collection_status = ""
        if assign_collections and steam_tag and imported_appids:
            steam_path = (self.cfgSteamPath.ReadStringValue() or "").strip()
            acct_id = (self.cfgSteamAccountId.ReadStringValue() or "").strip()
            try:
                _, col_created, _ = add_appids_to_steam_collection(
                    steam_path=steam_path,
                    account_id=acct_id,
                    collection_name=steam_tag,
                    unsigned_appids=imported_appids,
                    create_backup=do_backup,
                )
                verb = "created and assigned" if col_created else "assigned"
                collection_status = f"Steam Collection '{steam_tag}': {verb} {len(imported_appids)} game(s)"
            except Exception as exc:
                collection_status = f"Warning: failed to update Steam collection '{steam_tag}': {exc}"

        self.RefreshAll()

        summary_lines = [
            f"Store: {store_name}",
            f"Mode: {mode_short_map[import_mode]}",
            f"Added: {added}",
            f"Updated: {updated}",
            f"Skipped (already in Steam): {skipped}",
        ]
        if skipped_no_exe:
            summary_lines.append(f"Skipped (not installed / no executable): {skipped_no_exe}")
        if skipped_no_id:
            summary_lines.append(f"Skipped (missing numeric Ubisoft Game ID): {skipped_no_id}")
        if fallback_indirect_count:
            summary_lines.append(
                f"Fell back to {store_short} (Indirect) for uninstalled games: {fallback_indirect_count}"
            )
        if collection_status:
            summary_lines.append(collection_status)
        if import_art:
            summary_lines.append(f"Grid cover images copied: {art_copied}")
        if backup_path:
            summary_lines.append(f"Backup saved to:\n{backup_path}")
        if cancelled:
            summary_lines.append("\n(Import was cancelled partway; processed items were saved.)")
        summary_lines.append("\nStart or restart Steam to see the imported games in your library.")

        wx.MessageBox(
            "\n".join(summary_lines),
            "Import Complete",
            wx.OK | wx.ICON_INFORMATION,
            self,
        )

    def OnRemoveSteamShortcuts(self, event: wx.CommandEvent) -> None:
        selected_indices: List[int] = []
        row = self.steamList.GetFirstSelected()
        while row != -1:
            sc_idx = self.steamList.GetItemData(row)
            selected_indices.append(sc_idx)
            row = self.steamList.GetNextSelected(row)

        if not selected_indices:
            wx.MessageBox(
                "Select one or more Steam shortcuts in the left list to remove.",
                "No Steam Shortcuts Selected",
                wx.OK | wx.ICON_INFORMATION,
                self,
            )
            return

        names = [self.steam_shortcuts[i].appname for i in selected_indices]
        preview = "\n".join(f"  - {n}" for n in names[:15])
        if len(names) > 15:
            preview += f"\n  ... and {len(names) - 15} more"

        if (
            wx.MessageBox(
                f"Remove {len(selected_indices)} shortcut(s) from Steam's shortcuts.vdf?\n\n{preview}",
                "Confirm Removal",
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
                self,
            )
            != wx.YES
        ):
            return

        if not self._warn_if_steam_running():
            return

        shortcuts_path = self._current_shortcuts_path()
        do_backup = self.cfgBackupShortcuts.ReadBooleanValue()
        remove_set = set(selected_indices)
        removed_appids = [self.steam_shortcuts[i].unsigned_appid for i in selected_indices]
        remaining = [sc for i, sc in enumerate(self.steam_shortcuts) if i not in remove_set]

        try:
            backup_path = save_shortcuts(shortcuts_path, remaining, create_backup=do_backup)
        except Exception as exc:
            wx.MessageBox(f"Failed to save shortcuts.vdf:\n{exc}", "Save Error", wx.OK | wx.ICON_ERROR, self)
            return

        if self.cfgAssignCollections.ReadBooleanValue() and removed_appids:
            try:
                remove_appids_from_steam_collections(
                    steam_path=(self.cfgSteamPath.ReadStringValue() or "").strip(),
                    account_id=(self.cfgSteamAccountId.ReadStringValue() or "").strip(),
                    unsigned_appids=removed_appids,
                    create_backup=do_backup,
                )
            except Exception:
                pass

        self.RefreshAll()
        msg = f"Removed {len(selected_indices)} shortcut(s)."
        if backup_path:
            msg += f" Backup: {os.path.basename(backup_path)}"
        self.SetStatusText(msg, 0)

    def OnSyncSteamCollections(self, event: wx.CommandEvent) -> None:
        steam_path = (self.cfgSteamPath.ReadStringValue() or "").strip()
        acct_id = (self.cfgSteamAccountId.ReadStringValue() or "").strip()
        if not steam_path or not acct_id:
            wx.MessageBox(
                "Steam installation path or Steam Account ID is not configured.",
                "Steam Not Configured",
                wx.OK | wx.ICON_ERROR,
                self,
            )
            return

        epic_col = (self.cfgSteamTag.ReadStringValue() or "Epic Games").strip()
        ubi_col = (self.cfgUbisoftSteamTag.ReadStringValue() or "Ubisoft Connect").strip()
        ea_col = (self.cfgEaSteamTag.ReadStringValue() or "EA").strip()

        epic_count = sum(1 for sc in self.steam_shortcuts if sc.launch_type.startswith("Epic "))
        ubi_count = sum(1 for sc in self.steam_shortcuts if sc.launch_type.startswith("Ubisoft "))
        ea_count = sum(1 for sc in self.steam_shortcuts if sc.launch_type.startswith("EA "))
        if epic_count == 0 and ubi_count == 0 and ea_count == 0:
            wx.MessageBox(
                "No Epic Games, Ubisoft Connect, or EA shortcuts were found in Steam's shortcuts.vdf.",
                "Nothing to Sync",
                wx.OK | wx.ICON_INFORMATION,
                self,
            )
            return

        confirm_lines = [
            "Sync existing imported shortcuts into Steam Collections?\n",
        ]
        if epic_count:
            confirm_lines.append(f"  '{epic_col}': {epic_count} Epic shortcut(s)")
        if ubi_count:
            confirm_lines.append(f"  '{ubi_col}': {ubi_count} Ubisoft shortcut(s)")
        if ea_count:
            confirm_lines.append(f"  '{ea_col}': {ea_count} EA shortcut(s)")
        confirm_lines.append(
            "\nMissing collections will be created in Steam's cloud-storage-namespace-1.json "
            "and shortcut memberships will be updated in localconfig.vdf."
        )
        if wx.MessageBox("\n".join(confirm_lines), "Sync Steam Collections", wx.YES_NO | wx.ICON_QUESTION, self) != wx.YES:
            return

        if not self._warn_if_steam_running():
            return

        do_backup = self.cfgBackupShortcuts.ReadBooleanValue()
        try:
            results = sync_shortcuts_to_steam_collections(
                steam_path=steam_path,
                account_id=acct_id,
                shortcuts=self.steam_shortcuts,
                epic_collection_name=epic_col,
                ubisoft_collection_name=ubi_col,
                ea_collection_name=ea_col,
                create_backup=do_backup,
            )
        except Exception as exc:
            wx.MessageBox(
                f"Failed to sync Steam collections:\n{exc}",
                "Sync Error",
                wx.OK | wx.ICON_ERROR,
                self,
            )
            return

        lines = ["Steam collections synced successfully:\n"]
        for col_name, (was_created, count) in results.items():
            status = "created" if was_created else "existing"
            lines.append(f"  - {col_name} ({status}): {count} shortcut(s)")
        lines.append("\nStart or restart Steam to see your updated collections.")
        wx.MessageBox("\n".join(lines), "Collections Synced", wx.OK | wx.ICON_INFORMATION, self)
        self.SetStatusText("Synced Steam collections.", 0)

    def OnRestoreBackup(self, event: wx.CommandEvent) -> None:
        shortcuts_path = self._current_shortcuts_path()
        if not shortcuts_path:
            return
        config_dir = os.path.dirname(shortcuts_path)
        backups = sorted(glob.glob(f"{shortcuts_path}.bak.*"), reverse=True)
        if not backups:
            wx.MessageBox(
                f"No shortcuts.vdf backup files found in:\n{config_dir}",
                "No Backups Found",
                wx.OK | wx.ICON_INFORMATION,
                self,
            )
            return

        with wx.FileDialog(
            self,
            "Select shortcuts.vdf backup to restore",
            defaultDir=config_dir,
            defaultFile=os.path.basename(backups[0]),
            wildcard="Shortcuts backups (shortcuts.vdf.bak.*)|shortcuts.vdf.bak.*|All files (*.*)|*.*",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            chosen = dlg.GetPath()

        if (
            wx.MessageBox(
                f"Restore shortcuts.vdf from:\n{chosen}\n\nYour current shortcuts.vdf will be replaced.",
                "Confirm Restore",
                wx.YES_NO | wx.ICON_WARNING,
                self,
            )
            != wx.YES
        ):
            return

        if not self._warn_if_steam_running():
            return

        try:
            shutil.copy2(chosen, shortcuts_path)
        except OSError as exc:
            wx.MessageBox(f"Failed to restore backup:\n{exc}", "Restore Error", wx.OK | wx.ICON_ERROR, self)
            return

        self.RefreshAll()
        self.SetStatusText(f"Restored shortcuts.vdf from {os.path.basename(chosen)}", 0)

    def OnInspectSteamShortcut(self, event: wx.Event) -> None:
        row = self.steamList.GetFirstSelected()
        if row == -1:
            return
        sc_idx = self.steamList.GetItemData(row)
        sc = self.steam_shortcuts[sc_idx]
        fields = [
            ("App Name", sc.appname),
            ("AppID (Signed / Unsigned)", f"{sc.appid} / {sc.unsigned_appid}"),
            ("Launch Type", sc.launch_type),
            ("Exe", sc.exe),
            ("StartDir", sc.start_dir),
            ("LaunchOptions", sc.launch_options),
            ("Icon", sc.icon),
            ("Tags", ", ".join(sc.tags)),
        ]
        dlg = ShortcutDetailsDialog(self, f"Steam Shortcut: {sc.appname}", fields)
        dlg.ShowModal()
        dlg.Destroy()

    def OnInspectStoreGame(self, event: wx.Event) -> None:
        row = self.storeList.GetFirstSelected()
        if row == -1 or row >= len(self.filtered_store_games):
            return
        g = self.filtered_store_games[row]
        matched = self.store_match_map.get(g.relationship_id)
        uri = self._format_game_uri(g)

        if isinstance(g, UbisoftGame):
            ubi_exe = self.cfgUbisoftLauncherExe.ReadStringValue() or ""
            fields = [
                ("Title", g.title),
                ("Ubisoft Game ID", g.game_id or "(not set — use 'Set Game ID...')"),
                ("Space ID", g.space_id or "(none)"),
                ("Install State", "Installed" if g.is_installed else "Uninstalled (Install on Demand)"),
                ("Install Directory", g.install_dir or "(not installed)"),
                ("Game Executable", g.full_exe_path or "(none)"),
                ("Launch Arguments", g.launch_command or "(none)"),
                ("Steam Status", f"In Steam (matches '{matched[1].appname}')" if matched else "Not Imported"),
                ("Ubisoft Connect Exe", ubi_exe),
                ("Indirect Launch URI", uri or "(requires numeric Game ID)"),
                ("Cover Art / Icon", g.best_icon_path or g.art_url or "(none)"),
                ("Source", g.source),
            ]
            dlg = ShortcutDetailsDialog(self, f"Ubisoft Connect Game: {g.title}", fields)
        elif isinstance(g, EAGame):
            ea_exe = self.cfgEaLauncherExe.ReadStringValue() or ""
            fields = [
                ("Title", g.title),
                ("Offer ID", g.offer_id or "(none)"),
                ("Content ID", g.content_id or "(none)"),
                ("Install State", "Installed" if g.is_installed else "Uninstalled (Install on Demand)"),
                ("Install Directory", g.install_dir or "(not installed)"),
                ("Game Executable", g.full_exe_path or "(none)"),
                ("Launch Arguments", g.launch_command or "(none)"),
                ("Steam Status", f"In Steam (matches '{matched[1].appname}')" if matched else "Not Imported"),
                ("EA Launcher Exe", ea_exe),
                ("Indirect Launch URI", uri or "(unavailable)"),
                ("Hero Artwork", g.hero_image or "(none)"),
                ("Logo Artwork", g.logo_image or "(none)"),
                ("Source", g.source),
            ]
            dlg = ShortcutDetailsDialog(self, f"EA Game: {g.title}", fields)
        else:
            epic_exe = self.cfgEpicLauncherExe.ReadStringValue() or ""
            fields = [
                ("Title", g.title),
                ("Relationship ID", g.relationship_id),
                ("Namespace / Item / App", f"{g.namespace_id} / {g.item_id} / {g.app_name}"),
                ("Install State", "Installed" if g.is_installed else "Uninstalled (Install on Demand)"),
                ("Install Directory", g.install_dir or "(not installed)"),
                ("Game Executable", g.full_exe_path or "(none)"),
                ("Launch Arguments", g.launch_command or "(none)"),
                ("Steam Status", f"In Steam (matches '{matched[1].appname}')" if matched else "Not Imported"),
                ("Launcher Exe", epic_exe),
                ("Indirect Launch URI", uri),
                ("Categories", ", ".join(g.categories)),
                ("Portrait Cover Art", g.portrait_image or "(none)"),
                ("Source", g.source),
            ]
            dlg = ShortcutDetailsDialog(self, f"Epic Game: {g.title}", fields)

        dlg.ShowModal()
        dlg.Destroy()

    # ------------------------------------------------------------------
    # Settings Dialog (using ConfigBookDialog & ConfigItem)
    # ------------------------------------------------------------------
    def OnOpenSettings(self, event: Optional[wx.CommandEvent]) -> None:
        dlg = ConfigBookDialog.ConfigBookDialog(self, title="Steam Game Importer Configuration")
        dlg.SetMinSize((720, 440))

        # Steam tab
        dlg.AddConfigItem("Steam", "Steam Install Directory:", self.cfgSteamPath)
        dlg.AddConfigItem("Steam", "Steam User Account ID:", self.cfgSteamAccountId)
        dlg.AddConfigItem("Steam", "Python Executable (Streaming):", self.cfgPythonExe)

        # Epic Games tab
        dlg.AddConfigItem("Epic Games", "Epic Launcher Executable:", self.cfgEpicLauncherExe)
        dlg.AddConfigItem("Epic Games", "Epic Launcher v2 Data Dir:", self.cfgEpicDataDir)
        dlg.AddConfigItem("Epic Games", "Epic Legacy Manifests Dir:", self.cfgEpicLegacyDir)
        dlg.AddConfigItem("Epic Games", "EpicGameLauncher.py Script:", self.cfgStreamLauncherScript)
        dlg.AddConfigItem("Epic Games", "Steam Collection / Tag:", self.cfgSteamTag)
        dlg.AddConfigItem("Epic Games", "Silent Launch (&silent=true):", self.cfgSilentLaunch)
        dlg.AddConfigItem("Epic Games", "Indirect Launch URI Template:", self.cfgLaunchUriTemplate)

        # Ubisoft Connect tab
        dlg.AddConfigItem("Ubisoft Connect", "Ubisoft Connect Executable:", self.cfgUbisoftLauncherExe)
        dlg.AddConfigItem("Ubisoft Connect", "Ubisoft Data Directory:", self.cfgUbisoftDataDir)
        dlg.AddConfigItem("Ubisoft Connect", "Ubisoft .url Shortcuts Dir:", self.cfgUbisoftShortcutsDir)
        dlg.AddConfigItem("Ubisoft Connect", "UbisoftGameLauncher.py Script:", self.cfgUbisoftStreamScript)
        dlg.AddConfigItem("Ubisoft Connect", "Steam Collection / Tag:", self.cfgUbisoftSteamTag)
        dlg.AddConfigItem("Ubisoft Connect", "Indirect Launch URI Template:", self.cfgUbisoftLaunchUriTemplate)

        # EA tab
        dlg.AddConfigItem("EA", "EA Launcher Executable:", self.cfgEaLauncherExe)
        dlg.AddConfigItem("EA", "EA Games Install Dir:", self.cfgEaGamesDir)
        dlg.AddConfigItem("EA", "EA Desktop Data Dir:", self.cfgEaDataDir)
        dlg.AddConfigItem("EA", "EA .url Shortcuts Dir:", self.cfgEaShortcutsDir)
        dlg.AddConfigItem("EA", "EAGameLauncher.py Script:", self.cfgEaStreamScript)
        dlg.AddConfigItem("EA", "Steam Collection / Tag:", self.cfgEaSteamTag)
        dlg.AddConfigItem("EA", "Indirect Launch URI Template:", self.cfgEaLaunchUriTemplate)

        # Import Options tab
        dlg.AddConfigItem("Import Options", "Assign Imported Games to Steam Collections:", self.cfgAssignCollections)
        dlg.AddConfigItem("Import Options", "Copy Cached Cover Art to Steam Grid:", self.cfgImportCoverArt)
        dlg.AddConfigItem("Import Options", "Update Existing Matching Shortcuts:", self.cfgUpdateExisting)
        dlg.AddConfigItem("Import Options", "Backup shortcuts.vdf Before Saving:", self.cfgBackupShortcuts)

        # Filters tab
        dlg.AddConfigItem("Filters", "Hide DLC / Add-ons / Extras:", self.cfgHideDlc)
        dlg.AddConfigItem("Filters", "Hide Already Imported in Steam:", self.cfgHideImported)
        dlg.AddConfigItem("Filters", "Show Installed Games Only:", self.cfgInstalledOnly)

        dlg.CentreOnParent()
        dlg.ShowModal()
        dlg.Destroy()

        self.chkHideDlc.SetValue(self.cfgHideDlc.ReadBooleanValue())
        self.chkHideImported.SetValue(self.cfgHideImported.ReadBooleanValue())
        self.chkInstalledOnly.SetValue(self.cfgInstalledOnly.ReadBooleanValue())
        self.RefreshAll()

    def OnStoreChanged(self, event: wx.CommandEvent) -> None:
        self.checked_store_keys.clear()
        self.txtStoreSearch.SetValue("")
        self.RefreshAll()

    def OnSteamAccountChanged(self, event: wx.CommandEvent) -> None:
        sel = self.choiceSteamAccount.GetSelection()
        if sel != wx.NOT_FOUND:
            acct_id = self.choiceSteamAccount.GetClientData(sel)
            if acct_id:
                self.cfgSteamAccountId.WriteStringValue(str(acct_id))
                self.RefreshAll()

    def OnOpenSteamConfigFolder(self, event: wx.CommandEvent) -> None:
        shortcuts_path = self._current_shortcuts_path()
        folder = os.path.dirname(shortcuts_path) if shortcuts_path else ""
        if folder and os.path.isdir(folder):
            subprocess.Popen(["explorer", os.path.normpath(folder)])
        else:
            wx.MessageBox(
                f"Steam config directory does not exist:\n{folder or '(not configured)'}",
                "Folder Not Found",
                wx.OK | wx.ICON_WARNING,
                self,
            )

    def OnAbout(self, event: wx.CommandEvent) -> None:
        wx.MessageBox(
            "Steam Game Importer\n\n"
            "Scans your Epic Games, Ubisoft Connect, and EA libraries and imports selected titles "
            "into Steam as non-Steam shortcuts using Direct, Indirect (install-on-demand), "
            "or Streaming Launcher modes.",
            "About Steam Game Importer",
            wx.OK | wx.ICON_INFORMATION,
            self,
        )

    def OnClose(self, event: wx.CloseEvent) -> None:
        self._save_window_geometry()
        event.Skip()


class SteamGameImporterApp(wx.App):
    def OnInit(self) -> bool:
        frame = SteamGameImporterFrame()
        self.SetTopWindow(frame)
        frame.Show()
        return True


def main() -> None:
    app = SteamGameImporterApp(False)
    app.MainLoop()


if __name__ == "__main__":
    main()
