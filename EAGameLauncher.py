"""
EAGameLauncher.py - Generic launcher wrapper for EA App games launched through Steam.

Launches an EA game via EALauncher.exe's indirect URI protocol
(origin2://game/launch?offerIds=<offer_id>) and monitors processes launched from the
game's installation directory. Stays alive while the game is running and exits once the
game process(es) terminate, allowing Steam Remote Play / Streaming and Steam overlay
session tracking to remain active for the full play session.

Standalone standard-library script (Windows).
"""

from __future__ import annotations

import argparse
import ctypes
import glob
import logging
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.parse
import winreg
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple


# Win32 constants
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# EA App / Origin / generic helper process names that must never be treated as the game itself
IGNORED_PROCESS_NAMES: Set[str] = {
    "ealauncher.exe",
    "eadesktop.exe",
    "eabackgroundservice.exe",
    "ealocalhostsvc.exe",
    "eacrashreporter.exe",
    "errorreporter.exe",
    "link2ea.exe",
    "eaconnect_microsoft.exe",
    "easteamlauncher.exe",
    "eaegslauncher.exe",
    "eaupdater.exe",
    "eadestager.exe",
    "eaappinstaller.exe",
    "igoproxy.exe",
    "igoproxy64.exe",
    "origin.exe",
    "originclientservice.exe",
    "originwebhelperservice.exe",
    "originthinsetupinternal.exe",
    "activationui.exe",
    "touchup.exe",
    "cleanup.exe",
    "crashhandler.exe",
    "crashreportclient.exe",
    "ue4prereqsetup_x64.exe",
    "ueprereqsetup_x64.exe",
    "vc_redist.x64.exe",
    "vc_redist.x86.exe",
    "vcredist_x64.exe",
    "vcredist_x86.exe",
    "dxsetup.exe",
    "unins000.exe",
    "uninstall.exe",
    "steam.exe",
    "steamwebhelper.exe",
    "gameoverlayui.exe",
}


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


@dataclass
class ProcessInfo:
    pid: int
    parent_pid: int
    exe_name: str
    image_path: str = ""


def _setup_win32_apis():
    # Use a dedicated WinDLL instance so setting argtypes never collides with ctypes.windll.kernel32
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p

    kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = ctypes.c_bool

    kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = ctypes.c_bool

    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p

    kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    kernel32.QueryFullProcessImageNameW.restype = ctypes.c_bool

    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool

    return kernel32


_KERNEL32 = _setup_win32_apis()


def get_process_image_path(pid: int) -> str:
    """Query the full Win32 executable path for a PID, or '' if inaccessible."""
    if pid <= 4:
        return ""
    handle = _KERNEL32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf_len = ctypes.c_uint32(1024)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if _KERNEL32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return buf.value
        return ""
    finally:
        _KERNEL32.CloseHandle(handle)


def enumerate_processes(query_paths: bool = True) -> List[ProcessInfo]:
    """Enumerate all currently running Windows processes."""
    snapshot = _KERNEL32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return []

    processes: List[ProcessInfo] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not _KERNEL32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return processes
        while True:
            pid = int(entry.th32ProcessID)
            ppid = int(entry.th32ParentProcessID)
            name = str(entry.szExeFile)
            img_path = get_process_image_path(pid) if query_paths else ""
            processes.append(ProcessInfo(pid=pid, parent_pid=ppid, exe_name=name, image_path=img_path))
            if not _KERNEL32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        _KERNEL32.CloseHandle(snapshot)
    return processes


def normalize_dir(path: str) -> str:
    if not path:
        return ""
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def is_path_inside_dir(file_path: str, directory: str) -> bool:
    """Return True if file_path resides inside directory (case-insensitive, path-boundary safe)."""
    if not file_path or not directory:
        return False
    norm_file = os.path.normcase(os.path.normpath(file_path))
    norm_dir = os.path.normcase(os.path.normpath(directory))
    try:
        return os.path.commonpath([norm_file, norm_dir]) == norm_dir
    except ValueError:
        return False


