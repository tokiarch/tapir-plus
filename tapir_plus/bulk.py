"""Edit many elements in one go, by the same names the settings dialogs use."""

from collections import Counter
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from multiconn_archicad import ConnHeader
from multiconn_archicad.errors import MulticonnArchicadError
from pydantic import Field
from tapir_archicad_mcp.tools.tool_registry import register_tool_for_dispatch

from tapir_plus.data import UNDEFINED, Classifications, Properties, find_property, full_name, label, property_text, same_text
from tapir_plus.finder import Filter, Model, chunks, find, identifiers
from tapir_plus.settings import (
    WITH_LIBRARY_PART, WITH_PARAMETERS, Sample, Tool, _check_thickness, _modify_command, _validated_settings,
    common_settings, find_parameter, hint, readable_settings, resolve_value, same, split_settings, took_effect,
)
from tapir_plus.tools import Checkpoint, Parameters

MAX_LISTED = 20


class ChangeElementsParameters(Parameters):
    match: Filter = Field(description="Which elements to change; the same criteria as in FindElements.")
    settings: dict[str, Any] = Field(default_factory=dict, description="General settings, layer and story included.")
    parameters: dict[str, Any] = Field(default_factory=dict, description="Library part parameters, by name or label.")
    library_part: str | None = Field(default=None, description="Library part to exchange the present one for.")
    classifications: dict[str, str | None] = Field(default_factory=dict, description="Class by classification system.")
    properties: dict[str, Any] = Field(default_factory=dict, description="Property values by name or group/name.")
    max_elements: int = Field(default=500, ge=1, le=20000, description="Refuse to change more than this.")
    all_or_nothing: bool = Field(default=False, description="Undo everything if any element cannot be changed.")
    dry_run: bool = False


