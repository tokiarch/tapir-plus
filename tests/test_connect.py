"""Entering Tapir Plus in the settings of Claude Desktop."""

import json

import pytest

from tapir_plus import connect

COMMAND = "C:\\Tools\\tapir-plus.exe"


@pytest.fixture
def folder(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    path = tmp_path / "Roaming" / "Claude"
    path.mkdir(parents=True)
    return path


def read(folder):
    return json.loads((folder / connect.FILE).read_text(encoding="utf-8"))


def test_other_settings_stay(folder):
    before = {"theme": "dunkel ü", "mcpServers": {"rhino": {"command": "r", "args": ["one"], "env": {}}}, "list": []}
    (folder / connect.FILE).write_text(json.dumps(before), encoding="utf-8-sig")
    assert connect.main(COMMAND) == 0
    assert read(folder) == {**before, "mcpServers": {**before["mcpServers"], "tapir-plus": {"command": COMMAND}}}
    assert json.loads((folder / f"{connect.FILE}.before-tapir-plus").read_text(encoding="utf-8-sig")) == before


def test_second_run_keeps_own_options_and_the_first_backup(folder):
    (folder / connect.FILE).write_text('{"mcpServers": {"tapir-plus": {"command": "old", "args": ["--x"]}}}', encoding="utf-8")
    connect.main("older")
    connect.main(COMMAND)
    assert read(folder)["mcpServers"]["tapir-plus"] == {"command": COMMAND, "args": ["--x"]}
    assert '"old"' in (folder / f"{connect.FILE}.before-tapir-plus").read_text(encoding="utf-8")


def test_new_file_and_packaged_claude(folder, tmp_path):
    packaged = tmp_path / "Local" / "Packages" / "Claude_abc" / "LocalCache" / "Roaming" / "Claude"
    packaged.mkdir(parents=True)
    assert connect.main(COMMAND) == 0
    assert read(folder) == read(packaged) == {"mcpServers": {"tapir-plus": {"command": COMMAND}}}


@pytest.mark.parametrize("content", ["{ broken", "[]", '{"mcpServers": []}'])
def test_unreadable_settings_are_not_touched(folder, content):
    (folder / connect.FILE).write_text(content, encoding="utf-8")
    assert connect.main(COMMAND) == 1
    assert (folder / connect.FILE).read_text(encoding="utf-8") == content


def test_another_tapir_entry_is_mentioned(folder, capsys):
    (folder / connect.FILE).write_text('{"mcpServers": {"archi": {"command": "tapir-archicad-mcp"}}}', encoding="utf-8")
    connect.main(COMMAND)
    assert "Also there: archi" in capsys.readouterr().out and "archi" in read(folder)["mcpServers"]


def test_without_claude_nothing_is_written(folder, tmp_path):
    folder.rmdir()
    assert connect.main(COMMAND) == 1
    assert not list(tmp_path.rglob("*.json"))