def discover_install_dir_exes(install_dirs: Iterable[str]) -> Set[str]:
    """
    Collect lowercase .exe basenames under the game's installation directory(ies)
    as a fallback matcher for anti-cheat/protected processes (e.g. EA AntiCheat)
    whose full image path cannot be queried via OpenProcess.
    """
    exe_names: Set[str] = set()
    for base_dir in install_dirs:
        if not base_dir or not os.path.isdir(base_dir):
            continue
        for root, dirs, files in os.walk(base_dir):
            rel_depth = root[len(base_dir):].count(os.sep)
            if rel_depth > 5:
                dirs[:] = []
                continue
            dirs[:] = [
                d for d in dirs
                if d.lower() not in {"__installer", "support", "redist", "_commonredist"}
            ]
            for fname in files:
                fl = fname.lower()
                if fl.endswith(".exe") and fl not in IGNORED_PROCESS_NAMES:
                    exe_names.add(fl)
    return exe_names


def _extract_install_dir_from_dat(dat_path: str) -> str:
    """Extract UTF-16BE Windows install path from an Origin/EA LocalContent .dat file."""
    try:
        with open(dat_path, "rb") as f:
            raw = f.read()
    except OSError:
        return ""
    text = raw.decode("utf-16be", errors="ignore")
    m = re.search(r"([A-Za-z]:\\[^\x00\r\n]{2,240})", text)
    if m:
        candidate = os.path.normpath(m.group(1).strip())
        if os.path.isdir(candidate):
            return candidate
    return ""


def resolve_ea_installation(offer_id: str = "", content_id: str = "") -> str:
    """
    Dynamically look up the installation directory for an EA game by offer_id
    from C:\\ProgramData\\Origin\\LocalContent\\*\\*.dat (supports on-demand installs).
    """
    if not offer_id and not content_id:
        return ""

    sanitized_offer = re.sub(r"[^A-Za-z0-9._-]", "", offer_id).lower() if offer_id else ""
    local_content = r"C:\ProgramData\Origin\LocalContent"
    if sanitized_offer and os.path.isdir(local_content):
        for dat_path in glob.glob(os.path.join(local_content, "*", "*.dat")):
            stem = os.path.splitext(os.path.basename(dat_path))[0].lower()
            if stem == sanitized_offer:
                idir = _extract_install_dir_from_dat(dat_path)
                if idir:
                    return idir
    return ""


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


def parse_ea_uri_offer_id(uri: str) -> str:
    """Extract offerId from an origin2://game/launch?offerIds=<id> or origin://launchgamejump/<id> URI."""
    if not uri:
        return ""
    m = re.search(r"offerIds=([^&\s\"']+)", uri, re.IGNORECASE)
    if m:
        return urllib.parse.unquote(m.group(1)).split(",")[0].strip()
    m2 = re.search(r"origin://launchgamejump/([^/?&\s\"']+)", uri, re.IGNORECASE)
    if m2:
        return urllib.parse.unquote(m2.group(1)).strip()
    return ""


def build_ea_uri(offer_id: str = "", content_id: str = "") -> str:
    oid = offer_id.strip()
    if oid:
        return f"origin2://game/launch?offerIds={oid}"
    cid = content_id.strip()
    if cid:
        return f"origin2://game/launch?contentIds={cid}"
    return ""


