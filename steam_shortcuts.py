"""
Steam non-Steam shortcuts (shortcuts.vdf) reader, writer, discovery, and grid art helper.

Pure-Python implementation of Steam's binary VDF format so no third-party VDF library is required.
Preserves all existing shortcut fields and types when modifying shortcuts.vdf.
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import datetime
import json
import os
import re
import shutil
import struct
import time
import winreg
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple


# Binary VDF type tags
VDF_TYPE_MAP = 0x00
VDF_TYPE_STRING = 0x01
VDF_TYPE_INT32 = 0x02
VDF_TYPE_FLOAT32 = 0x03
VDF_TYPE_POINTER = 0x04
VDF_TYPE_WSTRING = 0x05
VDF_TYPE_COLOR = 0x06
VDF_TYPE_UINT64 = 0x07
VDF_TYPE_END = 0x08

STEAM_ID64_BASE = 76561197960265728


@dataclass
class SteamAccount:
    account_id: str
    persona_name: str = ""
    most_recent: bool = False
    shortcuts_path: str = ""
    grid_dir: str = ""

    @property
    def display_label(self) -> str:
        if self.persona_name:
            return f"{self.persona_name} ({self.account_id})"
        return self.account_id


@dataclass
class SteamShortcut:
    """Represents a single entry inside shortcuts.vdf."""

    index_key: str
    raw_fields: Dict[str, Tuple[int, Any]] = field(default_factory=dict)

    def _find_key(self, name: str) -> Optional[str]:
        target = name.lower()
        for k in self.raw_fields:
            if k.lower() == target:
                return k
        return None

    def get_str(self, name: str, default: str = "") -> str:
        k = self._find_key(name)
        if k is None:
            return default
        _, val = self.raw_fields[k]
        return str(val) if val is not None else default

    def get_int(self, name: str, default: int = 0) -> int:
        k = self._find_key(name)
        if k is None:
            return default
        _, val = self.raw_fields[k]
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    def set_str(self, name: str, value: str) -> None:
        k = self._find_key(name) or name
        self.raw_fields[k] = (VDF_TYPE_STRING, str(value))

    def set_int(self, name: str, value: int) -> None:
        k = self._find_key(name) or name
        self.raw_fields[k] = (VDF_TYPE_INT32, int(value))

    @property
    def appid(self) -> int:
        return self.get_int("appid", 0)

    @property
    def unsigned_appid(self) -> int:
        return self.appid & 0xFFFFFFFF

    @property
    def appname(self) -> str:
        return self.get_str("appname")

    @property
    def exe(self) -> str:
        return self.get_str("exe")

    @property
    def start_dir(self) -> str:
        return self.get_str("StartDir")

    @property
    def icon(self) -> str:
        return self.get_str("icon")

    @property
    def launch_options(self) -> str:
        return self.get_str("LaunchOptions")

    @property
    def tags(self) -> List[str]:
        k = self._find_key("tags")
        if k is None:
            return []
        t, val = self.raw_fields[k]
        if t != VDF_TYPE_MAP or not isinstance(val, dict):
            return []
        result = []
        for tk in sorted(val.keys(), key=lambda x: int(x) if x.isdigit() else x):
            _, tv = val[tk]
            if tv:
                result.append(str(tv))
        return result

    def set_tags(self, tag_list: List[str]) -> None:
        k = self._find_key("tags") or "tags"
        cleaned = [t.strip() for t in tag_list if t and t.strip()]
        tag_map = {str(i): (VDF_TYPE_STRING, t) for i, t in enumerate(cleaned)}
        self.raw_fields[k] = (VDF_TYPE_MAP, tag_map)

    @property
    def launch_type(self) -> str:
        exe_l = self.exe.lower()
        opts_l = self.launch_options.lower()
        tags_l = [t.lower() for t in self.tags]

        if "epicgamelauncher.py" in opts_l or "epicgamelauncher.py" in exe_l:
            return "Epic (Launcher)"
        if "ubisoftgamelauncher.py" in opts_l or "ubisoftgamelauncher.py" in exe_l:
            return "Ubisoft (Launcher)"
        if "eagamelauncher.py" in opts_l or "eagamelauncher.py" in exe_l:
            return "EA (Launcher)"

        if "com.epicgames.launcher://" in opts_l or "com.epicgames.launcher://" in exe_l:
            if "powershell.exe" in exe_l:
                return "Epic (PowerShell)"
            return "Epic (Indirect)"
        if "epicgameslauncher.exe" in exe_l:
            return "Epic (Indirect)"

        if "uplay://" in opts_l or "uplay://" in exe_l:
            return "Ubisoft (Indirect)"
        if any(name in exe_l for name in ("ubisoftconnect.exe", "upc.exe", "uplay.exe")):
            return "Ubisoft (Indirect)"

        if "origin2://" in opts_l or "origin2://" in exe_l or "origin://" in opts_l or "origin://" in exe_l:
            if "powershell.exe" in exe_l:
                return "EA (PowerShell)"
            return "EA (Indirect)"
        if any(name in exe_l for name in ("ealauncher.exe", "eadesktop.exe", "origin.exe")):
            return "EA (Indirect)"

        if (
            "epicgames" in exe_l
            or "-epicportal" in exe_l
            or "-epicportal" in opts_l
            or any("epic" in t for t in tags_l)
        ):
            return "Epic (Direct)"

        if "ubisoft" in exe_l or any(("ubisoft" in t or "uplay" in t) for t in tags_l):
            return "Ubisoft (Direct)"

        if (
            "origin games" in exe_l
            or "ea games" in exe_l
            or any(t in ("ea", "ea app", "ea games", "origin") for t in tags_l)
        ):
            return "EA (Direct)"

        return "External"


def compute_steam_shortcut_appid(exe: str, appname: str) -> int:
    """
    Compute Steam's standard non-Steam shortcut AppID as a signed 32-bit integer.

    Steam calculates: (CRC32(utf8(exe + appname)) | 0x80000000) stored as signed int32.
    """
    key_bytes = (exe + appname).encode("utf-8")
    u32 = (binascii.crc32(key_bytes) | 0x80000000) & 0xFFFFFFFF
    return struct.unpack("<i", struct.pack("<I", u32))[0]


def quote_steam_path(path: str) -> str:
    """Quote a path the way Steam stores exe / StartDir in shortcuts.vdf."""
    cleaned = path.strip().strip('"')
    if not cleaned:
        return ""
    return f'"{cleaned}"'


def create_steam_shortcut(
    appname: str,
    exe: str,
    start_dir: str,
    launch_options: str = "",
    icon: str = "",
    tags: Optional[List[str]] = None,
    index_key: str = "0",
) -> SteamShortcut:
    """Create a fully populated SteamShortcut with Steam's standard VDF fields."""
    quoted_exe = quote_steam_path(exe)
    quoted_start = quote_steam_path(start_dir)
    quoted_icon = icon.strip().strip('"')
    appid = compute_steam_shortcut_appid(quoted_exe, appname)

    tag_list = [t.strip() for t in (tags or []) if t and t.strip()]
    tag_map = {str(i): (VDF_TYPE_STRING, t) for i, t in enumerate(tag_list)}

    raw: Dict[str, Tuple[int, Any]] = {
        "appid": (VDF_TYPE_INT32, appid),
        "appname": (VDF_TYPE_STRING, appname),
        "exe": (VDF_TYPE_STRING, quoted_exe),
        "StartDir": (VDF_TYPE_STRING, quoted_start),
        "icon": (VDF_TYPE_STRING, quoted_icon),
        "ShortcutPath": (VDF_TYPE_STRING, ""),
        "LaunchOptions": (VDF_TYPE_STRING, launch_options),
        "IsHidden": (VDF_TYPE_INT32, 0),
        "AllowDesktopConfig": (VDF_TYPE_INT32, 1),
        "AllowOverlay": (VDF_TYPE_INT32, 1),
        "openvr": (VDF_TYPE_INT32, 0),
        "Devkit": (VDF_TYPE_INT32, 0),
        "DevkitGameID": (VDF_TYPE_STRING, ""),
        "DevkitOverrideAppID": (VDF_TYPE_INT32, 0),
        "LastPlayTime": (VDF_TYPE_INT32, 0),
        "FlatpakAppID": (VDF_TYPE_STRING, ""),
        "sortas": (VDF_TYPE_STRING, ""),
        "tags": (VDF_TYPE_MAP, tag_map),
    }
    return SteamShortcut(index_key=index_key, raw_fields=raw)


