"""Start Archicad without its window, work in it, and close it again.

Archicad has no mode without a user interface. What comes closest is an ordinary Archicad whose window is hidden. Its
dialogs stay visible, because one that nobody sees would block every command.
"""

import ctypes
import json
import re
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

import psutil
from mcp.server.mcpserver.exceptions import ToolError
from multiconn_archicad.clients.core.core_commands import CoreCommands
from multiconn_archicad.constants import DEFAULT_PORT_RANGE
from multiconn_archicad.errors import MulticonnArchicadError

PROGRAMS = Path("C:/Program Files/GRAPHISOFT")
RECORD = Path.home() / ".tapir_mcp" / "background.json"
MODAL_CLASSES = ("DGModalDlgClass", "#32770")
MAIN_CLASS = "DGFrameWindow"
# Dialogs with an answer that leaves the project as it was saved. All others are left to the caller.
SAFE_ANSWERS = {"Migration Assistant": "Skip Library Migration"}
BM_CLICK, WM_CLOSE = 0x00F5, 0x0010
SW_HIDE, SW_SHOW = 0, 5
DETACHED = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
BREAKAWAY = 0x01000000

_lock = threading.Lock()
_hiding: dict[int, threading.Event] = {}


# --- Windows ---------------------------------------------------------------------------------------


def _enumerate(function: Any, *before: Any) -> list[int]:
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def collect(handle: int, _: int) -> bool:
        found.append(handle)
        return True

    function(*before, collect, 0)
    return found


def _text(handle: int) -> str:
    buffer = ctypes.create_unicode_buffer(500)
    ctypes.windll.user32.GetWindowTextW(wintypes.HWND(handle), buffer, 500)
    return buffer.value


def _class(handle: int) -> str:
    buffer = ctypes.create_unicode_buffer(100)
    ctypes.windll.user32.GetClassNameW(wintypes.HWND(handle), buffer, 100)
    return buffer.value


def _windows(pid: int) -> list[int]:
    user32 = ctypes.windll.user32
    result = []
    for handle in _enumerate(user32.EnumWindows):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(handle), ctypes.byref(owner))
        if owner.value == pid:
            result.append(handle)
    return result


def _visible(handle: int) -> bool:
    return bool(ctypes.windll.user32.IsWindowVisible(wintypes.HWND(handle)))


def _controls(dialog: int) -> list[tuple[int, str, str]]:
    children = _enumerate(ctypes.windll.user32.EnumChildWindows, wintypes.HWND(dialog))
    return [(child, _class(child), text) for child in children if _visible(child) and (text := _text(child))]


def dialogs(pid: int) -> list[dict]:
    """The dialogs waiting for an answer, with their texts and buttons."""
    result = []
    for handle in _windows(pid):
        if _visible(handle) and _class(handle) in MODAL_CLASSES:
            controls = _controls(handle)
            result.append({
                "handle": handle,
                "title": _text(handle),
                "text": [text for _, kind, text in controls if kind != "Button"],
                "buttons": [text.replace("&", "") for _, kind, text in controls if kind == "Button"],
            })
    return result


def press(dialog: dict, button: str) -> None:
    wanted = button.replace("&", "").strip().casefold()
    for handle, kind, text in _controls(dialog["handle"]):
        if kind == "Button" and text.replace("&", "").strip().casefold() == wanted:
            ctypes.windll.user32.PostMessageW(wintypes.HWND(handle), BM_CLICK, 0, 0)
            return
    raise ToolError(f"The dialog '{dialog['title']}' has no button '{button}'. Buttons: {', '.join(dialog['buttons'])}.")


def _show_main_window(pid: int, visible: bool) -> None:
    for handle in _windows(pid):
        if _class(handle) == MAIN_CLASS and _text(handle) and _visible(handle) != visible:
            ctypes.windll.user32.ShowWindow(wintypes.HWND(handle), SW_SHOW if visible else SW_HIDE)


def _close_main_window(pid: int) -> None:
    for handle in _windows(pid):
        if _class(handle) == MAIN_CLASS and _text(handle):
            ctypes.windll.user32.PostMessageW(wintypes.HWND(handle), WM_CLOSE, 0, 0)


# --- Programs and processes ------------------------------------------------------------------------


def installed() -> dict[int, Path]:
    found = {}
    for program in PROGRAMS.glob("Archicad */Archicad.exe"):
        if match := re.fullmatch(r"Archicad (\d+)", program.parent.name, re.IGNORECASE):
            found[int(match[1])] = program
    return found


def with_tapir() -> set[int]:
    add_ons = (Path.home() / "Documents" / "Archicad Add-Ons").rglob("TapirAddOn_AC*_Win.apx")
    return {int(match[1]) for path in add_ons if (match := re.search(r"_AC(\d+)_", path.name))}


