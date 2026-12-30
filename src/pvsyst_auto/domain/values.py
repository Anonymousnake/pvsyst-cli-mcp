"""Strict value construction and the canonical, tagged UTF-8 wire format."""

from dataclasses import dataclass, fields
from functools import cache
from hashlib import sha256
import json
import math
import re
from types import UnionType
from typing import Annotated, Literal, Union, get_args, get_origin
from unicodedata import normalize


Digest = Annotated[str, "sha256"]
Version = Annotated[str, "semver"]
Use = Literal["launch", "compare", "recommend", "construct", "quote"]
Purpose = Literal["as_built", "design", "revision"]
Scope = Literal["project", "plane", "inverter", "mppt", "string", "module", "commercial"]
_PATH = re.compile(r"(?:^|\s)(?:[A-Za-z]:[\\/]|[\\/]|~[\\/]|file:|\.\.[\\/])", re.I)
_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_DIGEST = re.compile("[a-f0-9]{64}")
_members = cache(fields)


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def distinct(items, label: str, *, required: bool = True) -> None:
    keys = tuple(items)
    require(keys or not required, f"missing {label}")
    require(len(keys) == len(set(keys)), f"duplicate {label}")


def logical_name_key(name: str) -> str:
    parts = name.split("/")
    require(not any(character in name for character in ("\\", ":", "\0")), "invalid logical name")
    require(all(part and part == part.rstrip(" .") for part in parts), "ambiguous logical name")
    return normalize("NFC", name).casefold()


class Value:
    __slots__ = ()
    # A schema may add a group of defaulted fields. Partial groups remain invalid.
    wire_defaults = frozenset()

    def __post_init__(self) -> None:
        for member in _members(type(self)):
            original = getattr(self, member.name)
            checked = _convert(member.type, original, False)
            if checked is not original:
                object.__setattr__(self, member.name, checked)
        self._check()

    def _check(self) -> None:
        """Validate relationships after strict per-field validation."""

    def _check_wire(self, authenticated: tuple["Value", ...]) -> None:
        """Check any assertions which require independent host authentication."""


def _text(value: str, expected) -> str:
    require(value.strip() and not _PATH.search(value), "blank text or machine path")
    value.encode("utf-8")
    if expected is Digest:
        require(_DIGEST.fullmatch(value), "invalid SHA-256")
    if expected is Version:
        require(_VERSION.fullmatch(value), "invalid semantic version")
    return value


@cache
def _shape(expected):
    return get_origin(expected), get_args(expected)


def _variant(args, value, decoding, authenticated):
    for option in args:
        if get_origin(option) is tuple and type(value) is (list if decoding else tuple):
            return _convert(option, value, decoding, authenticated)
        if decoding and type(value) is dict and getattr(option, "__name__", None) == value.get("type"):
            return _convert(option, value, True, authenticated)
        if type(value) is option or (get_origin(option) in (Annotated, Literal) and value is not None):
            return _convert(option, value, decoding, authenticated)
    if type(value) is int and float in args:
        return _convert(float, value, decoding)
    raise ValueError("unknown variant")


def finite_number(value: int | float) -> float:
    require(type(value) in (int, float), "expected number")
    try:
        number = float(value)
    except OverflowError as error:
        raise ValueError("number out of range") from error
    require(math.isfinite(number) and number == value, "non-finite or lossy number")
    return number if number else 0.0


def _sequence(args, value, decoding, authenticated):
    require(type(value) is (list if decoding else tuple), "expected immutable sequence")
    if not decoding and len(args) == 2 and args[1] is Ellipsis:
        if args[0] is float:
            return tuple(map(finite_number, value))
        if args[0] is int:
            require(all(type(item) is int for item in value), "expected int")
            return value
    return tuple(_convert(args[0], item, decoding, authenticated) for item in value)


def _convert(expected, value, decoding: bool, authenticated=()):
    if decoding and type(value) not in (dict, list):
        return value
    origin, args = _shape(expected)
    if origin in (UnionType, Union):
        return _variant(args, value, decoding, authenticated)
    if origin is Literal:
        require(any(type(value) is type(tag) and value == tag for tag in args), "unknown tag")
        return value
    if origin is tuple:
        return _sequence(args, value, decoding, authenticated)
    if origin is Annotated or expected is str:
        require(type(value) is str, "expected text")
        return _text(value, expected)
    if expected is float:
        return finite_number(value)
    if decoding and issubclass(expected, Value):
        return decode_value(expected, value, authenticated=authenticated)
    require(type(value) is expected, f"expected {expected.__name__}")
    return value