def _read_cstring(data: bytes, pos: int) -> Tuple[str, int]:
    end = data.index(b"\x00", pos)
    return data[pos:end].decode("utf-8", errors="replace"), end + 1


def _parse_bvdf_map(data: bytes, pos: int = 0) -> Tuple[Dict[str, Tuple[int, Any]], int]:
    result: Dict[str, Tuple[int, Any]] = {}
    length = len(data)
    while pos < length:
        tag = data[pos]
        pos += 1
        if tag == VDF_TYPE_END:
            break
        key, pos = _read_cstring(data, pos)
        if tag == VDF_TYPE_MAP:
            val, pos = _parse_bvdf_map(data, pos)
        elif tag == VDF_TYPE_STRING:
            val, pos = _read_cstring(data, pos)
        elif tag in (VDF_TYPE_INT32, VDF_TYPE_POINTER, VDF_TYPE_COLOR):
            val = struct.unpack_from("<i", data, pos)[0]
            pos += 4
        elif tag == VDF_TYPE_FLOAT32:
            val = struct.unpack_from("<f", data, pos)[0]
            pos += 4
        elif tag == VDF_TYPE_UINT64:
            val = struct.unpack_from("<Q", data, pos)[0]
            pos += 8
        elif tag == VDF_TYPE_WSTRING:
            # UTF-16LE null-terminated
            end = pos
            while end + 1 < length and (data[end] != 0 or data[end + 1] != 0):
                end += 2
            val = data[pos:end].decode("utf-16le", errors="replace")
            pos = end + 2
        else:
            raise ValueError(f"Unsupported binary VDF type 0x{tag:02x} at byte offset {pos - 1}")
        result[key] = (tag, val)
    return result, pos


