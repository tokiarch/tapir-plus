# Tapir Plus

[![Install for Windows](installer/button.svg)](https://github.com/tokiarch/tapir-plus/releases/latest/download/Install-Tapir-Plus.cmd)

Lets Claude and other MCP clients work in Archicad: find elements, change many at once, edit tool settings, take pictures,
run scripts and undo.

It is a layer on top of [tapir-archicad-mcp](https://github.com/SzamosiMate/tapir-archicad-MCP), which it runs unchanged, so
all of that server's commands still work. That server in turn needs the
[Tapir add-on](https://github.com/ENZYME-APD/tapir-archicad-automation) in Archicad. This is an independent project, not made
or endorsed by the authors of either, or by Graphisoft.

**Status:** new. Tested on Windows with Archicad 28 and Tapir 3.1.0, on small projects. Not tested with Teamwork, very large
projects or other Archicad versions. Try it on a copy of your project first.

| Tool | What it does |
| --- | --- |
| `archicad_run_script` | Runs Python that calls many commands with loops and logic. Changes are blocked unless allowed, and undone if the script fails. |
| `archicad_find` | Finds elements by type, story, layer, class, settings and properties. Counts, groups, adds up quantities, and lists volume and area per building material. |
| `archicad_change_elements` | Makes one change to all elements that fit such a search, then reads it back. Can be previewed. |
| `archicad_look` | Returns a picture of a window, a named section or layout, or the 3D model from any side, with elements highlighted. Works before Archicad 30. |
| `archicad_undo` | Undoes or redoes steps and reports which elements that created, deleted or changed. |
| `archicad_overview` | Project info, stories, open window, selection and element counts in one call. |
| `archicad_get_settings` | Reads a settings dialog, such as Window Default Settings, with labels and drop-down options. |
| `archicad_change_settings` | Edits tool defaults or a placed element: size, library part and its parameters, classification, properties, marker. |
| `archicad_start` | Starts Archicad with its window hidden and opens a project, so it need not be open already. |
| `archicad_answer_dialog` | Reads a dialog that blocks Archicad and presses the button you name. |
| `archicad_close` | Saves or discards, then closes an Archicad that `archicad_start` opened. Never one you opened. |
| `archicad_describe` | Parameters of up to 8 commands as short signatures instead of long JSON schemas. |
| `archicad_call_tool` | As before, but finds the port itself while one Archicad is running. |

`allow_changes` guards against mistakes. It is not a sandbox: a script is ordinary Python running as you.

A failed or stopped script is undone with Archicad's own Undo, back to a checkpoint set before it. Archicad cannot undo
changes to attributes, favorites, tool defaults and files, and it keeps a limited number of steps (20 unless set higher in
its Work Environment); the result says whether everything was undone.

Layers, stories, building materials, composites, surfaces, fills and lines are given and returned by name.

Settings cover Window, Door, Skylight, Object, Lamp, Wall, Slab, Column, Beam, Roof, Shell, Mesh, Morph, Zone, Stair,
Railing and Curtain Wall. Known limits for tool defaults: Archicad does not take over markers or the height of a curtain
wall, and a composite gets its thickness from its layers. In some projects Archicad damages saved
railing settings at random. They are tried out first and saved again if damaged; if none is good, the defaults are left unchanged.

Working in the background is an ordinary Archicad with a hidden window: it still needs the program, a licence and the
time to start. Dialogs stay visible. When the server ends normally, hidden windows are shown again. Windows may also close
Archicad, without saving, together with the program that started it; `archicad_start` warns when that is possible, so save
before ending the session.

## Install

You need Windows, Archicad, and the
[Tapir add-on](https://github.com/ENZYME-APD/tapir-archicad-automation/releases/latest) in Archicad.

**With the installer:** click the button at the top of this page, close Claude completely, and open the downloaded file. It
asks before it starts, installs [uv](https://docs.astral.sh/uv/) if you do not have it, installs Tapir Plus for your Windows
account, and adds it to Claude Desktop after saving a copy of its settings. Your browser or Windows may warn about the file,
because it is new and not signed. It is plain text, so you can [read it first](installer/Install-Tapir-Plus.cmd).

**By hand,** with uv installed:

    uv tool install --python 3.13 "tapir-plus @ https://github.com/tokiarch/tapir-plus/archive/refs/tags/v0.1.0.zip"

Then add it to your MCP client, for example in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "tapir-plus": { "command": "tapir-plus" }
  }
}
```

If you already use `tapir-archicad-mcp`, remove its entry: Tapir Plus includes it.

If the client does not find the command, give the full path that `uv tool dir --bin` shows. `tapir-plus` accepts the same
options as `archicad-server`. Restart the client afterwards.

## Test

Close Archicad first, because the tests use its ports.

    uv run pytest

## Licence

Copyright (c) 2026 Md Toki Tazwar. MIT, see [LICENSE](LICENSE).

Built with the help of Claude, an AI model by Anthropic.
