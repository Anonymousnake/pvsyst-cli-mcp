"""MCP JSON-Schema lossless compaction, progressive disclosure, and on-demand schema resources.

Compacts exported ``tools/list`` JSON Schemas while preserving Draft 2020-12 validity
(nullability, discriminated unions, literal data, and recursive ``$ref`` resolution) and
leaving runtime Pydantic v2 argument validation (``fn_metadata.arg_model``) untouched.
"""
from __future__ import annotations

from copy import deepcopy
from importlib import import_module
import json
import logging
import re
from threading import RLock
from typing import Any

from mcp.server.mcpserver.exceptions import ResourceNotFoundError
from mcp.shared.exceptions import MCPError

_LOG = logging.getLogger(__name__)
_DEFS_KEY = "$defs"
_REF_KEY = "$ref"
_REF_PREFIX = "#/$defs/"
_SCHEMA_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,80}$")
_MAX_PROP_DESC_CHARS = 140
_TINY_INLINE_DEF_BYTES = 400
_LITERAL_KEYWORDS = frozenset({"const", "default", "enum", "examples"})
_INVALID_PARAMS = -32602

# Single-spec request wrappers whose top-level properties ARE the tool's argument list.
# Keep these expanded at level 1 while progressively deferring their deep nested sub-models.
KEEP_ROOT_DEFS: frozenset[str] = frozenset({
    "SingleDesignRequest",
    "FeasibilityStudyRequest",
    "HouseTaskRequest",
    "DesignOptionsRequest",
    "EngineeringRevisionRequest",
    "BatchSweepRequest",
})

SCHEMA_BUNDLES: dict[str, tuple[str, ...]] = {
    "economics": (
        "Economics", "Tariff", "Tou", "Demand", "P50P90", "Sensitivity",
        "RevenueStack", "MonteCarlo", "Augmentation", "Financing", "Vat", "Opex",
    ),
    "design": (
        "Design", "GroundLayout", "Terrain", "Bifacial", "Transformer",
        "Standalone", "Weather", "Electrical", "Sizing", "Capacity", "Module", "Inverter",
    ),
    "scene": (
        "House", "Obstacle", "Roof", "Mesh", "Layout", "String", "Gis", "Cad",
    ),
    "storage": (
        "Bess", "Storage", "Battery", "Load", "Availability", "PowerShift", "PeakShaving",
    ),
    "repower": (
        "Revision", "Variant", "Cabling", "Shading", "Soiling", "Spectral", "Unavailability",
    ),
}

_SCHEMA_SOURCE_MODULES: tuple[str, ...] = (
    "pvsyst_auto.api.schemas",
    "pvsyst_auto.api.schemas_design",
    "pvsyst_auto.api.schemas_devices",
    "pvsyst_auto.api.schemas_iteration",
    "pvsyst_auto.contracts.layout",
    "pvsyst_auto.contracts.placement",
    "pvsyst_auto.contracts.routing",
    "pvsyst_auto.api.schemas_economics",
    "pvsyst_auto.api.schemas_repower",
    "pvsyst_auto.api.schemas_scene",
    "pvsyst_auto.api.projects",
    "pvsyst_auto.api.weather",
    "pvsyst_auto.api.storage",
    "pvsyst_auto.api.results",
    "pvsyst_auto.api.simulation",
    "pvsyst_auto.api.engineering",
)


class SchemaNotFoundError(LookupError):
    """Raised when a syntactically valid schema name is not present in the catalog."""


_catalog_lock = RLock()
_SCHEMA_CATALOG: dict[str, dict[str, Any]] = {}
_SCHEMA_CATALOG_CI: dict[str, str] = {}
_ALL_MODELS_LOADED = False


def _trim_desc(text: str, limit: int = _MAX_PROP_DESC_CHARS) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    cut = clean[: limit - 3]
    if " " in cut and cut.rfind(" ") > limit // 2:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(".,;: ") + "..."