def _serialize_bvdf_map(mapping: Dict[str, Tuple[int, Any]], out: bytearray) -> None:
    for key, (tag, val) in mapping.items():
        out.append(tag)
        out.extend(key.encode("utf-8"))
        out.append(0x00)
        if tag == VDF_TYPE_MAP:
            _serialize_bvdf_map(val, out)
        elif tag == VDF_TYPE_STRING:
            out.extend(str(val).encode("utf-8"))
            out.append(0x00)
        elif tag in (VDF_TYPE_INT32, VDF_TYPE_POINTER, VDF_TYPE_COLOR):
            out.extend(struct.pack("<i", int(val)))
        elif tag == VDF_TYPE_FLOAT32:
            out.extend(struct.pack("<f", float(val)))
        elif tag == VDF_TYPE_UINT64:
            out.extend(struct.pack("<Q", int(val)))
        elif tag == VDF_TYPE_WSTRING:
            out.extend(str(val).encode("utf-16le"))
            out.extend(b"\x00\x00")
        else:
            raise ValueError(f"Unsupported binary VDF type 0x{tag:02x} for key {key!r}")
    out.append(VDF_TYPE_END)


def parse_shortcuts_bytes(data: bytes) -> List[SteamShortcut]:
    """Parse raw shortcuts.vdf bytes into a list of SteamShortcut objects."""
    if not data:
        return []
    root, _ = _parse_bvdf_map(data, 0)
    shortcuts_entry = None
    for k, v in root.items():
        if k.lower() == "shortcuts":
            shortcuts_entry = v
            break
    if not shortcuts_entry or shortcuts_entry[0] != VDF_TYPE_MAP:
        return []

    shortcuts_map: Dict[str, Tuple[int, Any]] = shortcuts_entry[1]
    ordered_keys = sorted(shortcuts_map.keys(), key=lambda x: int(x) if x.isdigit() else 999999)
    shortcuts: List[SteamShortcut] = []
    for k in ordered_keys:
        tag, entry_fields = shortcuts_map[k]
        if tag == VDF_TYPE_MAP and isinstance(entry_fields, dict):
            shortcuts.append(SteamShortcut(index_key=k, raw_fields=entry_fields))
    return shortcuts


