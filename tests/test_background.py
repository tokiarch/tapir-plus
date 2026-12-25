"""Starting and closing Archicad, with the program itself replaced."""

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from multiconn_archicad.errors import MulticonnArchicadError

from tapir_plus import background

MIGRATION = {"handle": 1, "title": "Migration Assistant", "text": [], "buttons": ["Migrate Archicad Libraries", "Skip Library Migration"]}
IN_USE = {"handle": 2, "title": "File in use", "text": ["Opened by someone"], "buttons": ["Open", "Cancel"]}


class Archicad:
    def __init__(self):
        self.running, self.launched, self.sent, self.pressed, self.dialogs = False, 0, [], [], []
        self.untitled = self.empty = False

    def launch(self, program, project):
        self.running, self.launched = True, self.launched + 1
        return 4242

    def press(self, dialog, button):
        self.pressed.append(button)
        self.dialogs.remove(dialog)

    def post_tapir_command(self, command, params=None, timeout=None):
        self.sent.append((command, params))
        if command == "QuitArchicad" and self.empty:
            raise MulticonnArchicadError("Invalid program status (no open project)")
        if command == "QuitArchicad":
            self.running = False
            raise MulticonnArchicadError("gone")
        return {"isUntitled": self.untitled, "success": True}


@pytest.fixture
def archicad(monkeypatch, tmp_path):
    fake = Archicad()
    monkeypatch.setattr(background, "RECORD", tmp_path / "background.json")
    monkeypatch.setattr(background, "choose_program", lambda version: (28, tmp_path / "Archicad.exe"))
    monkeypatch.setattr(background, "_launch", fake.launch)
    monkeypatch.setattr(background, "press", fake.press)
    monkeypatch.setattr(background, "dialogs", lambda pid: list(fake.dialogs))
    monkeypatch.setattr(background, "port_of", lambda pid: 19730)
    monkeypatch.setattr(background, "_process", lambda entry: fake.running)
    monkeypatch.setattr(background, "_show_main_window", lambda pid, visible: None)
    monkeypatch.setattr(background, "CoreCommands", lambda port: fake)
    monkeypatch.setattr(background.psutil, "Process", lambda pid: type("P", (), {"create_time": lambda self: 1.0})())
    monkeypatch.setattr(background.time, "sleep", lambda seconds: None)
    return fake


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "House.pln"
    path.touch()
    return str(path)


def test_start_is_hidden_and_not_repeated(archicad, project):
    first = background.start(project, None, False, 5)
    assert first["status"] == "ready" and first["port"] == 19730 and first["hidden"]
    assert ("SetArchicadVisibility", {"isVisible": False}) in archicad.sent
    background.start(project, None, False, 5)
    assert archicad.launched == 1


@pytest.mark.parametrize("tied", [True, False])
def test_warns_when_archicad_may_close_with_the_client(archicad, project, monkeypatch, tied):
    monkeypatch.setattr(background, "_may_close_with_client", lambda pid: tied)
    assert ("warning" in background.start(project, None, False, 5)) == tied


def test_libraries_are_not_migrated(archicad, project):
    archicad.dialogs = [MIGRATION]
    assert background.start(project, None, False, 5)["status"] == "ready"
    assert archicad.pressed == ["Skip Library Migration"]


def test_unknown_dialog_is_left_to_the_caller(archicad, project):
    archicad.dialogs = [IN_USE]
    answer = background.start(project, None, False, 5)
    assert answer["status"] == "waiting_for_dialog" and not archicad.pressed
    assert answer["dialogs"] == [{key: IN_USE[key] for key in ("title", "text", "buttons")}]


def test_missing_project_starts_nothing(archicad):
    with pytest.raises(ToolError, match="not an existing"):
        background.start("C:/nowhere/House.pln", None, False, 5)
    assert not archicad.launched


def test_only_own_instances_are_closed(archicad):
    with pytest.raises(ToolError, match="Only an Archicad started by"):
        background.close(False, None, None)
    assert not archicad.sent


def test_close_saves_only_when_told(archicad, project):
    background.start(project, None, False, 5)
    assert background.close(False, None, None) == {"status": "closed", "saved": None}
    assert "SaveProject" not in dict(archicad.sent)
    background.start(project, None, False, 5)
    assert background.close(True, None, None) == {"status": "closed", "saved": project}


def test_archicad_without_a_project_is_closed(archicad, project, monkeypatch):
    background.start(project, None, False, 5)
    archicad.empty = True
    monkeypatch.setattr(background, "_close_main_window", lambda pid: setattr(archicad, "running", False))
    assert background.close(False, None, None)["status"] == "closed"


def test_new_project_needs_a_file_to_be_saved(archicad):
    archicad.untitled = True
    archicad.launch(None, None)
    background._write_record([{"pid": 4242, "created": 1.0, "project": None, "version": 28}])
    with pytest.raises(ToolError, match="save_as"):
        background.close(True, None, None)
    assert archicad.running