class Edit:
    """One change to many elements: looked up and checked first, then written, then read back."""

    def __init__(self, model: Model, guids: list[str], params: ChangeElementsParameters) -> None:
        self.core = model.core
        self.model = model
        self.guids = guids
        self.params = params
        self.steps = 0
        self.failed: dict[str, str] = {}
        self.unsettled: dict[str, dict] = {}  # The settings of elements whose settings Archicad refused.
        self.changes: list[dict] = []
        self.checks: list[tuple[str, dict[str, Any], Any]] = []  # Name, wanted value per element, how to compare.
        self.kinds: dict[str, list[str]] = {}
        for guid in guids:
            self.kinds.setdefault(model.basics[guid]["type"], []).append(guid)

    def plan(self) -> None:
        """Look everything up, so that a mistake is found before the first change."""
        params = self.params
        if (params.settings.keys() - {"layer", "story"}) or params.parameters or params.library_part:
            if unsupported := self.kinds.keys() - set(Tool.__args__):
                raise ToolError(f"Not possible for {', '.join(sorted(unsupported))} elements. Leave them out with types.")
        if params.parameters and (without := self.kinds.keys() - set(WITH_PARAMETERS)):
            raise ToolError(f"{', '.join(sorted(without))} elements have no library part parameters. Leave them out with types.")
        if params.library_part and (without := self.kinds.keys() - set(WITH_LIBRARY_PART)):
            raise ToolError(f"{', '.join(sorted(without))} elements have no library part. Leave them out with types.")
        if params.library_part:
            self._record("libraryPart", self._library_parts(), dict.fromkeys(self.guids, params.library_part), same)
        self.settings = self._plan_settings()
        self.classes = self._plan_classes()
        # A new class can bring the properties and a new library part the parameters, so those have to wait.
        self.properties = None if params.classifications else self._plan_properties()
        self.parameters = None if params.library_part else self._plan_parameters()
        if params.dry_run:
            for name in ("properties", "parameters"):
                if getattr(self, name) is None and getattr(params, name):
                    self.changes.append({name: list(getattr(params, name)), "note": "Checked only when the change is made."})

    def apply(self) -> None:
        if part := self.params.library_part:
            change = {"libraryPart": {"name": part}, "keepParameters": True}
            items = [{**element, **change} for element in identifiers(self.guids)]
            self._write("ChangeLibraryPartOfElements", "elementsWithLibraryPart", items)
            self.model.forget()
        parameters = self._plan_parameters() if self.parameters is None else self.parameters
        for command, key, items in self.settings:
            self._write(command, key, items)
        self._write("SetClassificationsOfElements", "elementClassifications", self.classes)
        if self.classes:
            self.model.forget()
        properties = self._plan_properties() if self.properties is None else self.properties
        self._write("SetPropertyValuesOfElements", "elementPropertyValues", properties)
        self._write("SetGDLParametersOfElements", "elementsWithGDLParameters", parameters)

    def _write(self, command: str, key: str, items: list[dict]) -> None:
        for part in chunks(items):
            answer = self.core.post_tapir_command(command, {key: part})
            self.steps += 1
            for item, result in zip(part, answer.get("executionResults", []), strict=False):
                if result.get("error") or result.get("success") is False:
                    message = (result.get("error") or {}).get("message", "no reason given")
                    guid = item["elementId"]["guid"]
                    if command.startswith("Modify") and guid not in self.failed:
                        self.unsettled[guid] = {key: value for key, value in item.items() if key != "elementId"}
                    else:
                        self.unsettled.pop(guid, None)
                    self.failed.setdefault(guid, message)

    def _record(self, name: str, before: dict[str, Any], wanted: dict[str, Any], equal: Any) -> None:
        """List a change as old values with their number of elements, and remember it for the check afterwards."""
        counts = Counter("(none)" if before[guid] in (None, UNDEFINED) else str(before[guid]) for guid in wanted)
        values = list(wanted.values())
        same_for_all = all(value == values[0] for value in values)
        self.changes.append({
            "name": name, "to": values[0] if same_for_all else "differs per library part",
            "from": dict(counts.most_common(MAX_LISTED)), "elements": len(wanted),
        })
        self.checks.append((name, wanted, equal))

    # --- Settings ---

    def _plan_settings(self) -> list[tuple[str, str, list[dict]]]:
        settings = self.params.settings
        if not settings:
            return []
        steps, wanted = [], {}
        # Moving to another story or layer comes last, because it also works for elements without settings of their own.
        common_items = []
        for kind, guids in self.kinds.items():
            if kind in Tool.__args__:
                common, own = split_settings(self.model.names, kind, settings)
            else:
                common, own = split_settings(self.model.names, "Wall", settings)
            if own:
                [(key, [item])] = _validated_settings(kind, guids[0], own).items()
                details = self.model.details(guids)
                for guid in guids:
                    _check_thickness(kind, details[guid], settings)
                steps.append((_modify_command(kind), key, [{**item, "elementId": {"guid": guid}} for guid in guids]))
            if common:
                common_items += [{**element, "details": common} for element in identifiers(guids)]
            shown = readable_settings(self.model.names, settings, common, own)
            wanted |= dict.fromkeys(guids, shown)
        if common_items:
            steps.append(("SetDetailsOfElements", "elementsWithDetails", common_items))
        before = self._settings()
        for name in settings:
            values = {guid: before[guid].get(name) for guid in self.guids}
            self._record(name, values, {guid: wanted[guid][name] for guid in self.guids}, same)
        return steps

    def _settings(self) -> dict[str, dict]:
        """The present values of the settings to change."""
        names = self.model.names
        own = [name for name in self.params.settings if name not in ("layer", "story")]
        details = self.model.details(self.guids) if own else {}
        return {
            guid: common_settings(names, self.model.basics[guid])
            | {name: names.readable(details[guid][name], name) for name in own if name in details[guid]}
            for guid in self.guids
        }

    # --- Classification and properties ---

    def _plan_classes(self) -> list[dict]:
        items = []
        for name, wanted in self.params.classifications.items():
            known = self.model.classifications
            system = known.system(name)
            chosen = known.item(system, wanted) if wanted else None
            before = {guid: classes.get(system["name"]) for guid, classes in self.model.classes(self.guids).items()}
            to = label(chosen) if chosen else None
            self._record(system["name"], before, dict.fromkeys(self.guids, to), lambda first, second: first == second)
            items += [Classifications.change(element, system, chosen) for element in identifiers(self.guids)]
        return items

    def _plan_properties(self) -> list[dict]:
        if not self.params.properties:
            return []
        known = self.model.properties
        # Which properties there are depends on type and class, so one element of each combination is asked.
        classes = self.model.classes(self.guids)
        groups: dict[str, list[str]] = {}
        for guid in self.guids:
            groups.setdefault(repr((self.model.basics[guid]["type"], classes[guid])), []).append(guid)
        available = {}
        for members in groups.values():
            for item in known.available(identifiers(members[:1])[0]):
                available[item["propertyId"]["guid"]] = item
        chosen = [(find_property(list(available.values()), name), value) for name, value in self.params.properties.items()]
        values = [(definition, property_text(definition, value)) for definition, value in chosen]
        before = self._property_values([definition for definition, _ in values])
        for definition, value in values:
            name = full_name(definition)
            self._record(name, before[name], dict.fromkeys(self.guids, value), same_text)
        return [Properties.change(element, *change) for element in identifiers(self.guids) for change in values]

    def _property_values(self, definitions: list[dict]) -> dict[str, dict[str, str | None]]:
        result: dict[str, dict[str, str | None]] = {full_name(item): {} for item in definitions}
        for part in chunks(self.guids):
            for guid, values in zip(part, self.model.properties.read_all(identifiers(part), definitions), strict=True):
                for name, value in values.items():
                    result[name][guid] = value
        return result

    # --- Library parts ---

    def _library_parts(self) -> dict[str, str | None]:
        return {guid: (item.get("libPart") or {}).get("name") for guid, item in self.model.details(self.guids).items()}

    def _plan_parameters(self) -> list[dict]:
        if not self.params.parameters:
            return []
        groups: dict[Any, list[str]] = {}
        for guid, part in self._library_parts().items():
            groups.setdefault((self.model.basics[guid]["type"], part), []).append(guid)
        wanted: dict[str, dict[str, Any]] = {name: {} for name in self.params.parameters}
        before: dict[str, dict[str, Any]] = {name: {} for name in self.params.parameters}
        items = []
        self._parameter_names: dict[str, dict[str, str]] = {}
        for (kind, _), guids in groups.items():
            # The labels and choices of a library part are the same for all elements that use it.
            known = Sample(self.core, kind, guids[0]).parameters()
            chosen = {}
            for key, value in self.params.parameters.items():
                parameter = find_parameter(known, key, value)
                chosen[key] = parameter["name"], resolve_value(parameter, value)
            present = self._parameter_values(guids, [name for name, _ in chosen.values()])
            for guid, element in zip(guids, identifiers(guids), strict=True):
                self._parameter_names[guid] = {key: name for key, (name, _) in chosen.items()}
                for key, (name, value) in chosen.items():
                    wanted[key][guid], before[key][guid] = value, present[guid].get(name)
                items.append({**element, "gdlParameters": [{"name": name, "value": value} for name, value in chosen.values()]})
        for key in self.params.parameters:
            self._record(f"parameter {key}", before[key], wanted[key], same)
        return items

    def _parameter_values(self, guids: list[str], names: list[str]) -> dict[str, dict[str, Any]]:
        result = {}
        for part in chunks(guids):
            request = {"elements": identifiers(part), "parameterNames": names, "includePossibleValues": False}
            answer = self.core.post_tapir_command("GetGDLParametersOfElements", request)
            for guid, entry in zip(part, answer["gdlParametersOfElements"], strict=True):
                result[guid] = {item["name"]: item.get("value") for item in entry.get("parameters", [])}
        return result

    # --- Check ---

    def not_kept(self) -> list[dict]:
        """Read everything back; what Archicad did not keep, apart from the elements it refused."""
        self.model.forget()
        for guid, wanted in self.unsettled.items():
            if took_effect(wanted.get("meshData", wanted), self.model.details([guid])[guid]):
                del self.failed[guid]
        actual: dict[str, dict[str, Any]] = {}
        if self.params.settings:
            present = self._settings()
            # Some settings can be written but are not reported back.
            actual |= {name: {guid: item[name] for guid, item in present.items() if name in item} for name in self.params.settings}
        for name in self.params.classifications:
            system = self.model.classifications.system(name)["name"]
            actual[system] = {guid: item.get(system) for guid, item in self.model.classes(self.guids).items()}
        names = {name for name, _, equal in self.checks if equal is same_text}
        if names:
            actual |= self._property_values([item for item in self.model.properties.definitions.values() if full_name(item) in names])
        if self.params.library_part:
            actual["libraryPart"] = self._library_parts()
        if self.params.parameters:
            present = {}
            groups: dict[tuple, list[str]] = {}
            for guid, chosen in self._parameter_names.items():
                groups.setdefault(tuple(chosen.values()), []).append(guid)
            for chosen, guids in groups.items():
                present |= self._parameter_values(guids, list(chosen))
            for key in self.params.parameters:
                actual[f"parameter {key}"] = {guid: present[guid].get(chosen[key]) for guid, chosen in self._parameter_names.items()}
        return [
            {"guid": guid, "name": name, "wanted": value, "actual": actual[name][guid],
             **hint(self.model.basics[guid]["type"], name, value, actual[name][guid])}
            for name, wanted, equal in self.checks for guid, value in wanted.items()
            if guid not in self.failed and guid in actual[name] and not equal(value, actual[name][guid])
        ]


