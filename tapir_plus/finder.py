"""Find elements by what they are and what they contain, and add their values up."""

import fnmatch
import math
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cached_property
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from multiconn_archicad import ConnHeader
from pydantic import BeforeValidator, Field
from tapir_archicad_mcp.tools.tool_registry import get_tool_input_schema, register_tool_for_dispatch

from tapir_plus.data import UNDEFINED, Classifications, Properties, full_name
from tapir_plus.names import Names
from tapir_plus.settings import Tool, _modify_item
from tapir_plus.tools import Parameters, plain_guid, shown_window

CHUNK = 500
MODEL_WINDOWS = ("FloorPlan", "3DModel")
# Quantities every type of element has, by Archicad's own names, which are the same in every language.
QUANTITIES = {
    "area": "General_Area", "surfaceArea": "General_SurfaceArea", "volume": "General_NetVolume",
    "grossVolume": "General_GrossVolume", "length": "General_3DLength",
}

Operator = Literal["=", "!=", "<", "<=", ">", ">=", "contains", "empty", "not empty"]


class Condition(Parameters):
    field: str = Field(description=(
        "id, type, story, layer, class, area, surfaceArea, volume, grossVolume, length, a setting (height, compositeId...) "
        "or a property name."
    ))
    op: Operator = "="
    value: str | float | bool | None = Field(default=None, description="Text may contain * as a wildcard.")


class Filter(Parameters):
    """Which elements are meant. All given criteria must fit; within one list any item may."""

    types: list[str] | None = Field(default=None, description="Element types, e.g. ['Wall', 'Window'].")
    stories: list[str | int] | None = Field(default=None, description="Home stories by name or index.")
    layers: list[str] | None = Field(default=None, description="Layer names; * is a wildcard.")
    classes: list[str] | None = Field(default=None, description="Classification items by name or ID, with all below them.")
    where: list[Condition] | None = Field(default=None, description="Conditions on settings and properties.")
    selected: bool = Field(default=False, description="Only what is selected in Archicad now.")
    elements: list[Annotated[uuid.UUID, BeforeValidator(plain_guid)]] | None = Field(default=None, description="Only these GUIDs.")

    def is_empty(self) -> bool:
        return not self.model_dump(exclude_defaults=True, exclude_none=True)


class FindParameters(Filter):
    show: list[str] = Field(default_factory=list, description="More fields to list for each element.")
    group_by: list[str] = Field(default_factory=list, description="Count, and add up, per value of these fields.")
    sum: list[str] = Field(default_factory=list, description="Numeric fields to add up.")
    materials: bool = Field(default=False, description="Add up volume and area per building material.")
    limit: int = Field(default=50, ge=0, le=2000, description="Most elements to list. All are counted.")


class Model:
    """Reads the fields of many elements at once, each only when needed."""

    def __init__(self, core: Any) -> None:
        self.core = core
        self.names = Names(core)
        self.basics: dict[str, dict] = {}
        self._details: dict[str, dict] = {}
        self._classes: dict[str, dict] = {}

    @cached_property
    def classifications(self) -> Classifications:
        return Classifications(self.core)

    @cached_property
    def properties(self) -> Properties:
        return Properties(self.core)

    def load(self, guids: list[str]) -> list[str]:
        """Read type, ID, story and layer; returns the elements that exist."""
        fields = ["type", "id", "floorIndex", "layerIndex"]
        for guid, entry in self._entries(guids, fields):
            if "error" not in entry:
                self.basics[guid] = entry
        return [guid for guid in guids if guid in self.basics]

    def details(self, guids: list[str]) -> dict[str, dict]:
        for guid, entry in self._entries([guid for guid in guids if guid not in self._details], ["details"]):
            self._details[guid] = entry.get("details") or {}
        return {guid: self._details[guid] for guid in guids}

    def forget(self) -> None:
        """Read everything about the elements again, after a change."""
        self._details.clear()
        self._classes.clear()
        self.load(list(self.basics))

    def _entries(self, guids: list[str], fields: list[str]) -> Iterator[tuple[str, dict]]:
        for part in chunks(guids):
            request = {"elements": identifiers(part), "fields": fields}
            yield from zip(part, self.core.post_tapir_command("GetDetailsOfElements", request)["detailsOfElements"], strict=True)

    def classes(self, guids: list[str]) -> dict[str, dict[str, str | None]]:
        for part in chunks([guid for guid in guids if guid not in self._classes]):
            self._classes |= zip(part, self.classifications.read_all(identifiers(part)), strict=True)
        return {guid: self._classes[guid] for guid in guids}

    def values(self, guids: list[str], field: str) -> dict[str, Any]:
        """One field of every element; None where it has none."""
        if field == "guid":
            return {guid: guid for guid in guids}
        if field in ("type", "id"):
            return {guid: self.basics[guid].get(field) for guid in guids}
        if field == "story":
            return {guid: self.names.story_name(self.basics[guid].get("floorIndex", 0)) for guid in guids}
        if field == "layer":
            return {guid: self.names.layer(self.basics[guid].get("layerIndex", 0)) for guid in guids}
        if field == "class":
            chosen = self.classes(guids)
            return {guid: ", ".join(filter(None, chosen[guid].values())) or None for guid in guids}
        if field in QUANTITIES:
            return self._property_values(guids, [self.properties.built_in(QUANTITIES[field])])
        if field in setting_names():
            return {guid: self.names.readable(item.get(field), field) for guid, item in self.details(guids).items()}
        return self._property_values(guids, self.properties.named(field))

    def _property_values(self, guids: list[str], definitions: list[dict]) -> dict[str, Any]:
        # Archicad has built-in properties of one name for different tools, such as Thickness. The first with a value counts.
        result: dict[str, Any] = dict.fromkeys(guids)
        for part in chunks(guids):
            for guid, texts in zip(part, self.properties.read_all(identifiers(part), definitions, exact=True), strict=True):
                for definition in definitions:
                    text = texts[full_name(definition)]
                    if text not in (None, UNDEFINED):
                        result[guid] = _typed(definition, text)
                        break
        return result


    def materials(self, guids: list[str]) -> tuple[list[dict], int]:
        """Volume and area per building material, and the number of elements Archicad gives no materials for."""
        totals: dict[str, dict] = {}
        without = 0
        for part in chunks(guids):
            answer = self.core.post_tapir_command("GetQuantitiesOfElements", {"elements": identifiers(part)})
            for entry in answer["quantitiesOfElements"]:
                layers = [item for item in entry.get("composites") or [] if item.get("buildingMaterialId")]
                without += not layers
                used = set()
                for layer in layers:
                    identifier = layer["buildingMaterialId"]
                    guid = identifier.get("attributeId", identifier)["guid"]
                    total = totals.setdefault(guid, {"volume": 0.0, "area": 0.0, "elements": 0})
                    total["volume"] += layer.get("volume") or 0
                    total["area"] += layer.get("projectedArea") or 0
                    total["elements"] += guid not in used
                    used.add(guid)
        rows = [
            {"material": self.names.name_of("BuildingMaterial", guid) or guid, "volume": round(total["volume"], 6),
             "area": round(total["area"], 6), "elements": total["elements"]}
            for guid, total in totals.items()
        ]
        return sorted(rows, key=lambda row: -row["volume"]), without


