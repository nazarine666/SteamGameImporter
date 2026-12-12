"""
SteamGameImporter - wxPython utility to scan an Epic Games library and import
selected games into Steam as non-Steam shortcuts using indirect Epic Launcher URIs
for install-on-demand support.

Uses ConfigFile, ConfigItem, ConfigBookDialog, and ExtendedDialogs for configuration
and UI persistence.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
from typing import Dict, List, Optional, Set, Tuple

import wx

import ConfigBookDialog
import ConfigFile
import ConfigItem
import ExtendedDialogs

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
    scan_epic_library,
)
from steam_shortcuts import (
    SteamAccount,
    SteamShortcut,
    copy_steam_grid_art,
    create_steam_shortcut,
    detect_steam_path,
    discover_steam_accounts,
    get_grid_dir,
    get_shortcuts_path,
    is_steam_running,
    load_shortcuts,
    quote_steam_path,
    save_shortcuts,
)


APP_TITLE = "Steam Game Importer (Epic Games -> Steam)"

IMPORT_MODE_INDIRECT = 0
IMPORT_MODE_DIRECT = 1
IMPORT_MODE_STREAM = 2


class ImportModeDialog(wx.Dialog):
    """Radio-box dialog for selecting the Epic Games import launch mode (defaults to Direct)."""

    MODE_CHOICES = [
        "Indirect — Launch via Epic Games Launcher  [Epic (Indirect)]",
        "Direct — Launch the game executable directly  [Epic (Direct)]",
        "Stream — Launch via EpicGameLauncher.py for Steam Streaming  [Epic (Launcher)]",
    ]

    MODE_DESCRIPTIONS = {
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

    def __init__(
        self,
        parent: wx.Window,
        total_selected: int,
        installed_with_exe: int,
        default_mode: int = IMPORT_MODE_DIRECT,
    ):
        style = wx.DEFAULT_DIALOG_STYLE
        super().__init__(parent, wx.ID_ANY, title="Select Epic Import Mode", style=style)

        self.uninstalled_count = max(0, total_selected - installed_with_exe)

        main_sizer = wx.BoxSizer(wx.VERTICAL)

        summary = wx.StaticText(
            self,
            label=(
                f"Choose how to import {total_selected} selected Epic game(s) into Steam "
                f"({installed_with_exe} with local executable, {self.uninstalled_count} uninstalled):"
            ),
        )
        main_sizer.Add(summary, 0, wx.ALL | wx.EXPAND, 12)

        self.radioBox = wx.RadioBox(
            self,
            label="Epic Import Option",
            choices=self.MODE_CHOICES,
            majorDimension=1,
            style=wx.RA_SPECIFY_COLS,
        )
        self.radioBox.SetSelection(default_mode)
        self.radioBox.Bind(wx.EVT_RADIOBOX, self._on_mode_changed)
        main_sizer.Add(self.radioBox, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)

        self.lblDescription = wx.StaticText(self, label="")
        self.lblDescription.Wrap(520)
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
        self.lblDescription.SetLabel(self.MODE_DESCRIPTIONS.get(mode, ""))
        self.lblDescription.Wrap(520)
        self.chkFallbackIndirect.Enable(mode == IMPORT_MODE_DIRECT and self.uninstalled_count > 0)

    def GetSelectedMode(self) -> int:
        return self.radioBox.GetSelection()

    def GetFallbackToIndirect(self) -> bool:
        return self.chkFallbackIndirect.GetValue()


class ShortcutDetailsDialog(wx.Dialog):
    """Read-only modal dialog showing full properties of a Steam shortcut or Epic game."""

    def __init__(self, parent: wx.Window, title: str, fields: List[Tuple[str, str]]):
        style = wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER
        super().__init__(parent, wx.ID_ANY, title=title, style=style, size=(720, 420))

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
        super().__init__(None, wx.ID_ANY, APP_TITLE, size=(1260, 760))

        # Configuration backed by ConfigFile (auto-commits to SteamGameImporter.xml)
        self.config = ConfigFile.ConfigFile()
        self._init_config_items()

        # Runtime state
        self.steam_accounts: List[SteamAccount] = []
        self.steam_shortcuts: List[SteamShortcut] = []
        self.filtered_steam_indices: List[int] = []

        self.epic_games: List[EpicGame] = []
        self.filtered_epic_games: List[EpicGame] = []
        self.epic_match_map: Dict[str, Tuple[int, SteamShortcut]] = {}
        self.checked_epic_keys: Set[str] = set()

        self.steam_sort_col: int = 0
        self.steam_sort_asc: bool = True
        self.epic_sort_col: int = 0
        self.epic_sort_asc: bool = True
        self._populating_epic_list: bool = False

        # Build UI
        self._build_menu_bar()
        self._build_ui()
        self._restore_window_geometry()

        self.Bind(wx.EVT_CLOSE, self.OnClose)

        # Initial library scan after UI is ready
        wx.CallAfter(self.RefreshAll)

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
        default_stream_script = detect_stream_launcher_script()

        # Paths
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
        self.cfgPythonExe = ConfigItem.ConfigItem(
            self.config,
            "/Paths/PythonExecutable",
            "Python Executable (for Streaming)",
            defaultValue=default_python_exe,
            variableType=ConfigItem.TYPE_FILE,
        )
        self.cfgStreamLauncherScript = ConfigItem.ConfigItem(
            self.config,
            "/Paths/StreamLauncherScript",
            "EpicGameLauncher.py Script",
            defaultValue=default_stream_script,
            variableType=ConfigItem.TYPE_FILE,
        )

        # Import options
        self.cfgSteamTag = ConfigItem.ConfigItem(
            self.config,
            "/Import/SteamTag",
            "Steam Collection / Tag",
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
            "Indirect Launch URI Template",
            defaultValue=DEFAULT_LAUNCH_URI_TEMPLATE,
            variableType=ConfigItem.TYPE_STRING,
        )
        self.cfgImportCoverArt = ConfigItem.ConfigItem(
            self.config,
            "/Import/ImportCoverArt",
            "Copy Cached Epic Cover Art to Steam Grid",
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
        self.cfgSplitterPos = ConfigItem.ConfigItem(
            self.config,
            "/UI/SplitterPos",
            "Splitter Position",
            defaultValue=500,
            variableType=ConfigItem.TYPE_INTEGER,
        )

    def _restore_window_geometry(self) -> None:
        x = self.config.ReadIntegerValue("/UI/WindowX", default=None, readOnly=True)
        y = self.config.ReadIntegerValue("/UI/WindowY", default=None, readOnly=True)
        w = self.config.ReadIntegerValue("/UI/WindowWidth", default=1260, readOnly=True)
        h = self.config.ReadIntegerValue("/UI/WindowHeight", default=760, readOnly=True)
        maximized = self.config.ReadBooleanValue("/UI/WindowMaximized", default=False, readOnly=True)

        if w and h and w >= 640 and h >= 420:
            self.SetSize(wx.Size(w, h))

        if x is not None and y is not None:
            # Ensure saved position is visible on at least one active display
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
        mi_refresh = file_menu.Append(wx.ID_REFRESH, "&Rescan Libraries\tF5", "Rescan Steam and Epic libraries")
        mi_settings = file_menu.Append(wx.ID_PREFERENCES, "&Configuration...\tCtrl+,", "Open Configuration Dialog")
        file_menu.AppendSeparator()
        mi_open_folder = file_menu.Append(wx.ID_ANY, "Open Steam &Config Folder", "Open Steam userdata config folder")
        mi_restore_bak = file_menu.Append(wx.ID_ANY, "Restore shortcuts.vdf &Backup...", "Restore a previous backup")
        file_menu.AppendSeparator()
        mi_exit = file_menu.Append(wx.ID_EXIT, "E&xit\tAlt+F4", "Exit application")

        # Selection menu
        sel_menu = wx.Menu()
        mi_sel_all = sel_menu.Append(wx.ID_ANY, "Select &All Visible Epic Games\tCtrl+A")
        mi_sel_unimported = sel_menu.Append(wx.ID_ANY, "Select All &Not Yet in Steam")
        mi_sel_installed = sel_menu.Append(wx.ID_ANY, "Select &Installed Only")
        mi_sel_none = sel_menu.Append(wx.ID_ANY, "&Clear Selection\tCtrl+D")
        mi_sel_invert = sel_menu.Append(wx.ID_ANY, "In&vert Visible Selection")

        # Actions menu
        act_menu = wx.Menu()
        mi_import = act_menu.Append(wx.ID_ANY, "&Import Selected Epic Games to Steam\tCtrl+I")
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

        self.Bind(wx.EVT_MENU, lambda e: self.SelectAllVisibleEpic(), mi_sel_all)
        self.Bind(wx.EVT_MENU, lambda e: self.SelectNotImportedEpic(), mi_sel_unimported)
        self.Bind(wx.EVT_MENU, lambda e: self.SelectInstalledEpic(), mi_sel_installed)
        self.Bind(wx.EVT_MENU, lambda e: self.ClearEpicSelection(), mi_sel_none)
        self.Bind(wx.EVT_MENU, lambda e: self.InvertEpicSelection(), mi_sel_invert)

        self.Bind(wx.EVT_MENU, self.OnImportSelected, mi_import)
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
        self.choiceSteamAccount.SetMinSize((240, -1))
        self.choiceSteamAccount.Bind(wx.EVT_CHOICE, self.OnSteamAccountChanged)
        top_bar.Add(self.choiceSteamAccount, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)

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
        self.epicPanel = self._build_epic_panel(self.splitter)
        self.splitter.SetSubWindowsVerticalSplit(self.steamPanel, self.epicPanel)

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

        # Header
        header_row = wx.BoxSizer(wx.HORIZONTAL)
        self.lblSteamHeader = wx.StaticText(panel, label="Current Steam Imported Games (0)")
        hfont = self.lblSteamHeader.GetFont()
        hfont.SetWeight(wx.FONTWEIGHT_BOLD)
        self.lblSteamHeader.SetFont(hfont)
        header_row.Add(self.lblSteamHeader, 1, wx.ALIGN_CENTER_VERTICAL)
        sizer.Add(header_row, 0, wx.EXPAND | wx.BOTTOM, 4)

        # Search bar
        search_row = wx.BoxSizer(wx.HORIZONTAL)
        search_row.Add(wx.StaticText(panel, label="Filter:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.txtSteamSearch = wx.SearchCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.txtSteamSearch.ShowCancelButton(True)
        self.txtSteamSearch.SetDescriptiveText("Search Steam shortcuts...")
        self.txtSteamSearch.Bind(wx.EVT_TEXT, lambda e: self.PopulateSteamList())
        self.txtSteamSearch.Bind(wx.EVT_SEARCHCTRL_CANCEL_BTN, self._on_clear_steam_search)
        search_row.Add(self.txtSteamSearch, 1, wx.EXPAND)
        sizer.Add(search_row, 0, wx.EXPAND | wx.BOTTOM, 6)

        # Steam shortcuts ListCtrl
        self.steamList = wx.ListCtrl(
            panel,
            style=wx.LC_REPORT | wx.LC_HRULES | wx.LC_VRULES,
        )
        self.steamList.InsertColumn(0, "Game Name", width=200)
        self.steamList.InsertColumn(1, "Launch Type", width=120)
        self.steamList.InsertColumn(2, "Tags", width=110)
        self.steamList.InsertColumn(3, "Target / Launch Options", width=260)
        self.steamList.Bind(wx.EVT_LIST_COL_CLICK, self.OnSteamColClick)
        self.steamList.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.OnInspectSteamShortcut)
        sizer.Add(self.steamList, 1, wx.EXPAND | wx.BOTTOM, 6)

        # Bottom action buttons
        btn_row = wx.BoxSizer(wx.HORIZONTAL)
        self.btnInspectSteam = wx.Button(panel, label="Details...")
        self.btnInspectSteam.Bind(wx.EVT_BUTTON, self.OnInspectSteamShortcut)
        btn_row.Add(self.btnInspectSteam, 0, wx.RIGHT, 6)

        self.btnRemoveSteam = wx.Button(panel, label="Remove Selected")
        self.btnRemoveSteam.Bind(wx.EVT_BUTTON, self.OnRemoveSteamShortcuts)
        btn_row.Add(self.btnRemoveSteam, 0, wx.RIGHT, 6)

        btn_row.AddStretchSpacer(1)

        self.btnRestoreBackup = wx.Button(panel, label="Restore Backup...")
        self.btnRestoreBackup.Bind(wx.EVT_BUTTON, self.OnRestoreBackup)
        btn_row.Add(self.btnRestoreBackup, 0)

        sizer.Add(btn_row, 0, wx.EXPAND)

        panel.SetSizer(sizer)
        return panel

    def _build_epic_panel(self, parent: wx.Window) -> wx.Panel:
        panel = wx.Panel(parent)
        sizer = wx.BoxSizer(wx.VERTICAL)

        # Header
        header_row = wx.BoxSizer(wx.HORIZONTAL)
        self.lblEpicHeader = wx.StaticText(panel, label="Epic Games Library (0)")
        hfont = self.lblEpicHeader.GetFont()
        hfont.SetWeight(wx.FONTWEIGHT_BOLD)
        self.lblEpicHeader.SetFont(hfont)
        header_row.Add(self.lblEpicHeader, 1, wx.ALIGN_CENTER_VERTICAL)
        sizer.Add(header_row, 0, wx.EXPAND | wx.BOTTOM, 4)

        # Search bar
        search_row = wx.BoxSizer(wx.HORIZONTAL)
        search_row.Add(wx.StaticText(panel, label="Filter:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.txtEpicSearch = wx.SearchCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.txtEpicSearch.ShowCancelButton(True)
        self.txtEpicSearch.SetDescriptiveText("Search Epic library...")
        self.txtEpicSearch.Bind(wx.EVT_TEXT, lambda e: self.PopulateEpicList())
        self.txtEpicSearch.Bind(wx.EVT_SEARCHCTRL_CANCEL_BTN, self._on_clear_epic_search)
        search_row.Add(self.txtEpicSearch, 1, wx.EXPAND)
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
        panel.Bind(wx.EVT_CHECKBOX, self.OnEpicFilterCheckbox, self.chkHideDlc)
        panel.Bind(wx.EVT_CHECKBOX, self.OnEpicFilterCheckbox, self.chkHideImported)
        panel.Bind(wx.EVT_CHECKBOX, self.OnEpicFilterCheckbox, self.chkInstalledOnly)

        # Selection helper buttons
        sel_row = wx.BoxSizer(wx.HORIZONTAL)
        btn_all = wx.Button(panel, label="Select All")
        btn_unimp = wx.Button(panel, label="Select Not in Steam")
        btn_inst = wx.Button(panel, label="Select Installed")
        btn_none = wx.Button(panel, label="Select None")
        btn_inv = wx.Button(panel, label="Invert")

        btn_all.Bind(wx.EVT_BUTTON, lambda e: self.SelectAllVisibleEpic())
        btn_unimp.Bind(wx.EVT_BUTTON, lambda e: self.SelectNotImportedEpic())
        btn_inst.Bind(wx.EVT_BUTTON, lambda e: self.SelectInstalledEpic())
        btn_none.Bind(wx.EVT_BUTTON, lambda e: self.ClearEpicSelection())
        btn_inv.Bind(wx.EVT_BUTTON, lambda e: self.InvertEpicSelection())

        for b in (btn_all, btn_unimp, btn_inst, btn_none, btn_inv):
            sel_row.Add(b, 0, wx.RIGHT, 5)
        sizer.Add(sel_row, 0, wx.EXPAND | wx.BOTTOM, 6)

        # Epic games ListCtrl with native checkboxes
        self.epicList = wx.ListCtrl(
            panel,
            style=wx.LC_REPORT | wx.LC_HRULES | wx.LC_VRULES,
        )
        self.epicList.EnableCheckBoxes(True)
        self.epicList.InsertColumn(0, "Epic Game Title", width=250)
        self.epicList.InsertColumn(1, "Install State", width=95)
        self.epicList.InsertColumn(2, "Steam Status", width=105)
        self.epicList.InsertColumn(3, "Cover Art", width=70)
        self.epicList.InsertColumn(4, "Indirect Launch URI", width=260)

        self.epicList.Bind(wx.EVT_LIST_ITEM_CHECKED, self.OnEpicItemCheckToggled)
        self.epicList.Bind(wx.EVT_LIST_ITEM_UNCHECKED, self.OnEpicItemCheckToggled)
        self.epicList.Bind(wx.EVT_LIST_COL_CLICK, self.OnEpicColClick)
        self.epicList.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.OnInspectEpicGame)
        self.epicList.Bind(wx.EVT_KEY_DOWN, self.OnEpicListKeyDown)

        sizer.Add(self.epicList, 1, wx.EXPAND | wx.BOTTOM, 6)

        # Bottom action row
        bottom_row = wx.BoxSizer(wx.HORIZONTAL)
        self.btnInspectEpic = wx.Button(panel, label="Details...")
        self.btnInspectEpic.Bind(wx.EVT_BUTTON, self.OnInspectEpicGame)
        bottom_row.Add(self.btnInspectEpic, 0, wx.RIGHT, 8)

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

    def RefreshAll(self) -> None:
        wx.BeginBusyCursor()
        try:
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

            eglv2_dir = (self.cfgEpicDataDir.ReadStringValue() or "").strip()
            legacy_dir = (self.cfgEpicLegacyDir.ReadStringValue() or "").strip()
            self.epic_games = scan_epic_library(eglv2_dir=eglv2_dir, legacy_manifests_dir=legacy_dir)

            # Prune checked keys that no longer exist
            valid_keys = {g.relationship_id for g in self.epic_games}
            self.checked_epic_keys.intersection_update(valid_keys)

            self._rebuild_match_map()
            self.PopulateSteamList()
            self.PopulateEpicList()

            base_games = sum(1 for g in self.epic_games if not g.is_dlc_or_extra)
            installed_count = sum(1 for g in self.epic_games if g.is_installed and not g.is_dlc_or_extra)
            in_steam_count = sum(
                1 for g in self.epic_games if not g.is_dlc_or_extra and g.relationship_id in self.epic_match_map
            )
            self.SetStatusText(
                f"Loaded {len(self.steam_shortcuts)} Steam shortcuts | "
                f"{base_games} Epic games ({installed_count} installed, {in_steam_count} already in Steam, "
                f"{len(self.epic_games) - base_games} DLC/extras).",
                0,
            )
        finally:
            if wx.IsBusy():
                wx.EndBusyCursor()

    def _rebuild_match_map(self) -> None:
        self.epic_match_map = {}
        for g in self.epic_games:
            match = find_matching_steam_shortcut(g, self.steam_shortcuts)
            if match is not None:
                self.epic_match_map[g.relationship_id] = match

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
    # Epic List Population, Filtering, Sorting & Selection
    # ------------------------------------------------------------------
    def PopulateEpicList(self) -> None:
        query = self.txtEpicSearch.GetValue().strip().lower()
        hide_dlc = self.cfgHideDlc.ReadBooleanValue()
        hide_imported = self.cfgHideImported.ReadBooleanValue()
        installed_only = self.cfgInstalledOnly.ReadBooleanValue()
        silent = self.cfgSilentLaunch.ReadBooleanValue()
        template = self.cfgLaunchUriTemplate.ReadStringValue() or ""

        filtered: List[EpicGame] = []
        for g in self.epic_games:
            if hide_dlc and g.is_dlc_or_extra:
                continue
            in_steam = g.relationship_id in self.epic_match_map
            if hide_imported and in_steam:
                continue
            if installed_only and not g.is_installed:
                continue
            if query:
                haystack = f"{g.title} {g.app_name} {' '.join(g.categories)}".lower()
                if query not in haystack:
                    continue
            filtered.append(g)

        def sort_key(g: EpicGame):
            in_steam = g.relationship_id in self.epic_match_map
            if self.epic_sort_col == 0:
                return g.title.lower()
            if self.epic_sort_col == 1:
                return (0 if g.is_installed else 1, g.title.lower())
            if self.epic_sort_col == 2:
                return (0 if in_steam else 1, g.title.lower())
            if self.epic_sort_col == 3:
                has_art = bool(g.portrait_image or g.wide_image)
                return (0 if has_art else 1, g.title.lower())
            return (g.build_launch_uri(silent=silent, template=template).lower(), g.title.lower())

        filtered.sort(key=sort_key, reverse=not self.epic_sort_asc)
        self.filtered_epic_games = filtered

        muted_colour = wx.Colour(110, 110, 110)

        self._populating_epic_list = True
        self.epicList.Freeze()
        try:
            self.epicList.DeleteAllItems()
            for row, g in enumerate(filtered):
                in_steam = g.relationship_id in self.epic_match_map
                install_label = "Installed" if g.is_installed else "On-Demand"
                steam_label = "In Steam" if in_steam else "Not Imported"
                art_label = "Yes" if (g.portrait_image or g.wide_image) else "No"
                uri = g.build_launch_uri(silent=silent, template=template)

                item_idx = self.epicList.InsertItem(row, g.title)
                self.epicList.SetItem(item_idx, 1, install_label)
                self.epicList.SetItem(item_idx, 2, steam_label)
                self.epicList.SetItem(item_idx, 3, art_label)
                self.epicList.SetItem(item_idx, 4, uri)
                self.epicList.SetItemData(item_idx, row)

                if g.relationship_id in self.checked_epic_keys:
                    self.epicList.CheckItem(item_idx, True)

                if in_steam:
                    self.epicList.SetItemTextColour(item_idx, muted_colour)
        finally:
            self.epicList.Thaw()
            self._populating_epic_list = False

        self._update_epic_selection_labels()

    def _update_epic_selection_labels(self) -> None:
        total = len(self.epic_games)
        shown = len(self.filtered_epic_games)
        selected_count = len(self.checked_epic_keys)
        visible_selected = sum(
            1 for g in self.filtered_epic_games if g.relationship_id in self.checked_epic_keys
        )

        self.lblEpicHeader.SetLabel(
            f"Epic Games Library ({shown} shown / {total} total | {selected_count} selected)"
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

    def OnEpicFilterCheckbox(self, event: wx.CommandEvent) -> None:
        self.PopulateEpicList()

    def OnEpicColClick(self, event: wx.ListEvent) -> None:
        col = event.GetColumn()
        if col == self.epic_sort_col:
            self.epic_sort_asc = not self.epic_sort_asc
        else:
            self.epic_sort_col = col
            self.epic_sort_asc = True
        self.PopulateEpicList()

    def _on_clear_epic_search(self, event: wx.CommandEvent) -> None:
        self.txtEpicSearch.SetValue("")
        self.PopulateEpicList()

    def OnEpicItemCheckToggled(self, event: wx.ListEvent) -> None:
        if self._populating_epic_list:
            return
        idx = event.GetIndex()
        if 0 <= idx < len(self.filtered_epic_games):
            key = self.filtered_epic_games[idx].relationship_id
            if self.epicList.IsItemChecked(idx):
                self.checked_epic_keys.add(key)
            else:
                self.checked_epic_keys.discard(key)
            self._update_epic_selection_labels()

    def OnEpicListKeyDown(self, event: wx.KeyEvent) -> None:
        # Allow spacebar to toggle checkboxes for all highlighted rows at once
        if event.GetKeyCode() == wx.WXK_SPACE:
            selected_rows = []
            idx = self.epicList.GetFirstSelected()
            while idx != -1:
                selected_rows.append(idx)
                idx = self.epicList.GetNextSelected(idx)

            if len(selected_rows) > 1:
                any_unchecked = any(not self.epicList.IsItemChecked(r) for r in selected_rows)
                self._populating_epic_list = True
                try:
                    for r in selected_rows:
                        self.epicList.CheckItem(r, any_unchecked)
                        key = self.filtered_epic_games[r].relationship_id
                        if any_unchecked:
                            self.checked_epic_keys.add(key)
                        else:
                            self.checked_epic_keys.discard(key)
                finally:
                    self._populating_epic_list = False
                self._update_epic_selection_labels()
                return
        event.Skip()

    def SelectAllVisibleEpic(self) -> None:
        self._populating_epic_list = True
        try:
            for row, g in enumerate(self.filtered_epic_games):
                self.checked_epic_keys.add(g.relationship_id)
                self.epicList.CheckItem(row, True)
        finally:
            self._populating_epic_list = False
        self._update_epic_selection_labels()

    def SelectNotImportedEpic(self) -> None:
        self._populating_epic_list = True
        try:
            for row, g in enumerate(self.filtered_epic_games):
                should_check = g.relationship_id not in self.epic_match_map
                if should_check:
                    self.checked_epic_keys.add(g.relationship_id)
                else:
                    self.checked_epic_keys.discard(g.relationship_id)
                self.epicList.CheckItem(row, should_check)
        finally:
            self._populating_epic_list = False
        self._update_epic_selection_labels()

    def SelectInstalledEpic(self) -> None:
        self._populating_epic_list = True
        try:
            for row, g in enumerate(self.filtered_epic_games):
                should_check = g.is_installed
                if should_check:
                    self.checked_epic_keys.add(g.relationship_id)
                else:
                    self.checked_epic_keys.discard(g.relationship_id)
                self.epicList.CheckItem(row, should_check)
        finally:
            self._populating_epic_list = False
        self._update_epic_selection_labels()

    def ClearEpicSelection(self) -> None:
        self.checked_epic_keys.clear()
        self._populating_epic_list = True
        try:
            for row in range(self.epicList.GetItemCount()):
                self.epicList.CheckItem(row, False)
        finally:
            self._populating_epic_list = False
        self._update_epic_selection_labels()

    def InvertEpicSelection(self) -> None:
        self._populating_epic_list = True
        try:
            for row, g in enumerate(self.filtered_epic_games):
                if g.relationship_id in self.checked_epic_keys:
                    self.checked_epic_keys.discard(g.relationship_id)
                    self.epicList.CheckItem(row, False)
                else:
                    self.checked_epic_keys.add(g.relationship_id)
                    self.epicList.CheckItem(row, True)
        finally:
            self._populating_epic_list = False
        self._update_epic_selection_labels()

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
        selected_games = [g for g in self.epic_games if g.relationship_id in self.checked_epic_keys]
        if not selected_games:
            wx.MessageBox(
                "Please check one or more Epic games to import.",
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

        epic_exe = (self.cfgEpicLauncherExe.ReadStringValue() or "").strip()
        needs_epic_exe = (
            import_mode in (IMPORT_MODE_INDIRECT, IMPORT_MODE_STREAM)
            or (import_mode == IMPORT_MODE_DIRECT and fallback_to_indirect and uninstalled_count > 0)
        )
        if needs_epic_exe and (not epic_exe or not os.path.isfile(epic_exe)):
            wx.MessageBox(
                f"Epic Games Launcher executable not found:\n{epic_exe or '(not configured)'}\n\n"
                "Please set the path to EpicGamesLauncher.exe in Configuration.",
                "Epic Launcher Not Found",
                wx.OK | wx.ICON_ERROR,
                self,
            )
            self.OnOpenSettings(None)
            return

        python_exe = (self.cfgPythonExe.ReadStringValue() or "").strip()
        stream_script = (self.cfgStreamLauncherScript.ReadStringValue() or "").strip()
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
                    f"EpicGameLauncher.py script not found:\n{stream_script or '(not configured)'}\n\n"
                    "Please set EpicGameLauncher.py Script in Configuration.",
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

        update_existing = self.cfgUpdateExisting.ReadBooleanValue()
        import_art = self.cfgImportCoverArt.ReadBooleanValue()
        silent_launch = self.cfgSilentLaunch.ReadBooleanValue()
        uri_template = (self.cfgLaunchUriTemplate.ReadStringValue() or "").strip()
        steam_tag = (self.cfgSteamTag.ReadStringValue() or "").strip()
        do_backup = self.cfgBackupShortcuts.ReadBooleanValue()
        eglv2_dir = (self.cfgEpicDataDir.ReadStringValue() or "").strip()
        legacy_dir = (self.cfgEpicLegacyDir.ReadStringValue() or "").strip()

        new_count = sum(1 for g in selected_games if g.relationship_id not in self.epic_match_map)
        existing_count = len(selected_games) - new_count

        mode_label_map = {
            IMPORT_MODE_INDIRECT: f"Epic (Indirect) via {os.path.basename(epic_exe) if epic_exe else 'EpicGamesLauncher.exe'}",
            IMPORT_MODE_DIRECT: "Epic (Direct) via each game's executable",
            IMPORT_MODE_STREAM: f"Epic (Launcher) via {os.path.basename(python_exe)} -> {os.path.basename(stream_script)}",
        }
        mode_short_map = {
            IMPORT_MODE_INDIRECT: "Epic (Indirect)",
            IMPORT_MODE_DIRECT: "Epic (Direct)",
            IMPORT_MODE_STREAM: "Epic (Launcher)",
        }
        existing_action = f"update to {mode_short_map[import_mode]}" if update_existing else "skip"

        confirm_lines = [
            f"Import {len(selected_games)} selected Epic game(s) into Steam?\n",
            f"  Launch Mode: {mode_label_map[import_mode]}",
            f"  New shortcuts to add: {new_count}",
            f"  Already in Steam (will {existing_action}): {existing_count}",
        ]
        if import_mode == IMPORT_MODE_DIRECT and uninstalled_count > 0:
            uninst_action = "fall back to Epic (Indirect)" if fallback_to_indirect else "skip (no local executable)"
            confirm_lines.append(f"  Uninstalled games ({uninstalled_count}): will {uninst_action}")
        if needs_epic_exe:
            confirm_lines.append(f"  Epic Launcher Exe: {epic_exe}")
        confirm_lines.extend(
            [
                f"  Steam Tag: {steam_tag or '(none)'}",
                f"  Copy cached cover art to Steam grid: {'Yes' if import_art else 'No'}",
                f"  Target file: {shortcuts_path}",
            ]
        )
        if wx.MessageBox("\n".join(confirm_lines), "Confirm Import", wx.YES_NO | wx.ICON_QUESTION, self) != wx.YES:
            return

        epic_start_dir = os.path.dirname(epic_exe) if epic_exe else ""
        if epic_start_dir and not epic_start_dir.endswith(os.sep):
            epic_start_dir += os.sep
        stream_start_dir = os.path.dirname(stream_script) if stream_script else ""
        if stream_start_dir and not stream_start_dir.endswith(os.sep):
            stream_start_dir += os.sep
        grid_dir = self._current_grid_dir()

        # Reload fresh shortcuts from disk right before mutating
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
        fallback_indirect_count = 0
        art_copied = 0
        cancelled = False

        self.progressBar.SetRange(max(len(selected_games), 1))
        self.progressBar.SetContext("Importing Epic games...")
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
                launch_uri = game.build_launch_uri(silent=silent_launch, template=uri_template)

                if import_mode == IMPORT_MODE_DIRECT:
                    if game.full_exe_path:
                        target_exe = game.full_exe_path
                        target_start_dir = os.path.dirname(game.full_exe_path)
                        if target_start_dir and not target_start_dir.endswith(os.sep):
                            target_start_dir += os.sep
                        launch_options = game.launch_command
                        icon_path = game.full_exe_path
                    elif fallback_to_indirect:
                        target_exe = epic_exe
                        target_start_dir = epic_start_dir
                        launch_options = launch_uri
                        icon_path = game.best_icon_path
                        fallback_indirect_count += 1
                    else:
                        skipped_no_exe += 1
                        self.progressBar.SetValue(idx, checkDelta=False)
                        continue
                elif import_mode == IMPORT_MODE_STREAM:
                    target_exe = python_exe
                    target_start_dir = stream_start_dir
                    launch_options = build_stream_launch_options(
                        launcher_script=stream_script,
                        epic_launcher_exe=epic_exe,
                        game=game,
                        launch_uri=launch_uri,
                        epic_data_dir=eglv2_dir,
                        legacy_manifests_dir=legacy_dir,
                    )
                    icon_path = game.best_icon_path
                else:
                    # IMPORT_MODE_INDIRECT
                    target_exe = epic_exe
                    target_start_dir = epic_start_dir
                    launch_options = launch_uri
                    icon_path = game.best_icon_path

                match = find_matching_steam_shortcut(game, shortcuts)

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
                                overwrite=False,
                            )
                            art_copied += len(copied)
                        updated += 1
                        self.checked_epic_keys.discard(game.relationship_id)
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
                            overwrite=False,
                        )
                        art_copied += len(copied)
                    added += 1
                    self.checked_epic_keys.discard(game.relationship_id)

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

        self.RefreshAll()

        summary_lines = [
            f"Mode: {mode_short_map[import_mode]}",
            f"Added: {added}",
            f"Updated: {updated}",
            f"Skipped (already in Steam): {skipped}",
        ]
        if skipped_no_exe:
            summary_lines.append(f"Skipped (not installed / no executable): {skipped_no_exe}")
        if fallback_indirect_count:
            summary_lines.append(f"Fell back to Epic (Indirect) for uninstalled games: {fallback_indirect_count}")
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
        remaining = [sc for i, sc in enumerate(self.steam_shortcuts) if i not in remove_set]

        try:
            backup_path = save_shortcuts(shortcuts_path, remaining, create_backup=do_backup)
        except Exception as exc:
            wx.MessageBox(f"Failed to save shortcuts.vdf:\n{exc}", "Save Error", wx.OK | wx.ICON_ERROR, self)
            return

        self.RefreshAll()
        msg = f"Removed {len(selected_indices)} shortcut(s)."
        if backup_path:
            msg += f" Backup: {os.path.basename(backup_path)}"
        self.SetStatusText(msg, 0)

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

    def OnInspectEpicGame(self, event: wx.Event) -> None:
        row = self.epicList.GetFirstSelected()
        if row == -1 or row >= len(self.filtered_epic_games):
            return
        g = self.filtered_epic_games[row]
        silent = self.cfgSilentLaunch.ReadBooleanValue()
        template = self.cfgLaunchUriTemplate.ReadStringValue() or ""
        epic_exe = self.cfgEpicLauncherExe.ReadStringValue() or ""
        matched = self.epic_match_map.get(g.relationship_id)

        fields = [
            ("Title", g.title),
            ("Relationship ID", g.relationship_id),
            ("Namespace / Item / App", f"{g.namespace_id} / {g.item_id} / {g.app_name}"),
            ("Install State", "Installed" if g.is_installed else "Uninstalled (Install on Demand)"),
            ("Install Directory", g.install_dir or "(not installed)"),
            ("Game Executable", g.full_exe_path or "(none)"),
            ("Steam Status", f"In Steam (matches '{matched[1].appname}')" if matched else "Not Imported"),
            ("Launcher Exe", epic_exe),
            ("Indirect Launch URI", g.build_launch_uri(silent=silent, template=template)),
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
        dlg.SetMinSize((680, 420))

        # Paths tab
        dlg.AddConfigItem("Paths", "Steam Install Directory:", self.cfgSteamPath)
        dlg.AddConfigItem("Paths", "Steam User Account ID:", self.cfgSteamAccountId)
        dlg.AddConfigItem("Paths", "Epic Launcher Executable:", self.cfgEpicLauncherExe)
        dlg.AddConfigItem("Paths", "Epic Launcher v2 Data Dir:", self.cfgEpicDataDir)
        dlg.AddConfigItem("Paths", "Epic Legacy Manifests Dir:", self.cfgEpicLegacyDir)
        dlg.AddConfigItem("Paths", "Python Executable (Streaming):", self.cfgPythonExe)
        dlg.AddConfigItem("Paths", "EpicGameLauncher.py Script:", self.cfgStreamLauncherScript)

        # Import Options tab
        dlg.AddConfigItem("Import Options", "Steam Collection / Tag:", self.cfgSteamTag)
        dlg.AddConfigItem("Import Options", "Silent Launch (&silent=true):", self.cfgSilentLaunch)
        dlg.AddConfigItem("Import Options", "Indirect Launch URI Template:", self.cfgLaunchUriTemplate)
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

        # Sync main window checkboxes with any changes made inside Configuration dialog
        self.chkHideDlc.SetValue(self.cfgHideDlc.ReadBooleanValue())
        self.chkHideImported.SetValue(self.cfgHideImported.ReadBooleanValue())
        self.chkInstalledOnly.SetValue(self.cfgInstalledOnly.ReadBooleanValue())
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
            "Scans your Epic Games library (installed and uninstalled owned games) and imports "
            "selected titles into Steam as non-Steam shortcuts using Epic Games Launcher's "
            "indirect URI launch (com.epicgames.launcher://apps/...), enabling install-on-demand "
            "directly from Steam.",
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
