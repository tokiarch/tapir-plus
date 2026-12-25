"""Finding and changing many elements, against the stand-in of the settings tests."""

import math
import uuid
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from test_settings import DOOR, ROOF_WINDOW, WINDOW, Project, attribute, change, check_request

from tapir_plus.bulk import ChangeElementsParameters, change_elements
from tapir_plus.finder import Condition, FindParameters, find_elements, fits
from tapir_plus.names import Names
from tapir_plus.settings import hint, split_settings, took_effect
from tapir_plus.tools import REDO, UNDO, LookParameters, _aimed, camera, main_group, undo


class Building(Project):
    """Six windows on two stories; undo steps are whole copies of the elements."""

    def __init__(self) -> None:
        super().__init__()
        self.history, self.future = [], []
        self.refused: set[str] = set()
        self.false_alarm = False  # Report a failure, but make the change.
        self.calculates = True
        self.guids = [self.add() for _ in range(6)]
        for index, guid in enumerate(self.guids):
            self.elements[guid].update(width=1 + index / 10, story=index % 2, **{"class": (WINDOW, ROOF_WINDOW, DOOR)[index % 3]})

    def post_tapir_command(self, command, params=None):
        import copy

        before = copy.deepcopy(self.elements)
        if command == "ExecuteAppCommand":  # Not in the server's list of commands.
            return self.on_ExecuteAppCommand(params)
        answer = super().post_tapir_command(command, params)
        if command.startswith(("Modify", "Set", "Change", "Create", "Delete")) and command not in ("SetArchicadVisibility", "ChangeWindow"):
            self.history.append(before)
            self.future.clear()
        items = next((value for value in (params or {}).values() if isinstance(value, list)), [])
        if command == "ModifyWindows" and self.refused:
            for item in items:
                if (guid := item["elementId"]["guid"]) in self.refused and not self.false_alarm:
                    self.elements[guid] = before[guid]
            return {"executionResults": [
                {"success": False, "error": {"message": "locked"}} if item["elementId"]["guid"] in self.refused else {"success": True}
                for item in items]}
        return answer

    def on_CreateHotspots(self, params):
        self.elements[guid := str(uuid.uuid4())] = {**self.elements[self.guids[0]], "kind": "Hotspot"}
        return {"elements": [{"elementId": {"guid": guid}}]}

    def on_GetDetailsOfElements(self, params):
        if missing := [item for item in params["elements"] if item["elementId"]["guid"] not in self.elements]:
            assert len(params["elements"]) == len(missing) == 1
            return {"detailsOfElements": [{"error": {"message": "not found"}}]}
        return super().on_GetDetailsOfElements(params)

    def on_GetProjectInfo(self, params):
        return {"projectPath": "House.pln", "isUntitled": False, "isTeamwork": False}

    def on_GetArchicadVisibility(self, params):
        return {"isVisible": True}

    def on_ExecuteAppCommand(self, params):
        source, target = {UNDO: (self.history, self.future), REDO: (self.future, self.history)}[params["appCommandId"]["commandId"]]
        if not source:
            return {"success": False, "error": {"message": "disabled"}}
        target.append(self.elements)
        self.elements = source.pop()
        return {"success": True}

    def on_GetQuantitiesOfElements(self, params):
        return {"quantitiesOfElements": [{"type": "Window", "quantities": {}, "composites": [
            {"buildingMaterialId": {"attributeId": {"guid": attribute("BuildingMaterial", index)}}, "volume": index, "projectedArea": 2}
            for index in (1, 2, 2)]} for _ in params["elements"]]}


@pytest.fixture
def building():
    return Building()


def find(building, **arguments):
    return find_elements(SimpleNamespace(core=building), FindParameters(**arguments))


def edit(building, match, **arguments):
    return change_elements(SimpleNamespace(core=building), ChangeElementsParameters(match=match, **arguments))


def numbers(building, answer):
    return [building.guids.index(item["guid"]) for item in answer["elements"]]