def chunks(items: list) -> Iterator[list]:
    for start in range(0, len(items), CHUNK):
        yield items[start:start + CHUNK]


def identifiers(guids: list[str]) -> list[dict]:
    return [{"elementId": {"guid": guid}} for guid in guids]


def _typed(definition: dict, text: str) -> Any:
    kind = definition.get("propertyValueType")
    if kind == "Boolean":
        return text == "True"
    if kind in ("Real", "Integer") and definition.get("propertyCollectionType", "Single") == "Single":
        try:
            number = float(text)
        except ValueError:
            return text
        return int(number) if kind == "Integer" else float(f"{number:.9g}")
    return text


_setting_names: set[str] = set()


def setting_names() -> set[str]:
    if not _setting_names:
        _setting_names.update(name for kind in Tool.__args__ for name in _modify_item(kind)[2]["properties"])
    return _setting_names


# --- Filtering -------------------------------------------------------------------------------------


def find(core: Any, wanted: Filter, warnings: list[str]) -> tuple[Model, list[str]]:
    """The model with the elements that fit, in the project's own order."""
    model = Model(core)
    types = _element_types(wanted.types) if wanted.types else None
    stories = {model.names.story(item)["index"] for item in wanted.stories} if wanted.stories else None
    layers = _layers(model.names, wanted.layers) if wanted.layers else None
    if wanted.elements:
        guids = list(dict.fromkeys(str(item) for item in wanted.elements))
    elif wanted.selected:
        guids = _guids(core.post_tapir_command("GetSelectedElements"))
    else:
        with _model_window(core, warnings):
            guids = _guids(core.post_tapir_command("GetAllElements", {}))
    if wanted.elements and wanted.selected:
        selected = {guid.casefold() for guid in _guids(core.post_tapir_command("GetSelectedElements"))}
        guids = [guid for guid in guids if guid.casefold() in selected]
    found = model.load(guids)
    if wanted.elements and len(found) < len(guids):
        warnings.append(f"{len(guids) - len(found)} of the given elements do not exist.")

    def keep(fits: Any) -> None:
        found[:] = [guid for guid in found if fits(model.basics[guid])]

    if types is not None:
        keep(lambda item: item.get("type") in types)
    if stories is not None:
        keep(lambda item: item.get("floorIndex") in stories)
    if layers is not None:
        keep(lambda item: item.get("layerIndex") in layers)
    if wanted.classes:
        names = {name for item in wanted.classes for name in model.classifications.names_below(item)}
        chosen = model.classes(found)
        found[:] = [guid for guid in found if not names.isdisjoint(chosen[guid].items())]
    for condition in wanted.where or []:
        values = model.values(found, condition.field)
        found[:] = [guid for guid in found if fits(values[guid], condition)]
    return model, found