def serialize_shortcuts_bytes(shortcuts: List[SteamShortcut]) -> bytes:
    """Serialize a list of SteamShortcut objects into Steam binary VDF bytes."""
    shortcuts_map: Dict[str, Tuple[int, Any]] = {}
    for idx, sc in enumerate(shortcuts):
        shortcuts_map[str(idx)] = (VDF_TYPE_MAP, sc.raw_fields)
    root: Dict[str, Tuple[int, Any]] = {"shortcuts": (VDF_TYPE_MAP, shortcuts_map)}
    out = bytearray()
    _serialize_bvdf_map(root, out)
    return bytes(out)


def load_shortcuts(shortcuts_path: str) -> List[SteamShortcut]:
    """Load shortcuts from a Steam shortcuts.vdf file. Returns empty list if file does not exist."""
    if not shortcuts_path or not os.path.isfile(shortcuts_path):
        return []
    with open(shortcuts_path, "rb") as f:
        data = f.read()
    return parse_shortcuts_bytes(data)


def backup_shortcuts_file(shortcuts_path: str) -> Optional[str]:
    """Create a timestamped backup next to shortcuts.vdf. Returns backup path or None."""
    if not shortcuts_path or not os.path.isfile(shortcuts_path):
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"{shortcuts_path}.bak.{stamp}"
    shutil.copy2(shortcuts_path, backup_path)
    return backup_path


def save_shortcuts(
    shortcuts_path: str,
    shortcuts: List[SteamShortcut],
    create_backup: bool = True,
) -> Optional[str]:
    """
    Atomically save shortcuts to shortcuts.vdf.
    Returns the backup file path if a backup was created, otherwise None.
    """
    parent_dir = os.path.dirname(shortcuts_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    backup_path = None
    if create_backup and os.path.isfile(shortcuts_path):
        backup_path = backup_shortcuts_file(shortcuts_path)

    payload = serialize_shortcuts_bytes(shortcuts)
    tmp_path = f"{shortcuts_path}.tmp"
    with open(tmp_path, "wb") as f:
        f.write(payload)
    os.replace(tmp_path, shortcuts_path)
    return backup_path


def copy_steam_grid_art(
    grid_dir: str,
    unsigned_appid: int,
    portrait_image_path: Optional[str] = None,
    wide_image_path: Optional[str] = None,
    hero_image_path: Optional[str] = None,
    logo_image_path: Optional[str] = None,
    overwrite: bool = False,
) -> List[str]:
    """
    Copy local cover/hero/logo art into Steam's userdata/<id>/config/grid directory.

    Steam filenames:
    - Portrait cover: <unsigned_appid>p.<ext>
    - Wide / capsule: <unsigned_appid>.<ext>
    - Hero banner:    <unsigned_appid>_hero.<ext>
    - Logo overlay:   <unsigned_appid>_logo.<ext>
    """
    copied: List[str] = []
    if not grid_dir:
        return copied
    os.makedirs(grid_dir, exist_ok=True)

    pairs = [
        (portrait_image_path, f"{unsigned_appid}p"),
        (wide_image_path, f"{unsigned_appid}"),
        (hero_image_path, f"{unsigned_appid}_hero"),
        (logo_image_path, f"{unsigned_appid}_logo"),
    ]
    for src, stem in pairs:
        if not src or not os.path.isfile(src):
            continue
        _, ext = os.path.splitext(src)
        ext = ext.lower() or ".jpg"
        dst = os.path.join(grid_dir, f"{stem}{ext}")
        if not overwrite and os.path.exists(dst):
            continue
        shutil.copy2(src, dst)
        copied.append(dst)
    return copied


def detect_steam_path() -> str:
    """Auto-detect Steam's installation directory from Windows Registry or standard locations."""
    reg_locations = [
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
    ]
    for hive, subkey, val_name in reg_locations:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, val_name)
                if val:
                    norm = os.path.normpath(str(val))
                    if os.path.isdir(norm):
                        return norm
        except OSError:
            continue

    candidates = [
        r"C:\Program Files (x86)\Steam",
        r"C:\Program Files\Steam",
    ]
    for candidate in candidates:
        if os.path.isdir(candidate):
            return candidate
    return ""