def _make_nullable_type(type_val: str | list[str]) -> list[str]:
    types = [type_val] if isinstance(type_val, str) else list(type_val)
    if "null" not in types:
        types.append("null")
    return types


def _compact_node(node: Any, *, trim_descriptions: bool = True) -> Any:
    """Losslessly strip Pydantic boilerplate (`title`, `default: null`) while preserving Draft 2020-12 nullability."""
    if isinstance(node, list):
        return [_compact_node(item, trim_descriptions=trim_descriptions) for item in node]
    if not isinstance(node, dict):
        return node

    out: dict[str, Any] = {}
    for k, v in node.items():
        if k == "title":
            continue
        if k == "default" and v is None:
            continue
        if k in _LITERAL_KEYWORDS:
            # Never recurse into literal data values (`const`, `default`, `enum`, `examples`).
            out[k] = deepcopy(v)
            continue
        if k in ("properties", "patternProperties", "dependentSchemas") and isinstance(v, dict):
            # Never strip property keys even if a field happens to be named 'title' or 'default'.
            out[k] = {
                prop_name: _compact_node(prop_schema, trim_descriptions=trim_descriptions)
                for prop_name, prop_schema in v.items()
            }
            continue
        if k == _DEFS_KEY and isinstance(v, dict):
            out[k] = {
                def_name: _compact_node(def_schema, trim_descriptions=trim_descriptions)
                for def_name, def_schema in v.items()
            }
            continue
        if k == "discriminator" and isinstance(v, dict):
            out[k] = deepcopy(v)
            continue
        if k == "description" and isinstance(v, str) and trim_descriptions:
            out[k] = _trim_desc(v)
            continue
        out[k] = _compact_node(v, trim_descriptions=trim_descriptions)

    # Compact nullable `anyOf` WITHOUT dropping `null` validity under Draft 2020-12.
    if "anyOf" in out and isinstance(out["anyOf"], list):
        branches = out["anyOf"]
        non_null = [branch for branch in branches if branch != {"type": "null"}]
        if len(non_null) < len(branches):
            if len(non_null) == 1 and isinstance(non_null[0], dict):
                inner = non_null[0]
                if (
                    _REF_KEY not in inner
                    and "anyOf" not in inner
                    and "oneOf" not in inner
                    and "allOf" not in inner
                    and "const" not in inner
                    and "type" in inner
                ):
                    out.pop("anyOf")
                    for ik, iv in inner.items():
                        if ik not in out:
                            out[ik] = deepcopy(iv)
                    out["type"] = _make_nullable_type(out["type"])
                    if "enum" in out and isinstance(out["enum"], list) and None not in out["enum"]:
                        out["enum"] = [*out["enum"], None]
            elif len(non_null) > 1 and all(
                isinstance(b, dict) and set(b.keys()) == {"type"} and isinstance(b["type"], str)
                for b in non_null
            ):
                out.pop("anyOf")
                types: list[str] = []
                for b in non_null:
                    if b["type"] not in types:
                        types.append(b["type"])
                types.append("null")
                out["type"] = types
    return out


def _collect_refs(node: Any, acc: set[str]) -> None:
    if isinstance(node, list):
        for item in node:
            _collect_refs(item, acc)
    elif isinstance(node, dict):
        for k, v in node.items():
            if k in _LITERAL_KEYWORDS:
                continue
            if k == _REF_KEY and isinstance(v, str) and v.startswith(_REF_PREFIX):
                acc.add(v[len(_REF_PREFIX):])
            elif k == "discriminator" and isinstance(v, dict):
                mapping = v.get("mapping")
                if isinstance(mapping, dict):
                    for target in mapping.values():
                        if isinstance(target, str) and target.startswith(_REF_PREFIX):
                            acc.add(target[len(_REF_PREFIX):])
            else:
                _collect_refs(v, acc)


