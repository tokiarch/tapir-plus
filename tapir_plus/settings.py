"""Read and edit what Archicad's settings dialogs show, for tool defaults and placed elements.

Archicad has no command for the library part parameters of a tool default. They can be reached through a sample: an
element placed with the current defaults has them, and a favorite saved from the edited sample can be applied to the tool.
"""

import difflib
import math
import re
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from multiconn_archicad import ConnHeader
from multiconn_archicad.errors import MulticonnArchicadError
from pydantic import Field, ValidationError
from tapir_archicad_mcp.tools.tool_registry import get_tool_entry, get_tool_input_schema, register_tool_for_dispatch
from tapir_archicad_mcp.validation_errors import format_validation_error

from tapir_plus.data import (
    UNDEFINED, Classifications, Properties, ToolDefaults, find_property, full_name, label, property_text, same_text,
)
from tapir_plus.names import Names
from tapir_plus.signatures import unknown_keys
from tapir_plus.tools import Parameters, shown_window

Tool = Literal[
    "Window", "Door", "Skylight", "Object", "Lamp", "Wall", "Slab", "Column", "Beam", "Roof", "Shell", "Mesh", "Morph",
    "Zone", "Stair", "Railing", "CurtainWall",
]
OPENINGS = ("Window", "Door")
PLACED_BY_NAME = ("Object", "Lamp")
WITH_LIBRARY_PART = (*OPENINGS, "Skylight", *PLACED_BY_NAME)
# The library part of a zone is the stamp of its category, so it has parameters but no part of its own to choose.
WITH_PARAMETERS = (*WITH_LIBRARY_PART, "Zone")
WITH_MARKER = (*OPENINGS, "Skylight")
# Made of many parts, which a favorite does not always keep intact.
COMPOUND = ("Stair", "Railing", "CurtainWall")
ATTEMPTS = 60  # At worst about one in fourteen was good, and each takes half a second.
LAYERED = ("Slab", "Roof", "Shell")
# Where an element is, rather than how it is set up; meaningless for a tool default.
PLACEMENT = {
    "elementId", "begCoordinate", "endCoordinate", "coordinates", "origin", "centerOffset", "zCoordinate", "floorIndex",
    "polygonOutline", "polygonArcs", "polygonCoordinates", "holes", "arcAngle", "level", "sublines", "contourPolygon",
    "pivotLine", "pivotEdges", "edgeTrims", "edgeTypes", "edgeMaterials", "edgeSideMaterials", "anchorPosition", "translation",
    "rotationDegreesZ", "body", "xAxis", "yAxis", "zAxis", "profile", "secondProfile", "profilePlane", "secondProfilePlane",
    "contour", "removeContour", "extrusionVector", "extrusionLength", "axis", "geometry", "stampPosition", "nodes",
    "segments", "segment", "leftBoundary", "rightBoundary", "walkingLine", "customWalkingLine", "centerWalkingLine",
    "textureProjectionCoords",
}
FAR = 1000.0  # Metres from the origin, to keep samples clear of the model.
# Settings every element has; Archicad keeps them apart from those of the tool.
COMMON = {"layer": "layerIndex", "story": "floorIndex"}
MAX_PARAMETERS = 150
MAX_OPTIONS = 30
MAX_PROPERTIES = 80

# Two calls changing defaults at once would save each other's samples.
_lock = threading.Lock()


class TargetParameters(Parameters):
    tool: Tool | None = Field(default=None, description="Tool whose default settings are meant.")
    element: uuid.UUID | None = Field(default=None, description="GUID of a placed element, instead of tool.")
    library_part: str | None = Field(default=None, description="Library part to use, e.g. 'Window 26'.")


class InspectParameters(TargetParameters):
    search: str | None = Field(default=None, description="Only parameters whose name, label or options contain this.")


class ChangeParameters(TargetParameters):
    parameters: dict[str, Any] = Field(default_factory=dict, description="Library part parameters, by name or label.")
    settings: dict[str, Any] = Field(default_factory=dict, description="General settings, e.g. width or sillHeight.")
    classifications: dict[str, str | None] = Field(default_factory=dict, description="Class by classification system.")
    properties: dict[str, Any] = Field(default_factory=dict, description="Property values by name or group/name.")
    marker: dict[str, Any] = Field(default_factory=dict, description="Parameters of an opening's marker.")
    marker_part: str | None = Field(default=None, description="Library part for the marker, e.g. 'Window Marker'.")
    dry_run: bool = False