@pytest.mark.parametrize(("criteria", "expected"), [
    ({"types": ["windows"]}, [0, 1, 2, 3, 4, 5]),
    ({"types": ["Wall"]}, []),
    ({"stories": ["1. story"]}, [1, 3, 5]),
    ({"stories": [0], "where": [{"field": "width", "op": ">=", "value": 1.2}]}, [2, 4]),
    ({"layers": ["Wall*"]}, [0, 1, 2, 3, 4, 5]),
    ({"layers": ["Openings"]}, []),
    ({"classes": ["Window"]}, [0, 1, 3, 4]),
    ({"classes": ["Roof Window"]}, [1, 4]),
    ({"where": [{"field": "class", "value": "door"}]}, [2, 5]),
    ({"where": [{"field": "id", "op": "!=", "value": "1"}, {"field": "volume", "op": "<", "value": 2}]}, [1, 2, 3]),
    ({"where": [{"field": "Mortar thickness", "op": "empty"}], "selected": True}, [0]),
])
def test_criteria(building, criteria, expected):
    assert numbers(building, find(building, **criteria)) == expected


def test_elements_are_accepted_as_guid_or_identifier(building):
    guid = building.guids[0]
    for form in (guid, {"elementId": {"guid": guid}}):
        assert numbers(building, find(building, elements=[form])) == [0]
        assert str(LookParameters(elements=[form]).elements[0].model_dump(mode="json", by_alias=True)["elementId"]["guid"]) == guid


def test_totals_groups_and_materials(building):
    answer = find(building, group_by=["story"], sum=["volume"], show=["width", "Mortar thickness"], limit=1, materials=True)
    assert answer["count"] == 6 and answer["notListed"] == 5
    assert answer["sums"] == {"volume": pytest.approx(1.5 * 7.5)}
    assert [(group["story"], group["count"]) for group in answer["groups"]] == [("Ground Floor", 3), ("1. Story", 3)]
    assert answer["elements"][0] == {
        "guid": building.guids[0], "type": "Window", "id": "1", "story": "Ground Floor", "layer": "Walls", "width": 1.0,
        "Mortar thickness": None}
    assert answer["materials"] == [
        {"material": "Wool", "volume": 24, "area": 24, "elements": 6}, {"material": "Brick", "volume": 6, "area": 12, "elements": 6}]


@pytest.mark.parametrize(("actual", "op", "value", "expected"), [
    (0.3, "=", 0.30000001, True), (0.3, "<", 0.3, False), (0.3, "<=", 0.3, True), (0.3, ">=", 0.4, False), (0.3, ">", "0.2", True),
    ("SW - 01", "=", "sw*", True), ("a[1]", "=", "a[1]", True), ("abc", "contains", "B", True), (None, "!=", "x", True),
    (None, "=", "x", False), ("", "empty", None, True), (True, "=", True, True), (True, "!=", "true", False), ("3", "=", 3.0, True),
])
def test_comparisons(actual, op, value, expected):
    assert fits(actual, Condition(field="x", op=op, value=value)) is expected


@pytest.mark.parametrize(("arguments", "message"), [
    ({"types": ["Wnidow"]}, "no element type"),
    ({"stories": ["Ground Flor"]}, "Similar: Ground Floor"),
    ({"layers": ["Wals"]}, "Similar: Walls"),
    ({"classes": ["Dor"]}, "Similar: Door"),
    ({"where": [{"field": "widht", "value": 1}]}, "no setting or property 'widht'"),
    ({"where": [{"field": "width", "value": "wide"}]}, "is a number"),
    ({"where": [{"field": "id", "op": ">", "value": 3}]}, "is text"),
    ({"sum": ["layer"]}, "cannot be added up"),
])
def test_mistakes_in_a_search_are_explained(building, arguments, message):
    with pytest.raises(ToolError, match=message):
        find(building, **arguments)


def test_many_elements_are_changed_in_few_commands(building):
    building.log.clear()
    answer = edit(
        building, {"classes": ["Door", "Roof Window"]}, settings={"width": 2, "layer": "openings", "story": "1. Story"},
        parameters={"Main Sash": "Side Hung"}, properties={"Fire Resistance Rating": "1 hour"},
    )
    assert answer["verified"] is True and answer["elements"] == 4 and answer["undoSteps"] == 4
    assert answer["changes"][0] == {
        "name": "width", "to": 2, "from": {"1.1": 1, "1.2": 1, "1.4": 1, "1.5": 1}, "elements": 4}
    assert building.log.count("ModifyWindows") == building.log.count("SetPropertyValuesOfElements") == 1
    for index, guid in enumerate(building.guids):
        item = building.elements[guid]
        assert (item["width"] == 2 and item["layer"] == 2 and item["story"] == 1) == (index % 3 != 0)


