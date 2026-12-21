"""
EA App (EALauncher) library scanner, indirect URI builder, and Steam shortcut matcher.

Supports multiple local discovery sources (Windows, pure standard library):
1. C:\\ProgramData\\Origin\\LocalContent\\*\\*.dat — provides Offer IDs and install paths
   for both installed and previously-installed (on-demand) EA/Origin games.
2. Windows Registry (HKLM\\SOFTWARE\\WOW6432Node\\EA Games, Electronic Arts, and
   Uninstall entries published by Electronic Arts) + each installed game's
   __Installer\\installerdata.xml manifest (title, contentID, runtime launcher exe/args).
3. Configurable EA Games install directory (auto-detected from EA Desktop's machine.ini
   and standard EA Games / Origin Games paths) scanning for __Installer\\installerdata.xml.
4. EA Desktop catalog logs (C:\\ProgramData\\EA Desktop\\Logs\\EABackgroundServiceVerbose.log
   and %LOCALAPPDATA%\\Electronic Arts\\EA Desktop\\Logs\\EADesktopVerbose.log) —
   provides owned uninstalled and installed Offer IDs, slugs, and base-game vs DLC
   classification.
5. Optional user folder of '.url' shortcuts pointing to origin2:// or origin:// URIs.
6. Local SplashArtwork cache (%LOCALAPPDATA%\\Electronic Arts\\EA Desktop\\SplashArtwork)
   resolved via SHA-256 of offer_id / content_id for Steam hero and logo artwork.

Indirect launch format:
  TargetPath:    <EALauncher.exe>
  StartDir:      <directory of EALauncher.exe>
  LaunchOptions: origin2://game/launch?offerIds={offer_id}
"""

from __future__ import annotations

import configparser
import glob
import hashlib
import os
import re
import shlex
import winreg
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from epic_library import _quote_windows_arg, normalize_title
from steam_shortcuts import SteamShortcut


DEFAULT_EA_URI_TEMPLATE = "origin2://game/launch?offerIds={offer_id}"

_NON_GAME_EXES = {
    "unins000.exe",
    "uninstall.exe",
    "touchup.exe",
    "cleanup.exe",
    "easetup.exe",
    "ealauncher.exe",
    "eadesktop.exe",
    "eabackgroundservice.exe",
    "errorreporter.exe",
    "eacrashreporter.exe",
    "activationui.exe",
    "crashhandler.exe",
    "crashreportclient.exe",
    "igoproxy.exe",
    "igoproxy64.exe",
    "ue4prereqsetup_x64.exe",
    "ueprereqsetup_x64.exe",
    "vc_redist.x64.exe",
    "vc_redist.x86.exe",
    "vcredist_x64.exe",
    "vcredist_x86.exe",
    "dxsetup.exe",
    "dotnetfx35.exe",
    "eaanticheat.installer.exe",
    "eaanticheat.gameserviceinstaller.exe",
    "pbsetup.exe",
    "pbsvc.exe",
}

_EXCLUDED_REG_SUBKEYS = {
    "ea core",
    "ea desktop",
    "ea games",
    "eadm",
    "electronic arts",
    "origin",
    "ea app",
}


@dataclass
class EAGame:
    title: str
    offer_id: str = ""
    content_id: str = ""
    slug: str = ""
    is_installed: bool = False
    install_dir: str = ""
    launch_executable: str = ""
    launch_command: str = ""
    icon_path: str = ""
    portrait_image: str = ""
    wide_image: str = ""
    hero_image: str = ""
    logo_image: str = ""
    is_dlc_or_extra: bool = False
    categories: List[str] = field(default_factory=lambda: ["games"])
    source: str = "Registry"

    @property
    def relationship_id(self) -> str:
        if self.offer_id:
            return f"ea:{self.offer_id}"
        if self.content_id:
            return f"ea:cid:{self.content_id}"
        return f"ea:title:{normalize_title(self.title)}"

    @property
    def has_launch_id(self) -> bool:
        return bool(self.offer_id.strip() or self.content_id.strip())

    @property
    def full_exe_path(self) -> str:
        if self.launch_executable:
            if os.path.isabs(self.launch_executable) and os.path.isfile(self.launch_executable):
                return os.path.normpath(self.launch_executable)
            if self.install_dir:
                candidate = os.path.normpath(os.path.join(self.install_dir, self.launch_executable))
                if os.path.isfile(candidate):
                    return candidate
        if self.is_installed and self.install_dir and os.path.isdir(self.install_dir):
            guessed = guess_main_ea_executable(self.install_dir, self.title)
            if guessed:
                return guessed
        return ""

    @property
    def best_icon_path(self) -> str:
        exe = self.full_exe_path
        if exe:
            return exe
        if self.icon_path and os.path.isfile(self.icon_path):
            return self.icon_path
        if self.logo_image and os.path.isfile(self.logo_image):
            return self.logo_image
        if self.hero_image and os.path.isfile(self.hero_image):
            return self.hero_image
        return ""

    def build_launch_uri(self, template: Optional[str] = None) -> str:
        oid = self.offer_id.strip()
        cid = self.content_id.strip()
        if oid:
            tpl = (template or "").strip() or DEFAULT_EA_URI_TEMPLATE
            try:
                return tpl.format(offer_id=oid, content_id=cid)
            except (KeyError, ValueError):
                return DEFAULT_EA_URI_TEMPLATE.format(offer_id=oid)
        if cid:
            return f"origin2://game/launch?contentIds={cid}"
        return ""


