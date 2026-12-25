"""Settings dialogs, against a stand-in that keeps tool defaults, elements and favorites like Archicad does."""

import copy
import inspect
import uuid
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from tapir_archicad_mcp.tools.tool_registry import TOOL_DISCOVERY_CATALOG, get_tool_entry, get_tool_input_schema

from tapir_plus.settings import ATTEMPTS, _apply_to_tool, _check_thickness, ChangeParameters, InspectParameters, SampleSite, Tool, change_settings, inspect_settings
from tapir_plus.signatures import unknown_keys

NAMES = {tool["title"]: name for name, tool in TOOL_DISCOVERY_CATALOG.items()}


def check_request(command, params):
    """Fail on a request that does not fit Tapir's own definition of the command."""
    arguments = {"port": 19723, **({"params": params} if params is not None else {})}
    assert unknown_keys(get_tool_input_schema(NAMES[command]), arguments) == []
    get_tool_entry(NAMES[command]).arguments_model.model_validate(arguments)

SASH = {
    "name": "gs_opening_type", "displayName": "Main Sash", "index": 5, "type": "Integer", "value": 1,
    "valueDescription": "Fixed", "isLocked": False, "flags": ["Hidden"], "canHaveCustomValue": False,
    "possibleValues": [{"value": 1, "description": "Fixed"}, {"value": 2, "description": "Side Hung"}],
}
DETAIL = {
    "name": "gs_detlevel_3D", "displayName": "3D Detail Level", "index": 6, "type": "String", "value": "by MVO",
    "isLocked": False, "flags": [], "canHaveCustomValue": False, "possibleValues": ["by MVO", "Detailed", "Off"],
}
FRAME = {
    "name": "gs_frame_width", "displayName": "Frame Width", "index": 7, "type": "Length", "value": 0.06,
    "isLocked": False, "flags": [],
}

SYSTEM, WINDOW, ROOF_WINDOW, DOOR = ({"guid": str(uuid.UUID(int=number))} for number in range(1, 5))


def definition(number, group, name, **more):
    return {"propertyId": {"guid": str(uuid.UUID(int=number))}, "propertyType": "Custom", "propertyGroupName": group,
            "propertyName": name, "propertyIsEditable": True, "isExpressionBased": False, **more}


DATABASES = {"FloorPlan": {"guid": str(uuid.UUID(int=21))}, "3DModel": {"guid": str(uuid.UUID(int=22))}}
RATING = definition(11, "Fire", "Fire Resistance Rating", possibleEnumValues=[
    {"enumValue": {"displayValue": text}} for text in ("30 minutes", "1 hour")])
LENGTH = definition(12, "Brick", "Mortar thickness")
ELEMENT_ID = definition(14, "General", "Element ID", propertyType="StaticBuiltIn")
SAME_ID = definition(15, "Categories", "Element ID", propertyType="StaticBuiltIn")
VOLUME = definition(13, "Geometry", "Volume", isExpressionBased=True, propertyValueType="Real")


def attribute(kind, index):
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"{kind}{index}"))


# Archicad's own commands, which the Tapir add-on does not answer.
OFFICIAL = {
    f"API.{tool['title']}" for name, tool in TOOL_DISCOVERY_CATALOG.items()
    if "post_command(" in inspect.getsource(get_tool_entry(name).callable)
}


