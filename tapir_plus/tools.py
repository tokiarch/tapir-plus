"""The commands Tapir Plus adds, registered with the server's own dispatcher.

Going through the dispatcher gives them validation, background jobs and image results for free.
"""

import atexit
import base64
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Annotated, Any, Literal

import tapir_archicad_mcp.tools  # noqa: F401  Registers the server's own commands first.
from mcp.server.mcpserver.exceptions import ToolError
from multiconn_archicad import ConnHeader
from multiconn_archicad.errors import MulticonnArchicadError
from multiconn_archicad.models.tapir.types import ElementIdArrayItem
from PIL import Image
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field
from tapir_archicad_mcp.tools.tool_registry import TOOL_DISCOVERY_CATALOG, register_tool_for_dispatch

from tapir_plus.runner import is_read_only

MAX_RESULT_CHARS = 60_000
MAX_OUTPUT_CHARS = 20_000
UNDO, REDO = 769, 770  # Archicad's own numbers for Edit > Undo and Redo.


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Scripts ---------------------------------------------------------------------------------------


class ScriptParameters(Parameters):
    code: str = Field(description="Python source. Assign the answer to `result`.")
    allow_changes: bool = Field(default=False, description="Permit commands that can change the project or files.")
    undo_on_failure: bool = Field(default=True, description="Undo the script's changes if it fails or is stopped.")
    timeout_seconds: float = Field(default=300, gt=0, le=3600, description="Stop the script after this long.")