def normalize_offer_id_from_dat_stem(stem: str) -> str:
    """
    Convert a sanitized Origin/EA LocalContent .dat filename stem back into a valid Offer ID.
    Examples:
      'OFB-EAST52210'         -> 'OFB-EAST:52210'
      'DR225126100'           -> 'DR:225126100'
      'Origin.OFR.50.0001665' -> 'Origin.OFR.50.0001665'
    """
    cleaned = stem.strip()
    if ":" in cleaned or cleaned.lower().startswith("origin."):
        return cleaned
    m = re.match(r"^(OFB-[A-Z]+|DR|SIMS3)(\d+)$", cleaned, re.IGNORECASE)
    if m:
        return f"{m.group(1).upper()}:{m.group(2)}"
    return cleaned


def guess_main_ea_executable(install_dir: str, title: str = "") -> str:
    """Heuristically locate the main game executable inside an EA game's install directory."""
    if not install_dir or not os.path.isdir(install_dir):
        return ""

    norm_title = normalize_title(title)
    candidates: List[Tuple[int, int, str]] = []

    for root, dirs, files in os.walk(install_dir):
        depth = root[len(install_dir):].count(os.sep)
        if depth > 5:
            dirs[:] = []
            continue
        dirs[:] = [
            d for d in dirs
            if d.lower() not in {"__installer", "support", "redist", "_commonredist", "directx", "vcredist", "eaanticheat"}
        ]
        for fname in files:
            fl = fname.lower()
            if not fl.endswith(".exe"):
                continue
            if (
                fl in _NON_GAME_EXES
                or "unins" in fl
                or "setup" in fl
                or "redist" in fl
                or "crash" in fl
                or "touchup" in fl
                or "config" in fl
                or "worldbuilder" in fl
            ):
                continue
            full = os.path.normpath(os.path.join(root, fname))
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0

            stem_norm = normalize_title(os.path.splitext(fname)[0])
            score = 0
            if norm_title and stem_norm and (stem_norm in norm_title or norm_title in stem_norm):
                score += 100
            if depth == 0:
                score += 20
            elif any(tok in root[len(install_dir):].lower() for tok in ("bin", "game")):
                score += 15
            if "64" in fl or "shipping" in fl:
                score += 10
            if "launcher" in fl:
                score += 5
            candidates.append((score, size, full))

    if not candidates:
        return ""
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def detect_ea_launcher_exe() -> str:
    """Auto-detect EALauncher.exe from Windows Registry or standard locations."""
    for subkey in (
        r"SOFTWARE\Electronic Arts\EA Desktop",
        r"SOFTWARE\WOW6432Node\Electronic Arts\EA Desktop",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
                for val_name in ("LauncherAppPath", "DesktopAppPath", "ClientPath"):
                    try:
                        val, _ = winreg.QueryValueEx(key, val_name)
                        if val and os.path.isfile(str(val)):
                            return os.path.normpath(str(val))
                    except OSError:
                        continue
        except OSError:
            continue

    for hive, subkey in (
        (winreg.HKEY_CLASSES_ROOT, r"origin2\shell\open\command"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Classes\origin2\shell\open\command"),
        (winreg.HKEY_CLASSES_ROOT, r"origin\shell\open\command"),
    ):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                cmd, _ = winreg.QueryValueEx(key, "")
                if cmd:
                    try:
                        parts = shlex.split(str(cmd), posix=False)
                        if parts:
                            candidate = parts[0].strip('"')
                            if os.path.isfile(candidate):
                                return os.path.normpath(candidate)
                    except ValueError:
                        m = re.match(r'^"?([^"]+\.exe)"?', str(cmd).strip(), re.IGNORECASE)
                        if m and os.path.isfile(m.group(1)):
                            return os.path.normpath(m.group(1))
        except OSError:
            continue

    for candidate in (
        r"C:\Program Files\Electronic Arts\EA Desktop\EA Desktop\EALauncher.exe",
        r"C:\Program Files\Electronic Arts\EA Desktop\EA Desktop\EADesktop.exe",
    ):
        if os.path.isfile(candidate):
            return os.path.normpath(candidate)
    return ""


def detect_ea_data_dir() -> str:
    """Auto-detect %LOCALAPPDATA%\\Electronic Arts\\EA Desktop."""
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    if local_appdata:
        candidate = os.path.join(local_appdata, "Electronic Arts", "EA Desktop")
        if os.path.isdir(candidate):
            return os.path.normpath(candidate)
    return ""


def detect_ea_games_dir() -> str:
    """Auto-detect EA Games default installation directory from machine.ini or standard folders."""
    machine_ini = r"C:\ProgramData\EA Desktop\machine.ini"
    if os.path.isfile(machine_ini):
        try:
            with open(machine_ini, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.lower().startswith("machine.downloadinplacedir="):
                        val = line.split("=", 1)[1].strip()
                        if val:
                            norm = os.path.normpath(val)
                            if os.path.isdir(norm):
                                return norm
                            parent = os.path.dirname(norm)
                            if parent and os.path.isdir(parent):
                                return parent
        except OSError:
            pass

    for candidate in (
        r"C:\Program Files\EA Games",
        r"C:\Program Files (x86)\Origin Games",
    ):
        if os.path.isdir(candidate):
            return os.path.normpath(candidate)
    return ""


def detect_ea_stream_launcher_script() -> str:
    """Return the default path to EAGameLauncher.py alongside this module."""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, "EAGameLauncher.py"))


def build_ea_stream_launch_options(
    launcher_script: str,
    ea_launcher_exe: str,
    game: EAGame,
    launch_uri: str,
) -> str:
    """
    Build the Steam LaunchOptions string for invoking EAGameLauncher.py via Python
    with all parameters needed to launch the EA game and monitor its process(es).
    """
    parts: List[str] = [
        _quote_windows_arg(launcher_script),
        "--launcher",
        _quote_windows_arg(ea_launcher_exe),
        "--uri",
        _quote_windows_arg(launch_uri),
    ]
    if game.offer_id:
        parts.extend(["--offer-id", _quote_windows_arg(game.offer_id)])
    if game.content_id:
        parts.extend(["--content-id", _quote_windows_arg(game.content_id)])
    if game.install_dir:
        parts.extend(["--install-dir", _quote_windows_arg(game.install_dir)])
    if game.launch_executable:
        parts.extend(["--game-exe", _quote_windows_arg(game.launch_executable)])
    return " ".join(parts)


# ----------------------------------------------------------------------
# Manifest (__Installer\installerdata.xml) & SplashArtwork Helpers
# ----------------------------------------------------------------------
def _resolve_registry_macro_path(raw_path: str, install_dir: str) -> str:
    """
    Resolve EA manifest filePath macros like:
      '[HKEY_LOCAL_MACHINE\\SOFTWARE\\Electronic Arts\\Dead Space\\Install Dir]Dead Space.exe'
    """
    cleaned = raw_path.strip()
    if not cleaned:
        return ""

    m = re.match(r"^\[HKEY_LOCAL_MACHINE\\(.+)\](.*)$", cleaned, re.IGNORECASE)
    if m:
        reg_spec = m.group(1)
        rel_tail = m.group(2).lstrip("\\/")
        if "\\" in reg_spec:
            subkey, val_name = reg_spec.rsplit("\\", 1)
            for candidate_key in (subkey, subkey.replace("SOFTWARE\\", "SOFTWARE\\WOW6432Node\\", 1)):
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, candidate_key) as key:
                        base_val, _ = winreg.QueryValueEx(key, val_name)
                        if base_val:
                            joined = os.path.normpath(os.path.join(str(base_val), rel_tail))
                            if os.path.isfile(joined):
                                return joined
                except OSError:
                    continue
        # Fallback: resolve tail directly inside known install_dir
        if install_dir and rel_tail:
            joined = os.path.normpath(os.path.join(install_dir, rel_tail))
            if os.path.isfile(joined):
                return joined
        return rel_tail

    rel = cleaned.lstrip("\\/")
    if install_dir:
        joined = os.path.normpath(os.path.join(install_dir, rel))
        if os.path.isfile(joined):
            return joined
    return rel