def find_game_processes(
    processes: List[ProcessInfo],
    install_dirs: Set[str],
    fallback_exe_names: Set[str],
    tracked_pids: Set[int],
    self_pid: int,
) -> Dict[int, ProcessInfo]:
    """
    Identify running processes belonging to the launched EA game:
    1. Any process whose full executable image path is inside one of install_dirs.
    2. Any process whose image path could not be queried (e.g. EA AntiCheat protected)
       whose executable basename matches a known executable from install_dirs / --game-exe.
    3. Any child/descendant process spawned by an already-tracked game PID (excluding
       EA App / Origin / Steam helpers).
    """
    matched: Dict[int, ProcessInfo] = {}
    by_pid: Dict[int, ProcessInfo] = {p.pid: p for p in processes}

    for proc in processes:
        if proc.pid == self_pid:
            continue
        exe_lower = proc.exe_name.lower()
        if exe_lower in IGNORED_PROCESS_NAMES:
            continue

        if proc.image_path:
            if any(is_path_inside_dir(proc.image_path, d) for d in install_dirs):
                matched[proc.pid] = proc
                continue
        else:
            if exe_lower in fallback_exe_names:
                matched[proc.pid] = proc
                continue

    known_active_roots = set(tracked_pids) | set(matched.keys())
    changed = True
    while changed:
        changed = False
        for proc in processes:
            if proc.pid == self_pid or proc.pid in matched:
                continue
            if proc.exe_name.lower() in IGNORED_PROCESS_NAMES:
                continue
            if proc.parent_pid in known_active_roots and proc.parent_pid in by_pid:
                matched[proc.pid] = proc
                known_active_roots.add(proc.pid)
                changed = True

    return matched


def launch_ea_uri(launcher_exe: str, uri: str) -> None:
    """Invoke EALauncher.exe with the indirect URI (or fall back to Windows protocol handler)."""
    exe = launcher_exe if (launcher_exe and os.path.isfile(launcher_exe)) else detect_ea_launcher_exe()
    if exe and os.path.isfile(exe):
        logging.info("Launching via EALauncher: %s %s", exe, uri)
        subprocess.Popen(
            [exe, uri],
            cwd=os.path.dirname(exe),
            close_fds=True,
        )
    else:
        logging.info("EALauncher.exe not found; opening URI via Windows shell: %s", uri)
        os.startfile(uri)  # type: ignore[attr-defined]


