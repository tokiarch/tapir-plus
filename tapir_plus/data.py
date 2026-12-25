"""The Classification and Properties part of a settings dialog: names in, names out."""

import difflib
import re
from collections.abc import Iterable, Iterator
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

UNDEFINED = "<Undefined>"


def _check(item: dict, message: str) -> dict:
    if item.get("error") or item.get("success") is False:
        raise ToolError(f"{message}: {(item.get('error') or {}).get('message', 'no reason given')}")
    return item


def _guid(identifier: dict) -> str:
    return identifier["guid"].casefold()


# --- Classifications -------------------------------------------------------------------------------


class Classifications:
    """The classification systems of the project, loaded as far as needed."""

    def __init__(self, core: Any) -> None:
        self.core = core
        self.systems = core.post_command("API.GetAllClassificationSystems")["classificationSystems"]
        self._items: dict[str, list[dict]] = {}
        self._names: dict[str, dict[str, str]] = {}

    def items(self, system: dict) -> list[dict]:
        key = _guid(system["classificationSystemId"])
        if key not in self._items:
            request = {"classificationSystemId": system["classificationSystemId"]}
            answer = self.core.post_command("API.GetAllClassificationsInSystem", request)
            self._items[key] = list(_flatten(answer["classificationItems"]))
        return self._items[key]

    def system(self, name: str) -> dict:
        wanted = name.strip().casefold()
        full = [item for item in self.systems if wanted == f"{item['name']} {item.get('version', '')}".strip().casefold()]
        found = full or [item for item in self.systems if wanted == item["name"].casefold()]
        if len(found) != 1:
            known = ", ".join(f"{item['name']} {item.get('version', '')}".strip() for item in self.systems) or "none"
            raise ToolError(f"{'Several' if found else 'No'} classification systems are named '{name}'. Systems: {known}.")
        return found[0]

    def item(self, system: dict, name: str) -> dict:
        wanted = name.strip().casefold()
        items = self.items(system)
        found = [item for item in items if wanted in (item["id"].casefold(), label(item).casefold())]
        found = found or [item for item in items if wanted == item.get("name", "").casefold()]
        if len(found) == 1:
            return found[0]
        if found:
            raise ToolError(f"Several classes are named '{name}': {', '.join(map(label, found[:10]))}.")
        raise ToolError(f"'{system['name']}' has no class '{name}'.{_similar(wanted, map(label, items))}")

    def names_below(self, name: str) -> set[tuple[str, str]]:
        """The system and label of every class with this name, and of all classes below it."""
        wanted = name.strip().casefold()
        found = [
            (system, item) for system in self.systems for item in self.items(system)
            if wanted in (item["id"].casefold(), label(item).casefold(), item.get("name", "").casefold())
        ]
        if not found:
            known = (label(item) for system in self.systems for item in self.items(system))
            raise ToolError(f"There is no class '{name}'.{_similar(wanted, known)}")
        return {(system["name"], label(below)) for system, item in found for below in _flatten([item])}

    def read(self, element: dict) -> dict[str, str | None]:
        """The class of the element in each system, by name; None where it is unclassified."""
        return self.read_all([element])[0]

    def read_all(self, elements: list[dict]) -> list[dict[str, str | None]]:
        if not self.systems:
            return [{} for _ in elements]
        answer = self.core.post_tapir_command("GetClassificationsOfElements", {
            "elements": elements,
            "classificationSystemIds": [{"classificationSystemId": item["classificationSystemId"]} for item in self.systems],
        })
        return [self._chosen(entry) for entry in answer["elementClassifications"]]

    def _chosen(self, entry: dict) -> dict[str, str | None]:
        chosen = {}
        for item in _check(entry, "Could not read the classifications").get("classificationIds", []):
            item = item.get("classificationId", item)
            if item.get("classificationItemId"):
                chosen[_guid(item["classificationSystemId"])] = _guid(item["classificationItemId"])
        result: dict[str, str | None] = {}
        for system in self.systems:
            guid = chosen.get(_guid(system["classificationSystemId"]))
            result[system["name"]] = self._labels(system).get(guid) if guid else None
        return result

    def _labels(self, system: dict) -> dict[str, str]:
        key = _guid(system["classificationSystemId"])
        if key not in self._names:
            self._names[key] = {_guid(item["classificationItemId"]): label(item) for item in self.items(system)}
        return self._names[key]

    @staticmethod
    def change(element: dict, system: dict, item: dict | None) -> dict:
        identifier = {"classificationSystemId": system["classificationSystemId"]}
        if item:
            identifier["classificationItemId"] = item["classificationItemId"]
        return {**element, "classificationId": identifier}

    def write(self, element: dict, system: dict, item: dict | None) -> None:
        request = {"elementClassifications": [self.change(element, system, item)]}
        for result in self.core.post_tapir_command("SetClassificationsOfElements", request)["executionResults"]:
            _check(result, "Archicad refused the classification")