def test_class_brings_its_properties(building):
    answer = edit(building, {"classes": ["Window"]}, classifications={"Archicad Classification": "Door"},
                  properties={"Fire Resistance Rating": "30 minutes"})
    assert answer["verified"] is True
    assert find(building, classes=["Door"], where=[{"field": "Fire Resistance Rating", "value": "30 minutes"}])["count"] == 4


def test_dry_run_and_mistakes_leave_everything(building):
    import copy

    before = copy.deepcopy(building.elements)
    answer = edit(building, {"types": ["Window"]}, settings={"width": 2}, parameters={"Main Sash": "Side Hung"}, dry_run=True)
    assert [item["name"] for item in answer["changes"]] == ["width", "parameter Main Sash"]
    for match, arguments, message in (
        ({}, {"settings": {"width": 2}}, "match is empty"),
        ({"types": ["Wall"]}, {"settings": {"height": 2}}, "No element fits"),
        ({"types": ["Window"]}, {}, "Nothing to change"),
        ({"types": ["Window"]}, {"settings": {"width": 2}, "max_elements": 5}, "6 elements fit"),
        ({"types": ["Window"]}, {"settings": {"widht": 2}}, "Unknown setting"),
        ({"types": ["Window"]}, {"settings": {"layer": "Opening"}}, "Similar: Openings"),
        ({"types": ["Window"]}, {"settings": {"width": 2}, "parameters": {"Main Sash": "Slidng"}}, "Side Hung"),
        ({"types": ["Window"]}, {"properties": {"Volume": 2}}, "calculated"),
    ):
        with pytest.raises(ToolError, match=message):
            edit(building, match, **arguments)
    assert building.elements == before and not building.history


def test_refused_elements_are_reported(building):
    building.refused = {building.guids[1]}
    answer = edit(building, {"types": ["Window"]}, settings={"width": 2})
    assert answer["verified"] is False and answer["failed"] == [{"guid": building.guids[1], "error": "locked"}]
    assert "notKept" not in answer and find(building, where=[{"field": "width", "value": 2}])["count"] == 5


def test_false_alarms_are_recognized(building):
    building.refused, building.false_alarm = {building.guids[1]}, True
    assert edit(building, {"types": ["Window"]}, settings={"width": 2})["verified"] is True
    assert change(building, element=building.guids[1], settings={"width": 3})["verified"] is True
    building.false_alarm = False
    with pytest.raises(ToolError, match="locked"):
        change(building, element=building.guids[1], settings={"width": 4})


def test_every_segment_of_a_railing_counts():
    assert took_effect({"height": 1.1}, {"height": 1.1, "segments": [{"height": 1.1}, {"height": 1.1}]})
    assert not took_effect({"height": 1.1}, {"height": 1.1, "segments": [{"height": 1.1}, {"height": 1.0}]})
    assert not took_effect({"height": 1.1}, {})
    assert "longer landing edge" in hint("Stair", "flightWidth", 1.2, 0.9)["reason"]
    assert hint("Stair", "flightWidth", 0.8, 0.9) == hint("Wall", "height", 3, 2) == {}


def test_all_or_nothing_goes_back(building):
    import copy

    before = copy.deepcopy(building.elements)
    building.refused = {building.guids[1]}
    answer = edit(building, {"types": ["Window"]}, settings={"width": 2, "layer": "Openings"}, all_or_nothing=True)
    assert answer["undo"]["complete"] is True and building.elements == before


def test_undo_tells_what_it_did(building):
    edit(building, {"elements": building.guids[:2]}, settings={"width": 2})
    answer = undo(SimpleNamespace(core=building), 1, False)
    assert answer["steps"] == 1 and {item["guid"] for item in answer["changed"]["elements"]} == set(building.guids[:2])
    assert building.elements[building.guids[0]]["width"] == 1
    assert undo(SimpleNamespace(core=building), 1, True)["changed"]["count"] == 2
    building.history.clear()
    assert "nothing more to undo" in undo(SimpleNamespace(core=building), 3, False)["note"]


def test_layer_of_a_default_is_changed_by_name(building):
    assert change(building, tool="Window", settings={"layer": "Openings", "width": 3})["verified"] is True
    assert building.default["layer"] == 2


