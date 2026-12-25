"""Tests that never contact Archicad, so they can run beside the others."""

from tapir_plus.runner import is_read_only
from tapir_plus.signatures import describe_schema, unknown_keys
from tapir_plus.tools import Checkpoint


def test_tools_are_listed(server):
    found = {tool.name for tool in server.run(server.session.list_tools()).tools}
    assert "archicad_run_script" in server.started.instructions
    assert found == {
        "archicad_answer_dialog", "archicad_call_tool", "archicad_close", "archicad_start",
        "archicad_change_settings", "archicad_find", "archicad_change_elements", "archicad_undo", "archicad_describe", "archicad_get_command_schema", "archicad_get_job", "archicad_get_settings",
        "archicad_list_commands", "archicad_look", "archicad_overview", "archicad_run_script",
        "discovery_list_active_archicads",
    }


def test_describe_is_much_shorter_than_the_schema(server):
    name = "attributes_create_graphic_override_rules"
    full, short, walls, bad = server.call(
        ("archicad_get_command_schema", {"command_name": name}),
        ("archicad_describe", {"commands": [name]}),
        ("archicad_describe", {"commands": ["elements_create_walls", "project_get_stories"]}),
        ("archicad_describe", {"commands": ["nope"]}),
    )
    assert len(short.content[0].text) < len(full.content[0].text) / 8
    assert "wallsData: WallData[]" in walls.content[0].text
    assert "## project_get_stories" in walls.content[0].text and "params: none" in walls.content[0].text
    assert bad.is_error


class History:
    """An undo history that works like Archicad's, with a limited length."""

    def __init__(self, length=100):
        self.state, self.steps, self.length = frozenset(), [], length
        self.project, self.visible, self.shown = "a.pln", False, []

    def set(self, state):
        self.steps = [*self.steps, self.state][-self.length:]
        self.state = frozenset(state)

    def post_tapir_command(self, command, params=None):
        match command:
            case "GetProjectInfo":
                return {"projectPath": self.project, "isUntitled": False}
            case "CreateHotspots":
                self.set({*self.state, "checkpoint"})
                return {"elements": [{"elementId": {"guid": "checkpoint"}}]}
            case "DeleteElements":
                self.set(self.state - {"checkpoint"})
            case "GetArchicadVisibility":
                return {"isVisible": self.visible}
            case "SetArchicadVisibility":
                self.visible = params["isVisible"]
                self.shown.append(self.visible)
            case "GetDetailsOfElements":
                return {"detailsOfElements": [{"type": "Hotspot"} if "checkpoint" in self.state else {"error": {}}]}
            case "ExecuteAppCommand":
                if not self.steps or not self.visible:
                    return {"success": False, "error": {"message": "not enabled"}}
                self.state = self.steps.pop()
        return {"success": True}


def test_checkpoint_undoes_exactly_what_came_after_it():
    archicad = History()
    archicad.set({"wall"})
    checkpoint = Checkpoint(archicad)
    archicad.set({"wall", "slab"})
    archicad.set({"slab"})
    result = checkpoint.restore()
    assert result["complete"] is True and result["steps"] == 2
    assert archicad.state == {"wall"} and len(archicad.steps) == 1
    assert archicad.shown == [True, False]


def test_checkpoint_admits_when_it_cannot_undo_everything(monkeypatch):
    monkeypatch.setattr("tapir_plus.tools.time.sleep", lambda seconds: None)
    archicad = History(length=5)
    checkpoint = Checkpoint(archicad)
    for number in range(8):
        archicad.set({number})
    result = checkpoint.restore()
    assert result["complete"] is False and "Check the project" in result["note"]


def test_checkpoint_leaves_another_project_alone():
    archicad = History()
    checkpoint = Checkpoint(archicad)
    archicad.project = "b.pln"
    archicad.set({"work of the user"})
    assert checkpoint.restore()["complete"] is False
    assert archicad.state == {"work of the user"}


def test_signature_lists_types_that_do_not_fit():
    schema = {
        "$defs": {
            "A": {"properties": {"b": {"$ref": "#/$defs/B"}}, "required": ["b"]},
            "B": {"properties": {"n": {"anyOf": [{"type": "number"}, {"type": "null"}], "description": "Size."}}},
        },
        "properties": {"params": {"$ref": "#/$defs/A"}},
    }
    assert describe_schema(schema) == "params: A\nA = {\n  b: B\n}\nB = {\n  n?: number  # Size.\n}"
    assert describe_schema(schema, max_chars=1).endswith("(not shown, request with expand: B)")
    assert describe_schema(schema, ["B"]).startswith("B = {")


def test_only_reading_commands_count_as_read_only():
    from tapir_archicad_mcp.tools.tool_registry import TOOL_DISCOVERY_CATALOG

    import tapir_plus.settings  # noqa: F401

    changing = ("Set", "Create", "Delete", "Modify", "Change", "Move", "Execute", "Save", "Import", "Export", "IFC")
    for name, tool in TOOL_DISCOVERY_CATALOG.items():
        if tool["title"].replace("API.", "").startswith(changing):
            assert not is_read_only(tool["title"]), name
    assert is_read_only("GetStories") and is_read_only("API.GetProductInfo")
    assert not is_read_only("RunScript") and not is_read_only("menu_1311")
    assert not is_read_only("InspectSettings")


def test_unknown_keys_are_found_at_any_depth():
    schema = {
        "$defs": {"P": {"properties": {"walls": {"type": "array", "items": {"$ref": "#/$defs/W"}}}},
                  "W": {"anyOf": [{"properties": {"a": {}}}, {"properties": {"b": {}, "c": {}}}]}},
        "properties": {"params": {"$ref": "#/$defs/P"}},
    }
    assert unknown_keys(schema, {"params": {"walls": [{"a": 1}, {"b": 1, "c": 2}]}}) == []
    assert unknown_keys(schema, {"params": {"walls": [{"a": 1, "x": 1}], "y": 1}}) == ["params.walls[0].x", "params.y"]