def _parse_installerdata_xml(install_dir: str) -> Dict[str, str]:
    """
    Parse <install_dir>\\__Installer\\installerdata.xml (supports UTF-16 and UTF-8).
    Returns dict with keys: title, content_id, launch_exe, launch_params.
    """
    info: Dict[str, str] = {}
    xml_path = os.path.join(install_dir, "__Installer", "installerdata.xml")
    if not os.path.isfile(xml_path):
        return info

    try:
        with open(xml_path, "rb") as f:
            raw = f.read()
    except OSError:
        return info

    enc = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        root = ET.fromstring(raw.decode(enc, errors="replace"))
    except ET.ParseError:
        return info

    # Content ID
    for cid_el in root.findall(".//contentID"):
        if cid_el.text and cid_el.text.strip():
            info["content_id"] = cid_el.text.strip()
            break

    # Title (prefer en_US)
    title = ""
    for li in root.findall(".//localeInfo"):
        if li.attrib.get("locale", "").lower() == "en_us":
            t = li.find("title")
            if t is not None and t.text and t.text.strip():
                title = t.text.strip()
                break
    if not title:
        for gt in root.findall(".//gameTitle"):
            if gt.attrib.get("locale", "").lower() == "en_us" and gt.text and gt.text.strip():
                title = gt.text.strip()
                break
    if not title:
        for tag in (".//localeInfo/title", ".//gameTitle"):
            t = root.find(tag)
            if t is not None and t.text and t.text.strip():
                title = t.text.strip()
                break
    if title:
        info["title"] = title

    # Runtime launcher executable and parameters
    for launcher in root.findall(".//runtime/launcher"):
        fp = (launcher.findtext("filePath") or "").strip()
        if not fp:
            continue
        resolved = _resolve_registry_macro_path(fp, install_dir)
        if resolved:
            info["launch_exe"] = resolved
            params = (launcher.findtext("parameters") or "").strip()
            if params:
                info["launch_params"] = params
            break

    return info