def _register_defs_in_catalog(compacted_defs: dict[str, dict[str, Any]]) -> None:
    if not compacted_defs:
        return
    with _catalog_lock:
        for name, defn in compacted_defs.items():
            if name not in _SCHEMA_CATALOG:
                _SCHEMA_CATALOG[name] = deepcopy(defn)
                _SCHEMA_CATALOG_CI[name.casefold()] = name


def _summarize_deferred_def(
    name: str,
    defn: dict[str, Any],
    *,
    field_desc: str | None = None,
    default_val: Any = None,
    nullable: bool = False,
) -> dict[str, Any]:
    """Build a compact Draft 2020-12-valid stub pointing to `pvsyst://schemas/{name}`."""
    uri = f"pvsyst://schemas/{name}"
    if "enum" in defn:
        base_t = defn.get("type", "string")
        enum_vals = list(defn["enum"])
        if nullable and None not in enum_vals:
            enum_vals.append(None)
        stub: dict[str, Any] = {
            "type": _make_nullable_type(base_t) if nullable else base_t,
            "enum": enum_vals,
        }
        if field_desc:
            stub["description"] = _trim_desc(field_desc, 100)
        if default_val is not None:
            stub["default"] = deepcopy(default_val)
        return stub

    obj_type: str | list[str] = ["object", "null"] if nullable else "object"
    if "properties" in defn and isinstance(defn["properties"], dict):
        keys = list(defn["properties"].keys())
        shown = ", ".join(keys[:4]) + (f", +{len(keys) - 4}" if len(keys) > 4 else "")
        prefix = (_trim_desc(field_desc, 75).rstrip(".") + ". ") if field_desc else ""
        stub = {
            "type": obj_type,
            "description": f"{prefix}Keys: [{shown}]. Schema: {uri}",
        }
    elif "anyOf" in defn or "oneOf" in defn:
        branches = defn.get("anyOf") or defn.get("oneOf") or []
        labels = [
            (
                b[_REF_KEY][len(_REF_PREFIX):]
                if isinstance(b, dict) and isinstance(b.get(_REF_KEY), str) and b[_REF_KEY].startswith(_REF_PREFIX)
                else str(b.get("type", "object")) if isinstance(b, dict) else "any"
            )
            for b in branches[:5]
        ]
        prefix = (_trim_desc(field_desc, 75).rstrip(".") + ". ") if field_desc else ""
        stub = {
            "type": obj_type,
            "description": f"{prefix}Union[{', '.join(labels)}]. Schema: {uri}",
        }
    else:
        base_t = defn.get("type", "object")
        prefix = (_trim_desc(field_desc, 85).rstrip(".") + ". ") if field_desc else ""
        stub = {
            "type": _make_nullable_type(base_t) if nullable else base_t,
            "description": f"{prefix}Schema: {uri}",
        }

    if default_val is not None:
        stub["default"] = deepcopy(default_val)
    return stub


def _summarize_discriminated_union(
    node: dict[str, Any],
    defs: dict[str, dict[str, Any]],
    *,
    field_desc: str | None = None,
    default_val: Any = None,
    nullable: bool = False,
) -> dict[str, Any]:
    """Collapse a `oneOf`/`discriminator` ref union into a single valid Draft 2020-12 object stub."""
    disc = node.get("discriminator") if isinstance(node.get("discriminator"), dict) else {}
    prop_name = disc.get("propertyName")
    mapping = disc.get("mapping") if isinstance(disc.get("mapping"), dict) else {}

    parts: list[str] = []
    if mapping:
        for val, ref in mapping.items():
            target = ref[len(_REF_PREFIX):] if isinstance(ref, str) and ref.startswith(_REF_PREFIX) else str(ref)
            parts.append(f"{val}->pvsyst://schemas/{target}")
    else:
        for br in node.get("oneOf") or ():
            if isinstance(br, dict) and isinstance(br.get(_REF_KEY), str) and br[_REF_KEY].startswith(_REF_PREFIX):
                target = br[_REF_KEY][len(_REF_PREFIX):]
                parts.append(f"pvsyst://schemas/{target}")

    desc_src = field_desc or (node.get("description") if isinstance(node.get("description"), str) else None)
    prefix = (_trim_desc(desc_src, 65).rstrip(".") + ". ") if desc_src else ""
    if prop_name and parts:
        body = f"Discriminated by '{prop_name}': [{', '.join(parts)}]."
    elif parts:
        body = f"One of: [{', '.join(parts)}]."
    else:
        body = "Tagged object union."

    stub: dict[str, Any] = {
        "type": ["object", "null"] if nullable else "object",
        "description": f"{prefix}{body}",
    }
    if default_val is not None:
        stub["default"] = deepcopy(default_val)
    return stub


