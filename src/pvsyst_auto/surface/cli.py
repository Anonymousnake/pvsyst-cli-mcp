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


class _AppendRecord(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        records = getattr(namespace, self.dest, [])
        records.append(dict(zip(self.metavar, values, strict=True)))
        setattr(namespace, self.dest, records)


def _integer(value: str) -> int:
    if not re.fullmatch(r"-?(?:0|[1-9][0-9]*)", value):
        raise argparse.ArgumentTypeError("expected a decimal integer")
    return int(value)


def _flags(parser: argparse.ArgumentParser, schema: JsonSchemaValue) -> None:
    for name, field in schema["properties"].items():
        flag = "--" + name.replace("_", "-")
        shape = field["anyOf"][0] if "anyOf" in field else field
        kind = shape["type"]
        help_text = "required" if name in schema.get("required", ()) else "optional"
        if kind == "array" and "$ref" in shape["items"]:
            reference = shape["items"]["$ref"].split("/")[-1]
            fields = tuple(schema["$defs"][reference]["properties"])
            parser.add_argument(flag, action=_AppendRecord, nargs=len(fields), metavar=fields,
                                help=f"{help_text}; repeat per record")
        elif kind == "array":
            parser.add_argument(flag, action="append", help=f"{help_text}; repeat per item")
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
    return decode_object(stream.read())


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
    except Exception as error:
        print(f"pvsyst: {type(error).__name__}", file=sys.stderr)
        return 4
    if result["status"] == "invalid":
        return 2
    if result["status"] in ("blocked", "withheld", "conflict"):
        return 3
    return 4 if result["status"] == "error" else 0
