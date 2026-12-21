"""
Ubisoft Connect library scanner, indirect URI builder, and Steam shortcut matcher.

Supports multiple local discovery sources (Windows, pure standard library):
1. Windows Registry (HKLM\\SOFTWARE\\WOW6432Node\\Ubisoft\\Launcher\\Installs and
   Uninstall\\Uplay Install <id>) — authoritative for installed games, install dirs,
   executables, icons, and numeric Uplay game IDs.
2. Legacy unencrypted Ubisoft Connect 'configurations' cache file (if present) —
   provides numeric Uplay IDs, titles, executables, and cached art for owned games.
3. Optional user folder of Ubisoft '.url' shortcuts (containing uplay://launch/<id>/0).
4. Ubisoft Connect CEF IndexedDB Apollo cache (%LOCALAPPDATA%\\Ubisoft Game Launcher\\
   cache\\http2\\Default\\IndexedDB\\https_connect.cdn.ubisoft.com_0.indexeddb.blob) —
   discovers cached game titles, spaceIds, and artwork URLs on Ubisoft Connect v175+
   where configurations.vdat is encrypted.

Indirect launch format:
  TargetPath:    <UbisoftConnect.exe>
  StartDir:      <directory of UbisoftConnect.exe>
  LaunchOptions: uplay://launch/{game_id}/0
"""

from __future__ import annotations

import configparser
import glob
import json
import os
import re
import shlex
import winreg
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from epic_library import _quote_windows_arg, normalize_title
from steam_shortcuts import SteamShortcut


DEFAULT_UBISOFT_URI_TEMPLATE = "uplay://launch/{game_id}/0"

_NON_GAME_EXES = {
    "unins000.exe",
    "uninstall.exe",
    "ubisoftconnect.exe",
    "upc.exe",
    "uplay.exe",
    "uplaywebcore.exe",
    "ubisoftgamelauncher.exe",
    "ubisoftgamelauncher64.exe",
    "crashhandler.exe",
    "crashreportclient.exe",
    "ue4prereqsetup_x64.exe",
    "ueprereqsetup_x64.exe",
    "vc_redist.x64.exe",
    "vc_redist.x86.exe",
    "vcredist_x64.exe",
    "vcredist_x86.exe",
    "dxsetup.exe",
    "beservice.exe",
    "beservice_x64.exe",
    "easyanticheat_setup.exe",
    "easyanticheat_eos_setup.exe",
    "dotnetfx35.exe",
    "ndp452-kb2901907-x86-x64-allos-enu.exe",
}


@dataclass
class UbisoftGame:
    title: str
    game_id: str = ""
    space_id: str = ""
    is_installed: bool = False
    install_dir: str = ""
    launch_executable: str = ""
    launch_command: str = ""
    icon_path: str = ""
    portrait_image: str = ""
    wide_image: str = ""
    art_url: str = ""
    is_dlc_or_extra: bool = False
    categories: List[str] = field(default_factory=lambda: ["games"])
    source: str = "Registry"

    @property
    def relationship_id(self) -> str:
        if self.game_id:
            return f"ubisoft:{self.game_id}"
        if self.space_id:
            return f"ubisoft:space:{self.space_id}"
        return f"ubisoft:title:{normalize_title(self.title)}"

    @property
    def has_numeric_id(self) -> bool:
        return bool(self.game_id and self.game_id.strip().isdigit())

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
            guessed = guess_main_executable(self.install_dir, self.title)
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
        if self.portrait_image and os.path.isfile(self.portrait_image):
            return self.portrait_image
        if self.wide_image and os.path.isfile(self.wide_image):
            return self.wide_image
        return ""

    def build_launch_uri(self, template: Optional[str] = None) -> str:
        gid = self.game_id.strip()
        if not gid:
            return ""
        tpl = (template or "").strip() or DEFAULT_UBISOFT_URI_TEMPLATE
        try:
            return tpl.format(game_id=gid, space_id=self.space_id)
        except (KeyError, ValueError):
            return DEFAULT_UBISOFT_URI_TEMPLATE.format(game_id=gid)