def _resolve_ea_splash_artwork(
    ea_data_dir: str,
    offer_id: str = "",
    content_id: str = "",
) -> Tuple[str, str]:
    """
    Look up local EA Desktop SplashArtwork (-hero.jpg and -logo.png) by SHA-256 of
    offer_id or content_id (following .alias redirects if present).
    """
    if not ea_data_dir:
        return "", ""
    splash_dir = os.path.join(ea_data_dir, "SplashArtwork")
    if not os.path.isdir(splash_dir):
        return "", ""

    candidate_hashes: List[str] = []
    for raw_id in (offer_id, content_id):
        cleaned = raw_id.strip()
        if not cleaned:
            continue
        h = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        candidate_hashes.append(h)
        alias_path = os.path.join(splash_dir, f"{h}.alias")
        if os.path.isfile(alias_path):
            try:
                with open(alias_path, "r", encoding="utf-8", errors="ignore") as f:
                    target_h = f.read().strip()
                if target_h and target_h not in candidate_hashes:
                    candidate_hashes.append(target_h)
            except OSError:
                pass

    hero_img = ""
    logo_img = ""
    for h in candidate_hashes:
        if not hero_img:
            for ext in (".jpg", ".png", ".jpeg"):
                p = os.path.join(splash_dir, f"{h}-hero{ext}")
                if os.path.isfile(p):
                    hero_img = p
                    break
        if not logo_img:
            for ext in (".png", ".jpg"):
                p = os.path.join(splash_dir, f"{h}-logo{ext}")
                if os.path.isfile(p):
                    logo_img = p
                    break
        if hero_img and logo_img:
            break

    return hero_img, logo_img


def _extract_install_dir_from_dat(dat_path: str) -> str:
    try:
        with open(dat_path, "rb") as f:
            raw = f.read()
    except OSError:
        return ""
    text = raw.decode("utf-16be", errors="ignore")
    m = re.search(r"([A-Za-z]:\\[^\x00\r\n]{2,240})", text)
    if m:
        return os.path.normpath(m.group(1).strip())
    return ""


# ----------------------------------------------------------------------
# Individual Discovery Sources
# ----------------------------------------------------------------------
def scan_origin_local_content(local_content_dir: str = r"C:\ProgramData\Origin\LocalContent") -> List[EAGame]:
    """Scan C:\\ProgramData\\Origin\\LocalContent\\*\\*.dat for EA/Origin games and Offer IDs."""
    if not local_content_dir or not os.path.isdir(local_content_dir):
        return []

    games: List[EAGame] = []
    for folder in sorted(os.listdir(local_content_dir)):
        folder_path = os.path.join(local_content_dir, folder)
        if not os.path.isdir(folder_path):
            continue
        dats = sorted(glob.glob(os.path.join(folder_path, "*.dat")))
        if not dats:
            continue

        dat_path = dats[0]
        stem = os.path.splitext(os.path.basename(dat_path))[0]
        offer_id = normalize_offer_id_from_dat_stem(stem)
        idir = _extract_install_dir_from_dat(dat_path)
        is_installed = bool(idir and os.path.isdir(idir))

        xml_info = _parse_installerdata_xml(idir) if is_installed else {}
        title = xml_info.get("title") or folder
        content_id = xml_info.get("content_id", "")
        launch_exe = xml_info.get("launch_exe", "")
        launch_cmd = xml_info.get("launch_params", "")
        is_dlc = bool(re.search(r"\b(additional content|dlc|soundtrack|artbook|bonus content)\b", title, re.IGNORECASE))

        games.append(
            EAGame(
                title=title,
                offer_id=offer_id,
                content_id=content_id,
                is_installed=is_installed,
                install_dir=idir if is_installed else "",
                launch_executable=launch_exe,
                launch_command=launch_cmd,
                is_dlc_or_extra=is_dlc,
                source="LocalContent",
            )
        )

    return games


