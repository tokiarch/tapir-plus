"""Names of attributes, layers and stories in place of the identifiers and numbers Archicad works with."""

import difflib
import re
import uuid
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

# What an identifier in a setting refers to, by the name of the setting. The first match counts.
KINDS = (
    ("composite", "Composite"), ("profile", "Profile"), ("buildingmaterial", "BuildingMaterial"), ("category", "ZoneCategory"),
    ("line", "Line"), ("fill", "Fill"), ("surface", "Surface"), ("material", "Surface"),
)


def attribute_kind(setting: str) -> str | None:
    return next((kind for part, kind in KINDS if part in setting.casefold()), None)


class Names:
    """Looks names up in the open project, each list only once."""

    def __init__(self, core: Any) -> None:
        self.core = core
        self._attributes: dict[str, list[dict]] = {}
        self._stories: list[dict] | None = None

    def attributes(self, kind: str) -> list[dict]:
        if kind not in self._attributes:
            answer = self.core.post_tapir_command("GetAttributesByType", {"attributeType": kind})
            self._attributes[kind] = answer["attributes"]
        return self._attributes[kind]

    def attribute(self, kind: str, name: str) -> dict:
        return _pick(self.attributes(kind), name, _spaced(kind))

    def name_of(self, kind: str, guid: str) -> str | None:
        found = (item["name"] for item in self.attributes(kind) if item["attributeId"]["guid"].casefold() == guid.casefold())
        return next(found, None)

    def layer(self, index: int) -> str | None:
        return next((item["name"] for item in self.attributes("Layer") if item["index"] == index), None)

    def stories(self) -> list[dict]:
        if self._stories is None:
            self._stories = self.core.post_tapir_command("GetStories")["stories"]
        return self._stories

    def story(self, wanted: str | int) -> dict:
        """A story by its name or its number."""
        text = str(wanted).strip()
        if re.fullmatch(r"-?\d+", text) and (found := [item for item in self.stories() if item["index"] == int(text)]):
            return found[0]
        return _pick(self.stories(), text, "story")

    def story_name(self, index: int) -> str:
        return next((item["name"] for item in self.stories() if item["index"] == index), "") or f"Story {index}"

    # --- Settings ---

    def with_identifiers(self, value: Any, schema: dict, definitions: dict, setting: str = "") -> Any:
        """Replace attribute names in settings by the identifiers their schema asks for."""
        options = [schema, *(option for key in ("anyOf", "oneOf", "allOf") for option in schema.get(key) or [])]
        references = [option["$ref"].rsplit("/", 1)[-1] for option in options if "$ref" in option]
        if "AttributeId" in references:
            return self._identifier(value, setting)
        shapes = [definitions[name] for name in references] + options
        if isinstance(value, dict):
            fields = max((shape.get("properties") or {} for shape in shapes), key=lambda found: len(found.keys() & value.keys()))
            return {
                key: self.with_identifiers(item, fields.get(key, {}), definitions, setting if key == "attributeId" else key)
                for key, item in value.items()
            }
        if isinstance(value, list):
            items = next((shape["items"] for shape in shapes if isinstance(shape.get("items"), dict)), {})
            return [self.with_identifiers(item, items, definitions, setting) for item in value]
        return value

    def _identifier(self, value: Any, setting: str) -> Any:
        if not isinstance(value, str):
            return value
        try:
            return {"guid": str(uuid.UUID(value))}
        except ValueError:
            pass
        kind = attribute_kind(setting)
        if kind is None:
            raise ToolError(f"'{setting}' needs {{\"guid\": ...}}, because it is unclear what kind of attribute it takes.")
        return {"guid": self.attribute(kind, value)["attributeId"]["guid"]}

    def readable(self, value: Any, setting: str = "") -> Any:
        """The opposite: attribute identifiers in settings replaced by names."""
        if isinstance(value, list):
            return [self.readable(item, setting) for item in value]
        if not isinstance(value, dict):
            return value
        if value.keys() == {"guid"} and (kind := attribute_kind(setting)):
            return self.name_of(kind, value["guid"]) or value
        return {key: self.readable(item, setting if key == "attributeId" else key) for key, item in value.items()}


def _spaced(name: str) -> str:
    return re.sub(r"(?<!^)([A-Z])", r" \1", name).lower()


def _pick(items: list[dict], name: str, kind: str) -> dict:
    """The one item with this name. Upper and lower case only matter if the names differ in nothing else."""
    wanted = name.strip()
    found = [item for item in items if item["name"] == wanted]
    found = found or [item for item in items if item["name"].strip().casefold() == wanted.casefold()]
    if len(found) == 1:
        return found[0]
    if found:
        raise ToolError(f"Several items are named '{name}' ({kind}).")
    known = {item["name"].casefold(): item["name"] for item in items if item["name"]}
    similar = [known[key] for key in difflib.get_close_matches(wanted.casefold(), known, 5, 0.5)]
    similar += [text for key, text in known.items() if wanted.casefold() in key and text not in similar][:5]
    hint = f" Similar: {', '.join(similar)}." if similar else ""
    raise ToolError(f"The project has no {kind} '{name}'.{hint}")