def decode_value(expected, data, *, authenticated: tuple[Value, ...] = ()):
    require(type(data) is dict and data.get("type") == expected.__name__, "wrong record tag")
    members = _members(expected)
    names = {"type", *(member.name for member in members)}
    require(data.keys() == names or data.keys() == names - expected.wire_defaults, "wrong record fields")
    result = expected(**{m.name: _convert(m.type, data[m.name], True, authenticated)
                         for m in members if m.name in data})
    result._check_wire(authenticated)
    return result


def _tagged(value):
    require(isinstance(value, Value), "not a domain value")
    return {"type": type(value).__name__, **{
        member.name: getattr(value, member.name) for member in _members(type(value))
    }}


def _wire(value):
    if isinstance(value, Value):
        return value
    if type(value) is tuple:
        return [_wire(item) for item in value]
    if type(value) is float:
        require(math.isfinite(value), "non-finite number")
        return value if value else 0.0
    if type(value) is str:
        return _text(value, str)
    require(type(value) in (bool, int, type(None)), "not a domain value")
    return value


def canonical_bytes(value) -> bytes:
    return json.dumps(_wire(value), default=_tagged, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def fingerprint(namespace: str, *values) -> str:
    require(type(namespace) is str, "missing identity namespace")
    return sha256(canonical_bytes(("pvsyst_auto", namespace, values))).hexdigest()


HoldCode = Literal[
    "missing_identity", "missing_coverage", "incompatible_units", "safety", "grid_authority",
    "installed_contradiction", "mandatory_readback", "commercial_gap", "unresolved_conflict",
    "baseline_loss_not_observed", "required_channel_missing", "inconsistent_results",
    "roof_authority_missing", "sensitivity_only", "recommendation_restricted",
    "construction_restricted", "quotation_restricted", "commercial_dispute", "limited_replay",
    "hard_infeasible",
]


@dataclass(frozen=True, slots=True)
class Hold(Value):
    code: HoldCode
    subject: str
    scope: Scope
    prohibited_uses: tuple[Use, ...]
    evidence_ids: tuple[str, ...]
    remedy: str

    def _check(self):
        distinct(self.prohibited_uses, "prohibited uses")
        distinct(self.evidence_ids, "hold evidence")
        if self.code == "commercial_gap":
            require(self.scope == "commercial", "commercial gap outside commercial scope")
        if self.code == "commercial_dispute":
            require(self.scope == "commercial", "commercial dispute outside commercial scope")
        if self.code == "roof_authority_missing":
            require(self.scope == "plane", "roof authority requires plane scope")
        minimum = {
            "sensitivity_only": ("recommend", "construct", "quote"),
            "recommendation_restricted": ("recommend",),
            "construction_restricted": ("construct",),
            "quotation_restricted": ("quote",),
            "commercial_gap": ("quote",),
            "commercial_dispute": ("compare", "recommend", "quote"),
            "roof_authority_missing": ("launch",),
            "hard_infeasible": ("launch",),
            "baseline_loss_not_observed": ("compare", "recommend"),
            "required_channel_missing": ("compare", "recommend"),
            "inconsistent_results": ("compare", "recommend"),
            "mandatory_readback": ("compare", "recommend"),
            "unresolved_conflict": (),
            "limited_replay": (),
        }.get(self.code, ("launch", "recommend"))
        require(set(minimum) <= set(self.prohibited_uses), "missing restrictions")
        object.__setattr__(self, "prohibited_uses", tuple(sorted(self.prohibited_uses)))
        object.__setattr__(self, "evidence_ids", tuple(sorted(self.evidence_ids)))


@dataclass(frozen=True, slots=True)
class HoldSet(Value):
    holds: tuple[Hold, ...]

    def _check(self):
        object.__setattr__(self, "holds", tuple(sorted(set(self.holds), key=canonical_bytes)))

    def __or__(self, other: "HoldSet") -> "HoldSet":
        require(type(other) is HoldSet, "expected HoldSet")
        return HoldSet(self.holds + other.holds)

    def prohibits(self, use: Use) -> bool:
        _convert(Use, use, False)
        return any(use in hold.prohibited_uses for hold in self.holds)

    def includes(self, *others: "HoldSet") -> None:
        for other in others:
            require(set(other.holds) <= set(self.holds), "discarded hold")