def test_attributes_are_given_and_read_by_name(building):
    names = Names(building)
    settings = {"buildingMaterialId": "brick", "contourLineTypeId": attribute("Line", 2), "layer": "Openings", "height": 3,
                "sideMaterial": {"overridden": False}}
    common, own = split_settings(names, "Wall", settings)
    assert common == {"layerIndex": 2}
    assert own["buildingMaterialId"] == {"guid": attribute("BuildingMaterial", 1)}
    assert names.readable(own) == {
        "buildingMaterialId": "Brick", "contourLineTypeId": "Dashed", "height": 3, "sideMaterial": {"overridden": False}}
    with pytest.raises(ToolError, match="Similar: Brick"):
        split_settings(names, "Wall", {"buildingMaterialId": "Bric"})


def test_main_building_is_framed():
    def box(x, y, size=2):
        return {"xMin": x, "xMax": x + size, "yMin": y, "yMax": y + size, "zMin": 0, "zMax": 3}

    house = [box(100 + 6 * x, 50 + 6 * y) for x in range(4) for y in range(3)]
    assert main_group(house) == house
    assert main_group([box(0, 0), *house, box(110, 55, 500), box(400, 50), box(402, 50)]) == house
    assert main_group([box(5, 5)]) == [box(5, 5)]


@pytest.mark.parametrize("before", [
    {"isPersp": True, "perspective": {"cameraPosition": {"x": 1, "y": 2, "z": 3}, "targetPosition": {"x": 0, "y": 0, "z": 0},
                                      "distance": 2, "azimuth": 10, "viewCone": 60, "rollAngle": 0, "isTwoPointPersp": False}},
    {"isPersp": False, "axonometric": {"projectionType": "Isometric", "azimuth": 225}},
])
def test_own_3d_view_is_put_back(before):
    sent = []

    class Core:
        def post_tapir_command(self, command, params=None):
            check_request(command, params)
            sent.append((command, params))
            return {
                "Get3DProjectionSettings": before, "GetAllElements": {"elements": [{"elementId": {"guid": str(uuid.uuid4())}}]},
                "Get3DWindowSettings": {"hSize": 1000, "vSize": 500, "zoomScaleX": 2.0, "zoomScaleY": 2.0, "zoomDispX": 1, "zoomDispY": 1},
                "Get3DBoundingBoxes": {"boundingBoxes3D": [
                    {"boundingBox3D": {"xMin": 0, "xMax": 1, "yMin": 0, "yMax": 1, "zMin": 0, "zMax": 1}}]},
            }.get(command, {"success": True})

    warnings = []
    with _aimed(Core(), LookParameters(), [], warnings):
        aimed = next(params["perspective"] for command, params in sent if command == "Set3DProjectionSettings")
        assert aimed["azimuth"] == (10 if before["isPersp"] else 225)
        sent.clear()
    assert warnings == []
    assert sent[0][1] == ({"perspective": before["perspective"]} if before["isPersp"] else {"axonometry": before["axonometric"]})
    assert sent[1][1] == {"zoomScaleX": 2.0, "zoomScaleY": 2.0, "zoomDispX": 1, "zoomDispY": 1}


@pytest.mark.parametrize("azimuth", [0, 45, 270])
@pytest.mark.parametrize("height", [-30, 0, 25, 89])
def test_camera_sees_the_whole_box(azimuth, height):
    box = {"xMin": 10, "xMax": 50, "yMin": -5, "yMax": 5, "zMin": 0, "zMax": 12}
    view = camera(box, azimuth, height, 0.5)
    eye, target = ([view[key][axis] for axis in "xyz"] for key in ("cameraPosition", "targetPosition"))
    forward = [b - a for a, b in zip(eye, target)]
    length = math.hypot(*forward)
    forward = [value / length for value in forward]
    right = [forward[1], -forward[0], 0]
    right = [value / math.hypot(*right) for value in right]
    up = [right[1] * forward[2] - right[2] * forward[1], right[2] * forward[0] - right[0] * forward[2],
          right[0] * forward[1] - right[1] * forward[0]]
    limit = math.tan(math.radians(view["viewCone"] / 2))
    for x in (10, 50):
        for y in (-5, 5):
            for z in (0, 12):
                ray = [a - b for a, b in zip((x, y, z), eye)]
                depth, across, above = (sum(a * b for a, b in zip(ray, axis)) for axis in (forward, right, up))
                assert depth > 0 and abs(across) <= depth * limit and abs(above) <= depth * limit * 0.5