def _parse_loginusers_vdf(steam_path: str) -> Dict[str, Tuple[str, bool]]:
    """Parse Steam's config/loginusers.vdf into {account_id32: (persona_name, most_recent)}."""
    loginusers_path = os.path.join(steam_path, "config", "loginusers.vdf")
    result: Dict[str, Tuple[str, bool]] = {}
    if not os.path.isfile(loginusers_path):
        return result
    try:
        with open(loginusers_path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return result

    for sid64_str, body in re.findall(r'"(\d{17})"\s*\{([^}]*)\}', text):
        try:
            acct_id = str(int(sid64_str) - STEAM_ID64_BASE)
        except ValueError:
            continue
        pn_match = re.search(r'"PersonaName"\s*"([^"]*)"', body, re.IGNORECASE)
        mr_match = re.search(r'"MostRecent"\s*"([^"]*)"', body, re.IGNORECASE)
        persona = pn_match.group(1) if pn_match else ""
        most_recent = (mr_match.group(1) == "1") if mr_match else False
        result[acct_id] = (persona, most_recent)
    return result


def discover_steam_accounts(steam_path: str) -> List[SteamAccount]:
    """Discover Steam user accounts under <steam_path>/userdata."""
    accounts: List[SteamAccount] = []
    if not steam_path or not os.path.isdir(steam_path):
        return accounts

    userdata_dir = os.path.join(steam_path, "userdata")
    if not os.path.isdir(userdata_dir):
        return accounts

    login_info = _parse_loginusers_vdf(steam_path)

    for entry in sorted(os.listdir(userdata_dir)):
        if not entry.isdigit() or entry == "0":
            continue
        user_dir = os.path.join(userdata_dir, entry)
        if not os.path.isdir(user_dir):
            continue
        config_dir = os.path.join(user_dir, "config")
        shortcuts_path = os.path.join(config_dir, "shortcuts.vdf")
        grid_dir = os.path.join(config_dir, "grid")
        persona, most_recent = login_info.get(entry, ("", False))
        accounts.append(
            SteamAccount(
                account_id=entry,
                persona_name=persona,
                most_recent=most_recent,
                shortcuts_path=shortcuts_path,
                grid_dir=grid_dir,
            )
        )

    # Sort: most_recent first, then existing shortcuts.vdf first, then numeric id
    accounts.sort(
        key=lambda a: (
            not a.most_recent,
            not os.path.isfile(a.shortcuts_path),
            a.account_id,
        )
    )
    return accounts


def get_shortcuts_path(steam_path: str, account_id: str) -> str:
    if not steam_path or not account_id:
        return ""
    return os.path.join(steam_path, "userdata", str(account_id), "config", "shortcuts.vdf")


def get_grid_dir(steam_path: str, account_id: str) -> str:
    if not steam_path or not account_id:
        return ""
    return os.path.join(steam_path, "userdata", str(account_id), "config", "grid")


def get_cloudstorage_path(steam_path: str, account_id: str) -> str:
    if not steam_path or not account_id:
        return ""
    return os.path.join(
        steam_path,
        "userdata",
        str(account_id),
        "config",
        "cloudstorage",
        "cloud-storage-namespace-1.json",
    )


def get_localconfig_path(steam_path: str, account_id: str) -> str:
    if not steam_path or not account_id:
        return ""
    return os.path.join(steam_path, "userdata", str(account_id), "config", "localconfig.vdf")


# ----------------------------------------------------------------------
# Modern Steam Collections (cloud-storage-namespace-1.json + localconfig.vdf)
# ----------------------------------------------------------------------
def _make_collection_id(collection_name: str) -> str:
    """Create a deterministic Steam collection ID (same convention as Steam ROM Manager)."""
    encoded = base64.b64encode(collection_name.encode("utf-8")).decode("ascii")
    return f"sgi-{encoded}"


def _backup_file(path: str) -> Optional[str]:
    if not path or not os.path.isfile(path):
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"{path}.bak.{stamp}"
    shutil.copy2(path, backup_path)
    return backup_path


def _atomic_write_text(path: str, text: str, encoding: str = "utf-8") -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding=encoding, newline="") as f:
        f.write(text)
    os.replace(tmp_path, path)