def scan_ea_registry() -> List[EAGame]:
    """Scan installed EA games from Windows Registry (EA Games, Electronic Arts, Uninstall)."""
    by_dir: Dict[str, EAGame] = {}

    def _add_from_dir(reg_name: str, idir: str, icon_path: str = "") -> None:
        if not idir or not os.path.isdir(idir):
            return
        norm_dir = os.path.normpath(idir)
        dir_key = os.path.normcase(norm_dir)
        # Skip the EA Desktop client install itself
        if os.path.isfile(os.path.join(norm_dir, "EA Desktop", "EALauncher.exe")) or os.path.isfile(
            os.path.join(norm_dir, "EALauncher.exe")
        ):
            return

        xml_info = _parse_installerdata_xml(norm_dir)
        # Require either installerdata.xml or a non-empty icon/name that isn't an EA runtime component
        if not xml_info and reg_name.lower() in _EXCLUDED_REG_SUBKEYS:
            return

        title = xml_info.get("title") or reg_name or os.path.basename(norm_dir)
        is_dlc = bool(re.search(r"\b(additional content|dlc|soundtrack|artbook|bonus content)\b", title, re.IGNORECASE))

        existing = by_dir.get(dir_key)
        if existing is not None:
            if not existing.icon_path and icon_path:
                existing.icon_path = icon_path
            if not existing.content_id and xml_info.get("content_id"):
                existing.content_id = xml_info["content_id"]
            if not existing.launch_executable and xml_info.get("launch_exe"):
                existing.launch_executable = xml_info["launch_exe"]
            return

        by_dir[dir_key] = EAGame(
            title=title,
            content_id=xml_info.get("content_id", ""),
            is_installed=True,
            install_dir=norm_dir,
            launch_executable=xml_info.get("launch_exe", ""),
            launch_command=xml_info.get("launch_params", ""),
            icon_path=icon_path,
            is_dlc_or_extra=is_dlc,
            source="Registry",
        )

    # 1. EA Games & Electronic Arts registry keys
    for sub in (
        r"SOFTWARE\EA Games",
        r"SOFTWARE\WOW6432Node\EA Games",
        r"SOFTWARE\Electronic Arts",
        r"SOFTWARE\WOW6432Node\Electronic Arts",
        r"SOFTWARE\Maxis",
        r"SOFTWARE\WOW6432Node\Maxis",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, sub) as k:
                i = 0
                while True:
                    try:
                        name = winreg.EnumKey(k, i)
                        i += 1
                    except OSError:
                        break
                    if name.lower() in _EXCLUDED_REG_SUBKEYS:
                        continue
                    try:
                        with winreg.OpenKey(k, name) as gk:
                            for vn in ("Install Dir", "InstallDir", "InstallLocation"):
                                try:
                                    val, _ = winreg.QueryValueEx(gk, vn)
                                    if val and os.path.isdir(str(val)):
                                        _add_from_dir(name, str(val))
                                        break
                                except OSError:
                                    continue
                    except OSError:
                        continue
        except OSError:
            continue

    # 2. Windows Uninstall entries published by Electronic Arts
    for sub in (
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, sub) as k:
                i = 0
                while True:
                    try:
                        sk = winreg.EnumKey(k, i)
                        i += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(k, sk) as item:
                            pub = ""
                            try:
                                pub = str(winreg.QueryValueEx(item, "Publisher")[0])
                            except OSError:
                                pass
                            if "electronic arts" not in pub.lower():
                                continue
                            dn = ""
                            il = ""
                            icon = ""
                            try:
                                dn = str(winreg.QueryValueEx(item, "DisplayName")[0]).strip()
                            except OSError:
                                pass
                            if dn.lower() in {"ea app", "origin", "ea desktop"}:
                                continue
                            try:
                                il = str(winreg.QueryValueEx(item, "InstallLocation")[0]).strip()
                            except OSError:
                                pass
                            try:
                                raw_icon = str(winreg.QueryValueEx(item, "DisplayIcon")[0]).split(",")[0].strip().strip('"')
                                if raw_icon and os.path.isfile(raw_icon):
                                    icon = os.path.normpath(raw_icon)
                            except OSError:
                                pass
                            if il and os.path.isdir(il):
                                _add_from_dir(dn, il, icon_path=icon)
                    except OSError:
                        continue
        except OSError:
            continue

    return list(by_dir.values())


def scan_ea_install_directory(ea_games_dir: str) -> List[EAGame]:
    """Scan an EA Games root directory for subfolders containing __Installer\\installerdata.xml."""
    if not ea_games_dir or not os.path.isdir(ea_games_dir):
        return []

    games: List[EAGame] = []
    candidates = [ea_games_dir]
    try:
        for entry in os.listdir(ea_games_dir):
            full = os.path.join(ea_games_dir, entry)
            if os.path.isdir(full):
                candidates.append(full)
    except OSError:
        return []

    for cand in candidates:
        xml_info = _parse_installerdata_xml(cand)
        if not xml_info:
            continue
        title = xml_info.get("title") or os.path.basename(cand)
        is_dlc = bool(re.search(r"\b(additional content|dlc|soundtrack|artbook|bonus content)\b", title, re.IGNORECASE))
        games.append(
            EAGame(
                title=title,
                content_id=xml_info.get("content_id", ""),
                is_installed=True,
                install_dir=os.path.normpath(cand),
                launch_executable=xml_info.get("launch_exe", ""),
                launch_command=xml_info.get("launch_params", ""),
                is_dlc_or_extra=is_dlc,
                source="InstallDir",
            )
        )

    return games