@contextmanager
def _model_window(core: Any, warnings: list[str]) -> Iterator[None]:
    """In a section, layout and the like Archicad lists only what that window shows."""
    kind = core.post_tapir_command("GetCurrentWindowType").get("currentWindowType")
    with shown_window(core, None if kind in MODEL_WINDOWS else {"windowType": "FloorPlan"}, warnings):
        yield


def _guids(answer: dict) -> list[str]:
    return [item["elementId"]["guid"] for item in answer.get("elements", [])]


def _element_types(names: list[str]) -> set[str]:
    known = get_tool_input_schema("elements_filter_elements")["$defs"]["ElementType"]["enum"]
    by_name = {name.casefold(): name for name in known}
    result = set()
    for name in names:
        plain = name.replace(" ", "").casefold()
        found = by_name.get(plain) or by_name.get(plain.removesuffix("s")) or by_name.get(plain.removesuffix("es"))
        if not found:
            raise ToolError(f"There is no element type '{name}'. Types: {', '.join(known)}.")
        result.add(found)
    return result


def _layers(names: Names, wanted: list[str]) -> set[int]:
    result: set[int] = set()
    for name in wanted:
        if "*" in name:
            fitting = [item for item in names.attributes("Layer") if _like(item["name"], name)]
            if not fitting:
                raise ToolError(f"No layer fits '{name}'.")
            result.update(item["index"] for item in fitting)
        else:
            result.add(names.attribute("Layer", name)["index"])
    return result


def _like(text: str, pattern: str) -> bool:
    # Only * is special; square brackets are ordinary in Archicad's names.
    pattern = pattern.strip().casefold().replace("[", "[[]").replace("?", "[?]")
    return fnmatch.fnmatchcase(text.casefold(), pattern)


def fits(actual: Any, condition: Condition) -> bool:
    op, wanted = condition.op, condition.value
    if op in ("empty", "not empty"):
        return (actual in (None, "")) == (op == "empty")
    if wanted is None:
        raise ToolError(f"The condition on '{condition.field}' needs a value. To find missing values use op 'empty'.")
    if actual is None:
        return op == "!="
    if op == "contains":
        return str(wanted).casefold() in str(actual).casefold()
    if isinstance(actual, bool):
        equal = str(actual).casefold() == str(wanted).casefold()
    elif isinstance(actual, (int, float)):
        try:
            number = float(wanted)
        except ValueError:
            raise ToolError(f"'{condition.field}' is a number, so it cannot be compared with '{wanted}'.") from None
        equal = math.isclose(actual, number, rel_tol=1e-6, abs_tol=1e-4)
        if op in ("<", "<=", ">", ">="):
            return equal if equal and "=" in op else not equal and (actual < number) == (op[0] == "<")
    else:
        text = f"{wanted:g}" if isinstance(wanted, float) else str(wanted)
        equal = _like(str(actual), text)
    if op in ("=", "!="):
        return equal == (op == "=")
    raise ToolError(f"'{condition.field}' is text, so it cannot be compared with '{op}'. Use = or contains.")


# --- Command ---------------------------------------------------------------------------------------


def find_elements(conn_header: ConnHeader, params: FindParameters) -> dict:
    warnings: list[str] = []
    model, found = find(conn_header.core, params, warnings)
    result: dict[str, Any] = {"count": len(found)}
    numbers = {field: model.values(found, field) for field in params.sum}
    for field, values in numbers.items():
        if wrong := [value for value in values.values() if isinstance(value, (str, bool, dict, list))]:
            raise ToolError(f"'{field}' cannot be added up, because it is not a number (for example {wrong[0]!r}).")
        if missing := sum(value is None for value in values.values()):
            warnings.append(f"{missing} of {len(found)} elements have no '{field}'; it is left out of the sum.")
    if params.sum:
        result["sums"] = _sums(numbers, found)
    if params.group_by:
        fields = {field: model.values(found, field) for field in params.group_by}
        groups: dict[str, list[str]] = {}
        for guid in found:
            groups.setdefault(repr([values[guid] for values in fields.values()]), []).append(guid)
        result["groups"] = [
            {**{field: values[members[0]] for field, values in fields.items()}, "count": len(members), **_sums(numbers, members)}
            for members in sorted(groups.values(), key=len, reverse=True)
        ]
    if params.materials:
        result["materials"], without = model.materials(found)
        if without:
            warnings.append(f"Archicad gives no building materials for {without} of {len(found)} elements.")
    listed = found[:params.limit]
    shown = dict.fromkeys(["guid", "type", "id", "story", "layer", *params.show])
    columns = {field: model.values(listed, field) for field in shown}
    result["elements"] = [{field: values[guid] for field, values in columns.items()} for guid in listed]
    if len(listed) < len(found):
        result["notListed"] = len(found) - len(listed)
    return {**result, "warnings": warnings} if warnings else result


def _sums(numbers: dict[str, dict[str, Any]], guids: list[str]) -> dict[str, float]:
    return {field: round(math.fsum(values[guid] or 0 for guid in guids), 6) for field, values in numbers.items()}


register_tool_for_dispatch(
    find_elements,
    name="elements_find_elements",
    title="FindElements",
    description="Finds elements by type, story, layer, class, settings and properties; lists, groups and adds up values.",
    params_model=FindParameters,
)