class Project:
    """Answers the commands the settings tools use."""

    def __init__(self, window="FloorPlan") -> None:
        self.window = window
        self.default = {"libPart": {"name": "Window 26"}, "width": 0.9, "height": 1.5, "sillHeight": 1.0, "centerOffset": 0,
                        "parameters": copy.deepcopy([SASH, DETAIL, FRAME])}
        self.elements: dict[str, dict] = {}
        self.favorites: dict[str, dict] = {}
        self.log: list[str] = []
        self.ignored: set[str] = set()  # Parameters the library part's own script sets back.
        self.fail: str | None = None
        self.calculates = False  # Whether calculated properties have a value.
        self.ids = {"Wall": 1, "Window": 1}

    def add(self, kind="Window") -> str:
        guid = str(uuid.uuid4())
        self.elements[guid] = {"kind": kind, "layer": 1, "story": 0, **copy.deepcopy(self.default), "id": self.ids[kind]}
        self.ids[kind] += 1
        return guid

    def post_command(self, command, params=None):
        assert command in OFFICIAL
        return getattr(self, f"on_{command.removeprefix('API.')}")(params)

    def post_tapir_command(self, command, params=None):
        assert f"API.{command}" not in OFFICIAL, "Tapir does not have this command, Archicad itself does"
        self.log.append(command)
        check_request(command, params)
        if command == self.fail:
            return {"executionResults": [{"success": False, "error": {"code": 1, "message": "refused here"}}]}
        return getattr(self, f"on_{command}")(params) or {"executionResults": [{"success": True}]}

    def on_GetCurrentWindowType(self, params):
        return {"currentWindowType": self.window, "databaseId": DATABASES[self.window]}

    def on_ChangeWindow(self, params):
        # Like Archicad, which ignores the database of the 3D window but reports success.
        if "windowType" in params:
            self.window = params["windowType"]
        elif params["databaseId"] == DATABASES["FloorPlan"]:
            self.window = "FloorPlan"
        return {"success": True}

    def on_CreateWalls(self, params):
        return {"elements": [{"elementId": {"guid": self.add("Wall")}}]}

    def on_CreateWindows(self, params):
        [data] = params["windowsData"]
        assert self.elements[data["ownerWallId"]["guid"]]["kind"] == "Wall"
        guid = self.add()
        if part := data.get("libraryPartName"):
            self.elements[guid]["libPart"] = {"name": part}
        return {"elements": [{"elementId": {"guid": guid}}]}

    def on_GetGDLParametersOfElements(self, params):
        wanted = params.get("parameterNames")
        return {"gdlParametersOfElements": [
            {"parameters": [parameter for parameter in element["parameters"] if not wanted or parameter["name"] in wanted]}
            for element in self.chosen(params)]}

    def chosen(self, params, key="elements"):
        return [self.elements[item["elementId"]["guid"]] for item in params[key]]

    def on_GetDetailsOfElements(self, params):
        inner = ("kind", "parameters", "id", "layer", "story", "class", "properties", "marker")
        result = [{
            "type": element["kind"], "id": str(element["id"]), "layerIndex": element["layer"], "floorIndex": element["story"],
            "details": {key: value for key, value in element.items() if key not in inner},
        } for element in self.chosen(params)]
        fields = params.get("fields")
        return {"detailsOfElements": [{k: v for k, v in entry.items() if not fields or k in fields} for entry in result]}

    def on_SetDetailsOfElements(self, params):
        for item, element in zip(params["elementsWithDetails"], self.chosen(params, "elementsWithDetails")):
            element.update({{"layerIndex": "layer", "floorIndex": "story"}[k]: v for k, v in item["details"].items()})

    def on_GetAttributesByType(self, params):
        names = {"Layer": ["Walls", "Openings"], "Line": ["Solid", "Dashed"], "BuildingMaterial": ["Brick", "Wool"]}
        return {"attributes": [
            {"attributeId": {"guid": attribute(params["attributeType"], index)}, "index": index, "name": name}
            for index, name in enumerate(names.get(params["attributeType"], []), 1)]}

    def on_GetStories(self, params):
        return {"firstStory": 0, "lastStory": 1, "actStory": 0, "stories": [
            {"index": index, "name": name, "level": 3.0 * index} for index, name in enumerate(["Ground Floor", "1. Story"])]}

    def on_GetAllElements(self, params):
        return {"elements": [{"elementId": {"guid": guid}} for guid in self.elements]}

    def on_GetSelectedElements(self, params):
        return {"elements": [{"elementId": {"guid": guid}} for guid in list(self.elements)[:1]]}

    def on_GetMarkerParametersOfElements(self, params):
        [item] = params["elements"]
        marker = self.elements[item["elementId"]["guid"]].get("marker")
        return {"markerParametersOfElements": [copy.deepcopy(marker) if marker else {"error": {"message": "has no marker"}}]}

    def on_SetMarkerLibraryPartOfElements(self, params):
        [item] = params["elementsWithMarkerLibraryPart"]
        self.elements[item["elementId"]["guid"]]["marker"] = {
            "libPart": {"name": item["libraryPartName"]},
            "parameters": [{"name": "AC_TextPen_1", "displayName": "Text Pen", "type": "Pen", "value": 1, "flags": []}],
        }

    def on_SetMarkerParametersOfElements(self, params):
        [item] = params["elementsWithMarkerParameters"]
        [parameter] = self.elements[item["elementId"]["guid"]]["marker"]["parameters"]
        [change] = item["markerParameters"]
        assert change["name"] == parameter["name"]
        parameter["value"] = change["value"]

    def on_GetAllClassificationSystems(self, params):
        return {"classificationSystems": [{"classificationSystemId": SYSTEM, "name": "Archicad Classification", "version": "v 2.0"}]}

    def on_GetAllClassificationsInSystem(self, params):
        return {"classificationItems": [
            {"classificationItem": {"classificationItemId": WINDOW, "id": "Window", "name": "", "children": [
                {"classificationItem": {"classificationItemId": ROOF_WINDOW, "id": "Roof Window", "name": ""}}]}},
            {"classificationItem": {"classificationItemId": DOOR, "id": "Door", "name": ""}},
        ]}

    def on_GetClassificationsOfElements(self, params):
        return {"elementClassifications": [{"classificationIds": [
            {"classificationSystemId": SYSTEM, **({"classificationItemId": element["class"]} if element.get("class") else {})}
        ]} for element in self.chosen(params)]}

    def on_SetClassificationsOfElements(self, params):
        for item, element in zip(params["elementClassifications"], self.chosen(params, "elementClassifications")):
            element["class"] = item["classificationId"].get("classificationItemId")

    def on_GetAllProperties(self, params):
        return {"properties": copy.deepcopy([RATING, LENGTH, VOLUME, ELEMENT_ID, SAME_ID]), "propertyGroups": []}

    def on_GetAllPropertyIdsOfElements(self, params):
        [element] = self.chosen(params)
        # The rating belongs to doors and roof windows only, as properties depend on the classification.
        rated = element.get("class") in (DOOR, ROOF_WINDOW)
        found = [*([RATING] if rated else []), LENGTH, VOLUME, ELEMENT_ID, SAME_ID]
        return {"propertyIdsOfElements": [{"propertyIdsOfElement": {
            "propertyIds": [{"propertyId": definition["propertyId"]} for definition in found]}}]}

    def on_GetPropertyIds(self, params):
        known = {"General_ElementID": ELEMENT_ID, "General_NetVolume": VOLUME}
        return {"properties": [
            {"propertyId": known[item["nonLocalizedName"]]["propertyId"]} if item["nonLocalizedName"] in known
            else {"error": {"message": "unknown"}} for item in params["properties"]]}

    def on_GetPropertyValuesOfElementDefaults(self, params):
        assert params["properties"] == [{"propertyId": ELEMENT_ID["propertyId"]}]
        return {"propertyValues": [{"propertyValue": {"value": str(self.ids[params["elementType"]])}}]}

    def on_SetPropertyValuesOfElementDefaults(self, params):
        [item] = params["elementDefaultPropertyValues"]
        self.ids[item["elementType"]] = int(item["propertyValue"]["value"])

    def on_GetPropertyValuesOfElements(self, params):
        def value(element, guid):
            if guid == ELEMENT_ID["propertyId"]["guid"]:
                return str(element["id"])
            if guid == VOLUME["propertyId"]["guid"] and self.calculates:
                return str(element["width"] * element["height"])
            return element.get("properties", {}).get(guid, "<Undefined>")

        return {"propertyValuesForElements": [{"propertyValues": [
            {"propertyValue": {"value": value(element, item["propertyId"]["guid"])}} for item in params["properties"]
        ]} for element in self.chosen(params)]}

    def on_SetPropertyValuesOfElements(self, params):
        for item in params["elementPropertyValues"]:
            if item["propertyId"] == ELEMENT_ID["propertyId"]:
                self.elements[item["elementId"]["guid"]]["id"] = int(item["propertyValue"]["value"])
                continue
            values = self.elements[item["elementId"]["guid"]].setdefault("properties", {})
            text = "<Undefined>" if item.get("valueStatus") == "Default" else item["propertyValue"]["value"]
            values[item["propertyId"]["guid"]] = f"{float(text):.2f}" if text.replace(".", "").isdigit() else text
        return {"executionResults": [{"success": True} for _ in params["elementPropertyValues"]]}

    def on_ModifyWindows(self, params):
        for item, element in zip(params["windowsWithDetails"], self.chosen(params, "windowsWithDetails")):
            element.update({k: v for k, v in item.items() if k != "elementId"})

    def on_SetGDLParametersOfElements(self, params):
        if params.get("dryRun"):
            [item] = params["elementsWithGDLParameters"]
            return {"executionResults": [{"success": True, "wouldChange": item["gdlParameters"]}]}
        for item, element in zip(params["elementsWithGDLParameters"], self.chosen(params, "elementsWithGDLParameters")):
            for change in item["gdlParameters"]:
                for parameter in element["parameters"]:
                    if parameter["name"] == change["name"] and change["name"] not in self.ignored:
                        parameter["value"] = change["value"]

    def on_CreateFavoritesFromElements(self, params):
        [item] = params["favoritesFromElements"]
        self.favorites[item["favorite"]] = copy.deepcopy(self.elements[item["elementId"]["guid"]])

    def on_ApplyFavoritesToElementDefaults(self, params):
        [name] = params["favorites"]
        self.default = copy.deepcopy({k: v for k, v in self.favorites[name].items() if k not in ("kind", "id", "story")})
        self.ids["Window"] = self.favorites[name]["id"]

    def on_DeleteFavorites(self, params):
        for name in params["favorites"]:
            del self.favorites[name]

    def on_DeleteElements(self, params):
        for item in params["elements"]:
            del self.elements[item["elementId"]["guid"]]