def change_elements(conn_header: ConnHeader, params: ChangeElementsParameters) -> dict:
    core = conn_header.core
    if not (params.settings or params.parameters or params.library_part or params.classifications or params.properties):
        raise ToolError("Nothing to change: give settings, parameters, library_part, classifications or properties.")
    if params.match.is_empty():
        raise ToolError("match is empty, which would mean every element of the project. Give at least one criterion.")
    warnings: list[str] = []
    model, guids = find(core, params.match, warnings)
    if not guids:
        raise ToolError(" ".join(["No element fits match, so nothing was changed.", *warnings]))
    if len(guids) > params.max_elements:
        raise ToolError(f"{len(guids)} elements fit match, more than max_elements ({params.max_elements}). Nothing was changed.")
    edit = Edit(model, guids, params)
    edit.plan()
    result: dict[str, Any] = {
        "elements": len(guids), "types": {kind: len(found) for kind, found in edit.kinds.items()},
        "dryRun": params.dry_run, "changes": edit.changes,
    }
    if params.dry_run:
        return {**result, "warnings": warnings} if warnings else result
    checkpoint = Checkpoint(core)
    try:
        edit.apply()
        not_kept = edit.not_kept()
    except (ToolError, MulticonnArchicadError) as error:
        undone = checkpoint.restore()
        state = "Everything was undone." if undone["complete"] else undone["note"]
        raise ToolError(f"{error} {state}") from error
    result["undoSteps"] = edit.steps
    result["verified"] = not (edit.failed or not_kept)
    if edit.failed:
        result["failedCount"] = len(edit.failed)
        result["failed"] = [{"guid": guid, "error": text} for guid, text in list(edit.failed.items())[:MAX_LISTED]]
    if not_kept:
        result["notKeptCount"], result["notKept"] = len(not_kept), not_kept[:MAX_LISTED]
    if params.all_or_nothing and not result["verified"]:
        result["undo"] = checkpoint.restore()
    return {**result, "warnings": warnings} if warnings else result


register_tool_for_dispatch(
    change_elements,
    name="elements_change_elements",
    title="ChangeElements",
    description="Changes settings, library parts, classification and properties of all elements that fit given criteria.",
    params_model=ChangeElementsParameters,
)