def monitor_game_session(
    install_dirs: Set[str],
    game_exe: str = "",
    offer_id: str = "",
    content_id: str = "",
    startup_timeout: float = 180.0,
    poll_interval: float = 1.0,
    exit_grace: float = 5.0,
) -> int:
    """
    Wait for process(es) from the game's installation directory to launch, then wait until
    all matching game processes have exited (plus exit_grace seconds to handle launcher handoffs).
    """
    self_pid = os.getpid()
    active_dirs: Set[str] = {normalize_dir(d) for d in install_dirs if d}
    fallback_exe_names: Set[str] = set()

    def refresh_install_metadata() -> None:
        resolved_dir = resolve_ea_installation(offer_id=offer_id, content_id=content_id)
        if resolved_dir:
            norm = normalize_dir(resolved_dir)
            if norm not in active_dirs:
                logging.info("Resolved EA installation directory: %s", resolved_dir)
                active_dirs.add(norm)
        if game_exe:
            base = os.path.basename(game_exe).lower()
            if base.endswith(".exe") and base not in IGNORED_PROCESS_NAMES:
                fallback_exe_names.add(base)
        fallback_exe_names.update(discover_install_dir_exes(active_dirs))

    refresh_install_metadata()
    logging.info("Monitoring install dirs=%s fallback_exes=%s", sorted(active_dirs), sorted(fallback_exe_names))

    tracked_pids: Set[int] = set()
    game_started = False
    start_time = time.monotonic()
    last_meta_refresh = start_time
    zero_since: Optional[float] = None

    while True:
        now = time.monotonic()

        if not game_started and (now - last_meta_refresh) >= 3.0:
            refresh_install_metadata()
            last_meta_refresh = now

        processes = enumerate_processes(query_paths=True)
        matched = find_game_processes(
            processes=processes,
            install_dirs=active_dirs,
            fallback_exe_names=fallback_exe_names,
            tracked_pids=tracked_pids,
            self_pid=self_pid,
        )

        if matched:
            if not game_started:
                game_started = True
                logging.info(
                    "Detected game process(es): %s",
                    [(p.pid, p.exe_name, p.image_path) for p in matched.values()],
                )
            else:
                new_pids = set(matched.keys()) - tracked_pids
                if new_pids:
                    logging.info(
                        "Detected additional game process(es): %s",
                        [(matched[pid].pid, matched[pid].exe_name, matched[pid].image_path) for pid in new_pids],
                    )
            tracked_pids.update(matched.keys())
            zero_since = None
        else:
            if game_started:
                if zero_since is None:
                    zero_since = now
                    logging.info("All tracked game processes exited; waiting %.1fs grace period...", exit_grace)
                elif (now - zero_since) >= exit_grace:
                    logging.info("EA game session ended cleanly. Exiting launcher.")
                    return 0
            else:
                elapsed = now - start_time
                if elapsed >= startup_timeout:
                    logging.warning(
                        "Timed out after %.1fs waiting for a process from %s to start. Exiting.",
                        startup_timeout,
                        sorted(active_dirs),
                    )
                    return 0

        sleep_time = min(poll_interval, 0.5) if (not game_started or zero_since is not None) else poll_interval
        time.sleep(max(0.1, sleep_time))


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Launch an EA App game indirectly via EALauncher.exe and wait for its game process to exit."
    )
    parser.add_argument("--launcher", default="", help="Path to EALauncher.exe")
    parser.add_argument("--uri", default="", help="EA indirect launch URI (e.g. origin2://game/launch?offerIds=<id>)")
    parser.add_argument("--offer-id", default="", help="EA / Origin offer ID (e.g. OFB-EAST:52210)")
    parser.add_argument("--content-id", default="", help="EA content ID (optional)")
    parser.add_argument("--install-dir", default="", help="Game installation directory to monitor for processes")
    parser.add_argument("--game-exe", default="", help="Expected game executable (relative or full path)")
    parser.add_argument(
        "--startup-timeout",
        type=float,
        default=180.0,
        help="Seconds to wait for a game process to appear before exiting (default: 180)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.0,
        help="Seconds between process checks while the game is running (default: 1.0)",
    )
    parser.add_argument(
        "--exit-grace",
        type=float,
        default=5.0,
        help="Seconds to wait after last game process exits to allow launcher handoffs (default: 5.0)",
    )
    parser.add_argument("--log-file", default="", help="Optional log file path for diagnostics")
    parser.add_argument("--no-launch", action="store_true", help="Skip launching EALauncher (monitor only, for testing)")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    if args.log_file:
        logging.basicConfig(
            filename=args.log_file,
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
        )
    else:
        logging.basicConfig(
            level=logging.WARNING,
            format="%(asctime)s [%(levelname)s] %(message)s",
        )

    uri = args.uri.strip()
    offer_id = args.offer_id.strip()
    content_id = args.content_id.strip()

    if uri and not offer_id:
        offer_id = parse_ea_uri_offer_id(uri)
    elif not uri:
        uri = build_ea_uri(offer_id=offer_id, content_id=content_id)

    if not uri and not args.no_launch:
        logging.error("No launch URI or EA offer/content ID provided.")
        return 2

    if not args.no_launch:
        try:
            launch_ea_uri(args.launcher, uri)
        except Exception as exc:
            logging.exception("Failed to launch EA URI: %s", exc)
            return 1

    install_dirs: Set[str] = set()
    if args.install_dir:
        install_dirs.add(args.install_dir)

    try:
        return monitor_game_session(
            install_dirs=install_dirs,
            game_exe=args.game_exe,
            offer_id=offer_id,
            content_id=content_id,
            startup_timeout=args.startup_timeout,
            poll_interval=args.poll_interval,
            exit_grace=args.exit_grace,
        )
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
