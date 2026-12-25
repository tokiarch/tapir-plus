"""End-to-end tests: the real server over stdio, talking to a stand-in for Archicad's JSON API."""

import base64
import io
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from multiconn_archicad.constants import DEFAULT_PORT_RANGE
from multiconn_archicad.orchestration.system.network_utils import is_port_listening
from PIL import Image

WALLS = [{"elementId": {"guid": str(uuid.UUID(int=number))}} for number in range(1, 251)]


class FakeArchicad(ThreadingHTTPServer):
    def __init__(self, port: int) -> None:
        self.log: list[tuple[str, dict]] = []
        self.window = {"currentWindowType": "FloorPlan", "databaseId": {"guid": str(uuid.UUID(int=999))}}
        super().__init__(("127.0.0.1", port), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def answer(self, command: str, params: dict) -> dict:
        self.log.append((command, params))
        match command:
            case "GetProjectInfo":
                return {"isUntitled": True, "isTeamwork": False}
            case "GetArchicadLocation":
                return {"archicadLocation": "C:/Archicad.exe"}
            case "GetAddOnVersion":
                return {"version": "3.1.0"}
            case "GetAllElements":
                return {"elements": WALLS}
            case "GetSelectedElements":
                return {"elements": WALLS[:2]}
            case "GetCurrentWindowType":
                return self.window
            case "ChangeWindow":
                kind = params.get("windowType", "FloorPlan")
                self.window = {"currentWindowType": kind}
                return {"success": True}
            case "SaveCurrentWindowAsImage":
                Image.new("RGB", (3000, 1500), "white").save(params["imageFilePath"])
                return {"imageFilePath": params["imageFilePath"]}
            case "GetModelSummary":
                return {"error": {"code": 1, "message": "summary not supported"}}
            case "DeleteElements":
                return {"executionResults": [{"success": True}, {"success": False, "error": {"message": "locked"}}]}
        return {}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body["command"] == "API.ExecuteAddOnCommand":
            request = body["parameters"]
            answer = self.server.answer(request["addOnCommandId"]["commandName"], request["addOnCommandParameters"] or {})
            result = {"addOnCommandResponse": answer}
        elif body["command"] == "API.GetProductInfo":
            result = {"version": 28, "buildNumber": 4000, "languageCode": "INT"}
        else:
            result = {}
        data = json.dumps({"succeeded": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


@pytest.fixture(autouse=True)
def no_real_archicad():
    # The server finds Archicad by port, so a real one would receive the test commands.
    if any(is_port_listening("127.0.0.1", port) for port in DEFAULT_PORT_RANGE):
        pytest.exit("Close Archicad before running these tests.")


@pytest.fixture
def archicad(no_real_archicad):
    fake = FakeArchicad(DEFAULT_PORT_RANGE.start)
    yield fake
    fake.shutdown()
    fake.server_close()


@pytest.fixture
def script(server):
    def run(code, **arguments):
        [result] = server.call(("archicad_run_script", {"code": code, **arguments}))
        assert not result.is_error, result.content
        return result.structured_content

    return run


def names(archicad):
    return [name for name, _ in archicad.log]


def test_no_archicad_running(server):
    [result] = server.call(("archicad_overview", {}))
    assert result.is_error and "No running Archicad" in result.content[0].text


def test_port_is_found(server, archicad):
    [result] = server.call(("archicad_call_tool", {"name": "elements_get_selected_elements"}))
    assert not result.is_error, result.content
    assert len(result.structured_content["elements"]) == 2


def test_two_instances_need_a_port(server, archicad):
    second = FakeArchicad(DEFAULT_PORT_RANGE.start + 1)
    try:
        unclear, chosen = server.call(
            ("archicad_call_tool", {"name": "elements_get_selected_elements"}),
            ("archicad_call_tool", {"name": "elements_get_selected_elements", "arguments": {"port": 19724}}),
        )
    finally:
        second.shutdown()
        second.server_close()
    assert unclear.is_error and "19723, 19724" in unclear.content[0].text
    assert not chosen.is_error


def test_script_gets_unpaged_results_and_output(script, archicad):
    report = script(
        "walls = ac.call('GetAllElements')['elements']\n"
        "print('counting é')\nresult = len(walls)"
    )
    assert report["status"] == "completed"
    assert report["result"] == 250
    assert report["output"].strip() == "counting é"
    assert report["commandsRun"] == {"elements_get_all_elements": 1}


def test_script_changes_are_blocked_by_default(script, archicad):
    code = f"ac.call('elements_delete_elements', elements={WALLS[:2]!r})"
    report = script(code)
    assert report["status"] == "failed" and "allow_changes" in report["error"]
    assert "DeleteElements" not in names(archicad)

    report = script(code, allow_changes=True)
    assert report["status"] == "completed"
    assert "DeleteElements" in names(archicad)
    assert report["itemErrors"] == [
        {"command": "elements_delete_elements", "at": "executionResults[1]", "message": "locked"}
    ]


def test_script_batch_uses_tapir_names(script, archicad):
    report = script("ac.batch([('elements_create_slabs', {'slabsData': []})], dry_run=True)", allow_changes=True)
    assert report["status"] == "completed", report
    [params] = [params for name, params in archicad.log if name == "ExecuteCommands"]
    assert params["dryRun"] is True
    assert params["commands"][0]["command"] == "CreateSlabs"


def test_script_errors_are_helpful(server, archicad):
    codes = ["x = 1\nx / 0", "x = (", "ac.call('GetAllElements', wrong=1)", "ac.call('GetAllElement')"]
    answers = server.call_together(*(("archicad_run_script", {"code": code}) for code in codes))
    division, syntax, parameter, command = (answer.structured_content["error"] for answer in answers)
    assert division == "line 2, in <module>\nZeroDivisionError: division by zero"
    assert "SyntaxError" in syntax
    assert "no parameter params.wrong" in parameter
    assert "elements_get_all_elements" in command


def test_misspelled_arguments_are_refused(server, archicad):
    [result] = server.call(
        ("archicad_call_tool", {"name": "elements_get_all_elements", "arguments": {"params": {"filter": []}}})
    )
    assert result.is_error and "params.filter" in result.content[0].text
    assert "GetAllElements" not in names(archicad)


def test_endless_script_is_stopped(script, archicad):
    report = script("print('start', flush=True)\nwhile True: pass", timeout_seconds=1)
    assert report["status"] == "timed_out"
    assert report["output"].strip() == "start"


def test_large_result_goes_to_a_file(script, archicad):
    report = script("result = 'x' * 100_000")
    assert report["result"] is None
    path = Path(report["resultFile"])
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 100_000
    path.unlink()


def test_long_script_becomes_a_job(server, archicad):
    first = server.run(
        server.session.call_tool("archicad_run_script", {"code": "import time; time.sleep(2); result = 'done'"})
    )
    assert first.structured_content["status"] == "running"
    status = "running"
    while status == "running":
        [answer] = server.call(("archicad_get_job", {"job_handle": first.structured_content["jobHandle"]}))
        status = answer.structured_content["status"]
    assert answer.structured_content["result"]["result"] == "done"


def test_look_returns_a_picture_and_restores_the_window(server, archicad):
    [result] = server.call(("archicad_look", {"view": "3d", "max_size": 600}))
    assert not result.is_error, result.content
    [image] = [block for block in result.content if block.type == "image"]
    assert Image.open(io.BytesIO(base64.b64decode(image.data))).size == (600, 300)
    assert result.structured_content["window"] == "3DModel"
    changes = [params for name, params in archicad.log if name == "ChangeWindow"]
    assert changes == [{"windowType": "3DModel"}, {"databaseId": {"guid": str(uuid.UUID(int=999))}}]


def test_overview_survives_a_missing_command(server, archicad):
    [result] = server.call(("archicad_overview", {}))
    overview = result.structured_content
    assert overview["archicad"]["version"] == 28
    assert overview["selectedCount"] == 2
    assert "summary not supported" in overview["model"]["unavailable"]