def _vdf_unescape(text: str) -> str:
    """Unescape a text-VDF quoted string value."""
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "t":
                out.append("\t")
            elif nxt == "r":
                out.append("\r")
            elif nxt in ("\\", '"'):
                out.append(nxt)
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _vdf_escape(text: str) -> str:
    """Escape a string value for embedding inside a text-VDF quoted string."""
    return (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def _scan_vdf_quoted_string(text: str, start_quote_idx: int) -> Tuple[str, int]:
    """
    Starting at the opening '"' index in a text VDF file, return
    (raw_inner_content, index_after_closing_quote).
    """
    i = start_quote_idx + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            return text[start_quote_idx + 1:i], i + 1
        i += 1
    raise ValueError("Unterminated quoted string in VDF")


def _find_webstorage_block_span(text: str) -> Optional[Tuple[int, int]]:
    """
    Locate the opening '{' and matching closing '}' indices of the "WebStorage"
    block in localconfig.vdf, safely skipping quoted strings.
    """
    m = re.search(r'"WebStorage"\s*\{', text)
    if not m:
        return None
    open_brace = text.index("{", m.start())
    depth = 1
    i = open_brace + 1
    n = len(text)
    while i < n and depth > 0:
        ch = text[i]
        if ch == '"':
            _, i = _scan_vdf_quoted_string(text, i)
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return open_brace, i
        i += 1
    return None


def _find_vdf_key_value_in_span(text: str, start: int, end: int, target_key: str) -> Optional[Tuple[int, int, str]]:
    """
    Inside a flat VDF section span (between '{' and '}'), find a key-value pair
    matching target_key. Returns (value_open_quote_idx, value_after_close_quote_idx, raw_value).
    """
    i = start + 1
    while i < end:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == '"':
            key_raw, after_key = _scan_vdf_quoted_string(text, i)
            j = after_key
            while j < end and text[j] in " \t\r\n":
                j += 1
            if j >= end:
                break
            if text[j] == '"':
                val_raw, after_val = _scan_vdf_quoted_string(text, j)
                if key_raw == target_key:
                    return j, after_val, val_raw
                i = after_val
                continue
            elif text[j] == "{":
                # Skip nested block
                depth = 1
                k = j + 1
                while k < end and depth > 0:
                    if text[k] == '"':
                        _, k = _scan_vdf_quoted_string(text, k)
                        continue
                    if text[k] == "{":
                        depth += 1
                    elif text[k] == "}":
                        depth -= 1
                    k += 1
                i = k
                continue
        i += 1
    return None


def ensure_steam_collection(
    cloudstorage_path: str,
    collection_name: str,
    create_backup: bool = True,
) -> Tuple[str, bool]:
    """
    Ensure a Steam collection with the given name exists in cloud-storage-namespace-1.json.
    Reuses any existing active (non-deleted) collection with a matching name (case-insensitive),
    otherwise creates a new static collection entry.

    Returns (collection_id, was_created).
    """
    name_clean = collection_name.strip()
    if not name_clean:
        raise ValueError("collection_name must not be empty")

    entries: List[Any] = []
    if cloudstorage_path and os.path.isfile(cloudstorage_path):
        with open(cloudstorage_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
            if isinstance(loaded, list):
                entries = loaded

    # 1. Search for an existing active collection with matching name
    for item in entries:
        if not (isinstance(item, list) and len(item) >= 2 and isinstance(item[0], str) and isinstance(item[1], dict)):
            continue
        key, meta = item[0], item[1]
        if not key.startswith("user-collections.") or meta.get("is_deleted"):
            continue
        val_str = meta.get("value")
        if not val_str:
            continue
        try:
            col_obj = json.loads(val_str)
        except json.JSONDecodeError:
            continue
        if isinstance(col_obj, dict) and str(col_obj.get("name", "")).strip().lower() == name_clean.lower():
            existing_id = str(col_obj.get("id") or key[len("user-collections."):])
            return existing_id, False

    # 2. Not found -> create a new static collection entry
    col_id = _make_collection_id(name_clean)
    col_key = f"user-collections.{col_id}"
    now_ts = int(time.time())
    col_value = json.dumps(
        {
            "id": col_id,
            "name": name_clean,
            "added": [],
            "removed": [],
        },
        separators=(",", ":"),
    )
    new_meta = {
        "key": col_key,
        "timestamp": now_ts,
        "value": col_value,
        "conflictResolutionMethod": "custom",
        "strMethodId": "union-collections",
    }

    # Replace if a deleted tombstone with the same key already exists
    replaced = False
    for idx, item in enumerate(entries):
        if isinstance(item, list) and len(item) >= 2 and item[0] == col_key:
            entries[idx] = [col_key, new_meta]
            replaced = True
            break
    if not replaced:
        entries.append([col_key, new_meta])

    if create_backup and os.path.isfile(cloudstorage_path):
        _backup_file(cloudstorage_path)

    _atomic_write_text(cloudstorage_path, json.dumps(entries, separators=(",", ":")))
    return col_id, True


def update_localconfig_collections(
    localconfig_path: str,
    additions_by_col_id: Optional[Dict[str, Iterable[int]]] = None,
    removals_appids: Optional[Iterable[int]] = None,
    create_backup: bool = True,
) -> int:
    """
    Update non-Steam shortcut memberships in localconfig.vdf under
    WebStorage -> "user-collections".

    Steam stores non-Steam shortcut AppIDs (unsigned 32-bit ints) in localconfig.vdf
    keyed by collection ID from cloud-storage-namespace-1.json.

    Returns total number of AppID membership changes applied.
    """
    if not localconfig_path or not os.path.isfile(localconfig_path):
        return 0

    with open(localconfig_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()

    span = _find_webstorage_block_span(text)
    if span is None:
        return 0

    open_brace, close_brace = span
    found = _find_vdf_key_value_in_span(text, open_brace, close_brace, "user-collections")

    collections_map: Dict[str, Any] = {}
    if found is not None:
        _, _, raw_val = found
        unescaped = _vdf_unescape(raw_val)
        if unescaped.strip():
            try:
                parsed = json.loads(unescaped)
                if isinstance(parsed, dict):
                    collections_map = parsed
            except json.JSONDecodeError:
                collections_map = {}

    changes = 0

    # Apply additions per collection ID
    if additions_by_col_id:
        for col_id, appids in additions_by_col_id.items():
            if not col_id:
                continue
            entry = collections_map.get(col_id)
            if not isinstance(entry, dict):
                entry = {"id": col_id, "added": [], "removed": []}
                collections_map[col_id] = entry
            added_list = entry.setdefault("added", [])
            removed_list = entry.setdefault("removed", [])
            if not isinstance(added_list, list):
                added_list = []
                entry["added"] = added_list
            if not isinstance(removed_list, list):
                removed_list = []
                entry["removed"] = removed_list

            for raw_id in appids:
                u32 = int(raw_id) & 0xFFFFFFFF
                if u32 == 0:
                    continue
                if u32 in removed_list:
                    removed_list[:] = [x for x in removed_list if x != u32]
                    changes += 1
                if u32 not in added_list:
                    added_list.append(u32)
                    changes += 1

    # Apply removals across all collections
    if removals_appids:
        remove_set = {int(x) & 0xFFFFFFFF for x in removals_appids}
        for col_entry in collections_map.values():
            if not isinstance(col_entry, dict):
                continue
            added_list = col_entry.get("added")
            if isinstance(added_list, list):
                new_added = [x for x in added_list if (int(x) & 0xFFFFFFFF) not in remove_set]
                if len(new_added) != len(added_list):
                    changes += len(added_list) - len(new_added)
                    col_entry["added"] = new_added

    if changes == 0 and found is not None:
        return 0

    json_str = json.dumps(collections_map, separators=(",", ":"))
    escaped_vdf = _vdf_escape(json_str)

    if found is not None:
        val_start, val_end, _ = found
        new_text = text[:val_start] + f'"{escaped_vdf}"' + text[val_end:]
    else:
        newline = "\r\n" if "\r\n" in text[:4096] else "\n"
        insert_line = f'\t\t"user-collections"\t\t"{escaped_vdf}"{newline}'
        # Insert cleanly before the indentation preceding the closing '}' of WebStorage
        line_start = text.rfind("\n", 0, close_brace) + 1
        new_text = text[:line_start] + insert_line + text[line_start:]

    if create_backup:
        _backup_file(localconfig_path)

    _atomic_write_text(localconfig_path, new_text, encoding="utf-8")
    return changes


def add_appids_to_steam_collection(
    steam_path: str,
    account_id: str,
    collection_name: str,
    unsigned_appids: Iterable[int],
    create_backup: bool = True,
) -> Tuple[str, bool, int]:
    """
    Ensure `collection_name` exists in Steam's cloud-storage-namespace-1.json and add all
    provided non-Steam shortcut unsigned AppIDs to that collection in localconfig.vdf.

    Returns (collection_id, collection_was_created, appid_changes_count).
    """
    appids_list = [int(a) & 0xFFFFFFFF for a in unsigned_appids if int(a) != 0]
    if not collection_name or not collection_name.strip() or not appids_list:
        return "", False, 0

    cloudstorage_path = get_cloudstorage_path(steam_path, account_id)
    localconfig_path = get_localconfig_path(steam_path, account_id)

    col_id, was_created = ensure_steam_collection(
        cloudstorage_path,
        collection_name.strip(),
        create_backup=create_backup,
    )
    changes = update_localconfig_collections(
        localconfig_path,
        additions_by_col_id={col_id: appids_list},
        create_backup=create_backup,
    )
    return col_id, was_created, changes


def remove_appids_from_steam_collections(
    steam_path: str,
    account_id: str,
    unsigned_appids: Iterable[int],
    create_backup: bool = True,
) -> int:
    """Remove deleted non-Steam shortcut AppIDs from localconfig.vdf collections."""
    appids_list = [int(a) & 0xFFFFFFFF for a in unsigned_appids if int(a) != 0]
    if not appids_list:
        return 0
    localconfig_path = get_localconfig_path(steam_path, account_id)
    return update_localconfig_collections(
        localconfig_path,
        removals_appids=appids_list,
        create_backup=create_backup,
    )


def sync_shortcuts_to_steam_collections(
    steam_path: str,
    account_id: str,
    shortcuts: List[SteamShortcut],
    epic_collection_name: str = "Epic Games",
    ubisoft_collection_name: str = "Ubisoft Connect",
    ea_collection_name: str = "EA",
    create_backup: bool = True,
) -> Dict[str, Tuple[bool, int]]:
    """
    Assign all Epic, Ubisoft, and EA shortcuts in `shortcuts` to their respective Steam
    collections (creating collections if needed).

    Returns {collection_name: (was_created, shortcut_count)}.
    """
    grouped: Dict[str, List[int]] = {}
    for sc in shortcuts:
        u32 = sc.unsigned_appid
        if u32 == 0:
            continue
        target_collections: List[str] = []
        lt = sc.launch_type
        if lt.startswith("Epic ") and epic_collection_name.strip():
            target_collections.append(epic_collection_name.strip())
        elif lt.startswith("Ubisoft ") and ubisoft_collection_name.strip():
            target_collections.append(ubisoft_collection_name.strip())
        elif lt.startswith("EA ") and ea_collection_name.strip():
            target_collections.append(ea_collection_name.strip())

        for col_name in target_collections:
            grouped.setdefault(col_name, []).append(u32)

    if not grouped:
        return {}

    cloudstorage_path = get_cloudstorage_path(steam_path, account_id)
    localconfig_path = get_localconfig_path(steam_path, account_id)

    additions_by_col_id: Dict[str, List[int]] = {}
    col_info: Dict[str, Tuple[str, bool]] = {}
    backup_cloud = create_backup
    for col_name, appids in grouped.items():
        col_id, was_created = ensure_steam_collection(
            cloudstorage_path,
            col_name,
            create_backup=backup_cloud,
        )
        if was_created:
            backup_cloud = False  # Only need one backup per sync operation
        additions_by_col_id[col_id] = appids
        col_info[col_name] = (col_id, was_created)

    total_changes = update_localconfig_collections(
        localconfig_path,
        additions_by_col_id=additions_by_col_id,
        create_backup=create_backup,
    )

    results: Dict[str, Tuple[bool, int]] = {}
    for col_name, (col_id, was_created) in col_info.items():
        results[col_name] = (was_created, len(additions_by_col_id[col_id]) if total_changes >= 0 else 0)
    return results


def is_steam_running() -> bool:
    """Check whether steam.exe is currently running on Windows using Win32 Toolhelp32."""
    TH32CS_SNAPPROCESS = 0x00000002

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = ctypes.c_bool
    kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = ctypes.c_bool
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool

    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot in (0, -1, ctypes.c_void_p(-1).value):
        return False
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return False
        while True:
            if entry.szExeFile.lower() == "steam.exe":
                return True
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    return False
