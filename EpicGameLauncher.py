"""
EpicGameLauncher.py - Generic launcher wrapper for Epic Games launched through Steam.

Launches an Epic game via Epic Games Launcher's indirect URI protocol
(com.epicgames.launcher://apps/...) and monitors processes launched from the game's
installation directory. Stays alive while the game is running and exits once the
game process(es) terminate, allowing Steam Remote Play / Streaming and Steam overlay
session tracking to remain active for the full play session.

Standalone standard-library script (Windows).
"""

from __future__ import annotations

import argparse
import ctypes
import glob
import json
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

# Epic / generic helper process names that should never be treated as the game itself
IGNORED_PROCESS_NAMES: Set[str] = {
    "epicgameslauncher.exe",
    "epicwebhelper.exe",
    "epicgameslauncherupdate.exe",
    "epicgameslaunchermigrate.exe",
    "epicgameslaunchersetup.exe",
    "eosoverlayrenderer-win64-shipping.exe",
    "eosoverlayrenderer-win32-shipping.exe",
    "epiconlineservicesuserhelper.exe",
    "epiconlineserviceshost.exe",
    "crashreportclient.exe",
    "ue4prereqsetup_x64.exe",
    "ueprereqsetup_x64.exe",
    "vc_redist.x64.exe",
    "vc_redist.x86.exe",
    "dxsetup.exe",
    "unins000.exe",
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
        # Different drives
        return False


def discover_install_dir_exes(install_dirs: Iterable[str]) -> Set[str]:
    """
    Collect lowercase .exe basenames under the game's installation directory(ies)
    as a fallback matcher for anti-cheat/protected processes whose full image path
    cannot be queried via OpenProcess.
    """
    exe_names: Set[str] = set()
    for base_dir in install_dirs:
        if not base_dir or not os.path.isdir(base_dir):
            continue
        for root, dirs, files in os.walk(base_dir):
            # Limit traversal depth to stay fast on huge game trees
            rel_depth = root[len(base_dir):].count(os.sep)
            if rel_depth > 4:
                dirs[:] = []
                continue
            for fname in files:
                fl = fname.lower()
                if fl.endswith(".exe") and fl not in IGNORED_PROCESS_NAMES:
                    exe_names.add(fl)
    return exe_names


def resolve_epic_installation(
    namespace_id: str = "",
    item_id: str = "",
    app_name: str = "",
    epic_data_dir: str = "",
    legacy_manifests_dir: str = "",
) -> Tuple[str, str]:
    """
    Dynamically look up (install_dir, launch_executable) for an Epic game from:
    1. Epic Games Launcher v2 installations.jsonl
    2. Legacy Epic Games Launcher v1 Manifests/*.item
    """
    if not (namespace_id or item_id or app_name):
        return "", ""

    eglv2_dir = epic_data_dir or os.path.join(os.environ.get("LOCALAPPDATA", ""), "com.epicgames.eglv2")
    inst_file = os.path.join(eglv2_dir, "installations.jsonl") if eglv2_dir else ""
    if inst_file and os.path.isfile(inst_file):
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
                    rec_ns = str(rec.get("namespace") or "")
                    rec_iid = str(rec.get("itemId") or "")
                    rec_aid = str(rec.get("artifactId") or "")
                    exact_match = (
                        (namespace_id and item_id and app_name
                         and rec_ns.lower() == namespace_id.lower()
                         and rec_iid.lower() == item_id.lower()
                         and rec_aid.lower() == app_name.lower())
                        or (item_id and rec_iid.lower() == item_id.lower())
                        or (app_name and rec_aid.lower() == app_name.lower())
                    )
                    if exact_match:
                        d = str(rec.get("dir") or "")
                        exe = str(rec.get("launchExecutable") or "")
                        if d and os.path.isdir(d):
                            return os.path.normpath(d), exe
        except OSError:
            pass

    manifests_dir = legacy_manifests_dir or r"C:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests"
    if manifests_dir and os.path.isdir(manifests_dir):
        for item_path in glob.glob(os.path.join(manifests_dir, "*.item")):
            try:
                with open(item_path, "r", encoding="utf-8", errors="replace") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            rec_an = str(data.get("AppName") or "")
            rec_iid = str(data.get("CatalogItemId") or "")
            if (app_name and rec_an.lower() == app_name.lower()) or (item_id and rec_iid.lower() == item_id.lower()):
                d = str(data.get("InstallLocation") or "")
                exe = str(data.get("LaunchExecutable") or "")
                if d and os.path.isdir(d):
                    return os.path.normpath(d), exe

    return "", ""


def detect_epic_launcher_exe() -> str:
    """Auto-detect EpicGamesLauncher.exe from Windows Registry or standard locations."""
    reg_checks = [
        (winreg.HKEY_CURRENT_USER, r"Software\Classes\com.epicgames.launcher\shell\open\command"),
        (winreg.HKEY_CLASSES_ROOT, r"com.epicgames.launcher\shell\open\command"),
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


def parse_uri_identifiers(uri: str) -> Tuple[str, str, str]:
    """
    Extract (namespace_id, item_id, app_name) from an Epic launcher URI such as:
    com.epicgames.launcher://apps/<ns>%3A<item_id>%3A<app_name>?action=launch&silent=true
    """
    if not uri:
        return "", "", ""
    m = re.search(r"com\.epicgames\.launcher://apps/([^?&\"'\s]+)", uri, re.IGNORECASE)
    if not m:
        return "", "", ""
    decoded = urllib.parse.unquote(m.group(1))
    parts = decoded.split(":")
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 1:
        return "", "", parts[0]
    return "", "", ""


def build_uri(namespace_id: str, item_id: str, app_name: str, silent: bool = True) -> str:
    suffix = "?action=launch&silent=true" if silent else "?action=launch"
    if namespace_id and item_id and app_name:
        ns = urllib.parse.quote(namespace_id, safe="")
        iid = urllib.parse.quote(item_id, safe="")
        an = urllib.parse.quote(app_name, safe="")
        return f"com.epicgames.launcher://apps/{ns}%3A{iid}%3A{an}{suffix}"
    if app_name:
        an = urllib.parse.quote(app_name, safe="")
        return f"com.epicgames.launcher://apps/{an}{suffix}"
    return ""


def find_game_processes(
    processes: List[ProcessInfo],
    install_dirs: Set[str],
    fallback_exe_names: Set[str],
    tracked_pids: Set[int],
    self_pid: int,
) -> Dict[int, ProcessInfo]:
    """
    Identify running processes belonging to the launched game:
    1. Any process whose full executable image path is inside one of install_dirs.
    2. Any process whose image path could not be queried (e.g. protected/anti-cheat)
       whose executable basename matches a known executable from install_dirs / --game-exe.
    3. Any child/descendant process spawned by an already-tracked game PID (excluding
       known Epic/Steam helpers).
    """
    matched: Dict[int, ProcessInfo] = {}
    by_pid: Dict[int, ProcessInfo] = {p.pid: p for p in processes}

    # Pass 1: install-dir match and protected-exe fallback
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
            # Image path inaccessible (e.g. EAC / BattlEye protected process)
            if exe_lower in fallback_exe_names:
                matched[proc.pid] = proc
                continue

    # Pass 2: include live descendant processes of previously tracked or newly matched game PIDs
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


def launch_epic_uri(launcher_exe: str, uri: str) -> None:
    """Invoke EpicGamesLauncher.exe with the indirect URI (or fall back to OS protocol handler)."""
    exe = launcher_exe if (launcher_exe and os.path.isfile(launcher_exe)) else detect_epic_launcher_exe()
    if exe and os.path.isfile(exe):
        logging.info("Launching via EpicGamesLauncher: %s %s", exe, uri)
        subprocess.Popen(
            [exe, uri],
            cwd=os.path.dirname(exe),
            close_fds=True,
        )
    else:
        logging.info("EpicGamesLauncher.exe not found; opening URI via Windows shell: %s", uri)
        os.startfile(uri)  # type: ignore[attr-defined]


def monitor_game_session(
    install_dirs: Set[str],
    game_exe: str = "",
    namespace_id: str = "",
    item_id: str = "",
    app_name: str = "",
    epic_data_dir: str = "",
    legacy_manifests_dir: str = "",
    startup_timeout: float = 180.0,
    poll_interval: float = 1.0,
    exit_grace: float = 5.0,
) -> int:
    """
    Wait for process(es) from the game's installation directory to launch, then wait until
    all matching game processes have exited (plus exit_grace seconds to allow launcher handoffs).
    """
    self_pid = os.getpid()
    active_dirs: Set[str] = {normalize_dir(d) for d in install_dirs if d}
    fallback_exe_names: Set[str] = set()

    def refresh_install_metadata() -> None:
        resolved_dir, resolved_exe = resolve_epic_installation(
            namespace_id=namespace_id,
            item_id=item_id,
            app_name=app_name,
            epic_data_dir=epic_data_dir,
            legacy_manifests_dir=legacy_manifests_dir,
        )
        if resolved_dir:
            norm = normalize_dir(resolved_dir)
            if norm not in active_dirs:
                logging.info("Resolved installation directory: %s", resolved_dir)
                active_dirs.add(norm)
        for exe_candidate in (game_exe, resolved_exe):
            if exe_candidate:
                base = os.path.basename(exe_candidate).lower()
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

        # Periodically re-check Epic installations.jsonl (handles on-demand installs / moved games)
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
                    logging.info("Game session ended cleanly. Exiting launcher.")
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
        description="Launch an Epic Games title indirectly and wait for its game process to exit."
    )
    parser.add_argument("--launcher", default="", help="Path to EpicGamesLauncher.exe")
    parser.add_argument("--uri", default="", help="Epic indirect launch URI (com.epicgames.launcher://apps/...)")
    parser.add_argument("--install-dir", default="", help="Game installation directory to monitor for processes")
    parser.add_argument("--game-exe", default="", help="Expected game executable (relative or full path)")
    parser.add_argument("--namespace", default="", help="Epic catalog namespace ID")
    parser.add_argument("--item-id", default="", help="Epic catalog item ID")
    parser.add_argument("--app-name", default="", help="Epic app name / artifact ID")
    parser.add_argument("--epic-data-dir", default="", help="Path to Epic Launcher v2 data directory")
    parser.add_argument("--legacy-manifests-dir", default="", help="Path to legacy Epic v1 Manifests directory")
    parser.add_argument("--no-silent", action="store_true", help="Omit &silent=true if building URI from IDs")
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
    parser.add_argument("--no-launch", action="store_true", help="Skip launching Epic (monitor only, for testing)")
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

    ns = args.namespace
    iid = args.item_id
    an = args.app_name
    uri = args.uri.strip()

    if uri and not (ns and iid and an):
        u_ns, u_iid, u_an = parse_uri_identifiers(uri)
        ns = ns or u_ns
        iid = iid or u_iid
        an = an or u_an
    elif not uri:
        uri = build_uri(ns, iid, an, silent=not args.no_silent)

    if not uri and not args.no_launch:
        logging.error("No launch URI or Epic app identifiers provided.")
        return 2

    if not args.no_launch:
        try:
            launch_epic_uri(args.launcher, uri)
        except Exception as exc:
            logging.exception("Failed to launch Epic URI: %s", exc)
            return 1

    install_dirs: Set[str] = set()
    if args.install_dir:
        install_dirs.add(args.install_dir)

    try:
        return monitor_game_session(
            install_dirs=install_dirs,
            game_exe=args.game_exe,
            namespace_id=ns,
            item_id=iid,
            app_name=an,
            epic_data_dir=args.epic_data_dir,
            legacy_manifests_dir=args.legacy_manifests_dir,
            startup_timeout=args.startup_timeout,
            poll_interval=args.poll_interval,
            exit_grace=args.exit_grace,
        )
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