class Sample:
    """An element whose settings are read or edited."""

    def __init__(self, core: Any, kind: str, guid: str) -> None:
        self.core = core
        self.kind = kind
        self.guid = guid
        self.names = Names(core)
        self.identifier = {"elementId": {"guid": guid}}

    def parameters(self) -> list[dict]:
        if self.kind not in WITH_PARAMETERS:
            return []
        answer = self.core.post_tapir_command("GetGDLParametersOfElements", {"elements": [self.identifier]})
        [entry] = answer["gdlParametersOfElements"]
        _check_item(entry, "Could not read the library part parameters")
        return [item for item in entry["parameters"] if item.get("type") not in ("Title", "Separator")]

    def details(self) -> dict:
        answer = self.core.post_tapir_command("GetDetailsOfElements", {"elements": [self.identifier]})
        [entry] = answer["detailsOfElements"]
        return _check_item(entry, "Could not read the settings")["details"]

    def settings(self) -> dict:
        """The general settings, with names for layer, story and attributes."""
        request = {"elements": [self.identifier], "fields": list(COMMON.values())}
        [entry] = self.core.post_tapir_command("GetDetailsOfElements", request)["detailsOfElements"]
        editable = _editable_settings(self.kind)
        return common_settings(self.names, entry) | {
            key: self.names.readable(value, key) for key, value in self.details().items() if key in editable
        }

    def change_settings(self, settings: dict) -> None:
        common, own = split_settings(self.names, self.kind, settings)
        if own:
            try:
                self._execute(_modify_command(self.kind), _validated_settings(self.kind, self.guid, own))
            except ToolError:
                if not took_effect(own, self.details()):
                    raise
        if common:
            self._execute("SetDetailsOfElements", {"elementsWithDetails": [{**self.identifier, "details": common}]})

    def change_library_part(self, name: str) -> None:
        change = {**self.identifier, "libraryPart": {"name": name}, "keepParameters": True}
        self._execute("ChangeLibraryPartOfElements", {"elementsWithLibraryPart": [change]})

    def change_parameters(self, values: dict[str, Any], dry_run: bool) -> dict:
        change = {**self.identifier, "gdlParameters": [{"name": key, "value": value} for key, value in values.items()]}
        request = {"elementsWithGDLParameters": [change], "dryRun": dry_run}
        return self._execute("SetGDLParametersOfElements", request)

    def marker(self) -> dict | None:
        """The marker's library part and parameters, or None for an element without one."""
        if self.kind not in WITH_MARKER:
            return None
        answer = self.core.post_tapir_command("GetMarkerParametersOfElements", {"elements": [self.identifier]})
        [entry] = answer["markerParametersOfElements"]
        return None if entry.get("error") else entry

    def change_marker(self, part: str | None, values: dict[str, Any]) -> None:
        if part:
            change = {**self.identifier, "libraryPartName": part}
            self._execute("SetMarkerLibraryPartOfElements", {"elementsWithMarkerLibraryPart": [change]})
        if values:
            marker = self.marker()
            if marker is None:
                raise ToolError("This element has no marker. Give marker_part as well, e.g. 'Window Marker'.")
            named = {}
            for key, value in values.items():
                parameter = find_parameter(marker["parameters"], key, value)
                named[parameter["name"]] = resolve_value(parameter, value)
            updates = [{"name": name, "value": value} for name, value in named.items()]
            change = {**self.identifier, "markerParameters": updates}
            self._execute("SetMarkerParametersOfElements", {"elementsWithMarkerParameters": [change]})

    def _execute(self, command: str, request: dict) -> dict:
        answer = self.core.post_tapir_command(command, request)
        for item in answer.get("executionResults", []):
            _check_item(item, "Archicad refused the change")
        return answer


def _check_item(item: dict, message: str) -> dict:
    if item.get("error") or item.get("success") is False:
        raise ToolError(f"{message}: {(item.get('error') or {}).get('message', 'no reason given')}")
    return item


# --- General settings ------------------------------------------------------------------------------


def _plural(kind: str) -> str:
    return "Meshes" if kind == "Mesh" else f"{kind}s"


def _modify_command(kind: str) -> str:
    return f"Modify{_plural(kind)}"


def _modify_tool(kind: str) -> str:
    return f"elements_modify{re.sub('([A-Z])', r'_\1', _plural(kind)).lower()}"


def _modify_item(kind: str) -> tuple[str, str | None, dict]:
    """The name of the element list in a Modify command, that of the object its settings are in, and their schema."""
    schema = get_tool_input_schema(_modify_tool(kind))
    definitions = schema["$defs"]

    def resolve(reference: dict) -> dict:
        return definitions[reference["$ref"].rsplit("/", 1)[-1]]

    [(name, items)] = resolve(schema["properties"]["params"])["properties"].items()
    item = resolve(items["items"])
    if kind == "Mesh":
        return name, "meshData", resolve(item["properties"]["meshData"])
    return name, None, item