def _is_ref_union_with_deferred(node: dict[str, Any], defs: dict[str, dict[str, Any]]) -> bool:
    if not isinstance(node, dict):
        return False
    one_of = node.get("oneOf")
    if not isinstance(one_of, list) or not one_of:
        return False
    if "discriminator" in node:
        return True
    return all(
        isinstance(b, dict)
        and isinstance(b.get(_REF_KEY), str)
        and b[_REF_KEY].startswith(_REF_PREFIX)
        and b[_REF_KEY][len(_REF_PREFIX):] in defs
        for b in one_of
    )


def compact_tool_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Compact a tool's exported JSON Schema and index its full `$defs` for on-demand reads."""
    full_compacted = _compact_node(schema, trim_descriptions=False)
    full_defs = full_compacted.get(_DEFS_KEY)
    if isinstance(full_defs, dict):
        _register_defs_in_catalog(full_defs)

    s = _compact_node(schema, trim_descriptions=True)
    defs = s.pop(_DEFS_KEY, None)
    if not isinstance(defs, dict) or not defs:
        return s

    def _should_keep_root(def_name: str) -> bool:
        if def_name in KEEP_ROOT_DEFS:
            return True
        raw_defn = defs[def_name]
        if "enum" in raw_defn:
            return True
        encoded = json.dumps(raw_defn, ensure_ascii=False)
        return len(encoded) <= _TINY_INLINE_DEF_BYTES and _REF_KEY not in encoded

    kept_roots: list[str] = []
    kept_set: set[str] = set()

    def _rewrite(node: Any, *, parent_def: str | None) -> Any:
        if isinstance(node, list):
            return [_rewrite(item, parent_def=parent_def) for item in node]
        if not isinstance(node, dict):
            return node

        # 1. Discriminated `oneOf` union -> single valid object stub (prevents overlapping oneOf & dangling mapping)
        if _is_ref_union_with_deferred(node, defs):
            return _summarize_discriminated_union(
                node,
                defs,
                field_desc=node.get("description") if isinstance(node.get("description"), str) else None,
                default_val=node.get("default"),
                nullable=False,
            )

        # 2. Nullable wrapper `anyOf: [<ref or discriminated oneOf>, {"type": "null"}]`
        if "anyOf" in node and isinstance(node["anyOf"], list):
            branches = node["anyOf"]
            non_null = [b for b in branches if b != {"type": "null"}]
            if len(non_null) == 1 and len(non_null) < len(branches) and isinstance(non_null[0], dict):
                branch = non_null[0]
                fdesc = node.get("description") if isinstance(node.get("description"), str) else None
                dval = node.get("default")
                if _is_ref_union_with_deferred(branch, defs):
                    return _summarize_discriminated_union(
                        branch, defs, field_desc=fdesc, default_val=dval, nullable=True
                    )
                ref = branch.get(_REF_KEY)
                if isinstance(ref, str) and ref.startswith(_REF_PREFIX):
                    target = ref[len(_REF_PREFIX):]
                    if target in defs:
                        if parent_def is None and _should_keep_root(target):
                            if target not in kept_set:
                                kept_set.add(target)
                                kept_roots.append(target)
                            return deepcopy(node)
                        return _summarize_deferred_def(
                            target, defs[target], field_desc=fdesc, default_val=dval, nullable=True
                        )

        # 3. Direct `$ref`
        ref = node.get(_REF_KEY)
        if isinstance(ref, str) and ref.startswith(_REF_PREFIX):
            target = ref[len(_REF_PREFIX):]
            if target in defs:
                if parent_def is None and _should_keep_root(target):
                    if target not in kept_set:
                        kept_set.add(target)
                        kept_roots.append(target)
                    return deepcopy(node)
                return _summarize_deferred_def(
                    target,
                    defs[target],
                    field_desc=node.get("description") if isinstance(node.get("description"), str) else None,
                    default_val=node.get("default"),
                    nullable=False,
                )

        # 4. Recurse into all schema-bearing children (never into literal values)
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in _LITERAL_KEYWORDS or k == "discriminator":
                out[k] = deepcopy(v)
            elif k in ("properties", "patternProperties", "dependentSchemas") and isinstance(v, dict):
                out[k] = {pk: _rewrite(pv, parent_def=parent_def) for pk, pv in v.items()}
            else:
                out[k] = _rewrite(v, parent_def=parent_def)
        return out

    rewritten_root = _rewrite(s, parent_def=None)

    final_defs: dict[str, Any] = {}
    for name in kept_roots:
        final_defs[name] = _rewrite(defs[name], parent_def=name)

    if final_defs:
        rewritten_root[_DEFS_KEY] = final_defs
    return rewritten_root