@pytest.fixture
def project():
    return Project()


def read(project, **arguments):
    return inspect_settings(SimpleNamespace(core=project), InspectParameters(**arguments))


def change(project, **arguments):
    return change_settings(SimpleNamespace(core=project), ChangeParameters(**arguments))


def default_value(project, name):
    return next(item["value"] for item in project.default["parameters"] if item["name"] == name)


def assert_clean(project):
    assert not project.elements and not project.favorites


def test_default_dialog_is_read_and_leaves_nothing(project):
    dialog = read(project, tool="Window")
    assert dialog["libraryPart"] == "Window 26"
    assert dialog["settings"] == {
        "layer": "Walls", "story": "Ground Floor", "width": 0.9, "height": 1.5, "sillHeight": 1.0}
    assert [item["label"] for item in dialog["parameters"]] == ["3D Detail Level", "Frame Width"]
    assert_clean(project)


def test_search_finds_parameters_behind_graphical_pages(project):
    [sash] = read(project, tool="Window", search="side hung")["parameters"]
    assert sash == {
        "name": "gs_opening_type", "label": "Main Sash", "value": 1, "meaning": "Fixed", "options": ["Fixed", "Side Hung"],
    }


def test_defaults_are_changed_by_dialog_labels(project):
    result = change(
        project, tool="Window", settings={"width": 1.2, "sillHeight": 0.8},
        parameters={"Main Sash": "side hung", "3D Detail Level": "Detailed", "gs_frame_width": 0.08},
    )
    assert result["verified"] is True and "warnings" not in result
    assert {"parameter": "gs_opening_type", "label": "Main Sash", "from": 1, "to": 2} in result["changes"]
    assert {"setting": "width", "from": 0.9, "to": 1.2} in result["changes"]
    assert (project.default["width"], project.default["sillHeight"], project.default["height"]) == (1.2, 0.8, 1.5)
    assert default_value(project, "gs_opening_type") == 2
    assert default_value(project, "gs_detlevel_3D") == "Detailed"
    assert_clean(project)