def _editable_settings(kind: str) -> set[str]:
    return set(_modify_item(kind)[2]["properties"]) - PLACEMENT


def common_settings(names: Names, entry: dict) -> dict:
    result: dict[str, Any] = {}
    if "layerIndex" in entry:
        result["layer"] = names.layer(entry["layerIndex"])
    if "floorIndex" in entry:
        result["story"] = names.story_name(entry["floorIndex"])
    return result


def took_effect(settings: dict, details: dict) -> bool:
    """Whether settings are in place. Archicad reports failures for some railings although it makes the change."""
    segments = details.get("segments") or []
    return all(key in details and same(value, details[key]) for key, value in settings.items()) and (
        "height" not in settings or all(same(settings["height"], item.get("height", settings["height"])) for item in segments)
    )


def hint(kind: str, name: str, wanted: Any, actual: Any) -> dict:
    """Why Archicad did not keep a setting, where the reason is known."""
    if kind == "Stair" and name == "flightWidth" and isinstance(actual, (int, float)) and wanted > actual:
        return {"reason": (
            "The baseline leaves no room for wider flights, usually because the edge of a landing is shorter than the new "
            "width. Recreate the stair on a baseline with a longer landing edge (elements_recreate_stairs), then set the width."
        )}
    return {}


def split_settings(names: Names, kind: str, settings: dict) -> tuple[dict, dict]:
    """Settings as Archicad takes them: those every element has, and those of the tool. Names are looked up."""
    common = {}
    if (layer := settings.get("layer")) is not None:
        common["layerIndex"] = names.attribute("Layer", str(layer))["index"]
    if (story := settings.get("story")) is not None:
        common["floorIndex"] = names.story(story)["index"]
    own = {key: value for key, value in settings.items() if key not in COMMON}
    definitions = get_tool_input_schema(_modify_tool(kind))["$defs"]
    return common, names.with_identifiers(own, _modify_item(kind)[2], definitions)


def readable_settings(names: Names, settings: dict, common: dict, own: dict) -> dict:
    """Settings the way they read back, so that both can be compared."""
    shown = common_settings(names, common)
    return {key: shown[key] if key in shown else names.readable(own.get(key), key) for key in settings}


def _validated_settings(kind: str, guid: str, settings: dict) -> dict:
    name = _modify_tool(kind)
    list_name, container, _ = _modify_item(kind)
    # The port is only there to satisfy the model; the caller holds the connection.
    arguments = {"port": 19723, "params": {
        list_name: [{"elementId": {"guid": guid}, **({container: settings} if container else settings)}]
    }}
    prefix = f"{list_name}[0].{f'{container}.' if container else ''}"
    if unknown := unknown_keys(get_tool_input_schema(name), arguments):
        names = ", ".join(key.rsplit(prefix, 1)[-1] for key in unknown)
        raise ToolError(f"Unknown setting: {names}. A {kind} has: {', '.join(sorted(_editable_settings(kind)))}.")
    try:
        params = get_tool_entry(name).arguments_model.model_validate(arguments).params
    except ValidationError as error:
        raise ToolError(format_validation_error(name, error)) from None
    return params.model_dump(mode="json", by_alias=True, exclude_none=True)


# --- Library part parameters -----------------------------------------------------------------------


def find_parameter(parameters: list[dict], key: str, value: Any = None) -> dict:
    """Find a parameter by its GDL name, or by the label the dialog shows if only one fits.

    The dialog's own pages shorten labels: "Main Sash" there can be "Opening Type Main Sash" in the library part, next to
    an unrelated switch labelled "Main Sash". A drop-down choice given as value tells them apart."""
    wanted = key.strip().casefold()
    for item in parameters:
        if item["name"].casefold() == wanted:
            return item
    if isinstance(value, str):
        choice = value.strip().casefold()
        offering = [
            item for item in parameters
            if wanted in item.get("displayName", "").casefold()
            and any(str(option.get("label", option["value"])).strip().casefold() == choice for option in options_of(item))
        ]
        if len(offering) == 1:
            return offering[0]
    labelled = [item for item in parameters if item.get("displayName", "").strip().casefold() == wanted]
    if len(labelled) == 1:
        if isinstance(value, str) and not isinstance(labelled[0].get("value"), str) and not options_of(labelled[0]):
            # A switch or number of this name is not meant. Tell the choices of the drop-downs that may be.
            similar = [item for item in parameters if wanted in item.get("displayName", "").casefold() and options_of(item)]
            choices = "; ".join(
                f"{item['name']} ({item['displayName']}): "
                + ", ".join(str(option.get("label", option["value"])) for option in options_of(item)[:MAX_OPTIONS])
                for item in similar[:5]
            )
            if choices:
                raise ToolError(f"'{value}' is not a choice for '{key}'. {choices}.")
        return labelled[0]
    if labelled:
        raise ToolError(f"Several parameters are labelled '{key}': {', '.join(item['name'] for item in labelled)}.")
    known = {text.casefold(): item for item in parameters for text in (item["name"], item.get("displayName", ""))}
    close = {known[text]["name"]: known[text] for text in difflib.get_close_matches(wanted, known, 5, 0.5)}
    hint = ", ".join(f"{name} ({item.get('displayName')})" for name, item in close.items())
    raise ToolError(f"No parameter '{key}'.{f' Similar: {hint}.' if hint else ''} Use search in archicad_get_settings.")