def _ensure_all_schema_models_loaded() -> None:
    """Deterministically populate `_SCHEMA_CATALOG` from all API schema/tool modules (deadlock-free)."""
    global _ALL_MODELS_LOADED
    if _ALL_MODELS_LOADED:
        return
    # Import all modules BEFORE taking `_catalog_lock` so import-time `@categorized_tool`
    # registration can never deadlock with catalog publication.
    from pydantic import BaseModel

    discovered: dict[str, dict[str, Any]] = {}
    for mod_name in _SCHEMA_SOURCE_MODULES:
        try:
            mod = import_module(mod_name)
        except Exception:
            _LOG.warning("Could not load schema module %s", mod_name, exc_info=True)
            continue
        for attr_name in sorted(vars(mod)):
            attr = getattr(mod, attr_name, None)
            if isinstance(attr, type) and issubclass(attr, BaseModel) and attr is not BaseModel:
                try:
                    raw = attr.model_json_schema()
                except Exception:
                    _LOG.warning("Could not generate schema for %s.%s", mod_name, attr_name, exc_info=True)
                    continue
                comp = _compact_node(raw, trim_descriptions=False)
                sub_defs = comp.pop(_DEFS_KEY, None)
                discovered.setdefault(attr.__name__, comp)
                if isinstance(sub_defs, dict):
                    for d_name in sorted(sub_defs):
                        discovered.setdefault(d_name, sub_defs[d_name])
    with _catalog_lock:
        if not _ALL_MODELS_LOADED:
            for name in sorted(discovered):
                _SCHEMA_CATALOG[name] = deepcopy(discovered[name])
                _SCHEMA_CATALOG_CI[name.casefold()] = name
            _ALL_MODELS_LOADED = True


def _build_self_contained_schema(name: str) -> dict[str, Any]:
    """Return a complete JSON Schema for `name` with all transitive & recursive `$defs` resolved."""
    with _catalog_lock:
        root = deepcopy(_SCHEMA_CATALOG[name])
        transitive: dict[str, dict[str, Any]] = {}
        refs: set[str] = set()
        _collect_refs(root, refs)
        queue: list[str] = sorted(refs)
        expanded: set[str] = set()
        while queue:
            cur = queue.pop(0)
            if cur in expanded:
                continue
            expanded.add(cur)
            defn = _SCHEMA_CATALOG.get(cur)
            if defn is None:
                continue
            copied = deepcopy(defn)
            transitive[cur] = copied
            nested_refs: set[str] = set()
            _collect_refs(copied, nested_refs)
            for nr in sorted(nested_refs):
                if nr not in expanded:
                    queue.append(nr)
    if transitive:
        root[_DEFS_KEY] = transitive
    return root