def scan_ea_shortcuts_dir(shortcuts_dir: str) -> List[EAGame]:
    """Scan an optional directory of Windows .url shortcuts pointing to origin2:// or origin:// URIs."""
    if not shortcuts_dir or not os.path.isdir(shortcuts_dir):
        return []

    games: List[EAGame] = []
    for url_path in glob.glob(os.path.join(shortcuts_dir, "*.url")):
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(url_path, encoding="utf-8")
        except (OSError, configparser.Error):
            try:
                parser.read(url_path, encoding="cp1252")
            except (OSError, configparser.Error):
                continue
        if not parser.has_section("InternetShortcut"):
            continue
        url = parser.get("InternetShortcut", "URL", fallback="").strip()
        offer_id = ""
        m1 = re.search(r"offerIds=([^&\s\"']+)", url, re.IGNORECASE)
        if m1:
            offer_id = m1.group(1).split(",")[0].strip()
        else:
            m2 = re.search(r"origin://launchgamejump/([^/?&\s\"']+)", url, re.IGNORECASE)
            if m2:
                offer_id = m2.group(1).strip()
        if not offer_id:
            continue
        title = os.path.splitext(os.path.basename(url_path))[0].strip()
        icon_file = parser.get("InternetShortcut", "IconFile", fallback="").strip().strip('"')
        icon_path = os.path.normpath(icon_file) if (icon_file and os.path.isfile(icon_file)) else ""
        games.append(
            EAGame(
                title=title,
                offer_id=offer_id,
                icon_path=icon_path,
                source="Shortcuts",
            )
        )
    return games


_SLUG_LOWERCASE_WORDS = {
    "a",
    "an",
    "and",
    "as",
    "at",
    "by",
    "for",
    "from",
    "in",
    "into",
    "of",
    "on",
    "or",
    "the",
    "to",
    "with",
}

_SLUG_UPPERCASE_WORDS = {
    "ii",
    "iii",
    "iv",
    "v",
    "vi",
    "vii",
    "viii",
    "ix",
    "x",
    "ea",
    "fc",
    "f1",
    "nhl",
    "nfl",
    "nba",
    "ufc",
    "pga",
    "wrc",
    "dlc",
    "hd",
    "vr",
    "rpg",
}

_CATALOG_DLC_PATTERN = re.compile(
    r"(?:^|[\s\-_])("
    r"additional[\s\-_]+content|dlc|expansion|season[\s\-_]+pass|soundtrack|"
    r"artbook|bonus[\s\-_]+content|editor|pack|kit|bundle|upgrade|avatar|"
    r"shortcut|booster|currency|points|coins|preorder|pre[\s\-_]+order|skin|"
    r"weapon|map[\s\-_]+pack|ost"
    r")(?:$|[\s\-_])",
    re.IGNORECASE,
)


def _slug_to_title(slug: str) -> str:
    """Convert an EA catalog slug (e.g. 'dead-in-bermuda') into a clean display title."""
    tokens = [t for t in re.split(r"[\-_]+", slug.strip()) if t]
    if not tokens:
        return slug.strip()

    formatted: List[str] = []
    last_idx = len(tokens) - 1
    for i, tok in enumerate(tokens):
        low = tok.lower()
        if low == "vs":
            formatted.append("vs.")
        elif low in _SLUG_UPPERCASE_WORDS:
            formatted.append(low.upper())
        elif 0 < i < last_idx and low in _SLUG_LOWERCASE_WORDS:
            formatted.append(low)
        else:
            formatted.append(tok[0].upper() + tok[1:].lower())
    return " ".join(formatted)


