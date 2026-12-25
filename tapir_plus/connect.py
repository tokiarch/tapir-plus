"""Adds Tapir Plus to the settings of Claude Desktop. The installer runs this."""

import json
import os
import shutil
import sys
from pathlib import Path

NAME = "tapir-plus"
FILE = "claude_desktop_config.json"


def settings_folders() -> list[Path]:
    """Where Claude Desktop keeps its settings; the Windows package has a folder of its own."""
    ordinary = Path(os.environ["APPDATA"]) / "Claude"
    packaged = Path(os.environ["LOCALAPPDATA"]).glob("Packages/Claude_*/LocalCache/Roaming/Claude")
    return [folder for folder in (ordinary, *packaged) if folder.is_dir()]


def connect(folder: Path, command: str) -> list[str]:
    """Add or update the entry and leave everything else as it is. Returns other entries that seem to run Tapir."""
    path = folder / FILE
    text = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    config = json.loads(text) if text.strip() else {}
    servers = config.setdefault("mcpServers", {}) if isinstance(config, dict) else None
    if not isinstance(servers, dict):
        raise ValueError("it does not have the expected form")
    present = servers.get(NAME)
    entry = {**(present if isinstance(present, dict) else {}), "command": command}
    if entry != present:
        servers[NAME] = entry
        backup = path.with_name(f"{FILE}.before-tapir-plus")
        if path.exists() and not backup.exists():
            shutil.copy2(path, backup)
        draft = path.with_name(f"{FILE}.tapir-plus-new")
        draft.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
        draft.replace(path)
    return [name for name, other in servers.items() if name != NAME and "tapir" in json.dumps([name, other]).casefold()]


def main(command: str) -> int:
    folders = settings_folders()
    if not folders:
        print("Claude Desktop was not found, so no settings were changed.")
        return 1
    failed = False
    for folder in folders:
        try:
            others = connect(folder, command)
        except (OSError, ValueError) as error:
            failed = True
            print(f"{folder / FILE} was left unchanged: {error}")
            continue
        print(f"Tapir Plus is in the settings of Claude Desktop: {folder / FILE}")
        if others:
            print(f"Also there: {', '.join(others)}. Tapir Plus includes the Tapir server, so you may want to remove it.")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