def test_choice_decides_between_similar_labels(project):
    # As in the Archicad 28 library.
    project.default["parameters"] = [
        {"name": "isVentilation_01", "displayName": "Main Sash", "type": "Boolean", "value": True, "flags": []},
        {**SASH, "name": "gs_optype_01", "displayName": "Opening Type Main Sash"},
    ]
    change(project, tool="Window", parameters={"Main Sash": "Side Hung"})
    assert default_value(project, "gs_optype_01") == 2 and default_value(project, "isVentilation_01") is True
    change(project, tool="Window", parameters={"Main Sash": False})
    assert default_value(project, "isVentilation_01") is False


def test_thickness_of_a_composite_slab_is_refused():
    _check_thickness("Slab", {"structureType": "Basic"}, {"thickness": 0.25})
    _check_thickness("Slab", {"structureType": "Composite"}, {"thickness": 0.25, "structureType": "Basic"})
    with pytest.raises(ToolError, match="composite"):
        _check_thickness("Slab", {"structureType": "Composite"}, {"thickness": 0.25})


def test_library_part_of_the_default_is_changed(project):
    change(project, tool="Window", library_part="Variable Window 26")
    assert project.default["libPart"] == {"name": "Variable Window 26"}
    assert_clean(project)


def test_dry_run_changes_no_default(project):
    before = copy.deepcopy(project.default)
    result = change(project, tool="Window", settings={"width": 2}, parameters={"Main Sash": "Side Hung"}, dry_run=True)
    assert len(result["changes"]) == 2 and result["preview"]
    assert project.default == before and "CreateFavoritesFromElements" not in project.log
    assert_clean(project)


