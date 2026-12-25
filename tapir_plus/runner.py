"""Child process that runs one user script against Archicad and writes a JSON report."""

import difflib
import json
import logging
import os
import re
import sys
import threading
import traceback
from collections import Counter
from pathlib import Path
from typing import Any

SCRIPT_NAME = "<script>"
MAX_ITEM_ERRORS = 10

# Commands that only read. Anything not listed counts as a change, so a new command is blocked until reviewed.
_READ_ONLY = re.compile(
    r"(?:API\.)?(?:Get|Is|Can|Check|Find|Search|Query|Filter|Compare|Calculate|Read|Resolve|Measure"
    r"|Overview|ModelToScreen|ScreenToModel|ConvertUnitValues|TriangulatePolygons)(?![a-z])"
)


class ChangeBlocked(PermissionError):
    """A changing command was called without allow_changes."""


def is_read_only(title: str) -> bool:
    return _READ_ONLY.match(title.replace(" ", "")) is not None


class Archicad:
    """The `ac` object available to scripts."""

    def __init__(self, port: int, allow_changes: bool) -> None:
        from tapir_archicad_mcp.tools import tool_registry

        self.port = port
        self.allow_changes = allow_changes
        self.calls: Counter[str] = Counter()
        self.item_errors: list[dict] = []
        self.item_error_count = 0
        self._registry = tool_registry
        self._by_title = {
            tool["title"].replace(" ", "").removeprefix("API.").casefold(): name
            for name, tool in tool_registry.TOOL_DISCOVERY_CATALOG.items()
        }

    def call(self, command: str, params: dict | None = None, **fields: Any) -> dict:
        """Run a command by MCP or Tapir name and return its full result, never paged."""
        from pydantic import ValidationError
        from tapir_archicad_mcp.context import get_header
        from tapir_archicad_mcp.validation_errors import format_validation_error

        from tapir_plus.signatures import unknown_keys

        name = self._resolve(command)
        title = self._title(name)
        if not self.allow_changes and not is_read_only(title):
            raise ChangeBlocked(f"'{name}' can change the project. Run the script with allow_changes=true to permit it.")

        entry = self._registry.get_tool_entry(name)
        arguments: dict[str, Any] = {"port": self.port}
        if entry.params_model or params or fields:
            arguments["params"] = {**(params or {}), **fields}
        try:
            validated = entry.arguments_model.model_validate(arguments)
        except ValidationError as error:
            raise ValueError(format_validation_error(name, error)) from None

        if unknown := unknown_keys(self._registry.get_tool_input_schema(name), arguments):
            raise ValueError(f"'{name}' has no parameter {', '.join(unknown[:5])}. Check it with archicad_describe.")

        call_args = {"conn_header": get_header(self.port)}
        if entry.params_model:
            call_args["params"] = validated.params
        self.calls[name] += 1
        result = entry.callable(**call_args) or {}
        self._collect_item_errors(name, result)
        return result

    def batch(self, commands: list[tuple[str, dict]], dry_run: bool = False) -> dict:
        """Run several commands as one undo step that rolls back entirely if any of them fails."""
        steps = [{"command": self._title(self._resolve(name)), "parameters": params} for name, params in commands]
        return self.call("app_execute_commands", commands=steps, dryRun=dry_run)

    def _resolve(self, command: str) -> str:
        if command in self._registry.TOOL_CALLABLE_REGISTRY or command.startswith("menu_"):
            name = command
        else:
            name = self._by_title.get(command.removeprefix("API.").casefold())
        if name is None:
            close = difflib.get_close_matches(command.casefold(), [*self._by_title, *self._by_title.values()], 3)
            names = dict.fromkeys(self._by_title.get(match, match) for match in close)
            hint = f" Similar: {', '.join(names)}." if names else ""
            raise ValueError(f"Unknown command '{command}'.{hint} Look it up with archicad_list_commands.")
        if name == "app_run_script":
            raise ValueError("A script cannot start another script.")
        return name

    def _title(self, name: str) -> str:
        return self._registry.TOOL_DISCOVERY_CATALOG.get(name, {}).get("title", name)

    def _collect_item_errors(self, name: str, result: dict) -> None:
        """Record failures Archicad reports per item inside an otherwise successful response."""
        for field, value in result.items():
            for index, item in enumerate(value if isinstance(value, list) else [value]):
                if not isinstance(item, dict) or not (item.get("error") or item.get("success") is False):
                    continue
                self.item_error_count += 1
                if len(self.item_errors) < MAX_ITEM_ERRORS:
                    error = item.get("error")
                    message = error.get("message") if isinstance(error, dict) else error
                    self.item_errors.append(
                        {"command": name, "at": f"{field}[{index}]" if isinstance(value, list) else field,
                         "message": str(message or "failed")}
                    )


def _script_traceback(error: BaseException) -> str:
    """Keep only the frames that belong to the script."""
    if isinstance(error, SyntaxError):
        return "".join(traceback.format_exception_only(error)).strip()
    frames = [frame for frame in traceback.extract_tb(error.__traceback__) if frame.filename == SCRIPT_NAME]
    lines = [f"line {frame.lineno}, in {frame.name}" for frame in frames]
    return "\n".join([*lines, "".join(traceback.format_exception_only(error)).strip()])


def run(request: dict, report_path: Path) -> None:
    from multiconn_archicad import MultiConn
    from tapir_archicad_mcp.context import multi_conn_instance

    multi_conn_instance.set(MultiConn())
    ac = Archicad(request["port"], request["allow_changes"])
    lock = threading.Lock()

    def finish(status: str, result: Any = None, error: str | None = None) -> None:
        # Never released: only the first of the script and the watchdog may report.
        if not lock.acquire(blocking=False):
            threading.Event().wait()
        report: dict[str, Any] = {"status": status, "commandsRun": dict(ac.calls)}
        if error:
            report["error"] = error
        if ac.item_error_count:
            report["itemErrorCount"] = ac.item_error_count
            report["itemErrors"] = list(ac.item_errors)
        report["result"] = result
        report_path.write_text(json.dumps(report, ensure_ascii=False, default=str), encoding="utf-8")
        sys.stdout.flush()
        os._exit(0)

    def time_out() -> None:
        finish("timed_out", error=(
            f"Stopped after {request['timeout_seconds']} seconds. "
            "A command already sent to Archicad may still finish."
        ))

    watchdog = threading.Timer(request["timeout_seconds"], time_out)
    watchdog.daemon = True
    watchdog.start()

    scope: dict[str, Any] = {"__name__": "__main__", "ac": ac, "json": json, "result": None}
    try:
        exec(compile(request["code"], SCRIPT_NAME, "exec"), scope)
    except BaseException as error:
        if isinstance(error, SystemExit) and not error.code:
            finish("completed", scope.get("result"))
        finish("failed", scope.get("result"), _script_traceback(error))
    finish("completed", scope.get("result"))


if __name__ == "__main__":
    # The connection library parses sys.argv itself.
    path = Path(sys.argv.pop(1))
    # Registering every command takes seconds, so do it before waiting for the script.
    import tapir_plus.bulk  # noqa: F401

    # Connection messages would mix with what the script prints.
    logging.disable(logging.INFO)

    # Nothing arrives when the server exits without using this process.
    if text := sys.stdin.buffer.read():
        run(json.loads(text), path)
