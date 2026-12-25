"""Entry point: the Tapir server with the Tapir Plus tools added."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ToolAnnotations
from multiconn_archicad import Port
from multiconn_archicad.constants import DEFAULT_HOST, DEFAULT_PORT_RANGE
from multiconn_archicad.orchestration.system.network_utils import is_port_listening
from pydantic import Field
from tapir_archicad_mcp import server as upstream
from tapir_archicad_mcp.app import mcp
from tapir_archicad_mcp.context import get_header, multi_conn_instance
from tapir_archicad_mcp.tools.custom.functions import archicad_call_tool as upstream_call
from tapir_archicad_mcp.tools.tool_registry import TOOL_DISCOVERY_CATALOG, get_tool_entry, get_tool_input_schema

from tapir_plus import background
import tapir_plus.bulk  # noqa: F401  Registers all added commands, because it imports the other modules.
from tapir_plus.finder import Condition, Filter
from tapir_plus.settings import Tool
from tapir_plus.signatures import describe_schema, shorten, unknown_keys
from tapir_plus.tools import Direction, undo

INSTRUCTIONS = """Controls running Archicad instances through about 850 commands.

- Start with archicad_overview. `port` can be left out while only one Archicad is running.
- If no Archicad is running, archicad_start opens a project with the window hidden. Close it with archicad_close when
  the work is done; saving is a decision of the user.
- If Archicad reports an open modal dialog, read it with archicad_answer_dialog.
- Find commands with archicad_list_commands, then read several at once with archicad_describe. It is far shorter than
  archicad_get_command_schema, which is only needed for exact JSON schema details.