def options_of(parameter: dict) -> list[dict]:
    """The choices of a drop-down as {"value", "label"}; free ranges and steps are left out."""
    options = []
    for item in parameter.get("possibleValues") or []:
        if not isinstance(item, dict):
            options.append({"value": item})
        elif "value" in item and (label := item.get("description")):
            options.append({"value": item["value"], "label": label})
        elif "value" in item and item.get("flag") in (None, "", "Fixed"):
            options.append({"value": item["value"]})
    return options


def resolve_value(parameter: dict, value: Any) -> Any:
    """Turn the text of a drop-down choice into the value the library part stores."""
    if not isinstance(value, str):
        return value
    options = options_of(parameter)
    wanted = value.strip().casefold()
    for option in options:
        if wanted in (str(option.get("label", "")).strip().casefold(), str(option["value"]).strip().casefold()):
            return option["value"]
    numeric = isinstance(parameter.get("value"), (int, float))
    if numeric or (options and not parameter.get("canHaveCustomValue")):
        choices = ", ".join(repr(option.get("label", option["value"])) for option in options[:MAX_OPTIONS])
        raise ToolError(f"'{value}' is not a choice of {parameter['name']}. {f'Choices: {choices}' if choices else 'It takes a number.'}")
    return value


def _compact(parameter: dict) -> dict:
    result = {"name": parameter["name"], "label": parameter.get("displayName"), "value": parameter.get("value")}
    if meaning := parameter.get("valueDescription"):
        result["meaning"] = meaning
    if options := options_of(parameter):
        result["options"] = [option.get("label", option["value"]) for option in options[:MAX_OPTIONS]]
        if len(options) > MAX_OPTIONS:
            result["moreOptions"] = len(options) - MAX_OPTIONS
    if parameter.get("isLocked"):
        result["locked"] = True
    return result


def _matches(parameter: dict, search: str) -> bool:
    texts = [parameter["name"], parameter.get("displayName", ""), parameter.get("valueDescription") or ""]
    texts += [str(option.get("label", option["value"])) for option in options_of(parameter)]
    return any(search.casefold() in text.casefold() for text in texts)


def same(first: Any, second: Any) -> bool:
    if isinstance(first, (int, float)) and isinstance(second, (int, float)):
        return math.isclose(first, second, rel_tol=1e-6, abs_tol=1e-6)
    if isinstance(first, dict) and isinstance(second, dict):
        return all(key in second and same(value, second[key]) for key, value in first.items())
    if isinstance(first, list) and isinstance(second, list):
        return len(first) == len(second) and all(map(same, first, second))
    if isinstance(first, str) and isinstance(second, str):
        return first.casefold() == second.casefold()
    return first == second


# --- Samples ---------------------------------------------------------------------------------------