def guess_main_executable(install_dir: str, title: str = "") -> str:
    """
    Heuristically locate the primary game executable inside a Ubisoft game's
    installation directory when no explicit executable path was provided.
    """
    if not install_dir or not os.path.isdir(install_dir):
        return ""

    norm_title = normalize_title(title)
    candidates: List[Tuple[int, int, str]] = []

    for root, dirs, files in os.walk(install_dir):
        depth = root[len(install_dir):].count(os.sep)
        if depth > 3:
            dirs[:] = []
            continue
        # Skip common redist / support folders
        dirs[:] = [
            d for d in dirs
            if d.lower() not in {"support", "redist", "_commonredist", "directx", "vcredist", "battleye", "easyanticheat"}
        ]
        for fname in files:
            fl = fname.lower()
            if not fl.endswith(".exe"):
                continue
            if fl in _NON_GAME_EXES or "unins" in fl or "setup" in fl or "redist" in fl or "crash" in fl:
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
            elif "bin" in root[len(install_dir):].lower():
                score += 15
            if "64" in fl or "shipping" in fl:
                score += 10
            if "launcher" in fl or "be.exe" in fl:
                score -= 10
            candidates.append((score, size, full))

    if not candidates:
        return ""
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def detect_ubisoft_install_dir() -> str:
    """Auto-detect Ubisoft Connect installation directory from Windows Registry or standard paths."""
    for subkey in (
        r"SOFTWARE\WOW6432Node\Ubisoft\Launcher",
        r"SOFTWARE\Ubisoft\Launcher",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
                val, _ = winreg.QueryValueEx(key, "InstallDir")
                if val and os.path.isdir(str(val)):
                    return os.path.normpath(str(val))
        except OSError:
            continue

    for candidate in (
        r"C:\Program Files (x86)\Ubisoft\Ubisoft Game Launcher",
        r"C:\Program Files\Ubisoft\Ubisoft Game Launcher",
    ):
        if os.path.isdir(candidate):
            return os.path.normpath(candidate)
    return ""


def detect_ubisoft_launcher_exe() -> str:
    """Auto-detect UbisoftConnect.exe from Windows Registry protocol handler or install directory."""
    reg_checks = [
        (winreg.HKEY_CURRENT_USER, r"Software\Classes\uplay\shell\open\command"),
        (winreg.HKEY_CLASSES_ROOT, r"uplay\shell\open\command"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Classes\uplay\shell\open\command"),
    ]
    for hive, subkey in reg_checks:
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
                        m = re.match(r'^"([^"]+)"', str(cmd).strip())
                        if m and os.path.isfile(m.group(1)):
                            return os.path.normpath(m.group(1))
        except OSError:
            continue

    install_dir = detect_ubisoft_install_dir()
    if install_dir:
        for exe_name in ("UbisoftConnect.exe", "upc.exe", "Uplay.exe"):
            candidate = os.path.join(install_dir, exe_name)
            if os.path.isfile(candidate):
                return os.path.normpath(candidate)

    for candidate in (
        r"C:\Program Files (x86)\Ubisoft\Ubisoft Game Launcher\UbisoftConnect.exe",
        r"C:\Program Files\Ubisoft\Ubisoft Game Launcher\UbisoftConnect.exe",
    ):
        if os.path.isfile(candidate):
            return os.path.normpath(candidate)
    return ""


def detect_ubisoft_data_dir() -> str:
    """Auto-detect %LOCALAPPDATA%\\Ubisoft Game Launcher."""
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    if local_appdata:
        candidate = os.path.join(local_appdata, "Ubisoft Game Launcher")
        if os.path.isdir(candidate):
            return os.path.normpath(candidate)
    return ""


def detect_ubisoft_stream_launcher_script() -> str:
    """Return the default path to UbisoftGameLauncher.py alongside this module."""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, "UbisoftGameLauncher.py"))


