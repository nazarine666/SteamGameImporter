"""
Steam non-Steam shortcuts (shortcuts.vdf) reader, writer, discovery, and grid art helper.

Pure-Python implementation of Steam's binary VDF format so no third-party VDF library is required.
Preserves all existing shortcut fields and types when modifying shortcuts.vdf.
"""

from __future__ import annotations

import binascii
import ctypes
import datetime
import os
import re
import shutil
import struct
import winreg
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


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

        if (
            "epicgames" in exe_l
            or "-epicportal" in exe_l
            or "-epicportal" in opts_l
            or any("epic" in t for t in tags_l)
        ):
            return "Epic (Direct)"

        if "ubisoft" in exe_l or any(("ubisoft" in t or "uplay" in t) for t in tags_l):
            return "Ubisoft (Direct)"

        if "origin://" in opts_l:
            return "Origin"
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
    overwrite: bool = False,
) -> List[str]:
    """
    Copy local Epic cover art into Steam's userdata/<id>/config/grid directory.

    Steam filenames:
    - Portrait cover: <unsigned_appid>p.<ext>
    - Wide / capsule: <unsigned_appid>.<ext>
    """
    copied: List[str] = []
    if not grid_dir:
        return copied
    os.makedirs(grid_dir, exist_ok=True)

    pairs = [
        (portrait_image_path, f"{unsigned_appid}p"),
        (wide_image_path, f"{unsigned_appid}"),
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