class SampleSite:
    """Places elements with the current tool defaults, away from the model, and removes them again."""

    def __init__(self, core: Any, kind: str) -> None:
        self.core = core
        self.kind = kind
        self.created: list[str] = []
        self.wall: str | None = None
        self.defaults = ToolDefaults(core)
        # Every element placed moves the ID counter of its tool on, so the counters are put back afterwards.
        kinds = {kind, "Wall" if kind in OPENINGS else "Roof" if kind == "Skylight" else kind}
        self.ids = {item: self.defaults.read(item, "General_ElementID")[0] for item in kinds}

    def place(self, library_part: str | None = None, favorite: str | None = None) -> Sample:
        if self.kind in OPENINGS:
            if self.wall is None:
                # High and long enough for any opening, whatever the wall defaults are.
                self.wall = self._create("Wall", {
                    "begCoordinate": {"x": FAR, "y": FAR}, "endCoordinate": {"x": FAR + 60, "y": FAR},
                    "height": 30, "geometryType": "Straight", "profileType": "Normal",
                })
            data: dict[str, Any] = {"ownerWallId": {"guid": self.wall}, "centerOffset": 15 * len(self.created)}
        elif self.kind == "Skylight":
            if self.wall is None:
                corners = [{"x": FAR + x, "y": FAR + y} for x, y in ((0, 0), (60, 0), (60, 30), (0, 30))]
                self.wall = self._create("Roof", {
                    "level": 3, "polygonCoordinates": corners, "angle": 0.5,
                    "pivotLine": {"begCoordinate": corners[0], "endCoordinate": corners[1]},
                })
            data = {"ownerId": {"guid": self.wall}, "anchorPosition": {"x": FAR + 15 * len(self.created), "y": FAR + 10}}
        else:
            x = FAR + 30 * len(self.created)
            name, number = self.defaults.read("Zone", "Zone_ZoneName", "Zone_ZoneNumber") if self.kind == "Zone" else ("", "")
            start, end = {"x": x, "y": FAR}, {"x": x + 5, "y": FAR}
            corners = [start, end, {"x": x + 5, "y": FAR + 5}, {"x": x, "y": FAR + 5}]
            data = {
                "Wall": {"begCoordinate": start, "endCoordinate": end},
                "Beam": {"begCoordinate": start, "endCoordinate": end, "zCoordinate": 0},
                "Slab": {"level": 0, "polygonCoordinates": corners},
                "Roof": {"level": 3, "polygonCoordinates": corners},
                "Shell": {
                    "shellClass": "Extruded", "basePlane": {"origin": {**start, "z": 0}},
                    "extrusionVector": {"x": 0, "y": 5, "z": 0},
                    "profile": {"coordinates": [{"x": 0, "y": 0}, {"x": 2, "y": 1}, {"x": 4, "y": 0}]},
                },
                "Mesh": {"polygonCoordinates": [{**corner, "z": 0} for corner in corners]},
                "Morph": {"basePoint": {**start, "z": 0}, "size": {"x": 1, "y": 1, "z": 1}},
                "Zone": {"name": name or "", "numberStr": number or "", "geometry": {"polygonCoordinates": corners}},
                "Stair": {"baseLinePoints": [start, end], "zCoordinate": 0},
                "Railing": {"coordinates": [start, end]},
                "CurtainWall": {"coordinates": [start, end]},
            }.get(self.kind, {"coordinates": {**start, "z": 0}})
        if library_part:
            data["libraryPartName"] = library_part
        if favorite:
            data["favoriteName"] = favorite
        return Sample(self.core, self.kind, self._create(self.kind, data))

    def _create(self, kind: str, data: dict) -> str:
        plural = _plural(kind)
        answer = self.core.post_tapir_command(f"Create{plural}", {f"{plural[0].lower()}{plural[1:]}Data": [data]})
        [item] = answer["elements"]
        guid = _check_item(item, f"Could not place a sample {kind}")["elementId"]["guid"]
        self.created.append(guid)
        return guid

    def remove(self) -> str | None:
        """Delete the samples; returns a warning if some may be left."""
        if not self.created:
            return None
        elements = [{"elementId": {"guid": guid}} for guid in reversed(self.created)]
        try:
            for item in self.core.post_tapir_command("DeleteElements", {"elements": elements}).get("executionResults", []):
                _check_item(item, "refused")
        except (ToolError, MulticonnArchicadError) as error:
            return f"Sample elements may be left near x={FAR:g}, y={FAR:g} ({', '.join(self.created)}): {error}"
        try:
            for kind, wanted in self.ids.items():
                if wanted and self.defaults.read(kind, "General_ElementID")[0] != wanted:
                    self.defaults.write(kind, "General_ElementID", wanted)
        except (ToolError, MulticonnArchicadError) as error:
            return f"The next {kind} will get a higher ID than usual, because the counter could not be put back: {error}"
        return None


@contextmanager
def _sample_site(core: Any, kind: str, warnings: list[str]) -> Iterator[SampleSite]:
    with _lock, shown_window(core, {"windowType": "FloorPlan"}, warnings):
        site = SampleSite(core, kind)
        try:
            yield site
        except Exception as error:
            if warning := site.remove():
                raise ToolError(f"{error} {warning}") from error
            raise
        else:
            if warning := site.remove():
                warnings.append(warning)


def _apply_to_tool(site: SampleSite, sample: Sample, warnings: list[str]) -> None:
    """Make the sample's settings the defaults of its tool, through a temporary favorite."""
    # Applying a favorite that cannot be placed would leave the user's tool unable to place anything. In some projects
    # that happens to a railing at random, so such a favorite is tried out first, and saved again if it is no good.
    attempts = ATTEMPTS if sample.kind in COMPOUND else 1
    for attempt in range(1, attempts + 1):
        with _favorite(sample, warnings) as favorite:
            if sample.kind in COMPOUND:
                try:
                    site.place(favorite=favorite)
                except ToolError as error:
                    if attempt < attempts:
                        continue
                    raise ToolError(
                        f"The {sample.kind} defaults were left unchanged. Archicad could not place a {sample.kind} with "
                        f"settings saved this way in {attempts} attempts, so applying them would make the tool unusable. "
                        f"Try again, or change these defaults in Archicad's own settings dialog. ({error})"
                    ) from None
            sample._execute("ApplyFavoritesToElementDefaults", {"favorites": [favorite]})
            return