def test_values_archicad_does_not_keep_are_reported(project):
    project.ignored = {"gs_frame_width"}
    result = change(project, tool="Window", parameters={"Frame Width": 0.2})
    assert result["verified"] is False
    assert result["notKept"] == [{"name": "gs_frame_width", "wanted": 0.2, "actual": 0.06}]


def test_placed_element_is_changed_without_touching_defaults(project):
    guid = project.add()
    before = copy.deepcopy(project.default)
    assert change(project, element=guid, parameters={"Main Sash": "Side Hung"}, settings={"height": 2})["verified"]
    assert project.elements[guid]["height"] == 2 and list(project.elements) == [guid]
    assert project.default == before and "CreateWalls" not in project.log


def test_class_and_properties_of_the_default_are_changed(project):
    result = change(
        project, tool="Window", classifications={"Archicad Classification": "roof window"},
        properties={"Fire Resistance Rating": "1 HOUR", "Brick/Mortar thickness": 0.5},
    )
    assert result["verified"] is True, result
    assert {"classification": "Archicad Classification", "from": None, "to": "Roof Window"} in result["changes"]
    dialog = read(project, tool="Window")
    assert dialog["classifications"] == {"Archicad Classification": "Roof Window"}
    assert dialog["properties"] == {"Fire/Fire Resistance Rating": "1 hour", "Brick/Mortar thickness": "0.50"}
    change(project, tool="Window", classifications={"Archicad Classification v 2.0": None}, properties={"Mortar thickness": None})
    dialog = read(project, tool="Window")
    assert dialog["classifications"] == {"Archicad Classification": None} and dialog["properties"] == {}
    assert_clean(project)


def test_id_counters_are_put_back(project):
    read(project, tool="Window")
    change(project, tool="Window", settings={"width": 2})
    assert project.ids == {"Wall": 1, "Window": 1}
    change(project, tool="Window", properties={"Element ID": 40})
    assert project.ids == {"Wall": 1, "Window": 40}


def test_search_finds_empty_properties(project):
    assert read(project, tool="Window", search="mortar")["properties"] == {"Brick/Mortar thickness": None}


def test_marker_of_a_placed_window_is_changed(project):
    guid = project.add()
    with pytest.raises(ToolError, match="no marker"):
        change(project, element=guid, marker={"Text Pen": 5})
    assert change(project, element=guid, marker_part="Window Marker", marker={"Text Pen": 5})["verified"] is True
    marker = read(project, element=guid)["marker"]
    assert marker["libraryPart"] == "Window Marker" and marker["parameters"][0]["value"] == 5
    before = copy.deepcopy(project.elements)
    result = change(project, element=guid, marker={"Text Pen": 7}, dry_run=True)
    assert result["changes"] == [{"marker": "AC_TextPen_1", "to": 7}] and project.elements == before