- One simple command: archicad_call_tool. Loops, filters or results feeding later commands: archicad_run_script.
- Questions about the model (which, how many, how much area or volume): archicad_find. It filters, groups and adds up.
- The same change to many elements: archicad_change_elements, which takes the same filter. Try dry_run first.
- Settings dialogs (Window Default Settings and the like, or a placed element's settings): archicad_get_settings, then
  archicad_change_settings.
- Use archicad_look to check the result of visible changes. direction shows the 3D model from any side.
- Layers, stories, building materials, composites, surfaces, fills and lines are given by name in all of these tools.
- Lengths are in metres and angles in radians unless a command says otherwise.
- Scripts are blocked from changing anything until allow_changes is true. For changes prefer ac.batch, which is one undo
  step and rolls back on failure, and try dry_run first. If a script fails, its changes to elements are undone."""

PortArgument = Annotated[
    int | None, Field(description="Archicad port. Leave out while only one instance is running.")
]
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
CHANGES = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)


def resolve_port(port: int | None) -> int:
    """Pick the only running Archicad, or check that the requested one is connected."""
    connections = multi_conn_instance.get()
    # Look at the ports every time: a second Archicad opened meanwhile makes "the only one" ambiguous.
    with ThreadPoolExecutor(len(DEFAULT_PORT_RANGE)) as pool:
        listening = pool.map(lambda number: is_port_listening(DEFAULT_HOST, number), DEFAULT_PORT_RANGE)
        running = {Port(number) for number, found in zip(DEFAULT_PORT_RANGE, listening) if found}
    if running != set(connections.open_port_headers):
        connections.refresh.all_ports()
    known = connections.open_port_headers
    if port is not None:
        return port
    if not known:
        raise ToolError("No running Archicad was found. Start it in the background with archicad_start.")
    if len(known) > 1:
        ports = ", ".join(str(int(item)) for item in sorted(known))
        raise ToolError(
            f"Several Archicad instances are running (ports {ports}). Choose one with discovery_list_active_archicads."
        )
    return int(next(iter(known)))


async def _dispatch(name: str, port: int | None, params: dict | None = None) -> CallToolResult:
    arguments: dict[str, Any] = {"port": await asyncio.to_thread(resolve_port, port)}
    if params is not None:
        arguments["params"] = params
    return await upstream_call(name, arguments)


async def archicad_call_tool(name: str, arguments: dict | None = None) -> Annotated[CallToolResult, dict]:
    """Run one Archicad command by name. arguments is {"params": {...}}, plus "port" when several instances run.

    Read the parameters with archicad_describe first; do not guess them. If the result has a next_page_token, repeat the
    call with "page_token" added to arguments, or use archicad_run_script, which gets full results. Long executions
    return status 'running' and a jobHandle for archicad_get_job. After a lost response, list jobs with
    archicad_get_job before repeating a change."""
    arguments = dict(arguments or {})
    get_tool_entry(name)
    if unknown := unknown_keys(get_tool_input_schema(name), arguments):
        raise ToolError(f"'{name}' has no argument {', '.join(unknown[:5])}. Check it with archicad_describe.")
    arguments["port"] = await asyncio.to_thread(resolve_port, arguments.get("port"))
    return await upstream_call(name, arguments)


async def archicad_run_script(
    code: str,
    allow_changes: bool = False,
    undo_on_failure: bool = True,
    timeout_seconds: float = 300,
    port: PortArgument = None,
) -> Annotated[CallToolResult, dict]:
    """Run Python against Archicad: many commands, loops and calculations in one call.

    The script gets `ac` and assigns its answer to `result`; print() output is returned too.
      ac.call("elements_get_all_elements")  -> full result dict, never paged
      ac.batch([("CreateSlabs", {...}), ("CreateWalls", {...})], dry_run=True)  -> one undo step, rolls back on failure

    Commands that can change the project are blocked unless allow_changes is true; this guards against mistakes and is
    not a security sandbox. Failures of single items inside a successful command are listed in itemErrors, so check it.
    If a script with allow_changes fails or is stopped, its changes to elements are undone, back to the state before it;
    see undo in the result. Archicad cannot undo changes to attributes, favorites, tool defaults and files. Keep `result`
    small: very large results are saved to a file. Runs longer than the server's wait time continue as a job for archicad_get_job."""
    params = {
        "code": code, "allow_changes": allow_changes, "undo_on_failure": undo_on_failure, "timeout_seconds": timeout_seconds,
    }
    return await _dispatch("app_run_script", port, params)


async def archicad_look(
    view: Literal["current", "3d", "floor_plan"] = "current",
    drawing: str | None = None,
    direction: Direction | None = None,
    camera_height: float = 25,
    highlight: bool = False,
    story_index: int | None = None,
    elements: list[str | dict] | None = None,
    entire_drawing: bool = False,
    max_size: int = 1400,
    port: PortArgument = None,
) -> Annotated[CallToolResult, dict]:
    """See the Archicad window as a picture. Use it to check work, or to understand what the user is looking at.

    view can switch to the 3D window or floor plan and back; drawing opens a section, elevation, detail or layout by name.
    direction looks at the 3D model from that side, camera_height degrees above the horizon, and frames elements or
    else the main building; the user's own 3D view is put back afterwards. elements ([{"elementId": {"guid": "..."}}]) are zoomed to,
    and highlight colours them orange in 3D and draws the rest as lines. entire_drawing captures all of a 2D window; it is
    always on for drawing without elements."""
    params = {
        "drawing": drawing, "direction": direction, "camera_height": camera_height, "highlight": highlight,
        "view": view, "story_index": story_index, "elements": elements,
        "entire_drawing": entire_drawing, "max_size": max_size,
    }
    return await _dispatch("app_look", port, params)


async def archicad_overview(port: PortArgument = None) -> Annotated[CallToolResult, dict]:
    """Get the project's basics in one call: versions, project info, stories, open window, selection and element counts."""
    return await _dispatch("project_overview", port)


async def archicad_find(
    types: list[str] | None = None,
    stories: list[str | int] | None = None,
    layers: list[str] | None = None,
    classes: list[str] | None = None,
    where: list[Condition] | None = None,
    selected: bool = False,
    elements: list[str | dict] | None = None,
    show: list[str] | None = None,
    group_by: list[str] | None = None,
    sum: list[str] | None = None,
    materials: bool = False,
    limit: int = 50,
    port: PortArgument = None,
) -> Annotated[CallToolResult, dict]:
    """Find elements in the model and count, list, group or add up what they contain. Nothing is changed.

    types ["Wall"], stories by name or index, layers with * as wildcard, classes with everything below them, and where:
    [{"field": "height", "op": ">", "value": 2.5}]. A field is id, type, story, layer, class; a quantity: area
    (on plan), surfaceArea, volume (net), grossVolume, length; a setting as named by archicad_get_settings (height,
    compositeId); or any property by name or group/name, calculated ones included. show lists more fields per element,
    group_by counts per value, sum adds numbers up, in total and per group. materials gives volume and area per building
    material. For totals alone use limit 0.

    Numbers are in metres, square and cubic metres; angles of settings are radians, those of properties degrees."""
    params = {
        "types": types, "stories": stories, "layers": layers, "classes": classes, "selected": selected, "elements": elements,
        "where": [item.model_dump(mode="json") for item in where] if where else None,
        "show": show or [], "group_by": group_by or [], "sum": sum or [], "materials": materials, "limit": limit,
    }
    return await _dispatch("elements_find_elements", port, params)


async def archicad_change_elements(
    match: Filter,
    settings: dict[str, Any] | None = None,
    parameters: dict[str, Any] | None = None,
    library_part: str | None = None,
    classifications: dict[str, str | None] | None = None,
    properties: dict[str, Any] | None = None,
    max_elements: int = 500,
    all_or_nothing: bool = False,
    dry_run: bool = False,
    port: PortArgument = None,
) -> Annotated[CallToolResult, dict]:
    """Make the same change to every placed element that fits match, in one go.

    match takes the criteria of archicad_find: {"types": ["Wall"], "stories": ["Ground Floor"]}. The changes are given as in
    archicad_change_settings, attributes by name: settings {"height": 3, "layer": "Structural - Bearing", "compositeId":
    "Brick Double Plastered"}, parameters {"Main Sash": "Side Hung"}, library_part, classifications and properties.

    Use dry_run first: it changes nothing and lists the old values with their number of elements. Afterwards everything is
    read back: see verified, failed (refused elements) and notKept. undoSteps is what archicad_undo needs to take it all
    back, less where nothing changed. More than max_elements are refused. If the change as a
    whole goes wrong it is undone; with all_or_nothing also if single elements could not be changed."""
    params = {
        "match": match.model_dump(mode="json", exclude_none=True), "settings": settings or {}, "parameters": parameters or {},
        "library_part": library_part, "classifications": classifications or {}, "properties": properties or {},
        "max_elements": max_elements, "all_or_nothing": all_or_nothing, "dry_run": dry_run,
    }
    return await _dispatch("elements_change_elements", port, params)


async def archicad_undo(
    steps: Annotated[int, Field(ge=1, le=100)] = 1, redo: bool = False, port: PortArgument = None
) -> dict:
    """Undo the last steps in Archicad, or redo them, and report which elements were created, deleted or changed by it.

    One tool call can be several steps, and the user's own work is in the same history. So go a step at a time, compare
    the report with what should be undone, and use redo if it went too far. Attributes, favorites and tool defaults
    cannot be undone."""
    number = await asyncio.to_thread(resolve_port, port)
    return await asyncio.to_thread(lambda: undo(get_header(Port(number)), steps, redo))


async def archicad_get_settings(
    tool: Tool | None = None,
    element: str | None = None,
    library_part: str | None = None,
    search: str | None = None,
    port: PortArgument = None,
) -> Annotated[CallToolResult, dict]:
    """Read a settings dialog: the default settings of a tool, or those of a placed element (GUID).

    Returns general settings (size, sill, reveal, pens...) and the library part's parameters with their labels, values and
    drop-down options. Without search only the parameters visible in the parameter list are returned; many options on
    the dialog's graphical pages, such as opening type, are found only with search. library_part reads another part's
    settings, and is required for Object and Lamp. Classifications, the properties that have a value and the marker are
    returned too; search also finds empty properties.

    Archicad offers no direct way to read a tool default, so for tool a sample is placed 1 km from the origin and
    deleted again. This adds undo steps but leaves nothing in the model. Reading an element changes nothing."""
    params = {"tool": tool, "element": element, "library_part": library_part, "search": search}
    return await _dispatch("app_inspect_settings", port, params)


async def archicad_change_settings(
    tool: Tool | None = None,
    element: str | None = None,
    parameters: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
    library_part: str | None = None,
    classifications: dict[str, str | None] | None = None,
    properties: dict[str, Any] | None = None,
    marker: dict[str, Any] | None = None,
    marker_part: str | None = None,
    dry_run: bool = False,
    port: PortArgument = None,
) -> Annotated[CallToolResult, dict]:
    """Edit a settings dialog: the defaults of a tool for elements placed from now on, or one placed element (GUID).

    parameters are library part parameters by GDL name or dialog label, and drop-down values may be given as shown:
    {"Main Sash": "Side Hung"}. settings are general ones by the names archicad_get_settings returns: {"width": 0.9,
    "sillHeight": 1.0}. library_part selects another part, e.g. "Window 26". Lengths are in metres. Layer, materials and
    other attributes are given by name: {"layer": "Structural - Bearing", "compositeId": "Brick Double Plastered"}.
    classifications sets classes by system, {"Archicad Classification": "Door"}, or null for unclassified. properties
    sets property values by name or group/name, {"Fire Resistance Rating": "1 hour"}, or null for the default value.
    marker sets parameters of the marker of a placed Window, Door or Skylight; marker_part chooses or adds the marker.
    Archicad does not take over markers or the height of a curtain wall into the tool's defaults.

    The result lists old and new values and is checked by reading back: see verified and notKept. Changing a tool
    default cannot be undone in Archicad, so use dry_run first and keep the old values. It uses a temporary sample
    element and favorite, which are removed. Changes to a placed element can be undone."""
    params = {
        "tool": tool, "element": element, "library_part": library_part,
        "parameters": parameters or {}, "settings": settings or {}, "dry_run": dry_run,
        "classifications": classifications or {}, "properties": properties or {},
        "marker": marker or {}, "marker_part": marker_part,
    }
    return await _dispatch("app_change_settings", port, params)


async def archicad_start(
    project: str | None = None, version: int | None = None, show: bool = False, wait_seconds: float = 100
) -> dict:
    """Start Archicad in the background, with its window hidden, so that commands work without the user opening it.

    project is the full path of a .pln; without it a new project from the default template is opened. Starting takes
    about half a minute or more. If status is 'starting', call again with the same project to keep waiting. With
    'waiting_for_dialog' Archicad needs an answer first. The Migration Assistant for older libraries is answered with
    Skip Library Migration, which keeps the project's own libraries. Do not open a file the user has open already."""
    return await asyncio.to_thread(background.start, project, version, show, wait_seconds)


async def archicad_answer_dialog(button: str | None = None, title: str | None = None, port: PortArgument = None) -> dict:
    """Read the dialogs that block Archicad, or press a button of one by its text. Without button nothing is pressed.

    Buttons can have lasting effects, so ask the user unless the right answer is clear from their request."""
    return await asyncio.to_thread(background.answer_dialog, button, title, port)


async def archicad_close(save: bool, save_as: str | None = None, port: PortArgument = None) -> dict:
    """Close an Archicad started by archicad_start. An Archicad the user opened is never closed.

    save=false discards all unsaved changes for good, so tell the user if there are any. A new project needs save_as,
    the full path of a .pln that does not exist yet."""
    return await asyncio.to_thread(background.close, save, save_as, port)


def archicad_describe(
    commands: Annotated[list[str], Field(min_length=1, max_length=8, description="Exact command names.")],
    expand: Annotated[
        list[str] | None, Field(description="Show only these types, for one command whose types were not all shown.")
    ] = None,
) -> str:
    """Read what commands do and the parameters they take, as short type signatures. `?` marks optional fields.

    The result describes the value of "params". Very large commands list the types left out; request those with expand."""
    if expand and len(commands) != 1:
        raise ToolError("expand works with one command at a time.")
    blocks = []
    for name in commands:
        schema = get_tool_input_schema(name)
        try:
            signature = describe_schema(schema, expand)
        except ValueError as error:
            raise ToolError(str(error)) from None
        about = TOOL_DISCOVERY_CATALOG.get(name, {}).get("description", "Archicad menu action.")
        paged = "\n(result is paged)" if get_tool_entry(name).pagination_field else ""
        blocks.append(f"## {name}\n{shorten(about, 700)}{paged}\n{signature}")
    return "\n\n".join(blocks)


def install() -> None:
    """Add the tools to the upstream server, replacing its call tool with the one that finds the port."""
    mcp._lowlevel_server.instructions = INSTRUCTIONS
    mcp.remove_tool("archicad_call_tool")
    mcp.add_tool(archicad_call_tool, annotations=CHANGES)
    for tool in (
        archicad_run_script, archicad_get_settings, archicad_change_settings, archicad_change_elements, archicad_undo,
        archicad_start, archicad_answer_dialog, archicad_close,
    ):
        mcp.add_tool(tool, annotations=CHANGES)
    for tool in (archicad_find, archicad_look, archicad_overview):
        mcp.add_tool(tool, annotations=READ_ONLY)
    mcp.add_tool(archicad_describe, annotations=READ_ONLY, structured_output=False)


def main() -> None:
    install()
    try:
        upstream.main()
    finally:
        background.show_all()


if __name__ == "__main__":
    main()