@contextmanager
def _favorite(sample: Sample, warnings: list[str]) -> Iterator[str]:
    """A favorite with the sample's settings, deleted at the end."""
    name = f"Tapir Plus {uuid.uuid4().hex[:12]}"
    sample._execute("CreateFavoritesFromElements", {"favoritesFromElements": [{**sample.identifier, "favorite": name}]})
    try:
        yield name
    finally:
        try:
            sample._execute("DeleteFavorites", {"favorites": [name]})
        except (ToolError, MulticonnArchicadError) as error:
            warnings.append(f"The temporary favorite '{name}' could not be deleted: {error}")


# --- Commands --------------------------------------------------------------------------------------


def _check_target(params: TargetParameters) -> None:
    if (params.tool is None) == (params.element is None):
        raise ToolError("Give either tool, for the default settings, or element, for a placed element.")
    if params.tool in PLACED_BY_NAME and not params.library_part:
        raise ToolError(f"{params.tool} defaults need library_part; the part's own values are the starting point.")
    if params.tool and params.library_part and params.tool not in WITH_LIBRARY_PART:
        raise ToolError(f"A {params.tool} has no library part.")


def _placed(core: Any, element: uuid.UUID) -> Sample:
    sample = Sample(core, "", str(element))
    answer = core.post_tapir_command("GetDetailsOfElements", {"elements": [sample.identifier], "fields": ["type"]})
    [entry] = answer["detailsOfElements"]
    kind = _check_item(entry, "Could not find the element").get("type")
    if kind not in Tool.__args__:
        raise ToolError(f"{kind} elements are not supported here. Supported: {', '.join(Tool.__args__)}.")
    sample.kind = kind
    return sample


def _describe(sample: Sample, search: str | None) -> dict:
    parameters = sample.parameters()
    if search:
        # Parameters behind the dialog's graphical pages are flagged hidden, so a search covers them too.
        found = [item for item in parameters if _matches(item, search)]
    else:
        found = [item for item in parameters if "Hidden" not in item.get("flags", [])]
    details = sample.details()
    result: dict[str, Any] = {"type": sample.kind}
    if part := details.get("libPart"):
        result["libraryPart"] = part.get("name")
    result["settings"] = {
        key: value for key, value in sample.settings().items() if not search or search.casefold() in key.casefold()
    }
    result["parameters"] = [_compact(item) for item in found[:MAX_PARAMETERS]]
    result["parameterCounts"] = {"total": len(parameters), "found": len(found), "returned": len(result["parameters"])}
    if marker := sample.marker():
        shown = [item for item in marker["parameters"] if item.get("displayName") and (not search or _matches(item, search))]
        result["marker"] = {
            "libraryPart": (marker.get("libPart") or {}).get("name"),
            "parameters": [_compact(item) for item in shown[:MAX_PARAMETERS if search else MAX_OPTIONS]],
            "found": len(shown),
        }
    return result | _describe_data(sample, search)


def _describe_data(sample: Sample, search: str | None) -> dict:
    """Classification and Properties. Without search only the properties that have a value are listed."""
    result: dict[str, Any] = {"classifications": Classifications(sample.core).read(sample.identifier)}
    known = Properties(sample.core)
    available = known.available(sample.identifier)
    if search:
        available = [item for item in available if search.casefold() in full_name(item).casefold()]
    else:
        available = [item for item in available if item["propertyType"] == "Custom"]
    values = known.read(sample.identifier, available)
    values = {name: None if value == UNDEFINED else value for name, value in values.items()}
    if not search:
        result["emptyProperties"] = sum(value is None for value in values.values())
        values = {name: value for name, value in values.items() if value is not None}
    result["properties"] = dict(list(values.items())[:MAX_PROPERTIES])
    if len(values) > MAX_PROPERTIES:
        result["moreProperties"] = len(values) - MAX_PROPERTIES
    return result


def inspect_settings(conn_header: ConnHeader, params: InspectParameters) -> dict:
    _check_target(params)
    core = conn_header.core
    if params.element:
        if params.library_part:
            raise ToolError("library_part can only be read together with tool.")
        return _describe(_placed(core, params.element), params.search)
    warnings: list[str] = []
    with _sample_site(core, params.tool, warnings) as site:
        result = _describe(site.place(params.library_part), params.search)
    return {**result, "warnings": warnings} if warnings else result


