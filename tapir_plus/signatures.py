"""Render JSON schemas as short, readable type signatures."""

import re
from collections import deque
from typing import Any

MAX_CHARS = 14_000
MAX_DESCRIPTION = 160
MAX_ENUM_VALUES = 40


def describe_schema(schema: dict[str, Any], expand: list[str] | None = None, max_chars: int = MAX_CHARS) -> str:
    """Describe a command's params and the types they use, nearest types first.

    Types that do not fit within max_chars are listed by name, to be requested through expand.
    """
    definitions = schema.get("$defs", {})
    params = schema.get("properties", {}).get("params")

    if expand:
        unknown = [name for name in expand if name not in definitions]
        if unknown:
            raise ValueError(f"Unknown type(s): {', '.join(unknown)}. Known: {', '.join(sorted(definitions)) or 'none'}")
        lines: list[str] = []
        queue = deque(expand)
    elif params is None:
        return "params: none"
    else:
        found: list[str] = []
        lines = [f"params: {_type(params, found)}"]
        queue = deque(found)

    seen: set[str] = set()
    omitted: list[str] = []
    size = sum(map(len, lines))
    while queue:
        name = queue.popleft()
        if name in seen or name not in definitions:
            continue
        seen.add(name)
        found = []
        text = _definition(name, definitions[name], found)
        queue.extend(found)
        # The first definition is always shown, however long it is.
        if len(lines) > 1 and size + len(text) > max_chars:
            omitted.append(name)
            continue
        lines.append(text)
        size += len(text)
    if omitted:
        lines.append(f"(not shown, request with expand: {', '.join(omitted)})")
    return "\n".join(lines)


def unknown_keys(schema: dict[str, Any], arguments: dict[str, Any]) -> list[str]:
    """Find argument names the schema does not have; the command models drop them without an error."""
    return _unknown(schema, arguments, schema.get("$defs", {}), "")


def _unknown(schema: dict, value: Any, definitions: dict, path: str) -> list[str]:
    if ref := schema.get("$ref"):
        return _unknown(definitions.get(ref.rsplit("/", 1)[-1], {}), value, definitions, path)
    if options := schema.get("anyOf") or schema.get("oneOf"):
        # The alternative that fits best is the one the caller meant.
        return min((_unknown(option, value, definitions, path) for option in options), key=len)
    if isinstance(value, list):
        items = schema.get("items", {})
        return [key for index, item in enumerate(value) for key in _unknown(items, item, definitions, f"{path}[{index}]")]
    properties = schema.get("properties")
    if not isinstance(value, dict) or not properties or schema.get("additionalProperties"):
        return []
    found = []
    for key, item in value.items():
        place = f"{path}.{key}" if path else key
        found += _unknown(properties[key], item, definitions, place) if key in properties else [place]
    return found


def _definition(name: str, schema: dict, found: list[str]) -> str:
    note = _note(schema)
    if "enum" in schema:
        return f"{name} = {_enum(schema)}{note}"
    if "properties" not in schema:
        return f"{name} = {_type(schema, found)}{note}"
    required = set(schema.get("required", ()))
    fields = [
        f"  {key}{'' if key in required else '?'}: {_type(value, found)}{_note(value)}"
        for key, value in schema["properties"].items()
    ]
    return "\n".join([f"{name} = {{{note}", *fields, "}"])


def _type(schema: dict, found: list[str]) -> str:
    if ref := schema.get("$ref"):
        name = ref.rsplit("/", 1)[-1]
        found.append(name)
        return name
    for key in ("anyOf", "oneOf", "allOf"):
        if options := schema.get(key):
            # Optional fields already carry a "?".
            kinds = [_type(option, found) for option in options if option.get("type") != "null"]
            return (" & " if key == "allOf" else " | ").join(dict.fromkeys(kinds)) or "null"
    if "enum" in schema:
        return _enum(schema)
    if "const" in schema:
        return repr(schema["const"])
    kind = schema.get("type", "any")
    if kind == "array":
        item = _type(schema.get("items", {}), found)
        text = f"({item})[]" if " " in item else f"{item}[]"
        low, high = schema.get("minItems"), schema.get("maxItems")
        return f"{text}<{low or 0}..{'' if high is None else high}>" if low or high else text
    if kind == "object" and schema.get("properties"):
        required = set(schema.get("required", ()))
        inner = ", ".join(
            f"{key}{'' if key in required else '?'}: {_type(value, found)}"
            for key, value in schema["properties"].items()
        )
        return f"{{{inner}}}"
    return str(schema.get("format") or kind)


def _enum(schema: dict) -> str:
    values = schema["enum"]
    text = " | ".join(repr(value) for value in values[:MAX_ENUM_VALUES])
    return text if len(values) <= MAX_ENUM_VALUES else f"{text} | ...{len(values) - MAX_ENUM_VALUES} more"


def _note(schema: dict) -> str:
    text = re.sub(r"\s+", " ", schema.get("description") or "").strip()
    limits = [f"{word} {schema[key]}" for key, word in (("minimum", "min"), ("maximum", "max")) if key in schema]
    text = "; ".join([*limits, *([shorten(text, MAX_DESCRIPTION)] if text else [])])
    return f"  # {text}" if text else ""


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."