def label(item: dict) -> str:
    return f"{item['id']} {item.get('name', '')}".strip()


def _similar(wanted: str, labels: Iterable[str]) -> str:
    known = {text.casefold(): text for text in labels}
    close = [key for key in known if wanted in key] + difflib.get_close_matches(wanted, known, 5, 0.6)
    found = [known[key] for key in dict.fromkeys(close)]
    return f" Similar: {', '.join(found[:10])}." if found else ""


def _flatten(items: list[dict]) -> Iterator[dict]:
    for item in items:
        item = item.get("classificationItem", item)
        yield item
        yield from _flatten(item.get("children") or [])


# --- Properties ------------------------------------------------------------------------------------


class Properties:
    """The properties an element has, found by name."""

    def __init__(self, core: Any) -> None:
        self.core = core
        answer = core.post_tapir_command("GetAllProperties", {"includeAvailability": False})
        self.definitions = {_guid(item["propertyId"]): item for item in answer["properties"]}

    def available(self, element: dict) -> list[dict]:
        """Everything that can be edited, and what the project defines itself."""
        answer = self.core.post_command("API.GetAllPropertyIdsOfElements", {"elements": [element]})
        [entry] = answer["propertyIdsOfElements"]
        entry = _check(entry, "Could not read the properties")
        identifiers = entry.get("propertyIdsOfElement", entry).get("propertyIds", [])
        found = [self.definitions.get(_guid(item["propertyId"])) for item in identifiers]
        return [item for item in found if item and (item["propertyType"] == "Custom" or item.get("propertyIsEditable"))]

    def named(self, name: str) -> list[dict]:
        """The properties with this name or group/name, calculated ones included; the project's own come first."""
        wanted = name.strip().casefold()
        known = list(self.definitions.values())
        found = [item for item in known if full_name(item).casefold() == wanted]
        found = found or [item for item in known if item["propertyName"].casefold() == wanted]
        own = [item for item in found if item["propertyType"] == "Custom"]
        if len(own) > 1:
            raise ToolError(f"Several properties are named '{name}': {', '.join(map(full_name, own[:10]))}. Give group/name.")
        if not found:
            similar = dict.fromkeys(full_name(item) for item in known if wanted in item["propertyName"].casefold())
            hint = f" Similar: {', '.join(list(similar)[:10])}." if similar else ""
            raise ToolError(f"There is no setting or property '{name}'.{hint}")
        return own + [item for item in found if item not in own]

    def built_in(self, name: str) -> dict:
        """A property by Archicad's own name for it."""
        request = {"properties": [{"type": "BuiltIn", "nonLocalizedName": name}]}
        [found] = self.core.post_command("API.GetPropertyIds", request)["properties"]
        definition = self.definitions.get(_guid(found["propertyId"])) if found.get("propertyId") else None
        if definition is None:
            raise ToolError(f"This version of Archicad has no property '{name}'.")
        return definition

    def read(self, element: dict, definitions: list[dict]) -> dict[str, str | None]:
        return self.read_all([element], definitions)[0]

    def read_all(self, elements: list[dict], definitions: list[dict], exact: bool = False) -> list[dict[str, str | None]]:
        """The values of each element as text, or with exact as plain numbers in metres and degrees."""
        if not definitions:
            return [{} for _ in elements]
        request = {"elements": elements, "properties": [{"propertyId": item["propertyId"]} for item in definitions]}
        if exact:
            request["useSIUnits"] = True
        result = []
        for entry in self.core.post_tapir_command("GetPropertyValuesOfElements", request)["propertyValuesForElements"]:
            values: dict[str, str | None] = {}
            for item, value in zip(definitions, _check(entry, "Could not read the properties")["propertyValues"], strict=True):
                text = None if value.get("error") else value.get("propertyValue", {}).get("value")
                if values.get(full_name(item)) is None:
                    values[full_name(item)] = text
            result.append(values)
        return result

    def write(self, element: dict, values: list[tuple[dict, str | None]]) -> None:
        changes = [self.change(element, definition, value) for definition, value in values]
        answer = self.core.post_tapir_command("SetPropertyValuesOfElements", {"elementPropertyValues": changes})
        for (definition, _), result in zip(values, answer["executionResults"], strict=True):
            _check(result, f"Archicad refused the property '{full_name(definition)}'")

    @staticmethod
    def change(element: dict, definition: dict, value: str | None) -> dict:
        change = {**element, "propertyId": definition["propertyId"]}
        # None gives the element the default value of the property back.
        return {**change, "valueStatus": "Default"} if value is None else {**change, "propertyValue": {"value": value}}