def change_settings(conn_header: ConnHeader, params: ChangeParameters) -> dict:
    _check_target(params)
    data = params.classifications or params.properties
    if not (params.parameters or params.settings or params.library_part or data or params.marker or params.marker_part):
        raise ToolError("Nothing to change: give parameters, settings, classifications, properties, marker or library_part.")
    if params.tool and (params.marker or params.marker_part):
        raise ToolError("Archicad does not take over a marker into a tool default. Change it on placed elements instead.")
    if params.tool and (misplaced := (PLACEMENT | {"story"}) & params.settings.keys()):
        raise ToolError(f"A tool default has no {', '.join(sorted(misplaced))}.")
    core = conn_header.core
    warnings: list[str] = []
    if params.element:
        sample = _placed(core, params.element)
        if (params.marker or params.marker_part) and sample.kind not in WITH_MARKER:
            raise ToolError(f"A {sample.kind} has no marker.")
        if params.library_part and params.dry_run:
            raise ToolError("Changing the library part of a placed element cannot be previewed.")
        if params.library_part:
            sample.change_library_part(params.library_part)
        result = _edit(sample, params)
        if not params.dry_run:
            result |= _verify(sample, result["changes"])
    else:
        with _sample_site(core, params.tool, warnings) as site:
            sample = site.place(params.library_part)
            old_id = site.defaults.element_id(sample.identifier) if params.properties else None
            result = _edit(sample, params)
            if not params.dry_run:
                if params.properties and (new_id := site.defaults.element_id(sample.identifier)) != old_id:
                    site.ids[params.tool] = new_id
                _apply_to_tool(site, sample, warnings)
                # A new sample shows what the tool really places now. Object and Lamp samples start from the
                # library part instead of the tool, so for those only the edited sample can be checked.
                if params.tool in PLACED_BY_NAME:
                    result |= _verify(sample, result["changes"])
                    [part] = site.defaults.read(params.tool, "General_LibraryPartName")
                    if part is not None and part.casefold() != params.library_part.casefold():
                        lost = {"name": "libraryPart", "wanted": params.library_part, "actual": part}
                        result |= {"verified": False, "notKept": [*result.get("notKept", []), lost]}
                else:
                    result |= _verify(site.place(), result["changes"])
    result = {"type": sample.kind, "dryRun": params.dry_run, **result}
    return {**result, "warnings": warnings} if warnings else result


def _edit(sample: Sample, params: ChangeParameters) -> dict:
    """Change the sample, or only work out the changes in a dry run."""
    parameters = sample.parameters() if params.parameters else []
    if params.parameters and not parameters:
        raise ToolError(f"A {sample.kind} has no library part parameters. Use settings.")
    changes, values = [], {}
    write_data = _plan_data(sample, params, changes)
    # Check everything before changing anything.
    if params.settings:
        common, own = split_settings(sample.names, sample.kind, params.settings)
        if own:
            _validated_settings(sample.kind, sample.guid, own)
        before = sample.settings()
        placement = sample.details() if PLACEMENT & params.settings.keys() else {}
        _check_thickness(sample.kind, before, params.settings)
        wanted_settings = readable_settings(sample.names, params.settings, common, own)
        changes += [
            {"setting": key, "from": before.get(key, placement.get(key)), "to": value} for key, value in wanted_settings.items()
        ]
    for key, wanted in params.parameters.items():
        parameter = find_parameter(parameters, key, wanted)
        values[parameter["name"]] = value = resolve_value(parameter, wanted)
        change = {"parameter": parameter["name"], "label": parameter.get("displayName")}
        changes.append({**change, "from": parameter.get("value"), "to": value})

    if params.settings and not params.dry_run:
        sample.change_settings(params.settings)
    if not params.dry_run:
        write_data()
        sample.change_marker(params.marker_part, params.marker)
    if params.marker or params.marker_part:
        marker = sample.marker() or {"parameters": []}
        if not marker["parameters"] and not params.marker_part:
            raise ToolError("This element has no marker. Give marker_part as well, e.g. 'Window Marker'.")
        if params.marker_part:
            changes.append({"marker": "libraryPart", "to": params.marker_part})
        # Before the marker's part is changed its parameters cannot be looked up.
        for key, wanted in params.marker.items() if marker["parameters"] and not (params.dry_run and params.marker_part) else ():
            parameter = find_parameter(marker["parameters"], key, wanted)
            changes.append({"marker": parameter["name"], "to": resolve_value(parameter, wanted)})
    result: dict[str, Any] = {"changes": changes}
    if params.library_part:
        result["libraryPart"] = params.library_part
    if values:
        answer = sample.change_parameters(values, params.dry_run)
        if params.dry_run and (preview := answer.get("executionResults")):
            result["preview"] = preview
    return result