def choose_program(version: int | None) -> tuple[int, Path]:
    programs = installed()
    if not programs:
        raise ToolError(f"No Archicad was found in {PROGRAMS}.")
    if version is None:
        # A version without the Tapir add-on would start but answer no commands.
        version = max(programs.keys() & with_tapir() or programs)
    if version not in programs:
        raise ToolError(f"Archicad {version} is not installed. Installed: {', '.join(map(str, sorted(programs)))}.")
    return version, programs[version]


def _read_record() -> list[dict]:
    """The instances started here that still run, also those an earlier server started."""
    try:
        entries = json.loads(RECORD.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [entry for entry in entries if _process(entry)]


def _write_record(entries: list[dict]) -> None:
    RECORD.parent.mkdir(parents=True, exist_ok=True)
    RECORD.write_text(json.dumps(entries), encoding="utf-8")


def _process(entry: dict) -> psutil.Process | None:
    try:
        process = psutil.Process(entry["pid"])
        # Windows reuses process ids.
        return process if abs(process.create_time() - entry["created"]) < 1 else None
    except psutil.Error:
        return None


def port_of(pid: int) -> int | None:
    try:
        for connection in psutil.Process(pid).net_connections("tcp"):
            if connection.status == psutil.CONN_LISTEN and connection.laddr.port in DEFAULT_PORT_RANGE:
                return connection.laddr.port
    except psutil.Error:
        pass
    return None


def _launch(program: Path, project: Path) -> int:
    startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=SW_HIDE)
    # The standard streams belong to the MCP connection, so Archicad must not get them.
    options: dict[str, Any] = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
    for flags in (DETACHED | BREAKAWAY, DETACHED):
        try:
            return subprocess.Popen(
                [str(program), str(project)], startupinfo=startup, creationflags=flags, cwd=program.parent, **options
            ).pid
        except PermissionError:
            # The client may not let its programs outlive it; then Archicad closes together with it.
            continue
    raise ToolError(f"Windows refused to start {program}.")


def _may_close_with_client(pid: int) -> bool:
    """Whether Windows still counts the process to a group, which may be ended together with the MCP client."""
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return True
    try:
        grouped = wintypes.BOOL()
        return not kernel.IsProcessInJob(handle, None, ctypes.byref(grouped)) or bool(grouped.value)
    finally:
        kernel.CloseHandle(handle)


# --- Tools -----------------------------------------------------------------------------------------


def _public(found: list[dict]) -> list[dict]:
    return [{key: value for key, value in item.items() if key != "handle"} for item in found]


def _project_info(port: int) -> dict:
    return CoreCommands(port).post_tapir_command("GetProjectInfo", {}, timeout=10)


def start(project: str | None, version: int | None, show: bool, wait_seconds: float) -> dict:
    if sys.platform != "win32":
        raise ToolError("Starting Archicad in the background works on Windows only.")
    path = Path(project).expanduser().resolve() if project else None
    if path and (not path.is_file() or path.suffix.lower() not in (".pln", ".pla", ".tpl")):
        raise ToolError(f"{path} is not an existing .pln, .pla or .tpl file.")
    with _lock:
        entries = _read_record()
        wanted = str(path) if path else None
        entry = next((item for item in entries if item["project"] == wanted), None)
        if entry is None:
            version, program = choose_program(version)
            opened = path or next(iter(sorted(program.parent.glob("Defaults/Archicad/*.tpl"))), None)
            if opened is None:
                raise ToolError("No Archicad template was found for a new project. Give a project file.")
            pid = _launch(program, opened)
            entry = {"pid": pid, "created": psutil.Process(pid).create_time(), "project": wanted, "version": version}
            _write_record([*entries, entry])
        return _wait_until_ready(entry, show, wait_seconds)


def _keep_hidden(entry: dict) -> None:
    """Hide the window until Archicad is ready, also between calls: it shows itself several times while it loads."""
    if entry["pid"] in _hiding:
        return
    stop = _hiding[entry["pid"]] = threading.Event()

    def run() -> None:
        while not stop.wait(0.1) and _process(entry):
            _show_main_window(entry["pid"], False)

    threading.Thread(target=run, daemon=True).start()


def _stop_hiding(pid: int) -> None:
    if stop := _hiding.pop(pid, None):
        stop.set()