def scan_ea_catalog_logs(
    ea_programdata_dir: str = r"C:\ProgramData\EA Desktop",
    ea_data_dir: str = "",
) -> List[EAGame]:
    """
    Scan EA Desktop's plaintext verbose logs for the full owned EA library
    (including uninstalled games not present in legacy Origin LocalContent):
      1. <ea_programdata_dir>\\Logs\\EABackgroundServiceVerbose.log (and .bak):
         parseCatalogQueryResponse lines with offer ID, slug, and baseGameSlug.
      2. <ea_data_dir>\\Logs\\EADesktopVerbose.log (and .bak):
         getGameStatusV2 lines with offerId and slug (secondary fallback).
    """
    # Map offer_id_lower -> (offer_id, slug, base_slug, has_exact_base_slug)
    entries: Dict[str, Tuple[str, str, str, bool]] = {}

    bg_pattern = re.compile(
        r"offer \[([^\]]+)\] has slug \[([^\]]+)\] and baseGameSlug \[([^\]]*)\]"
    )
    if ea_programdata_dir:
        bg_logs_dir = os.path.join(ea_programdata_dir, "Logs")
        # Read .bak first, then .log so the newest log overrides older mappings.
        for fname in ("EABackgroundServiceVerbose.bak", "EABackgroundServiceVerbose.log"):
            log_path = os.path.join(bg_logs_dir, fname)
            if not os.path.isfile(log_path):
                continue
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if "has slug [" not in line:
                            continue
                        m = bg_pattern.search(line)
                        if not m:
                            continue
                        offer_id = m.group(1).strip()
                        slug = m.group(2).strip()
                        base_slug = m.group(3).strip()
                        if offer_id and slug:
                            entries[offer_id.lower()] = (offer_id, slug, base_slug, True)
            except OSError:
                continue

    # Secondary fallback: EADesktopVerbose.log (only for offers not already parsed above)
    data_dir = ea_data_dir or detect_ea_data_dir()
    desktop_pattern = re.compile(r"offerId=\[([^\]]+)\]\s+slug=\[([^\]]+)\]")
    if data_dir:
        desktop_logs_dir = os.path.join(data_dir, "Logs")
        for fname in ("EADesktopVerbose.bak", "EADesktopVerbose.log"):
            log_path = os.path.join(desktop_logs_dir, fname)
            if not os.path.isfile(log_path):
                continue
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if "offerId=[" not in line or "slug=[" not in line:
                            continue
                        m = desktop_pattern.search(line)
                        if not m:
                            continue
                        offer_id = m.group(1).strip()
                        slug = m.group(2).strip()
                        key = offer_id.lower()
                        if offer_id and slug and key not in entries:
                            entries[key] = (offer_id, slug, "", False)
            except OSError:
                continue

    if not entries:
        return []

    # Sort deterministically: base games first, preferring Origin.OFR.* offers over legacy
    # OFB-EAST/DR offers when multiple entitlements share the exact same base slug.
    def _entry_sort_key(item: Tuple[str, str, str, bool]) -> Tuple[int, str, int, str]:
        offer_id, slug, base_slug, has_base = item
        if has_base:
            is_dlc = bool(base_slug and slug.lower() != base_slug.lower())
        else:
            is_dlc = bool(_CATALOG_DLC_PATTERN.search(slug))
        # Prefer newer Origin.OFR.* offer IDs when deduplicating uninstalled base offers
        offer_rank = 0 if offer_id.lower().startswith("origin.ofr.") else 1
        return (1 if is_dlc else 0, slug.lower(), offer_rank, offer_id.lower())

    games: List[EAGame] = []
    for offer_id, slug, base_slug, has_base in sorted(entries.values(), key=_entry_sort_key):
        if has_base:
            is_dlc = bool(base_slug and slug.lower() != base_slug.lower())
        else:
            is_dlc = bool(_CATALOG_DLC_PATTERN.search(slug))
        title = _slug_to_title(slug)
        games.append(
            EAGame(
                title=title,
                offer_id=offer_id,
                slug=slug,
                is_installed=False,
                is_dlc_or_extra=is_dlc,
                source="CatalogLog",
            )
        )

    return games


