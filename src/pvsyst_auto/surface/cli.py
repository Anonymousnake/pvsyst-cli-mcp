"""Product CLI. Bootstrap supplies the study service and propagates main's exit code."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from functools import cache
import json
import re
import sys

from pydantic import JsonValue
from pydantic.json_schema import JsonSchemaValue

from .registry import OPERATIONS, ServiceProtocol, invoke
from .schemas import decode_object


class _SingleValue(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if hasattr(namespace, self.dest):
            raise argparse.ArgumentError(self, "option may only be given once")
        setattr(namespace, self.dest, True if self.nargs == 0 else values)


def _integer(value: str) -> int:
    if not re.fullmatch(r"-?(?:0|[1-9][0-9]*)", value):
        raise argparse.ArgumentTypeError("expected a decimal integer")
    return int(value)


def _json_object(value: str) -> dict[str, JsonValue]:
    try:
        return decode_object(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _object_or_file(value: str) -> str | dict[str, JsonValue]:
    return _json_object(value) if value.lstrip().startswith("{") else value


def _bool_or_object(value: str) -> bool | dict[str, JsonValue]:
    token = value.strip()
    lowered = token.casefold()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if token.startswith("{"):
        return _json_object(token)
    raise argparse.ArgumentTypeError("expected true, false or a JSON object")


def _flags(parser: argparse.ArgumentParser, schema: JsonSchemaValue) -> None:
    for name, field in schema["properties"].items():
        flag = "--" + name.replace("_", "-")
        options = [item for item in field.get("anyOf", [field]) if item.get("type") != "null"]
        shape = options[0]
        kind = shape.get("type")
        help_text = field.get("description") or ("required" if name in schema.get("required", ()) else "optional")
        kinds = {item.get("type") for item in options}
        if kind == "array":
            item = str if shape["items"].get("type") == "string" else _json_object
            parser.add_argument(flag, action="append", type=item, help=f"{help_text} Repeat for each item.")
        elif len(options) > 1 and {"boolean", "object"} <= kinds:
            parser.add_argument(flag, action=_SingleValue, nargs="?", const=True, type=_bool_or_object,
                                metavar="BOOL_OR_JSON", help=help_text)
        elif len(options) > 1:
            parser.add_argument(flag, action=_SingleValue, type=_object_or_file, metavar="JSON_OR_PATH", help=help_text)
        elif kind == "object" or "$ref" in shape:
            parser.add_argument(flag, action=_SingleValue, type=_json_object, metavar="JSON", help=help_text)
        elif kind == "boolean":
            parser.add_argument(flag, action=_SingleValue, nargs=0, help=help_text)
        else:
            parser.add_argument(flag, action=_SingleValue, choices=shape.get("enum"),
                                type=_integer if kind == "integer" else str, help=help_text)


@cache
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pvsyst", allow_abbrev=False)
    commands = parser.add_subparsers(required=True, metavar="COMMAND")
    commands.add_parser("mcp-serve", allow_abbrev=False, help="Serve MCP over standard input/output.")
    for operation in OPERATIONS:
        command = commands.add_parser(
            operation.command, description=operation.description, help=operation.description,
            allow_abbrev=False, argument_default=argparse.SUPPRESS,
        )
        command.set_defaults(operation=operation.name)
        command.add_argument("--json", choices=("-",), action=_SingleValue,
                             help="Read one JSON object from stdin instead of flags.")
        _flags(command, operation.request.model_json_schema())
    return parser


def _arguments(options: dict[str, JsonValue]) -> dict[str, JsonValue]:
    if "json" not in options:
        return options
    if len(options) != 1:
        raise ValueError("--json - cannot be combined with request flags")
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    raw = stream.read()
    raw = raw.removeprefix(b"\xef\xbb\xbf") if isinstance(raw, (bytes, bytearray)) else raw.removeprefix("\ufeff")
    return decode_object(raw)


def main(service: ServiceProtocol, argv: Sequence[str] | None = None) -> int:
    try:
        options = vars(build_parser().parse_args(argv))
        operation = options.pop("operation", None)
        arguments = _arguments(options)
    except SystemExit as exit_request:
        return int(exit_request.code)
    except (ValueError, RecursionError) as error:
        print(f"pvsyst: {error}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"pvsyst: {type(error).__name__}", file=sys.stderr)
        return 4
    try:
        if operation is None:
            from .mcp_server import serve_stdio

            asyncio.run(serve_stdio(service))
            return 0
        result = invoke(service, operation, arguments)
        print(json.dumps(result, allow_nan=False, separators=(",", ":")))
    except OSError as error:
        print(f"pvsyst: {type(error).__name__}", file=sys.stderr)
        return 4
    return {"ok": 0, "preview": 0, "invalid": 2, "error": 4}.get(result["status"], 3)