def _wait_until_ready(entry: dict, show: bool, wait_seconds: float) -> dict:
    pid = entry["pid"]
    if show:
        _stop_hiding(pid)
        _show_main_window(pid, True)
    else:
        _keep_hidden(entry)
    result = {"project": entry["project"] or "new project", "version": entry["version"]}
    answered: list[str] = []
    problem = None
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if not _process(entry):
            raise ToolError("Archicad closed while it was starting.")
        waiting = dialogs(pid)
        for dialog in waiting:
            if dialog["title"] in SAFE_ANSWERS and SAFE_ANSWERS[dialog["title"]] in dialog["buttons"]:
                press(dialog, SAFE_ANSWERS[dialog["title"]])
                answered.append(f"{dialog['title']}: {SAFE_ANSWERS[dialog['title']]}")
                time.sleep(1)
                break
        else:
            if waiting:
                return {**result, "status": "waiting_for_dialog", "dialogs": _public(waiting), "next": (
                    "Ask the user unless the answer is clear, press a button with archicad_answer_dialog, then call "
                    "archicad_start again with the same project.")}
            if port := port_of(pid):
                try:
                    _project_info(port)
                    CoreCommands(port).post_tapir_command("SetArchicadVisibility", {"isVisible": show})
                except MulticonnArchicadError as error:
                    problem = str(error)
                else:
                    _stop_hiding(pid)
                    done = {**result, "status": "ready", "port": port, "hidden": not show}
                    if _may_close_with_client(pid):
                        done["warning"] = (
                            "This Archicad may close without saving when the program that started it ends, such as this "
                            "session or the Claude app. Ask the user about saving before the work ends.")
                    return {**done, "answeredDialogs": answered} if answered else done
        time.sleep(0.5)
    waiting_result = {**result, "status": "starting", "next": "Call archicad_start again with the same project."}
    return {**waiting_result, "lastAnswer": problem} if problem else waiting_result


def _pid_at(port: int) -> int:
    for process in psutil.process_iter(["name"]):
        if (process.info["name"] or "").casefold() == "archicad.exe" and port_of(process.pid) == port:
            return process.pid
    raise ToolError(f"No Archicad was found on port {port}.")


def _all_archicads() -> list[int]:
    return [item.pid for item in psutil.process_iter(["name"]) if (item.info["name"] or "").casefold() == "archicad.exe"]


def answer_dialog(button: str | None, title: str | None, port: int | None) -> dict:
    """List the dialogs Archicad waits in, or press a button of one."""
    pids = [_pid_at(port)] if port else _all_archicads()
    waiting = [item for pid in pids for item in dialogs(pid)]
    if title:
        waiting = [item for item in waiting if item["title"].casefold() == title.casefold()]
    if button is None:
        return {"dialogs": _public(waiting)}
    if len(waiting) != 1:
        titles = ", ".join(repr(item["title"]) for item in waiting) or "none"
        raise ToolError(f"Expected one waiting dialog, found: {titles}. Choose with title or port.")
    [dialog] = waiting
    press(dialog, button)
    for _ in range(20):
        time.sleep(0.25)
        now = [item for pid in pids for item in dialogs(pid)]
        if dialog["handle"] not in [item["handle"] for item in now]:
            return {"pressed": button, "closed": True, "dialogs": _public(now)}
    return {"pressed": button, "closed": False, "dialogs": _public(now)}


def close(save: bool, save_as: str | None, port: int | None) -> dict:
    """Close an Archicad started here. The user's own Archicad is never closed."""
    with _lock:
        entries = _read_record()
        chosen = [item for item in entries if port is None or port_of(item["pid"]) == port]
        if len(chosen) != 1:
            ports = ", ".join(str(port_of(item["pid"])) for item in entries) or "none"
            raise ToolError(f"Only an Archicad started by archicad_start can be closed. Give its port; running: {ports}.")
        [entry] = chosen
        number = port_of(entry["pid"])
        if number is None or dialogs(entry["pid"]):
            raise ToolError("Archicad is busy or waits in a dialog. Look with archicad_answer_dialog.")
        core = CoreCommands(number)
        saved = None
        if save:
            if _project_info(number).get("isUntitled") and not save_as:
                raise ToolError("The project has no file yet. Give save_as, the full path of a new .pln file.")
            if save_as and Path(save_as).exists():
                raise ToolError(f"{save_as} already exists.")
            answer = core.post_tapir_command("SaveProject", {"projectPath": save_as} if save_as else {}, timeout=300)
            if answer.get("success") is not True:
                raise ToolError(f"Saving failed, so Archicad was left open: {answer}")
            saved = save_as or entry["project"]
        try:
            core.post_tapir_command("QuitArchicad", timeout=15)
        except MulticonnArchicadError as error:
            # Otherwise it may just be gone before it answers.
            if "no open project" in str(error):
                _close_main_window(entry["pid"])
        for _ in range(120):
            if not _process(entry):
                _write_record([item for item in entries if item is not entry])
                return {"status": "closed", "saved": saved}
            if waiting := dialogs(entry["pid"]):
                return {"status": "waiting_for_dialog", "saved": saved, "dialogs": _public(waiting)}
            time.sleep(0.5)
        return {"status": "still_closing", "saved": saved}


def show_all() -> None:
    """Show the hidden instances, so that none is forgotten with unsaved work when the server ends."""
    if sys.platform == "win32":
        for entry in _read_record():
            _stop_hiding(entry["pid"])
            _show_main_window(entry["pid"], True)
