"""
Epic Games library scanner and indirect launch URI builder.

Supports:
- Epic Games Launcher v2 (%LOCALAPPDATA%\\com.epicgames.eglv2):
  Reads library-cache.json (all owned games, installed and uninstalled),
  catalog-cache.json (titles, categories, DLC detection, artwork metadata),
  installations.jsonl (installed paths and executables), and cached cover art.
- Legacy Epic Games Launcher v1 manifests (*.item) as an additional/fallback source.

Generates indirect launch arguments matching Windows/EGL shortcuts like:
  TargetPath:    <EpicGamesLauncher.exe>
  StartDir:      <directory of EpicGamesLauncher.exe>
  LaunchOptions: com.epicgames.launcher://apps/{namespace}%3A{item_id}%3A{app_name}?action=launch&silent=true
so games can be launched or installed on demand directly from Steam.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import sys
import urllib.parse
import winreg
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from steam_shortcuts import SteamShortcut


DEFAULT_LAUNCH_URI_TEMPLATE = (
    "com.epicgames.launcher://apps/{namespace}%3A{item_id}%3A{app_name}?action=launch&silent=true"
)
DEFAULT_LAUNCH_URI_NO_SILENT = (
    "com.epicgames.launcher://apps/{namespace}%3A{item_id}%3A{app_name}?action=launch"
)


@dataclass
class EpicGame:
    title: str
    namespace_id: str
    item_id: str
    app_name: str
    is_installed: bool = False
    install_dir: str = ""
    launch_executable: str = ""
    launch_command: str = ""
    is_dlc_or_extra: bool = False
    categories: List[str] = field(default_factory=list)
    platforms: List[str] = field(default_factory=list)
    acquisition_date: str = ""
    portrait_image: str = ""
    wide_image: str = ""
    source: str = "EGLv2"

    @property
    def relationship_id(self) -> str:
        return f"{self.namespace_id}:{self.item_id}:{self.app_name}"

    @property
    def full_exe_path(self) -> str:
        if not self.install_dir or not self.launch_executable:
            return ""
        candidate = os.path.normpath(os.path.join(self.install_dir, self.launch_executable))
        return candidate if os.path.isfile(candidate) else ""

    @property
    def best_icon_path(self) -> str:
        """
        Choose the best local icon path for Steam:
        1. Installed game's executable (matches Death Stranding.lnk IconLocation)
        2. Local cached cover art image (Steam accepts .jpg/.png icons)
        3. Empty string
        """
        exe = self.full_exe_path
        if exe:
            return exe
        if self.portrait_image and os.path.isfile(self.portrait_image):
            return self.portrait_image
        if self.wide_image and os.path.isfile(self.wide_image):
            return self.wide_image
        return ""

    def build_launch_uri(
        self,
        silent: bool = True,
        template: Optional[str] = None,
    ) -> str:
        """
        Build the indirect com.epicgames.launcher://apps/... URI matching Death Stranding.lnk.
        """
        ns = urllib.parse.quote(self.namespace_id, safe="")
        iid = urllib.parse.quote(self.item_id, safe="")
        an = urllib.parse.quote(self.app_name, safe="")

        if template and template.strip():
            uri = template.strip().format(
                namespace=ns,
                item_id=iid,
                app_name=an,
            )
            if not silent:
                uri = re.sub(r"([?&])silent=true(&?)", lambda m: m.group(1) if m.group(2) else "", uri, flags=re.I)
                uri = uri.rstrip("?&")
            return uri

        if self.namespace_id and self.item_id and self.app_name:
            base_tpl = DEFAULT_LAUNCH_URI_TEMPLATE if silent else DEFAULT_LAUNCH_URI_NO_SILENT
            return base_tpl.format(namespace=ns, item_id=iid, app_name=an)

        # Fallback if a legacy manifest lacked namespace or item_id
        suffix = "?action=launch&silent=true" if silent else "?action=launch"
        return f"com.epicgames.launcher://apps/{an}{suffix}"


def normalize_title(text: str) -> str:
    """Normalize a game title for fuzzy duplicate matching (strips ® ™ punctuation/spaces)."""
    if not text:
        return ""
    cleaned = text.lower()
    cleaned = cleaned.replace("®", "").replace("™", "").replace("©", "")
    cleaned = re.sub(r"[^a-z0-9]+", "", cleaned)
    return cleaned


def detect_epic_launcher_exe() -> str:
    """
    Auto-detect EpicGamesLauncher.exe path.
    Checks the Windows com.epicgames.launcher protocol handler first (exact match for EGL v2),
    then falls back to standard EGL v2 and legacy EGL v1 install locations.
    """
    reg_checks = [
        (winreg.HKEY_CURRENT_USER, r"Software\Classes\com.epicgames.launcher\shell\open\command"),
        (winreg.HKEY_CLASSES_ROOT, r"com.epicgames.launcher\shell\open\command"),
    ]
    for hive, subkey in reg_checks:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                cmd, _ = winreg.QueryValueEx(key, "")
                if cmd:
                    # Extract executable path from e.g. '"C:\...\EpicGamesLauncher.exe" "%1"'
                    try:
                        parts = shlex.split(str(cmd), posix=False)
                        if parts:
                            exe_candidate = parts[0].strip('"')
                            if os.path.isfile(exe_candidate):
                                return os.path.normpath(exe_candidate)
                    except ValueError:
                        m = re.match(r'^"([^"]+)"', str(cmd).strip())
                        if m and os.path.isfile(m.group(1)):
                            return os.path.normpath(m.group(1))
        except OSError:
            continue

    local_appdata = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.path.join(local_appdata, "Epic Games", "Launcher", "EpicGamesLauncher.exe"),
        r"C:\Program Files (x86)\Epic Games\Launcher\Portal\Binaries\Win64\EpicGamesLauncher.exe",
        r"C:\Program Files (x86)\Epic Games\Launcher\Portal\Binaries\Win32\EpicGamesLauncher.exe",
        r"C:\Program Files\Epic Games\Launcher\Portal\Binaries\Win64\EpicGamesLauncher.exe",
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return os.path.normpath(candidate)
    return ""


def detect_eglv2_data_dir() -> str:
    """Auto-detect %LOCALAPPDATA%\\com.epicgames.eglv2."""
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    if local_appdata:
        candidate = os.path.join(local_appdata, "com.epicgames.eglv2")
        if os.path.isdir(candidate):
            return os.path.normpath(candidate)
    return ""


def detect_legacy_manifests_dir() -> str:
    """Auto-detect legacy Epic Games Launcher v1 Manifests directory if present."""
    candidates = [
        r"C:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests",
    ]
    for candidate in candidates:
        if os.path.isdir(candidate):
            return os.path.normpath(candidate)
    return ""


def detect_python_executable(prefer_windowless: bool = True) -> str:
    """
    Detect the Python executable for running EpicGameLauncher.py.
    Prefers pythonw.exe alongside the current interpreter so no console window flashes
    over Steam Big Picture / Remote Play streams.
    """
    current = os.path.normpath(sys.executable) if sys.executable else ""
    if prefer_windowless and current:
        pythonw = os.path.join(os.path.dirname(current), "pythonw.exe")
        if os.path.isfile(pythonw):
            return os.path.normpath(pythonw)
    return current


def detect_stream_launcher_script() -> str:
    """Return the default path to EpicGameLauncher.py alongside this module."""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, "EpicGameLauncher.py"))


def _quote_windows_arg(value: str) -> str:
    """
    Quote a Windows command-line argument safely for CreateProcess / CommandLineToArgvW.
    Strips trailing backslashes (except bare drive roots like 'C:\\') so they cannot
    escape the closing double quote.
    """
    cleaned = str(value).strip().strip('"')
    if len(cleaned) > 3:
        cleaned = cleaned.rstrip("\\")
    return f'"{cleaned}"'


def build_stream_launch_options(
    launcher_script: str,
    epic_launcher_exe: str,
    game: EpicGame,
    launch_uri: str,
    epic_data_dir: str = "",
    legacy_manifests_dir: str = "",
) -> str:
    """
    Build the Steam LaunchOptions string for invoking EpicGameLauncher.py via Python
    with all parameters needed to launch the Epic game and monitor its process(es).
    """
    parts: List[str] = [
        _quote_windows_arg(launcher_script),
        "--launcher",
        _quote_windows_arg(epic_launcher_exe),
        "--uri",
        _quote_windows_arg(launch_uri),
    ]
    if game.namespace_id:
        parts.extend(["--namespace", _quote_windows_arg(game.namespace_id)])
    if game.item_id:
        parts.extend(["--item-id", _quote_windows_arg(game.item_id)])
    if game.app_name:
        parts.extend(["--app-name", _quote_windows_arg(game.app_name)])
    if game.install_dir:
        parts.extend(["--install-dir", _quote_windows_arg(game.install_dir)])
    if game.launch_executable:
        parts.extend(["--game-exe", _quote_windows_arg(game.launch_executable)])
    if epic_data_dir:
        parts.extend(["--epic-data-dir", _quote_windows_arg(epic_data_dir)])
    if legacy_manifests_dir:
        parts.extend(["--legacy-manifests-dir", _quote_windows_arg(legacy_manifests_dir)])
    return " ".join(parts)


def _resolve_cached_image(images_dir: str, md5_hash: Optional[str]) -> str:
    if not images_dir or not md5_hash:
        return ""
    for ext in (".jpg", ".png", ".jpeg", ".webp"):
        p = os.path.join(images_dir, f"{md5_hash}{ext}")
        if os.path.isfile(p):
            return p
    return ""


def _load_eglv2_installations(eglv2_dir: str) -> Dict[str, dict]:
    """
    Load installed games from installations.jsonl keyed by:
    - relationship key 'namespace:itemId:artifactId'
    - itemId (as secondary lookup)
    """
    installs: Dict[str, dict] = {}
    inst_file = os.path.join(eglv2_dir, "installations.jsonl")
    if not os.path.isfile(inst_file):
        return installs
    try:
        with open(inst_file, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "installationId" not in rec:
                    continue
                ns = rec.get("namespace", "")
                iid = rec.get("itemId", "")
                aid = rec.get("artifactId", "")
                if ns and iid and aid:
                    installs[f"{ns}:{iid}:{aid}"] = rec
                if iid and iid not in installs:
                    installs[iid] = rec
    except OSError:
        pass
    return installs


def _find_eglv2_library_caches(eglv2_dir: str) -> List[str]:
    """Find library-cache.json files under cache/prod/account/*/ sorted newest first."""
    pattern = os.path.join(eglv2_dir, "cache", "prod", "account", "*", "library-cache.json")
    matches = glob.glob(pattern)
    matches.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return matches


def scan_eglv2_library(eglv2_dir: str) -> List[EpicGame]:
    """Scan all owned Epic games from Epic Games Launcher v2 local cache."""
    if not eglv2_dir or not os.path.isdir(eglv2_dir):
        return []

    library_files = _find_eglv2_library_caches(eglv2_dir)
    if not library_files:
        return []

    catalog_path = os.path.join(eglv2_dir, "cache", "prod", "catalog-cache.json")
    catalog_items: Dict[str, dict] = {}
    if os.path.isfile(catalog_path):
        try:
            with open(catalog_path, "r", encoding="utf-8", errors="replace") as f:
                cat_data = json.load(f)
                catalog_items = cat_data.get("items", {}) if isinstance(cat_data, dict) else {}
        except (OSError, json.JSONDecodeError):
            catalog_items = {}

    installations = _load_eglv2_installations(eglv2_dir)
    images_dir = os.path.join(eglv2_dir, "images")

    games_by_rel: Dict[str, EpicGame] = {}

    for lib_path in library_files:
        try:
            with open(lib_path, "r", encoding="utf-8", errors="replace") as f:
                lib_data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue

        items = lib_data.get("items", []) if isinstance(lib_data, dict) else []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            if entry.get("owned") is False:
                continue

            app_id = entry.get("appId") or {}
            ns = str(app_id.get("namespaceId") or "").strip()
            iid = str(app_id.get("itemId") or "").strip()
            an = str(app_id.get("appName") or "").strip()
            if not (ns and iid and an):
                continue

            rel_id = f"{ns}:{iid}:{an}"
            if rel_id in games_by_rel:
                continue

            cat_entry = catalog_items.get(iid) or {}
            cat_item = cat_entry.get("item") if isinstance(cat_entry, dict) else None
            cat_item = cat_item if isinstance(cat_item, dict) else {}

            title = str(entry.get("title") or cat_item.get("title") or an).strip()
            categories = [
                str(c.get("path"))
                for c in (cat_item.get("categories") or [])
                if isinstance(c, dict) and c.get("path")
            ]
            cat_set = set(categories)

            has_main_game = bool(cat_item.get("mainGameItem"))
            is_dlc_or_extra = (
                has_main_game
                or ("addons" in cat_set)
                or ("digitalextras" in cat_set)
                or ("engines" in cat_set)
                or (bool(cat_set) and "games" not in cat_set)
            )

            platforms_set = set()
            for rel_info in (cat_item.get("releaseInfo") or []):
                if isinstance(rel_info, dict):
                    for p in (rel_info.get("platform") or []):
                        if p:
                            platforms_set.add(str(p))

            portrait_img = ""
            wide_img = ""
            for ki in (cat_item.get("keyImages") or []):
                if not isinstance(ki, dict):
                    continue
                img_type = ki.get("type", "")
                md5 = ki.get("md5")
                resolved = _resolve_cached_image(images_dir, md5)
                if not resolved:
                    continue
                if img_type == "DieselGameBoxTall" and not portrait_img:
                    portrait_img = resolved
                elif img_type == "DieselGameBox" and not wide_img:
                    wide_img = resolved

            inst = installations.get(rel_id) or installations.get(iid)
            is_installed = False
            install_dir = ""
            launch_exe = ""
            launch_cmd = ""
            if inst and inst.get("complete", True):
                d = str(inst.get("dir") or "")
                if d and os.path.isdir(d):
                    is_installed = True
                    install_dir = d
                    launch_exe = str(inst.get("launchExecutable") or "")
                    launch_cmd = str(inst.get("launchCommand") or "").strip()

            games_by_rel[rel_id] = EpicGame(
                title=title,
                namespace_id=ns,
                item_id=iid,
                app_name=an,
                is_installed=is_installed,
                install_dir=install_dir,
                launch_executable=launch_exe,
                launch_command=launch_cmd,
                is_dlc_or_extra=is_dlc_or_extra,
                categories=sorted(cat_set),
                platforms=sorted(platforms_set),
                acquisition_date=str(entry.get("acquisitionDate") or ""),
                portrait_image=portrait_img,
                wide_image=wide_img,
                source="EGLv2",
            )

    return sorted(games_by_rel.values(), key=lambda g: g.title.lower())


def scan_legacy_manifests(manifests_dir: str) -> List[EpicGame]:
    """Scan installed games from legacy Epic Games Launcher v1 *.item manifest files."""
    if not manifests_dir or not os.path.isdir(manifests_dir):
        return []

    games: List[EpicGame] = []
    for item_path in glob.glob(os.path.join(manifests_dir, "*.item")):
        try:
            with open(item_path, "r", encoding="utf-8", errors="replace") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue

        ns = str(data.get("CatalogNamespace") or "").strip()
        iid = str(data.get("CatalogItemId") or "").strip()
        an = str(data.get("AppName") or "").strip()
        title = str(data.get("DisplayName") or an).strip()
        if not an:
            continue

        install_dir = str(data.get("InstallLocation") or "")
        launch_exe = str(data.get("LaunchExecutable") or "")
        launch_cmd = str(data.get("LaunchCommand") or "").strip()
        main_app = str(data.get("MainGameAppName") or "")
        is_dlc = bool(main_app and main_app != an)
        is_installed = bool(install_dir and os.path.isdir(install_dir))

        games.append(
            EpicGame(
                title=title,
                namespace_id=ns,
                item_id=iid,
                app_name=an,
                is_installed=is_installed,
                install_dir=install_dir,
                launch_executable=launch_exe,
                launch_command=launch_cmd,
                is_dlc_or_extra=is_dlc,
                categories=["games"] if not is_dlc else ["addons"],
                platforms=["Windows"],
                source="Legacy Manifest",
            )
        )

    games.sort(key=lambda g: g.title.lower())
    return games


def scan_epic_library(
    eglv2_dir: str = "",
    legacy_manifests_dir: str = "",
) -> List[EpicGame]:
    """
    Scan Epic Games library combining EGL v2 cache (all owned games, installed + uninstalled)
    with optional legacy manifest files.
    """
    games = scan_eglv2_library(eglv2_dir)
    seen_keys = {
        (g.namespace_id.lower(), g.item_id.lower(), g.app_name.lower())
        for g in games
    }
    seen_appnames = {g.app_name.lower() for g in games}

    if legacy_manifests_dir:
        for legacy in scan_legacy_manifests(legacy_manifests_dir):
            key = (legacy.namespace_id.lower(), legacy.item_id.lower(), legacy.app_name.lower())
            if key not in seen_keys and legacy.app_name.lower() not in seen_appnames:
                games.append(legacy)
                seen_keys.add(key)
                seen_appnames.add(legacy.app_name.lower())

    games.sort(key=lambda g: g.title.lower())
    return games


def find_matching_steam_shortcut(
    game: EpicGame,
    shortcuts: List[SteamShortcut],
) -> Optional[Tuple[int, SteamShortcut]]:
    """
    Find whether an EpicGame already exists in the Steam shortcuts list.
    Returns (index_in_shortcuts, SteamShortcut) or None.

    Matches by:
    1. Full indirect URI relationship ID (ns%3Aiid%3Aan or ns:iid:an)
    2. Legacy com.epicgames.launcher://apps/<appName> URI
    3. Installed executable path match
    4. Normalized game title match
    """
    rel_encoded = f"{game.namespace_id}%3a{game.item_id}%3a{game.app_name}".lower()
    rel_raw = f"{game.namespace_id}:{game.item_id}:{game.app_name}".lower()
    app_uri_prefix = f"com.epicgames.launcher://apps/{game.app_name}".lower()
    norm_game_title = normalize_title(game.title)
    norm_game_exe = os.path.normcase(os.path.normpath(game.full_exe_path)) if game.full_exe_path else ""

    # Pass 1: exact Epic URI match (highest confidence)
    for idx, sc in enumerate(shortcuts):
        combined = f"{sc.exe} {sc.launch_options}".lower()
        if game.namespace_id and game.item_id and (rel_encoded in combined or rel_raw in combined):
            return idx, sc
        if app_uri_prefix in combined:
            # Ensure app_name boundary so short names don't falsely prefix-match
            after_idx = combined.find(app_uri_prefix) + len(app_uri_prefix)
            if after_idx >= len(combined) or combined[after_idx] in ("?", '"', "'", " ", "&", "/"):
                return idx, sc

    # Pass 2: installed exe path match
    if norm_game_exe:
        for idx, sc in enumerate(shortcuts):
            sc_exe = sc.exe.strip().strip('"')
            if sc_exe:
                # Strip trailing args after closing quote if exe was '"path" -arg'
                m = re.match(r'^"([^"]+)"', sc.exe.strip())
                clean_exe = m.group(1) if m else sc_exe
                if os.path.normcase(os.path.normpath(clean_exe)) == norm_game_exe:
                    return idx, sc
            sc_icon = sc.icon.strip().strip('"')
            if sc_icon and os.path.normcase(os.path.normpath(sc_icon)) == norm_game_exe:
                return idx, sc

    # Pass 3: normalized title match (skip shortcuts explicitly belonging to another store)
    if norm_game_title:
        for idx, sc in enumerate(shortcuts):
            lt = sc.launch_type
            if lt.startswith("Ubisoft ") or lt.startswith("EA ") or lt == "Origin":
                continue
            if normalize_title(sc.appname) == norm_game_title:
                return idx, sc

    return None