def get_schema_index_json() -> str:
    """Render `pvsyst://schemas/index` listing all available on-demand sub-schemas and bundles."""
    _ensure_all_schema_models_loaded()
    with _catalog_lock:
        entries: dict[str, dict[str, Any]] = {}
        for name in sorted(_SCHEMA_CATALOG):
            defn = _SCHEMA_CATALOG[name]
            props = defn.get("properties") if isinstance(defn.get("properties"), dict) else {}
            entry: dict[str, Any] = {
                "uri": f"pvsyst://schemas/{name}",
                "keys": list(props.keys()),
            }
            req = defn.get("required")
            if isinstance(req, list) and req:
                entry["required"] = list(req)
            entries[name] = entry
    payload = {
        "usage": "Read pvsyst://schemas/{schema_name} for any exact model or domain bundle.",
        "bundles": {b: f"pvsyst://schemas/{b}" for b in sorted(SCHEMA_BUNDLES)},
        "count": len(entries),
        "schemas": entries,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def get_schema_by_name_json(schema_name: str) -> str:
    """Render `pvsyst://schemas/{schema_name}` for a single model or logical domain bundle."""
    cleaned = (schema_name or "").strip()
    if not _SCHEMA_NAME_RE.fullmatch(cleaned):
        raise ValueError("Invalid schema name; expected 1-80 alphanumeric/underscore characters. Read pvsyst://schemas/index.")
    _ensure_all_schema_models_loaded()
    key_ci = cleaned.casefold()

    if key_ci == "index":
        return get_schema_index_json()

    if key_ci in SCHEMA_BUNDLES:
        prefixes = SCHEMA_BUNDLES[key_ci]
        with _catalog_lock:
            matched = sorted(
                n for n in _SCHEMA_CATALOG
                if any(p.lower() in n.lower() for p in prefixes)
            )
        bundle = {n: _build_self_contained_schema(n) for n in matched}
        return json.dumps({"bundle": key_ci, "count": len(bundle), "schemas": bundle}, ensure_ascii=False, indent=2)

    with _catalog_lock:
        canonical = _SCHEMA_CATALOG_CI.get(key_ci)
    if canonical is None:
        raise SchemaNotFoundError(f"Unknown schema {cleaned!r}. Read pvsyst://schemas/index for available names and bundles.")
    return json.dumps({"schema": canonical, "definition": _build_self_contained_schema(canonical)}, ensure_ascii=False, indent=2)


def register_schema_resources(server: Any) -> None:
    """Attach on-demand JSON Schema resources to ``server``."""
    @server.resource(
        "pvsyst://schemas/index",
        name="pvsyst_schemas_index",
        title="PVsyst Tool Sub-Schema Index",
        description="Compact directory of all deferred sub-model JSON Schemas and domain bundles (economics, design, scene, storage, repower).",
        mime_type="application/json",
    )
    def schemas_index_resource() -> str:
        return get_schema_index_json()

    @server.resource(
        "pvsyst://schemas/{schema_name}",
        name="pvsyst_schema_by_name",
        title="PVsyst On-Demand Sub-Schema",
        description="Full self-contained JSON Schema for any deferred sub-model (e.g. EconomicsFinancialConfig, GroundLayoutRequest, P50P90Spec) or domain bundle (economics, design, scene, storage, repower).",
        mime_type="application/json",
    )
    def schema_by_name_resource(schema_name: str) -> str:
        try:
            return get_schema_by_name_json(schema_name)
        except SchemaNotFoundError as exc:
            raise ResourceNotFoundError(str(exc)) from None
        except ValueError as exc:
            raise MCPError(code=_INVALID_PARAMS, message=str(exc)) from None