class ScriptProcess:
    """A process that has loaded every command and runs one script."""

    def __init__(self) -> None:
        self.folder = tempfile.TemporaryDirectory(prefix="tapir-plus-", ignore_cleanup_errors=True)
        self.report_path = Path(self.folder.name, "report.json")
        self.output_path = Path(self.folder.name, "output.txt")
        with self.output_path.open("wb") as output:
            self.process = subprocess.Popen(
                [sys.executable, "-I", "-X", "utf8", "-m", "tapir_plus.runner", str(self.report_path)],
                stdin=subprocess.PIPE, stdout=output, stderr=output, cwd=self.folder.name,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

    def run(self, request: dict) -> tuple[dict, str]:
        """Return the report and everything the script printed."""
        try:
            self.process.stdin.write(json.dumps(request).encode())
            self.process.stdin.close()
            # The script process enforces its own timeout; this only covers it failing to.
            self.process.wait(request["timeout_seconds"] + 60)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
        printed = self.output_path.read_text(encoding="utf-8", errors="replace")
        if not self.report_path.exists():
            raise ToolError(f"The script process ended without a report.\n{printed[-3000:]}")
        return json.loads(self.report_path.read_text(encoding="utf-8")), printed

    def close(self) -> None:
        # Without a script the process ends by itself once its input closes.
        self.process.stdin.close()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()
        self.folder.cleanup()


class Standby:
    """Keeps one process ready after the first script, because loading the commands takes seconds."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ready: ScriptProcess | None = None

    def take(self) -> ScriptProcess:
        with self._lock:
            ready, self._ready = self._ready, None
        if ready is not None and ready.process.poll() is not None:
            ready.close()
            ready = None
        return ready or ScriptProcess()

    def refill(self) -> None:
        with self._lock:
            if self._ready is None:
                self._ready = ScriptProcess()

    def close(self) -> None:
        with self._lock:
            ready, self._ready = self._ready, None
        if ready is not None:
            ready.close()


standby = Standby()
atexit.register(standby.close)


def run_script(conn_header: ConnHeader, params: ScriptParameters) -> dict:
    process = standby.take()
    standby.refill()
    checkpoint = Checkpoint(conn_header.core) if params.allow_changes and params.undo_on_failure else None
    try:
        report, printed = process.run({**params.model_dump(), "port": int(conn_header.port)})
    except ToolError as error:
        raise ToolError(f"{error}\nUndo: {json.dumps(checkpoint.restore())}" if checkpoint else str(error)) from None
    finally:
        process.close()
    if checkpoint and report["status"] != "completed":
        titles = [TOOL_DISCOVERY_CATALOG.get(name, {}).get("title", name) for name in report["commandsRun"]]
        if not all(map(is_read_only, titles)):
            report["undo"] = checkpoint.restore()
    if printed:
        report["output"] = _limit_output(printed)
    return _limit_result(report)


class Checkpoint:
    """A place in the undo history to return to.

    Archicad tells neither how many undo steps there are nor what they belong to. So a hotspot is created and
    deleted first: once undoing brings it back, everything after it is undone. One more step removes it again. Because it
    is deleted before the work starts, it never appears when the user undoes that work."""

    MAX_STEPS = 500

    def __init__(self, core: Any) -> None:
        self.core = core
        self.element: dict | None = None
        self.problem: str | None = None
        self.project = self._open_project()
        try:
            # A hotspot fits in every window and, unlike other elements, does not use up an element ID.
            request = {"hotspotsData": [{"position": {"x": 1000, "y": 1000}}]}
            [item] = core.post_tapir_command("CreateHotspots", request)["elements"]
            if "elementId" not in item:
                raise ToolError((item.get("error") or {}).get("message", "no reason given"))
            self.element = {"elementId": item["elementId"]}
            core.post_tapir_command("DeleteElements", {"elements": [self.element]})
        except (ToolError, MulticonnArchicadError, KeyError, ValueError) as error:
            # A read-only project or an old add-on, for example. The script can still be of use.
            self.problem = str(error)

    def restore(self) -> dict:
        if self.problem:
            return {"complete": False, "note": f"Nothing was undone: no checkpoint could be set ({self.problem})."}
        steps, problem = 0, None
        try:
            if self._open_project() != self.project:
                return {"complete": False, "note": "Nothing was undone: the script opened, closed or renamed the project."}
            with visible(self.core):
                while not self._exists() and steps < self.MAX_STEPS:
                    app_command(self.core, UNDO)
                    steps += 1
                if self._exists():
                    app_command(self.core, UNDO)
                    return {"complete": True, "steps": steps - 1, "note": (
                        "Changes to elements were undone. Attributes, favorites, tool defaults and files are not "
                        "covered by Archicad's undo, so check those if the script changed any.")}
        except (ToolError, MulticonnArchicadError) as error:
            problem = str(error)
        return {"complete": False, "steps": steps, "note": (
            f"Only part of the changes could be undone{f' ({problem})' if problem else ''}. Check the project.")}

    def _open_project(self) -> tuple:
        info = self.core.post_tapir_command("GetProjectInfo")
        return info.get("projectLocation"), info.get("projectPath"), info.get("isUntitled")

    def _exists(self) -> bool:
        request = {"elements": [self.element], "fields": ["type"]}
        return "error" not in self.core.post_tapir_command("GetDetailsOfElements", request)["detailsOfElements"][0]


@contextmanager
def visible(core: Any) -> Iterator[None]:
    """Archicad does not update its Undo and Redo commands while its window is hidden, so show it meanwhile."""
    hidden = core.post_tapir_command("GetArchicadVisibility").get("isVisible") is False
    if hidden:
        core.post_tapir_command("SetArchicadVisibility", {"isVisible": True})
    try:
        yield
    finally:
        if hidden:
            core.post_tapir_command("SetArchicadVisibility", {"isVisible": False})


def app_command(core: Any, number: int) -> None:
    command = {"appCommandId": {"commandId": number, "developerId": 0, "productId": 0}}
    for attempt in range(10):
        try:
            _require_success(core.post_tapir_command("ExecuteAppCommand", command), "Archicad refused the command")
            return
        except (ToolError, MulticonnArchicadError):
            # Just after the window is shown the command can still be disabled.
            if attempt == 9:
                raise
            time.sleep(0.2)


def _limit_output(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return f"[first {len(text) - MAX_OUTPUT_CHARS} characters dropped]\n{text[-MAX_OUTPUT_CHARS:]}"


def _limit_result(report: dict) -> dict:
    """Write an oversized result to a file so it cannot flood the conversation."""
    text = json.dumps(report["result"], ensure_ascii=False)
    if len(text) <= MAX_RESULT_CHARS:
        return report
    handle, path = tempfile.mkstemp(prefix="tapir-plus-result-", suffix=".json")
    with os.fdopen(handle, "w", encoding="utf-8") as file:
        file.write(text)
    note = f"The result has {len(text)} characters, so it was saved to a file. Return a summary or fewer fields."
    return {**report, "result": None, "resultFile": path, "resultNote": note, "resultPreview": text[:2000]}


register_tool_for_dispatch(
    run_script,
    name="app_run_script",
    title="RunScript",
    description="Runs a Python script that can call any other command, with loops and logic between the calls.",
    params_model=ScriptParameters,
)


# --- Screenshots -----------------------------------------------------------------------------------


# Where the camera stands, in degrees counterclockwise from east.
DIRECTIONS = {
    "east": 0, "northeast": 45, "north": 90, "northwest": 135, "west": 180, "southwest": 225, "south": 270, "southeast": 315,
    "top": 270,
}
VIEW_CONE = 45
GAP = 15.0  # Metres between elements that are taken to belong together.
HIGHLIGHT, FADED = [255, 60, 0, 255], [200, 200, 200, 110]
Direction = Literal["north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest", "top"]


def plain_guid(item: Any) -> Any:
    """Commands write an element as {"elementId": {"guid": ...}}, searches as its GUID. Both are accepted."""
    identifier = item.get("elementId") if isinstance(item, dict) else None
    return identifier.get("guid", item) if isinstance(identifier, dict) else item


def _wrapped_guid(item: Any) -> Any:
    return {"elementId": {"guid": item}} if isinstance(item, str) else item


class LookParameters(Parameters):
    view: Literal["current", "3d", "floor_plan"] = Field(
        default="current", description="Window to capture. The previous window is brought back afterwards."
    )
    drawing: str | None = Field(
        default=None, description="Name of a section, elevation, detail, worksheet or layout to capture, instead of view."
    )
    direction: Direction | None = Field(
        default=None, description="Look at the 3D model from this side, framing elements or the main building."
    )
    camera_height: float = Field(default=25, ge=-89, le=89, description="Degrees above the horizon; only with direction.")
    highlight: bool = Field(default=False, description="Show elements in orange and all else as lines, in 3D.")
    story_index: int | None = Field(default=None, description="Story to show; only with view floor_plan.")
    elements: list[Annotated[ElementIdArrayItem, BeforeValidator(_wrapped_guid)]] | None = Field(
        default=None, description="Zoom to these elements. In a 2D window the zoom stays changed."
    )
    entire_drawing: bool = Field(default=False, description="Capture all of a 2D window instead of its current zoom.")
    max_size: int = Field(default=1400, ge=200, le=4000, description="Longest image side in pixels.")


def look(conn_header: ConnHeader, params: LookParameters) -> dict:
    if params.story_index is not None and params.view != "floor_plan":
        raise ToolError("story_index needs view='floor_plan'.")
    if params.drawing and (params.view != "current" or params.direction):
        raise ToolError("drawing cannot be combined with view or direction.")
    if params.direction and params.view == "floor_plan":
        raise ToolError("direction needs the 3D window.")
    if params.highlight and (not params.elements or params.drawing or params.view == "floor_plan"):
        raise ToolError("highlight needs elements, and shows only in the 3D window.")
    core = conn_header.core
    target: dict[str, Any] | None = None
    if params.drawing:
        target = {"databaseId": _drawing(core, params.drawing)["databaseId"]}
    elif params.direction or params.highlight:
        target = {"windowType": "3DModel"}
    elif params.view != "current":
        target = {"windowType": "3DModel" if params.view == "3d" else "FloorPlan"}
        if params.story_index is not None:
            target["storyIndex"] = params.story_index
    warnings: list[str] = []
    elements = [element.model_dump(mode="json", by_alias=True) for element in params.elements or []]
    # Archicad's own zoom does not reliably reach the 3D window, so elements are framed there with the camera as well.
    aimed = params.direction or params.highlight or (elements and params.view == "3d")
    with (
        shown_window(core, target, warnings),
        _highlighted(core, elements if params.highlight else [], warnings),
        _aimed(core, params, elements, warnings) if aimed else nullcontext(),
    ):
        if elements and not aimed:
            _require_success(core.post_tapir_command("ZoomToElements", {"elements": elements}), "Could not zoom")
        captured = core.post_tapir_command("GetCurrentWindowType").get("currentWindowType")
        image, size = _capture(core, params)
    result = {"window": captured, "size": size, "image": image}
    return {**result, "warnings": warnings} if warnings else result


@contextmanager
def shown_window(core: Any, target: dict | None, warnings: list[str]) -> Iterator[None]:
    """Switch to a window for the duration of the block, unless it is already the current one."""
    previous = core.post_tapir_command("GetCurrentWindowType")
    if target is None or target == {"windowType": previous.get("currentWindowType")}:
        yield
        return
    try:
        _require_success(core.post_tapir_command("ChangeWindow", target), "Could not open the window")
        yield
    finally:
        try:
            _require_success(core.post_tapir_command("ChangeWindow", _window_target(previous)), "refused")
            shown = core.post_tapir_command("GetCurrentWindowType").get("currentWindowType")
            if shown != previous.get("currentWindowType"):
                warnings.append(f"Could not return to the previous window ({previous.get('currentWindowType')}).")
        except (ToolError, MulticonnArchicadError) as error:
            warnings.append(f"Could not return to the previous window: {error}")


def _drawing(core: Any, name: str) -> dict:
    """A section, elevation, layout or the like by its name, its reference, or both."""
    known = core.post_tapir_command("GetDatabases", {})["databases"]
    wanted = name.strip().casefold()

    def names(item: dict) -> list[str]:
        title, reference = item.get("name", ""), item.get("referenceId", "")
        return [text.strip().casefold() for text in (title, reference, f"{reference} {title}")]

    found = [item for item in known if wanted in names(item)]
    if len(found) == 1:
        return found[0]
    listed = found or [item for item in known if wanted in names(item)[2]] or known
    texts = [f"{item.get('referenceId', '')} {item.get('name', '')}".strip() + f" ({item['type']})" for item in listed[:20]]
    raise ToolError(f"{'Several drawings are' if found else 'No drawing is'} named '{name}'. There are: {', '.join(texts) or 'none'}.")


@contextmanager
def _highlighted(core: Any, elements: list[dict], warnings: list[str]) -> Iterator[None]:
    if not elements:
        yield
        return
    request = {"elements": elements, "highlightedColors": [HIGHLIGHT] * len(elements), "nonHighlightedColor": FADED}
    # Drawn as lines, the rest cannot hide the elements.
    request["wireframe3D"] = True
    try:
        _require_success(core.post_tapir_command("HighlightElements", request), "Could not highlight the elements")
        # The 3D window takes the colours over only when it is rebuilt.
        core.post_tapir_command("RebuildView", {})
        yield
    finally:
        try:
            core.post_tapir_command("HighlightElements", {"elements": [], "highlightedColors": []})
            core.post_tapir_command("RebuildView", {})
        except MulticonnArchicadError as error:
            warnings.append(f"The highlight could not be removed: {error}")


@contextmanager
def _aimed(core: Any, params: LookParameters, elements: list[dict], warnings: list[str]) -> Iterator[None]:
    """Point the camera of the 3D window for the duration of the block."""
    before = core.post_tapir_command("Get3DProjectionSettings")
    window = core.post_tapir_command("Get3DWindowSettings")
    box = _bounding_box(core, elements, warnings)
    height = 89 if params.direction == "top" else params.camera_height
    aspect = window["vSize"] / window["hSize"] if window.get("hSize") and window.get("vSize") else 0.5
    try:
        # Without a direction, look from the side the user looks from.
        own = before["perspective"] if before.get("isPersp") else before["axonometric"]
        azimuth = DIRECTIONS[params.direction] if params.direction else own.get("azimuth", 270)
        # What is highlighted should be seen with its surroundings.
        perspective = camera(box, azimuth, height, aspect, 2.5 if params.highlight else 1.08)
        answer = core.post_tapir_command("Set3DProjectionSettings", {"perspective": perspective})
        _require_success(answer, "Could not aim the camera")
        core.post_tapir_command("RebuildView", {})
        yield
    finally:
        try:
            # The same thing has different names for reading and writing.
            view = {"perspective": before["perspective"]} if before.get("isPersp") else {"axonometry": before["axonometric"]}
            answer = core.post_tapir_command("Set3DProjectionSettings", view)
            _require_success(answer, "refused")
            zoom = {key: value for key, value in window.items() if key.startswith("zoom")}
            core.post_tapir_command("Set3DWindowSettings", zoom)
            core.post_tapir_command("RebuildView", {})
        except (ToolError, MulticonnArchicadError, KeyError) as error:
            warnings.append(f"The 3D view could not be put back as it was: {error}")


def _bounding_box(core: Any, elements: list[dict], warnings: list[str]) -> dict:
    everything = not elements
    if everything:
        elements = core.post_tapir_command("GetAllElements", {"filters": ["IsVisibleIn3D"]})["elements"]
    boxes = []
    if elements:
        answer = core.post_tapir_command("Get3DBoundingBoxes", {"elements": elements})
        boxes = [item["boundingBox3D"] for item in answer["boundingBoxes3D"] if "boundingBox3D" in item]
    if not boxes:
        raise ToolError("There is nothing to look at: no element with a 3D shape was found.")
    if everything and (left_out := len(boxes) - len(boxes := main_group(boxes))):
        warnings.append(
            f"{left_out} elements far from the main building, or much larger than it, are not framed. "
            "Give elements to look at something else."
        )
    return {
        key: (min if key.endswith("Min") else max)(box[key] for box in boxes)
        for key in ("xMin", "xMax", "yMin", "yMax", "zMin", "zMax")
    }


def main_group(boxes: list[dict]) -> list[dict]:
    """Where most elements are. Otherwise a second building or a road far away would make everything tiny."""
    centers = [((box["xMin"] + box["xMax"]) / 2, (box["yMin"] + box["yMax"]) / 2) for box in boxes]
    cells = Counter((x // GAP, y // GAP) for x, y in centers)
    [(cell, _)] = cells.most_common(1)
    members = {index for index, (x, y) in enumerate(centers) if (x // GAP, y // GAP) == cell}
    while True:
        ranges = [(min(values), max(values)) for values in zip(*(centers[index] for index in members))]
        near = {
            index for index, center in enumerate(centers)
            if all(low - GAP <= value <= high + GAP for value, (low, high) in zip(center, ranges))
        }
        if near <= members:
            break
        members |= near
    size = 2 * max(high - low + GAP for low, high in ranges)
    fitting = [boxes[index] for index in sorted(members)]
    fitting = [box for box in fitting if max(box["xMax"] - box["xMin"], box["yMax"] - box["yMin"]) <= size]
    return fitting or boxes


def camera(box: dict, azimuth: float, height: float, aspect: float, margin: float = 1.08) -> dict:
    """A camera that sees all of the box. aspect is the height of the picture divided by its width."""
    center = [(box[f"{axis}Min"] + box[f"{axis}Max"]) / 2 for axis in "xyz"]
    turn, rise = math.radians(azimuth), math.radians(height)
    towards = (math.cos(rise) * math.cos(turn), math.cos(rise) * math.sin(turn), math.sin(rise))
    right = (-math.sin(turn), math.cos(turn), 0.0)
    up = (-math.sin(rise) * math.cos(turn), -math.sin(rise) * math.sin(turn), math.cos(rise))
    horizontal = math.tan(math.radians(VIEW_CONE / 2))
    vertical = horizontal * aspect
    distance = 1.0
    for x in (box["xMin"], box["xMax"]):
        for y in (box["yMin"], box["yMax"]):
            for z in (box["zMin"], box["zMax"]):
                corner = [value - middle for value, middle in zip((x, y, z), center)]
                depth, across, above = (
                    sum(first * second for first, second in zip(corner, axis)) for axis in (towards, right, up)
                )
                # The nearer a corner is to the camera, the further away the camera has to be.
                distance = max(distance, depth + abs(across) / horizontal, depth + abs(above) / vertical)
    distance *= margin
    position = [middle + distance * part for middle, part in zip(center, towards)]
    return {
        "cameraPosition": dict(zip("xyz", position)), "targetPosition": dict(zip("xyz", center)),
        "distance": distance * math.cos(rise), "azimuth": azimuth, "viewCone": VIEW_CONE, "rollAngle": 0,
        "isTwoPointPersp": False,
    }


def _window_target(window: dict) -> dict:
    # Given the database of the 3D window, Archicad reports success and stays where it is.
    if window.get("currentWindowType") == "3DModel":
        return {"windowType": "3DModel"}
    if database := window.get("databaseId"):
        return {"databaseId": database}
    return {"windowType": window.get("currentWindowType")}


def _require_success(response: dict, message: str) -> dict:
    if response.get("success") is False:
        raise ToolError(f"{message}: {(response.get('error') or {}).get('message', 'no reason given')}")
    return response


def _capture(core: Any, params: LookParameters) -> tuple[str, list[int]]:
    with tempfile.TemporaryDirectory(prefix="tapir-plus-", ignore_cleanup_errors=True) as folder:
        path = Path(folder, "view.png")
        # A drawing opened by name shows whatever it was last zoomed to, which may be an empty corner.
        entire = params.entire_drawing or bool(params.drawing and not params.elements)
        request = {"imageFilePath": str(path), "format": "png", "entireDrawing": entire}
        _require_success(core.post_tapir_command("SaveCurrentWindowAsImage", request), "Could not capture the window")
        if not path.exists():
            raise ToolError("Archicad reported success but wrote no image.")
        with Image.open(path) as source:
            image = source.convert("RGB")
    image.thumbnail((params.max_size, params.max_size))
    buffer = io.BytesIO()
    image.save(buffer, "PNG", optimize=True)
    return base64.b64encode(buffer.getvalue()).decode("ascii"), list(image.size)


register_tool_for_dispatch(
    look,
    name="app_look",
    title="Look",
    description="Returns a picture of an Archicad window. Works in versions before Archicad 30 as well.",
    params_model=LookParameters,
    image_field="image",
)


# --- Overview --------------------------------------------------------------------------------------


def overview(conn_header: ConnHeader) -> dict:
    core = conn_header.core
    sections: dict[str, Callable[[], Any]] = {
        "archicad": lambda: core.post_command("API.GetProductInfo"),
        "tapir": lambda: core.post_tapir_command("GetAddOnVersion"),
        "project": lambda: core.post_tapir_command("GetProjectInfo"),
        "stories": lambda: core.post_tapir_command("GetStories"),
        "window": lambda: core.post_tapir_command("GetCurrentWindowType"),
        "selectedCount": lambda: len(core.post_tapir_command("GetSelectedElements").get("elements", [])),
        "model": lambda: core.post_tapir_command("GetModelSummary", {}),
    }
    result = {}
    for name, fetch in sections.items():
        # An older add-on may lack one command; the rest is still useful.
        try:
            result[name] = fetch()
        except MulticonnArchicadError as error:
            result[name] = {"unavailable": str(error)}
    return result


register_tool_for_dispatch(
    overview,
    name="project_overview",
    title="Overview",
    description="Returns project info, stories, current window, selection size and element counts in one call.",
)


# --- Undo ------------------------------------------------------------------------------------------


def undo(conn_header: ConnHeader, steps: int, redo: bool) -> dict:
    """Undo or redo, and tell what it did to the elements, because Archicad itself does not name its undo steps."""
    core = conn_header.core
    before = _snapshot(core)
    done, problem = 0, None
    with visible(core):
        for _ in range(steps):
            try:
                app_command(core, REDO if redo else UNDO)
            except (ToolError, MulticonnArchicadError) as error:
                problem = str(error)
                break
            done += 1
    after = _snapshot(core)
    changed = [guid for guid in before.keys() & after.keys() if before[guid] != after[guid]]
    result = {
        "steps": done, "created": _listed(after.keys() - before.keys(), after),
        "deleted": _listed(before.keys() - after.keys(), before), "changed": _listed(changed, after),
    }
    if done and not (changed or before.keys() ^ after.keys()):
        result["note"] = "No element was created, deleted or given other settings. It can have been a property or class."
    if problem:
        result["note"] = f"Stopped after {done} of {steps} steps: there is nothing more to {'redo' if redo else 'undo'}. ({problem})"
    return result


def _snapshot(core: Any) -> dict[str, tuple[str, str]]:
    elements = core.post_tapir_command("GetAllElements", {})["elements"]
    result = {}
    for start in range(0, len(elements), 500):
        part = elements[start:start + 500]
        details = core.post_tapir_command("GetDetailsOfElements", {"elements": part})["detailsOfElements"]
        for element, entry in zip(part, details):
            result[element["elementId"]["guid"]] = (entry.get("type", ""), json.dumps(entry, sort_keys=True))
    return result


def _listed(guids: Any, elements: dict[str, tuple[str, str]]) -> dict:
    guids = sorted(guids)
    return {"count": len(guids), "elements": [{"guid": guid, "type": elements[guid][0]} for guid in guids[:20]]}