def _plan_data(sample: Sample, params: ChangeParameters, changes: list[dict]) -> Callable[[], None]:
    """Look up classes and properties, list the changes, and return what carries them out."""
    steps: list[Callable[[], None]] = []
    if params.classifications:
        known = Classifications(sample.core)
        before = known.read(sample.identifier)
        for name, wanted in params.classifications.items():
            system = known.system(name)
            item = known.item(system, wanted) if wanted else None
            to = label(item) if item else None
            changes.append({"classification": system["name"], "from": before.get(system["name"]), "to": to})
            steps.append(partial(known.write, sample.identifier, system, item))
    if params.properties:
        properties = Properties(sample.core)

        def look_up() -> list[tuple[dict, str | None]]:
            available = properties.available(sample.identifier)
            found = [(find_property(available, name), wanted) for name, wanted in params.properties.items()]
            return [(definition, property_text(definition, wanted)) for definition, wanted in found]

        def write() -> None:
            # A new class can bring the properties, so they are looked up after it is set.
            values = look_up()
            before = properties.read(sample.identifier, [definition for definition, _ in values])
            for definition, value in values:
                name = full_name(definition)
                old = None if before[name] == UNDEFINED else before[name]
                changes.append({"property": name, "from": old, "to": value})
            if not params.dry_run:
                properties.write(sample.identifier, values)

        if not params.classifications:
            look_up()
        if params.dry_run and not params.classifications:
            write()
        elif params.dry_run:
            changes.append({"property": list(params.properties), "note": "Checked only after the classification is set."})
        steps.append(write)

    def run() -> None:
        for step in steps:
            step()

    return run


def _check_thickness(kind: str, before: dict, settings: dict) -> None:
    """Archicad accepts a thickness for a composite and ignores it."""
    structure = settings.get("structureType", before.get("structureType"))
    if kind in LAYERED and "thickness" in settings and structure == "Composite":
        raise ToolError(
            f"This {kind.lower()} is a composite, so its layers set the thickness. Choose another composite with compositeId, "
            "or also set structureType to 'Basic' (with buildingMaterialId) to give it a thickness of its own."
        )


def _verify(sample: Sample, changes: list[dict]) -> dict:
    """Read the settings back and report what Archicad did not keep."""
    settings = sample.details() | sample.settings() if any("setting" in change for change in changes) else {}
    parameters = {}
    if any("parameter" in change for change in changes):
        parameters = {item["name"]: item.get("value") for item in sample.parameters()}
    not_kept = []
    if any("classification" in change for change in changes):
        classes = Classifications(sample.core).read(sample.identifier)
        for change in changes:
            if "classification" in change and classes.get(change["classification"]) != change["to"]:
                actual = classes.get(change["classification"])
                not_kept.append({"name": change["classification"], "wanted": change["to"], "actual": actual})
    if any("property" in change for change in changes):
        known = Properties(sample.core)
        available = {full_name(item): item for item in known.available(sample.identifier)}
        wanted = {change["property"]: change["to"] for change in changes if "property" in change}
        values = known.read(sample.identifier, [available[name] for name in wanted if name in available])
        for name, value in wanted.items():
            if not same_text(value, values.get(name)):
                not_kept.append({"name": name, "wanted": value, "actual": values.get(name)})
    if any("marker" in change for change in changes):
        marker = sample.marker() or {"parameters": []}
        actual_marker = {item["name"]: item.get("value") for item in marker["parameters"]}
        actual_marker["libraryPart"] = (marker.get("libPart") or {}).get("name")
        for change in changes:
            if "marker" in change and not same(change["to"], actual_marker.get(change["marker"])):
                actual = actual_marker.get(change["marker"])
                not_kept.append({"name": f"marker {change['marker']}", "wanted": change["to"], "actual": actual})
    for change in changes:
        if "setting" not in change and "parameter" not in change:
            continue
        source, key = (settings, change["setting"]) if "setting" in change else (parameters, change["parameter"])
        # Some settings can be written but are not reported back.
        if key in source and not same(change["to"], source[key]):
            reason = hint(sample.kind, key, change["to"], source[key])
            not_kept.append({"name": key, "wanted": change["to"], "actual": source[key], **reason})
    return {"verified": not not_kept, **({"notKept": not_kept} if not_kept else {})}


register_tool_for_dispatch(
    inspect_settings,
    name="app_inspect_settings",
    # Not named Get...: for a tool default it places and removes a sample, so scripts need allow_changes.
    title="InspectSettings",
    description="Reads the settings dialog of a tool default or placed element, library part parameters included.",
    params_model=InspectParameters,
)
register_tool_for_dispatch(
    change_settings,
    name="app_change_settings",
    title="ChangeSettings",
    description="Edits the settings dialog of a tool default or placed element, library part parameters included.",
    params_model=ChangeParameters,
)