# ----------------------------------------------------------------------
# Combined Scanner & Steam Shortcut Matching
# ----------------------------------------------------------------------
def scan_ea_library(
    ea_data_dir: str = "",
    ea_games_dir: str = "",
    local_content_dir: str = r"C:\ProgramData\Origin\LocalContent",
    shortcuts_dir: str = "",
    custom_offer_ids: Optional[Dict[str, str]] = None,
    ea_programdata_dir: str = r"C:\ProgramData\EA Desktop",
) -> List[EAGame]:
    """
    Combine all local EA / Origin discovery sources into a unified, deduplicated list,
    enriched with local SplashArtwork hero & logo images.
    """
    merged_by_offer: Dict[str, EAGame] = {}
    merged_by_dir: Dict[str, EAGame] = {}
    merged_by_cid: Dict[str, EAGame] = {}
    merged_by_slug: Dict[str, EAGame] = {}
    merged_by_title: Dict[str, EAGame] = {}

    def register_game(g: EAGame) -> None:
        norm_t = normalize_title(g.title)
        if not g.offer_id and custom_offer_ids:
            override = (
                custom_offer_ids.get(g.content_id)
                or custom_offer_ids.get(norm_t)
                or ""
            ).strip()
            if override:
                g.offer_id = override

        dir_key = os.path.normcase(os.path.normpath(g.install_dir)) if g.install_dir else ""
        offer_key = g.offer_id.lower() if g.offer_id else ""
        cid_key = g.content_id.lower() if g.content_id else ""
        slug_key = g.slug.lower() if g.slug else ""

        existing = (
            (merged_by_offer.get(offer_key) if offer_key else None)
            or (merged_by_dir.get(dir_key) if dir_key else None)
            or (merged_by_cid.get(cid_key) if cid_key else None)
            or (merged_by_slug.get(slug_key) if slug_key else None)
            or (merged_by_title.get(norm_t) if norm_t else None)
        )

        if existing is not None:
            if not existing.offer_id and g.offer_id:
                existing.offer_id = g.offer_id
                merged_by_offer[g.offer_id.lower()] = existing
            if not existing.content_id and g.content_id:
                existing.content_id = g.content_id
                merged_by_cid[g.content_id.lower()] = existing
            if not existing.slug and g.slug:
                existing.slug = g.slug
                merged_by_slug[g.slug.lower()] = existing
            if not existing.is_installed and g.is_installed:
                existing.is_installed = True
                existing.install_dir = g.install_dir
                if dir_key:
                    merged_by_dir[dir_key] = existing
            if not existing.launch_executable and g.launch_executable:
                existing.launch_executable = g.launch_executable
            if not existing.launch_command and g.launch_command:
                existing.launch_command = g.launch_command
            if not existing.icon_path and g.icon_path:
                existing.icon_path = g.icon_path
            return

        if offer_key:
            merged_by_offer[offer_key] = g
        if dir_key:
            merged_by_dir[dir_key] = g
        if cid_key:
            merged_by_cid[cid_key] = g
        if slug_key:
            merged_by_slug[slug_key] = g
        if norm_t:
            merged_by_title[norm_t] = g

    # 1. Origin\LocalContent .dat files (gives Offer IDs + both installed and uninstalled games)
    for g in scan_origin_local_content(local_content_dir):
        register_game(g)

    # 2. Windows Registry + installerdata.xml
    for g in scan_ea_registry():
        register_game(g)

    # 3. Configured EA Games install directory (plus auto-detected default)
    dirs_to_scan = []
    if ea_games_dir and os.path.isdir(ea_games_dir):
        dirs_to_scan.append(ea_games_dir)
    auto_games_dir = detect_ea_games_dir()
    if auto_games_dir and os.path.isdir(auto_games_dir):
        if not any(os.path.normcase(auto_games_dir) == os.path.normcase(d) for d in dirs_to_scan):
            dirs_to_scan.append(auto_games_dir)
    for d in dirs_to_scan:
        for g in scan_ea_install_directory(d):
            register_game(g)

    # 4. Optional .url shortcuts directory
    if shortcuts_dir:
        for g in scan_ea_shortcuts_dir(shortcuts_dir):
            register_game(g)

    # 5. EA Desktop verbose catalog logs (adds uninstalled owned games and attaches
    #    slugs/offer IDs to already-discovered installed games).
    data_dir = ea_data_dir or detect_ea_data_dir()
    catalog_games = scan_ea_catalog_logs(
        ea_programdata_dir=ea_programdata_dir,
        ea_data_dir=data_dir,
    )
    # Pass A: link slugs to already-registered games by exact offer_id first so
    # alternate entitlements for the same base slug merge cleanly into the installed game.
    for g in catalog_games:
        offer_key = g.offer_id.lower() if g.offer_id else ""
        if offer_key and offer_key in merged_by_offer:
            existing = merged_by_offer[offer_key]
            if g.slug and not existing.slug:
                existing.slug = g.slug
                merged_by_slug[g.slug.lower()] = existing
    # Pass B: register remaining catalog games (merges duplicates by slug/title)
    for g in catalog_games:
        register_game(g)

    # Deduplicate objects and attach SplashArtwork hero/logo images
    unique_games: List[EAGame] = []
    seen_objs = set()
    for collection in (
        merged_by_offer.values(),
        merged_by_dir.values(),
        merged_by_cid.values(),
        merged_by_slug.values(),
        merged_by_title.values(),
    ):
        for g in collection:
            if id(g) not in seen_objs:
                seen_objs.add(id(g))
                hero, logo = _resolve_ea_splash_artwork(data_dir, offer_id=g.offer_id, content_id=g.content_id)
                if hero and not g.hero_image:
                    g.hero_image = hero
                if logo and not g.logo_image:
                    g.logo_image = logo
                unique_games.append(g)

    unique_games.sort(key=lambda g: g.title.lower())
    return unique_games


def find_matching_ea_shortcut(
    game: EAGame,
    shortcuts: List[SteamShortcut],
) -> Optional[Tuple[int, SteamShortcut]]:
    """
    Find whether an EAGame already exists in Steam's shortcuts list.
    Matches by:
    1. offer_id or content_id in origin2:// / origin:// / --offer-id LaunchOptions
    2. Installed executable path match
    3. Normalized game title match (excluding shortcuts from Epic / Ubisoft)
    """
    oid = game.offer_id.strip().lower()
    cid = game.content_id.strip().lower()
    norm_title = normalize_title(game.title)
    norm_exe = os.path.normcase(os.path.normpath(game.full_exe_path)) if game.full_exe_path else ""

    if oid or cid:
        for idx, sc in enumerate(shortcuts):
            combined = f"{sc.exe} {sc.launch_options}".lower()
            if oid and oid in combined:
                return idx, sc
            if cid and f"contentids={cid}" in combined:
                return idx, sc

    if norm_exe:
        for idx, sc in enumerate(shortcuts):
            sc_exe = sc.exe.strip().strip('"')
            if sc_exe:
                m = re.match(r'^"([^"]+)"', sc.exe.strip())
                clean_exe = m.group(1) if m else sc_exe
                if os.path.normcase(os.path.normpath(clean_exe)) == norm_exe:
                    return idx, sc
            sc_icon = sc.icon.strip().strip('"')
            if sc_icon and os.path.normcase(os.path.normpath(sc_icon)) == norm_exe:
                return idx, sc

    if norm_title:
        for idx, sc in enumerate(shortcuts):
            lt = sc.launch_type
            if lt.startswith("Epic ") or lt.startswith("Ubisoft "):
                continue
            if normalize_title(sc.appname) == norm_title:
                return idx, sc

    return None