def build_ubisoft_stream_launch_options(
    launcher_script: str,
    ubisoft_launcher_exe: str,
    game: UbisoftGame,
    launch_uri: str,
) -> str:
    """
    Build the Steam LaunchOptions string for invoking UbisoftGameLauncher.py via Python
    with all parameters needed to launch the Ubisoft game and monitor its process(es).
    """
    parts: List[str] = [
        _quote_windows_arg(launcher_script),
        "--launcher",
        _quote_windows_arg(ubisoft_launcher_exe),
        "--uri",
        _quote_windows_arg(launch_uri),
    ]
    if game.game_id:
        parts.extend(["--game-id", _quote_windows_arg(game.game_id)])
    if game.install_dir:
        parts.extend(["--install-dir", _quote_windows_arg(game.install_dir)])
    if game.launch_executable:
        parts.extend(["--game-exe", _quote_windows_arg(game.launch_executable)])
    return " ".join(parts)


# ----------------------------------------------------------------------
# Source 1: Windows Registry (Installed Ubisoft Games)
# ----------------------------------------------------------------------
def scan_ubisoft_registry() -> List[UbisoftGame]:
    """Scan installed Ubisoft Connect games from Windows Registry."""
    installs: Dict[str, str] = {}
    for subkey in (
        r"SOFTWARE\WOW6432Node\Ubisoft\Launcher\Installs",
        r"SOFTWARE\Ubisoft\Launcher\Installs",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
                idx = 0
                while True:
                    try:
                        gid = winreg.EnumKey(key, idx)
                        idx += 1
                    except OSError:
                        break
                    if not gid.isdigit():
                        continue
                    try:
                        with winreg.OpenKey(key, gid) as gkey:
                            idir, _ = winreg.QueryValueEx(gkey, "InstallDir")
                            if idir:
                                installs[gid] = os.path.normpath(str(idir))
                    except OSError:
                        continue
        except OSError:
            continue

    uninstall_meta: Dict[str, dict] = {}
    for subkey in (
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
                idx = 0
                while True:
                    try:
                        sk = winreg.EnumKey(key, idx)
                        idx += 1
                    except OSError:
                        break
                    m = re.match(r"^Uplay Install (\d+)$", sk, re.IGNORECASE)
                    if not m:
                        continue
                    gid = m.group(1)
                    meta: Dict[str, str] = {}
                    try:
                        with winreg.OpenKey(key, sk) as item:
                            for field_name in ("DisplayName", "InstallLocation", "DisplayIcon"):
                                try:
                                    val, _ = winreg.QueryValueEx(item, field_name)
                                    if val:
                                        meta[field_name] = str(val)
                                except OSError:
                                    pass
                    except OSError:
                        continue
                    uninstall_meta[gid] = meta
        except OSError:
            continue

    all_ids = sorted(set(installs.keys()) | set(uninstall_meta.keys()), key=lambda x: int(x))
    games: List[UbisoftGame] = []

    for gid in all_ids:
        meta = uninstall_meta.get(gid, {})
        idir = installs.get(gid) or meta.get("InstallLocation", "")
        idir = os.path.normpath(idir) if idir else ""
        is_installed = bool(idir and os.path.isdir(idir))

        title = (meta.get("DisplayName") or "").strip()
        if not title and idir:
            title = os.path.basename(idir.rstrip("\\/"))
        if not title:
            title = f"Ubisoft Game {gid}"

        icon_raw = meta.get("DisplayIcon", "")
        icon_clean = icon_raw.split(",")[0].strip().strip('"') if icon_raw else ""
        icon_path = os.path.normpath(icon_clean) if (icon_clean and os.path.isfile(icon_clean)) else ""

        launch_exe = ""
        if icon_path.lower().endswith(".exe"):
            launch_exe = icon_path
        elif is_installed:
            launch_exe = guess_main_executable(idir, title)

        games.append(
            UbisoftGame(
                title=title,
                game_id=gid,
                is_installed=is_installed,
                install_dir=idir if is_installed else "",
                launch_executable=launch_exe,
                icon_path=icon_path,
                source="Registry",
            )
        )

    return games


# ----------------------------------------------------------------------
# Source 2: Legacy unencrypted Ubisoft 'configurations' file
# ----------------------------------------------------------------------
def _read_varint(data: bytes, pos: int) -> Tuple[int, int]:
    val = 0
    shift = 0
    length = len(data)
    while pos < length:
        b = data[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 64:
            break
    return val, pos


def _parse_legacy_configurations_file(config_path: str, assets_dir: str = "") -> List[UbisoftGame]:
    """
    Parse legacy unencrypted Ubisoft Connect 'configurations' binary/YAML cache file.
    Extracts numeric uplay_id, title, relative executable, space_id, and cached artwork.
    """
    if not config_path or not os.path.isfile(config_path):
        return []
    try:
        with open(config_path, "rb") as f:
            raw = f.read()
    except OSError:
        return []

    # Quick check: legacy unencrypted configurations contain ASCII 'version: 2.0' YAML blocks
    if b"version:" not in raw and b"root:" not in raw:
        return []

    games: List[UbisoftGame] = []
    seen_ids = set()

    # Locate protobuf records containing a uplay_id varint (field 1, tag 0x08) followed by
    # a length-delimited YAML string (field 3, tag 0x1a) starting with 'version:'
    pos = 0
    length = len(raw)
    while pos < length:
        idx = raw.find(b"version:", pos)
        if idx == -1:
            break

        # Walk back up to 32 bytes to locate protobuf field 1 (0x08 <uplay_id>) and field 3 (0x1a <len>)
        uplay_id = ""
        yaml_bytes = b""
        search_start = max(0, idx - 32)
        for back in range(idx - 1, search_start - 1, -1):
            if raw[back] == 0x1A:
                str_len, str_start = _read_varint(raw, back + 1)
                if str_start == idx and 0 < str_len <= length - str_start:
                    yaml_bytes = raw[str_start:str_start + str_len]
                    # Look right before 'back' for field 1 (0x08 <uplay_id>)
                    for id_pos in range(back - 1, max(-1, search_start - 1), -1):
                        if raw[id_pos] == 0x08:
                            cand_id, after_id = _read_varint(raw, id_pos + 1)
                            if 0 < cand_id < 10_000_000 and after_id <= back:
                                uplay_id = str(cand_id)
                                break
                    break

        if not yaml_bytes:
            pos = idx + 8
            continue

        pos = idx + len(yaml_bytes)
        if not uplay_id or uplay_id in seen_ids:
            continue

        yaml_text = yaml_bytes.decode("utf-8", errors="replace")

        # Extract basic fields from the YAML block without requiring PyYAML
        name_m = re.search(r"^\s{2,4}name:\s*['\"]?([^'\"\r\n]+)['\"]?", yaml_text, re.MULTILINE)
        if not name_m:
            continue
        title = name_m.group(1).strip()
        if not title or title.upper() in {"GAMENAME", "NAME", "DEFAULT"}:
            # Check localized default name table
            loc_m = re.search(r"^\s+GAMENAME:\s*['\"]?([^'\"\r\n]+)['\"]?", yaml_text, re.MULTILINE)
            if loc_m:
                title = loc_m.group(1).strip()
            else:
                continue

        space_m = re.search(r"^\s+space_id:\s*['\"]?([0-9a-fA-F-]{36})['\"]?", yaml_text, re.MULTILINE)
        space_id = space_m.group(1) if space_m else ""

        exe_m = re.search(r"relative:\s*['\"]?([^'\"\r\n]+\.exe)['\"]?", yaml_text, re.IGNORECASE)
        rel_exe = exe_m.group(1).strip() if exe_m else ""

        thumb_m = re.search(r"thumb_image:\s*['\"]?([^'\"\r\n]+)['\"]?", yaml_text)
        thumb_img = ""
        if thumb_m and assets_dir:
            cand = os.path.join(assets_dir, thumb_m.group(1).strip())
            if os.path.isfile(cand):
                thumb_img = cand

        icon_m = re.search(r"icon_image:\s*['\"]?([^'\"\r\n]+)['\"]?", yaml_text)
        icon_img = ""
        if icon_m and assets_dir:
            cand = os.path.join(assets_dir, icon_m.group(1).strip())
            if os.path.isfile(cand):
                icon_img = cand

        is_dlc = bool(re.search(r"\b(dlc|season pass|soundtrack|artbook)\b", title, re.IGNORECASE))

        seen_ids.add(uplay_id)
        games.append(
            UbisoftGame(
                title=title,
                game_id=uplay_id,
                space_id=space_id,
                launch_executable=rel_exe,
                icon_path=icon_img,
                portrait_image=thumb_img,
                is_dlc_or_extra=is_dlc,
                source="Configurations",
            )
        )

    return games


# ----------------------------------------------------------------------
# Source 3: Optional .url shortcuts folder (uplay://launch/<id>/0)
# ----------------------------------------------------------------------
def scan_ubisoft_shortcuts_dir(shortcuts_dir: str) -> List[UbisoftGame]:
    """Scan a directory of Windows .url shortcuts pointing to uplay://launch/<id>/0."""
    if not shortcuts_dir or not os.path.isdir(shortcuts_dir):
        return []

    games: List[UbisoftGame] = []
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
        m = re.search(r"uplay://(?:launch|install)/(\d+)", url, re.IGNORECASE)
        if not m:
            continue
        gid = m.group(1)
        title = os.path.splitext(os.path.basename(url_path))[0].strip()
        icon_file = parser.get("InternetShortcut", "IconFile", fallback="").strip().strip('"')
        icon_path = os.path.normpath(icon_file) if (icon_file and os.path.isfile(icon_file)) else ""

        games.append(
            UbisoftGame(
                title=title,
                game_id=gid,
                icon_path=icon_path,
                source="Shortcuts",
            )
        )

    return games


# ----------------------------------------------------------------------
# Source 4: Ubisoft Connect CEF IndexedDB Apollo GraphQL Cache
# ----------------------------------------------------------------------
def _snappy_decompress(src: bytes) -> bytes:
    """Pure-Python Snappy block decompressor for Chromium IndexedDB blobs."""
    pos = 0
    length = len(src)
    ulen = 0
    shift = 0
    while pos < length:
        b = src[pos]
        pos += 1
        ulen |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
        if shift > 35:
            raise ValueError("Invalid Snappy length varint")

    out = bytearray()
    while pos < length:
        tag = src[pos]
        pos += 1
        ttype = tag & 0x03
        if ttype == 0:
            llen = tag >> 2
            if llen < 60:
                llen += 1
            else:
                nbytes = llen - 59
                if pos + nbytes > length:
                    raise ValueError("Truncated Snappy literal length")
                llen = int.from_bytes(src[pos:pos + nbytes], "little") + 1
                pos += nbytes
            if pos + llen > length:
                raise ValueError("Truncated Snappy literal")
            out.extend(src[pos:pos + llen])
            pos += llen
        else:
            if ttype == 1:
                clen = ((tag >> 2) & 0x07) + 4
                if pos >= length:
                    raise ValueError("Truncated Snappy copy-1")
                off = ((tag & 0xE0) << 3) | src[pos]
                pos += 1
            elif ttype == 2:
                clen = (tag >> 2) + 1
                if pos + 2 > length:
                    raise ValueError("Truncated Snappy copy-2")
                off = int.from_bytes(src[pos:pos + 2], "little")
                pos += 2
            else:
                clen = (tag >> 2) + 1
                if pos + 4 > length:
                    raise ValueError("Truncated Snappy copy-4")
                off = int.from_bytes(src[pos:pos + 4], "little")
                pos += 4
            if off <= 0 or off > len(out):
                raise ValueError(f"Invalid Snappy copy offset {off}")
            for _ in range(clen):
                out.append(out[-off])
    return bytes(out)


def _extract_apollo_json_from_blob(blob_bytes: bytes) -> Optional[dict]:
    """Decode a Chromium IndexedDB Blink/Snappy blob containing an Apollo GraphQL JSON cache."""
    payload = blob_bytes
    # Chromium IndexedDB Snappy wrapper starts with 0xFF 0x11 0x02
    if len(blob_bytes) > 4 and blob_bytes[0] == 0xFF and blob_bytes[1] == 0x11 and blob_bytes[2] == 0x02:
        try:
            payload = _snappy_decompress(blob_bytes[3:])
        except Exception:
            return None

    # Look for UTF-16LE JSON object '{"' or UTF-8 JSON object '{"'
    utf16_marker = b'{\x00"\x00'
    idx16 = payload.find(utf16_marker)
    if idx16 != -1:
        text = payload[idx16:].decode("utf-16le", errors="ignore")
        try:
            obj, _ = json.JSONDecoder().raw_decode(text)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    utf8_marker = b'{"'
    idx8 = payload.find(utf8_marker)
    if idx8 != -1:
        text = payload[idx8:].decode("utf-8", errors="ignore")
        try:
            obj, _ = json.JSONDecoder().raw_decode(text)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    return None


def _game_has_ownership_signal(obj: dict, game_obj: dict) -> bool:
    """
    Return True if the Apollo GraphQL cache contains explicit user ownership or
    play history for this Game node (lastPlayedDate or ownedCrossplayPlatforms).
    """
    viewer_edge = game_obj.get("viewer")
    if not isinstance(viewer_edge, dict):
        return False
    meta_ref = (viewer_edge.get("meta") or {}).get("__ref", "")
    if not meta_ref:
        return False
    meta = obj.get(meta_ref)
    if not isinstance(meta, dict):
        return False
    if meta.get("lastPlayedDate"):
        return True
    owned_plats = (meta.get("ownedCrossplayPlatforms") or {}).get("nodes")
    if isinstance(owned_plats, list) and len(owned_plats) > 0:
        return True
    return False


def _select_owned_games_from_apollo(
    obj: dict,
    known_installed_titles: Optional[set] = None,
) -> List[dict]:
    """
    Extract only the user's owned library Game nodes from Ubisoft Connect's Apollo
    GraphQL cache, excluding 'Recommendations for you', store promos, and free-demo carousels.

    In Ubisoft Connect's ROOT_QUERY, each UI section caches a separate
    `games({"spaceIds":[...]})` list:
    - The owned library batch contains games with UserGameMeta ownership/play signals
      (lastPlayedDate, ownedCrossplayPlatforms), viewer.lastPlayedGame, or installed games.
    - Recommendations and Free Games/Demos batches have zero ownership/play signals.
    """
    rq = obj.get("ROOT_QUERY")
    if not isinstance(rq, dict):
        return []

    installed_norm = known_installed_titles or set()

    # Identify viewer.lastPlayedGame ref if present
    last_played_ref = ""
    viewer_ref = (rq.get("viewer") or {}).get("__ref", "")
    if viewer_ref and isinstance(obj.get(viewer_ref), dict):
        lp_edge = obj[viewer_ref].get("lastPlayedGame")
        if isinstance(lp_edge, dict):
            last_played_ref = (lp_edge.get("node") or {}).get("__ref", "")

    selected_refs: List[str] = []
    seen_refs = set()

    for qkey, qval in rq.items():
        if not qkey.startswith("games(") or not isinstance(qval, list) or not qval:
            continue

        resolved_nodes: List[Tuple[str, dict]] = []
        for entry in qval:
            if not isinstance(entry, dict):
                continue
            ref = entry.get("__ref", "")
            gobj = obj.get(ref)
            if isinstance(gobj, dict) and gobj.get("__typename") == "Game":
                resolved_nodes.append((ref, gobj))

        if not resolved_nodes:
            continue

        # Count genuine ownership/play/installed signals in this query batch
        signal_count = 0
        for ref, gobj in resolved_nodes:
            has_signal = (
                _game_has_ownership_signal(obj, gobj)
                or (last_played_ref and ref == last_played_ref)
                or (installed_norm and normalize_title(str(gobj.get("name") or "")) in installed_norm)
            )
            if has_signal:
                signal_count += 1

        # Skip batches with zero ownership signals (e.g. Recommendations, Free Games/Demos)
        if signal_count == 0:
            continue

        # Skip single-item lookup queries unless the game itself has ownership signal
        if len(resolved_nodes) == 1:
            ref, gobj = resolved_nodes[0]
            if not _game_has_ownership_signal(obj, gobj) and ref != last_played_ref:
                continue

        for ref, gobj in resolved_nodes:
            if ref not in seen_refs:
                seen_refs.add(ref)
                selected_refs.append(ref)

    # Always include viewer.lastPlayedGame if present
    if last_played_ref and last_played_ref not in seen_refs and isinstance(obj.get(last_played_ref), dict):
        seen_refs.add(last_played_ref)
        selected_refs.append(last_played_ref)

    return [obj[ref] for ref in selected_refs if isinstance(obj.get(ref), dict)]


def scan_ubisoft_indexeddb(
    ubisoft_data_dir: str,
    known_installed_titles: Optional[set] = None,
) -> List[UbisoftGame]:
    """
    Scan Ubisoft Connect's unencrypted CEF IndexedDB Apollo GraphQL cache for the user's
    owned library Game entries (filtering out Recommendations and Free Demo carousels).
    """
    if not ubisoft_data_dir or not os.path.isdir(ubisoft_data_dir):
        return []

    idb_root = os.path.join(
        ubisoft_data_dir,
        "cache",
        "http2",
        "Default",
        "IndexedDB",
        "https_connect.cdn.ubisoft.com_0.indexeddb.blob",
    )
    if not os.path.isdir(idb_root):
        return []

    games_by_space: Dict[str, UbisoftGame] = {}
    for root, _, files in os.walk(idb_root):
        for fname in files:
            fpath = os.path.join(root, fname)
            try:
                if os.path.getsize(fpath) < 100:
                    continue
                with open(fpath, "rb") as f:
                    blob_bytes = f.read()
            except OSError:
                continue

            obj = _extract_apollo_json_from_blob(blob_bytes)
            if not obj:
                continue

            for val in _select_owned_games_from_apollo(obj, known_installed_titles=known_installed_titles):
                title = str(val.get("name") or "").strip()
                space_id = str(val.get("spaceId") or val.get("id") or "").strip()
                if not title or not space_id:
                    continue
                if space_id in games_by_space:
                    continue

                art_url = str(val.get("lowBoxArtUrl") or val.get("backgroundUrl") or "").strip()
                is_dlc = bool(re.search(r"\b(test server|dlc|soundtrack|artbook)\b", title, re.IGNORECASE))
                games_by_space[space_id] = UbisoftGame(
                    title=title,
                    game_id="",
                    space_id=space_id,
                    art_url=art_url,
                    is_dlc_or_extra=is_dlc,
                    source="IndexedDB Cache",
                )

    return sorted(games_by_space.values(), key=lambda g: g.title.lower())


# ----------------------------------------------------------------------
# Combined Scanner & Steam Shortcut Matching
# ----------------------------------------------------------------------
def scan_ubisoft_library(
    ubisoft_data_dir: str = "",
    ubisoft_install_dir: str = "",
    shortcuts_dir: str = "",
    custom_game_ids: Optional[Dict[str, str]] = None,
) -> List[UbisoftGame]:
    """
    Combine all local Ubisoft Connect sources into a unified, deduplicated game list:
    1. Windows Registry installed games (highest priority for install_dir/exe/numeric ID)
    2. Legacy unencrypted 'configurations' file (if present)
    3. Optional '.url' shortcuts folder
    4. Ubisoft Connect IndexedDB Apollo cache
    """
    merged_by_id: Dict[str, UbisoftGame] = {}
    merged_by_title: Dict[str, UbisoftGame] = {}
    merged_by_space: Dict[str, UbisoftGame] = {}

    def register_game(g: UbisoftGame) -> None:
        # Apply user-saved numeric Game ID override if missing
        if not g.game_id and custom_game_ids:
            override = (
                custom_game_ids.get(g.space_id)
                or custom_game_ids.get(normalize_title(g.title))
                or ""
            ).strip()
            if override.isdigit():
                g.game_id = override

        norm_t = normalize_title(g.title)
        existing = (
            (merged_by_id.get(g.game_id) if g.game_id else None)
            or (merged_by_space.get(g.space_id) if g.space_id else None)
            or (merged_by_title.get(norm_t) if norm_t else None)
        )

        if existing is not None:
            # Merge missing fields without clobbering authoritative installed/registry info
            if not existing.game_id and g.game_id:
                existing.game_id = g.game_id
                merged_by_id[g.game_id] = existing
            if not existing.space_id and g.space_id:
                existing.space_id = g.space_id
                merged_by_space[g.space_id] = existing
            if not existing.is_installed and g.is_installed:
                existing.is_installed = True
                existing.install_dir = g.install_dir
            if not existing.launch_executable and g.launch_executable:
                existing.launch_executable = g.launch_executable
            if not existing.launch_command and g.launch_command:
                existing.launch_command = g.launch_command
            if not existing.icon_path and g.icon_path:
                existing.icon_path = g.icon_path
            if not existing.portrait_image and g.portrait_image:
                existing.portrait_image = g.portrait_image
            if not existing.wide_image and g.wide_image:
                existing.wide_image = g.wide_image
            if not existing.art_url and g.art_url:
                existing.art_url = g.art_url
            return

        if g.game_id:
            merged_by_id[g.game_id] = g
        if g.space_id:
            merged_by_space[g.space_id] = g
        if norm_t:
            merged_by_title[norm_t] = g

    # 1. Registry installed games
    registry_games = scan_ubisoft_registry()
    installed_titles = {normalize_title(g.title) for g in registry_games if g.title}
    for g in registry_games:
        register_game(g)

    # 2. Legacy configurations file (check both install_dir and data_dir)
    install_dir = ubisoft_install_dir or detect_ubisoft_install_dir()
    data_dir = ubisoft_data_dir or detect_ubisoft_data_dir()
    config_candidates = []
    for base in (install_dir, data_dir):
        if base:
            config_candidates.append((
                os.path.join(base, "cache", "configuration", "configurations"),
                os.path.join(base, "cache", "assets"),
            ))
    for cfg_path, assets_dir in config_candidates:
        for g in _parse_legacy_configurations_file(cfg_path, assets_dir=assets_dir):
            register_game(g)

    # 3. Optional .url shortcuts directory
    if shortcuts_dir:
        for g in scan_ubisoft_shortcuts_dir(shortcuts_dir):
            register_game(g)

    # 4. IndexedDB Apollo cache (owned library queries only; excludes Recommendations/Demos)
    if data_dir:
        for g in scan_ubisoft_indexeddb(data_dir, known_installed_titles=installed_titles):
            register_game(g)

    # Deduplicate object identities
    unique_games: List[UbisoftGame] = []
    seen_objs = set()
    for collection in (merged_by_id.values(), merged_by_space.values(), merged_by_title.values()):
        for g in collection:
            if id(g) not in seen_objs:
                seen_objs.add(id(g))
                unique_games.append(g)

    unique_games.sort(key=lambda g: g.title.lower())
    return unique_games


def find_matching_ubisoft_shortcut(
    game: UbisoftGame,
    shortcuts: List[SteamShortcut],
) -> Optional[Tuple[int, SteamShortcut]]:
    """
    Find whether a UbisoftGame already exists in Steam's shortcuts list.
    Matches by:
    1. uplay://launch/<game_id> URI or --game-id "<game_id>" in LaunchOptions/exe
    2. Installed executable path match
    3. Normalized game title match
    """
    gid = game.game_id.strip()
    norm_title = normalize_title(game.title)
    norm_exe = os.path.normcase(os.path.normpath(game.full_exe_path)) if game.full_exe_path else ""

    if gid:
        uri_re = re.compile(rf"uplay://(?:launch|install|open/game)/{re.escape(gid)}(?:/|\b)", re.IGNORECASE)
        arg_re = re.compile(rf"--game-id\s+\"?{re.escape(gid)}\"?(?:\s|$)", re.IGNORECASE)
        for idx, sc in enumerate(shortcuts):
            combined = f"{sc.exe} {sc.launch_options}"
            if uri_re.search(combined) or arg_re.search(combined):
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
            # Do not falsely match a shortcut explicitly imported from another store (e.g. Epic/EA)
            lt = sc.launch_type
            if lt.startswith("Epic ") or lt.startswith("EA ") or lt == "Origin":
                continue
            if normalize_title(sc.appname) == norm_title:
                return idx, sc

    return None