class ToolDefaults:
    """Built-in properties of tool defaults, by Archicad's own names, which are the same in every language."""

    def __init__(self, core: Any) -> None:
        self.core = core

    def _identifiers(self, names: tuple[str, ...]) -> list[dict | None]:
        request = {"properties": [{"type": "BuiltIn", "nonLocalizedName": name} for name in names]}
        found = self.core.post_command("API.GetPropertyIds", request)["properties"]
        return [{"propertyId": item["propertyId"]} if item.get("propertyId") else None for item in found]

    def read(self, kind: str, *names: str) -> list[str | None]:
        """The values, with None for a property this tool or version does not have."""
        identifiers = self._identifiers(names)
        known = [item for item in identifiers if item]
        if not known:
            return [None] * len(names)
        request = {"elementType": kind, "properties": known}
        values = iter(self.core.post_tapir_command("GetPropertyValuesOfElementDefaults", request)["propertyValues"])
        return [(next(values).get("propertyValue") or {}).get("value") if item else None for item in identifiers]

    def write(self, kind: str, name: str, value: str) -> None:
        [identifier] = self._identifiers((name,))
        change = {"elementType": kind, **(identifier or {}), "propertyValue": {"value": value}}
        answer = self.core.post_tapir_command("SetPropertyValuesOfElementDefaults", {"elementDefaultPropertyValues": [change]})
        _check(answer["executionResults"][0], "refused")

    def element_id(self, element: dict) -> str | None:
        """The ID of a placed element."""
        request = {"elements": [element], "properties": self._identifiers(("General_ElementID",))}
        if request["properties"] == [None]:
            return None
        [entry] = self.core.post_tapir_command("GetPropertyValuesOfElements", request)["propertyValuesForElements"]
        return (entry.get("propertyValues", [{}])[0].get("propertyValue") or {}).get("value")


def full_name(definition: dict) -> str:
    return f"{definition['propertyGroupName']}/{definition['propertyName']}"


def choices(definition: dict) -> list[str]:
    return [item.get("enumValue", item)["displayValue"] for item in definition.get("possibleEnumValues") or []]


def find_property(definitions: list[dict], name: str) -> dict:
    wanted = name.strip().casefold()
    found = [item for item in definitions if full_name(item).casefold() == wanted]
    found = found or [item for item in definitions if item["propertyName"].casefold() == wanted]
    if all(item["propertyType"] != "Custom" for item in found):
        # Archicad shows one built-in property in several groups, such as the Element ID.
        found = found[:1]
    if len(found) == 1:
        definition = found[0]
        if definition.get("isExpressionBased") or definition.get("propertyIsEditable") is False:
            raise ToolError(f"The property '{full_name(definition)}' is calculated by Archicad and cannot be set.")
        return definition
    if found:
        raise ToolError(f"Several properties are named '{name}': {', '.join(map(full_name, found[:10]))}. Give group/name.")
    similar = [full_name(item) for item in definitions if wanted in item["propertyName"].casefold()][:10]
    hint = f" Similar: {', '.join(similar)}." if similar else ""
    raise ToolError(
        f"There is no property '{name}' for this element.{hint} Which properties it has depends on its classification."
    )


def property_text(definition: dict, value: Any) -> str | None:
    """The text Archicad expects for a value, after checking it against the choices of an option set."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, list):
        return "; ".join(str(property_text(definition, item)) for item in value)
    text = str(value)
    if options := choices(definition):
        for option in options:
            if option.casefold() == text.strip().casefold():
                return option
        raise ToolError(f"'{text}' is not a choice of '{full_name(definition)}'. Choices: {', '.join(options)}.")
    return text


def same_text(wanted: str | None, actual: str | None) -> bool:
    """Archicad returns numbers with the project's decimals and units, such as 2.50 for 2.5."""
    if wanted is None or wanted == actual:
        return True
    if actual is None:
        return False
    if wanted.strip().casefold() == actual.strip().casefold():
        return True
    first, second = _number(wanted), _number(actual)
    # A few decimals are lost in the text, so only a clear difference counts.
    return first is not None and second is not None and abs(first - second) <= max(0.006, abs(first) * 1e-3)


def _number(text: str) -> float | None:
    match = re.match(r"\s*(-?\d+(?:[.,]\d+)?)", text)
    return float(match[1].replace(",", ".")) if match else None