@pytest.mark.parametrize(("arguments", "message"), [
    ({"tool": "Window", "classifications": {"Archicad Classification": "Dor"}}, "no class 'Dor'"),
    ({"tool": "Window", "classifications": {"Uniclass": "Door"}}, "Systems: Archicad Classification v 2.0"),
    ({"tool": "Window", "properties": {"Fire Resistance Rating": "1 hour"}}, "depends on its classification"),
    ({"tool": "Window", "properties": {"Volume": 1}}, "calculated by Archicad"),
    ({"tool": "Window", "marker_part": "Window Marker"}, "does not take over a marker"),
    ({"tool": "Window", "parameters": {"Main Sash": "Sliding"}}, "Choices: 'Fixed', 'Side Hung'"),
    ({"tool": "Window", "parameters": {"Main Sas": 1}}, "gs_opening_type (Main Sash)"),
    ({"tool": "Window", "settings": {"widht": 1}}, "Unknown setting: widht"),
    ({"tool": "Window", "settings": {"centerOffset": 1}}, "has no centerOffset"),
    ({"tool": "Window"}, "Nothing to change"),
    ({"tool": "Object", "settings": {"angle": 1}}, "need library_part"),
    ({"settings": {"width": 1}}, "either tool"),
])
def test_mistakes_change_nothing(project, arguments, message):
    before = copy.deepcopy(project.default)
    with pytest.raises(ToolError) as error:
        change(project, **arguments)
    assert message in str(error.value)
    assert project.default == before
    assert_clean(project)


@pytest.mark.parametrize("command", ["ModifyWindows", "CreateFavoritesFromElements", "ApplyFavoritesToElementDefaults"])
def test_samples_are_removed_when_archicad_refuses(project, command):
    project.fail = command
    with pytest.raises(ToolError, match="refused here"):
        change(project, tool="Window", settings={"width": 2})
    assert_clean(project)


def test_leftovers_are_reported(project):
    project.fail = "DeleteElements"
    [warning] = read(project, tool="Window")["warnings"]
    assert all(guid in warning for guid in project.elements)


def test_other_window_is_restored():
    project = Project(window="3DModel")
    read(project, tool="Window")
    assert project.window == "3DModel"
    assert project.log[:2] == ["GetCurrentWindowType", "ChangeWindow"]


@pytest.mark.parametrize("kind", ["Stair", "Railing", "CurtainWall"])
def test_default_is_not_touched_if_its_favorite_cannot_be_placed(kind):
    log = []
    good_from = ATTEMPTS + 1

    class Core:
        def post_command(self, command, params):
            return {"properties": [{"error": {}} for _ in params["properties"]]}

        def post_tapir_command(self, command, params=None):
            check_request(command, params)
            log.append(command)
            if command == f"Create{kind}s":
                [data] = next(iter(params.values()))
                if "favoriteName" in data and log.count("CreateFavoritesFromElements") < good_from:
                    return {"elements": [{"error": {"message": "cannot be read back"}}]}
                return {"elements": [{"elementId": {"guid": str(uuid.uuid4())}}]}
            return {"executionResults": [{"success": True}]}

    site = SampleSite(Core(), kind)
    with pytest.raises(ToolError, match="left unchanged"):
        _apply_to_tool(site, site.place(), [])
    assert "ApplyFavoritesToElementDefaults" not in log and log[-1] == "DeleteFavorites"
    assert log.count("CreateFavoritesFromElements") == log.count("DeleteFavorites") == ATTEMPTS

    # A favorite that turns out right later is the one that is applied.
    log.clear()
    good_from = 3
    _apply_to_tool(site, site.place(), [])
    assert log.count("CreateFavoritesFromElements") == log.count("DeleteFavorites") == 3
    assert log.count("ApplyFavoritesToElementDefaults") == 1


@pytest.mark.parametrize("kind", Tool.__args__)
def test_sample_requests_fit_every_tool(kind):
    class Core:
        def post_command(self, command, params):
            return {"properties": [{"error": {}} for _ in params["properties"]]}

        def post_tapir_command(self, command, params):
            check_request(command, params)
            return {"elements": [{"elementId": {"guid": str(uuid.uuid4())}}]}

    site = SampleSite(Core(), kind)
    sample = site.place("Some Part" if kind in ("Window", "Door", "Object", "Lamp") else None)
    setting = {
        "Object": {"pen": 1}, "Lamp": {"pen": 1}, "Slab": {"thickness": 0.3}, "Mesh": {"contourPen": 1},
        "Zone": {"height": 3}, "Stair": {"flightWidth": 1.2}, "Railing": {"height": 1},
    }
    sample.change_settings(setting.get(kind, {"displayOption": "Standard"}))
    assert site.remove() is None
