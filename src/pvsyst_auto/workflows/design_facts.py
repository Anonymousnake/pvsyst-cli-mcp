"""Resolve explicitly labelled design facts without opening PVsyst or choosing a component proxy."""
from __future__ import annotations

import csv
import re
from collections import Counter, defaultdict
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from pathlib import Path

from pvsyst_auto.project.paths import safe_filename
from pvsyst_auto.workflows._conflict_impact import analyze_conflict_impacts
from pvsyst_auto.workflows._design_facts_extract import (
    _DASHES, _EQUIPMENT, _FIELDS, _Field, _INHERITED_MODEL_FIELDS, _INJECTION_LIMITS, _LABELS,
    _MAX_CHARS, _MAX_FACTS, _MAX_RECORDS, _MISSING, _NUMBER, _PdfPage, _SERIES_NOTE, _TAG,
    _TOPOLOGY, _UNITS, _VALUE, _WIRE, _conflict, _issue, _key, _question, _read_source, _warn,
)
from pvsyst_auto.workflows._design_quantity_scope import (
    COVERAGE_QUESTION, QUANTITY_FIELDS, check_quantity_coverage, quantity_identifiers, separate_quantities,
)
from pvsyst_auto.workflows._equipment_columns import EFFICIENCY_FIELD
from pvsyst_auto.workflows._equipment_options import associate_catalogue, equipment_options
from pvsyst_auto.workflows._equipment_text import superseded
from pvsyst_auto.workflows._installation_evidence import bind_installations
from pvsyst_auto.workflows._intake_conflicts import detect_intake_conflicts
from pvsyst_auto.workflows._intake_records import INTAKE_FIELDS, INTAKE_NUMERIC_FIELDS, TERM_FIELDS, collect_records
from pvsyst_auto.workflows._pv_fact_registers import register_records
from pvsyst_auto.workflows._source_wiring import merge_trackers
from pvsyst_auto.workflows._weather_csv_routing import needs_station_key


_AREA_M2_VALUE = re.compile(rf"(?P<number>{_NUMBER})\s*(?P<unit>m2)", re.I | re.ASCII)
_FEEDER = re.compile(rf"({_TAG})/MPPT ({_TAG}): ([1-9]|[1-5][0-9]|6[0-4])", re.I)
_LINK_FIELDS = {"string_connection", "feeder_summary"}
_FACT_LABELS = {**{name: name for name in _LINK_FIELDS | {"module.file_name", "inverter.file_name"} | INTAKE_FIELDS}, **_LABELS}


def _field(record):
    label = record.label_key
    if record.rating_evidence and EFFICIENCY_FIELD.fullmatch(label):
        return label
    if label in _INHERITED_MODEL_FIELDS and record.equipment:
        label = f"{record.equipment}.{label}"
    return _FACT_LABELS.get(label)


def _value(field, raw):
    text = raw.strip().translate(_DASHES)
    efficiency = EFFICIENCY_FIELD.fullmatch(field)
    if field not in _FIELDS and field not in INTAKE_NUMERIC_FIELDS and not efficiency:
        if field in {"module.file_name", "inverter.file_name"}:
            safe_filename(text, ".PAN" if field.startswith("module.") else ".OND")
        if not text or len(text) > 160 or any(ord(char) < 32 for char in text):
            raise ValueError("Expected a nonblank label of at most 160 characters")
        if field == "hemisphere":
            hemisphere = {"north": "north", "northern": "north", "northern hemisphere": "north", "北半球": "north",
                          "south": "south", "southern": "south", "southern hemisphere": "south", "南半球": "south"}.get(_key(text))
            if not hemisphere:
                raise ValueError("Identify the geographic hemisphere as north or south")
            return hemisphere, raw, "", ""
        if field == "string_connection" and not _WIRE.fullmatch(text):
            raise ValueError("Expected a labelled string, inverter and MPPT connection")
        if field == "feeder_summary" and not _FEEDER.fullmatch(text):
            raise ValueError("Expected an inverter, MPPT and feeder string count")
        if field == "weather.country_code" and not re.fullmatch(r"[a-zA-Z]{2}", text):
            raise ValueError("Expected a two-letter country code")
        if field in {"weather.csv_name", "weather.sit_name", "weather.met_name"}:
            safe_filename(text, "." + field[8:11])
        return (text.upper() if field == "weather.country_code" else text), raw, "", ""
    desc = _Field("%", 0, 100, ()) if efficiency else (
        INTAKE_NUMERIC_FIELDS[field] if field in INTAKE_NUMERIC_FIELDS else _FIELDS[field]
    )
    if re.search(r"[:=：]", text):
        raise ValueError(f"Expected one value for {field}; separate labelled fields with periods or semicolons")
    if field == "modules_per_string" and (note := _SERIES_NOTE.fullmatch(text)):
        text = note[1]
    match = _VALUE.fullmatch(text)
    if not match and desc.unit == "m²":
        match = _AREA_M2_VALUE.fullmatch(text)
    if not match:
        raise ValueError("Expected one decimal number with the stated unit")
    number, unit = match["number"], match["unit"].strip()
    conversion = _UNITS[desc.unit].get(_key(unit))
    if conversion is None:
        raise ValueError(f"Expected {desc.unit or 'a unitless count'}; found {unit or 'no unit'}")
    try:
        value = Decimal(number) * Decimal(str(conversion))
        if not Decimal(str(desc.minimum)) <= value <= Decimal(str(desc.maximum)):
            raise ValueError(f"Value outside {desc.minimum}–{desc.maximum} {desc.unit}".rstrip())
        if desc.integer and value != value.to_integral_value():
            raise ValueError("Expected an integer count")
        if field == "losses.dc_wiring_loss_pct" and value != value.quantize(Decimal("0.01")):
            raise ValueError("STC DC wiring loss requires 0.01 percentage-point resolution")
    except InvalidOperation as exc:
        raise ValueError("Invalid decimal number") from exc
    return int(value) if desc.integer else float(value), number, unit, desc.unit


def _same(first, second):
    if isinstance(first, str) and isinstance(second, str):
        return _key(first) == _key(second)
    if isinstance(first, bool) != isinstance(second, bool):
        return False
    return first == second


def _add_fact(report, field, value, *, status, raw=None, unit="", canonical_unit="", source=None, scope=None, depends=()):
    if len(report["facts"]) >= _MAX_FACTS:
        raise ValueError("Evidence exceeds the 1,000-fact limit; narrow the source set")
    fact = {
        "id": f"f{len(report['facts']) + 1}", "field": field, "value": value, "unit": canonical_unit,
        "raw_value": raw, "raw_unit": unit, "status": status, "source": source, "scope": scope or {},
        "depends_on": list(depends),
    }
    report["facts"].append(fact)
    return fact


def _collect(workspace, config, report, *, document_blocks=None):
    entries = []
    documents = []
    char_count = 0
    order = {entry["id"]: index for index, entry in enumerate(config["sources"])}
    for entry in sorted(config["sources"], key=needs_station_key):
        field = f"design_sources.sources.{entry['id']}"
        try:
            source, blocks = _read_source(workspace, entry, report, documents=documents)
            char_count += sum(len(block.text) for block in blocks)
            if char_count > _MAX_CHARS:
                raise ValueError("Combined extracted material exceeds 300,000 characters")
            rows = []
            effective = {**source.entry, "_model_selectors": {
                equipment: config.get(f"{equipment}_model") for equipment in _EQUIPMENT
            }}
            if source.format in {"pan", "ond"}:
                effective["equipment"] = "module" if source.format == "pan" else "inverter"
            for block in blocks:
                for record in collect_records(block, source, effective, report):
                    if len(entries) + len(rows) >= _MAX_RECORDS:
                        raise ValueError("Source set exceeds the 6,000-record limit")
                    rows.append((source, record))
            entries.extend(rows)
            if source.format in ('txt', 'csv', 'text'):
                documents.extend((source, block) for block in blocks)
        except FileNotFoundError:
            _issue(report, field, "Source not found. Use the exact workspace-relative path, e.g. UserData/readings.csv or Meteo/weather.csv; no folders are searched.")
        except (ValueError, OSError, csv.Error, RuntimeError) as exc:
            _issue(report, field, f"Cannot read source: {exc}" if not isinstance(exc, OSError) else "Cannot open or read the workspace source")
        except Exception as exc:
            if not type(exc).__module__.startswith("pypdf"):
                raise
            _issue(report, field, f"Malformed PDF ({type(exc).__name__})")
    report["sources"].sort(key=lambda item: order[item["id"]])
    for records in (entries, documents):
        records.sort(key=lambda item: order[item[0].entry["id"]])
    register_records(documents, entries, report, _MAX_RECORDS)
    if document_blocks is not None:
        document_blocks.extend(documents)
    return entries


def _groups(rows):
    return {_key(row.group): row.group for _, row in rows if row.group and _field(row)}


def _selection(config, spec, report, rows):
    groups = _groups(rows)
    report['groups'] = sorted(groups.values(), key=_key)
    group = _key(config.get("group")) if config.get("group") else None
    if group is None and len(groups) == 1:
        group = next(iter(groups))
    if (group is None and len(groups) > 1) or (group and group not in groups):
        _issue(report, "design_sources.group", "Select one exact group supported by the documents")
        return {}, []
    scoped_docs = {source.entry["id"] for source, row in rows if row.group and _field(row)}
    array_fields = _TOPOLOGY | _LINK_FIELDS | {"target_dc_kw", "dc_wire_length_m", "dc_wiring_equivalent_mohm", "losses.dc_wiring_loss_pct"}
    rows = [(source, row) for source, row in rows if (row.group is not None and _key(row.group) == group)
            or (row.group is None and not (source.entry["id"] in scoped_docs and _field(row) in array_fields))]
    rows = list(associate_catalogue(rows))
    installed = bind_installations(rows, report)
    selection = {"group": groups.get(group)}
    for role in _EQUIPMENT:
        incoming = _get(spec, f"{role}.model")
        chosen = config.get(f"{role}_model")
        if chosen and incoming and not _same(chosen, incoming):
            _issue(report, f"{role}.model", "Explicit spec and source model selector disagree")
        models, pdf_models = {}, {}
        catalogue = False
        for source, row in rows:
            field = _field(row) or ""
            if field == f"{role}.model":
                model = row.value
            elif row.model and row.equipment == role:
                model = row.model
            else:
                continue
            if isinstance(row.block, _PdfPage) and row.column:
                if field.startswith(role + "."):
                    pdf_models[_key(model)] = model, source.entry["id"], row.block.page, row.line
            else:
                models[_key(model)] = model
                catalogue |= "header_line" in row.metadata
        exact = chosen or incoming
        if role in installed:
            if len(installed[role]) > 1:
                _issue(report, f"{role}.model", "Separate distinct installed models into scoped equipment groups")
            elif not exact:
                exact = next(iter(installed[role].values()))
            elif _key(exact) not in installed[role]:
                _issue(report, f"{role}.model", "Requested model differs from the installed equipment register")
        if exact or not models and len(pdf_models) == 1:
            models.update({key: item[0] for key, item in pdf_models.items()})
        elif not models and pdf_models:
            _, source_id, page, line = next(iter(pdf_models.values()))
            _warn(report, f"design_sources.sources.{source_id}",
                  f"PDF page {page}, line {line}: multiple {role} model columns; select an exact model to bind ratings.")
        if exact and _key(exact) not in models and (chosen or models):
            _issue(report, f"{role}.model", "Exact model was not found in the selected material; suffixes and grid variants are significant")
        if not exact and len(models) > 1:
            _issue(report, f"{role}.model", "Multiple exact models found; supply the model selector or a scoped equipment table")
        if not exact and catalogue and len(models) == 1:
            _question(report, f"{role}.model", "Confirm the exact catalogue model before using its ratings.")
        selection[role] = exact or (next(iter(models.values())) if len(models) == 1 and not catalogue else None)
    options = equipment_options(rows, selection, _value)
    if options:
        report["equipment_options"] = options
    return selection, rows


def _records_to_facts(report, selection, rows):
    """Bind synthesized links to the same table row, never to a similarly numbered line in another block."""
    local_models = defaultdict(dict)
    table_scopes = {}
    selected_catalogues = set()
    installed = defaultdict(set)
    suppliers = defaultdict(set)
    for source, row in rows:
        if row.quantity_scope:
            table_scopes[source.entry["id"], id(row.block), row.line] = row.quantity_scope
        field = _field(row)
        if field in ("module.model", "inverter.model"):
            role = field.split(".")[0]
            identity = _key(row.value)
            local_models[(source.entry["id"], row.group, role)][identity] = row.value
            if row.metadata.get("installed"):
                installed[role].add(identity)
            elif (source.entry["kind"] == "datasheet" or source.entry.get("equipment") or source.format in {"pan", "ond"}
                  or row.column) and not superseded(source.entry):
                suppliers[source.entry["id"], role].add(identity)
            if "header_line" in row.metadata and _same(row.value, selection.get(role)):
                selected_catalogues.add(role)
        if row.model and row.equipment:
            local_models[(source.entry["id"], row.group, row.equipment)][_key(row.model)] = row.model
    unmatched = {(name, role) for (name, role), models in suppliers.items()
                 if role in installed and models.isdisjoint(installed[role])}
    facts = defaultdict(list)
    for source, row in rows:
        if not (field := _field(row)):
            continue
        role = field.split(".")[0]
        model = row.model
        if model and row.equipment and field in _TOPOLOGY | {"target_dc_kw"} and not _same(model, selection.get(row.equipment)):
            continue
        if role in _EQUIPMENT:
            if row.equipment and role != row.equipment:
                _issue(report, field, f"Source {source.entry['id']} labels the wrong equipment role")
                continue
            known = local_models[(source.entry["id"], row.group, role)]
            if field == f"{role}.model":
                model = row.value
            elif model is None and len(known) == 1:
                model = next(iter(known.values()))
            if model is None:
                _question(report, field, f"Identify the exact equipment model for {source.entry['id']}, line {row.line}.")
                continue
            registry = (row.metadata.get("installed") or role in selected_catalogues and row.metadata.get("identity_register")
                        or field == f"{role}.model" and (source.entry["id"], role) in unmatched)
            if not registry and not _same(model, selection.get(role)):
                continue
        where = source.evidence(row)
        where["label"] = row.label[:160]
        if field == f"{role}.model" and where.get("ambiguous_identity"):
            _issue(report, field, f"{model} has ambiguous {where['ambiguous_identity']} evidence; provide one complete order code.")
        if field == f"{role}.model" and superseded(where):
            _issue(report, field, f"{model} has superseded evidence in {where['source_id']}; supply the current schedule.")
        if field == f"{role}.model" and _key(where.get("status", "")) in {
            "held", "hold", "on hold", "stock only", "withdrawn", "unavailable", "not offered",
        }:
            _issue(report, field, f"{model} is marked {where['status']} by {where['source_id']}, line {where['status_line']}; confirm eligibility.")
        scope = {key: val for key, val in (("equipment", role if role in _EQUIPMENT else None), ("group", row.group),
                                           ("model", model), ("feeder", row.feeder)) if val}
        source_field = field
        if field in _LINK_FIELDS and not where.get('wiring_sources') and (
                identifiers := table_scopes.get((source.entry["id"], id(row.block), row.line))):
            scope.update(identifiers)
            field = f"local.{field}"
        elif field in QUANTITY_FIELDS or field in TERM_FIELDS:
            scope.update(row.quantity_scope)
        status = "transcribed" if row.block.page and row.block.region else source.entry.get("kind")
        if _key(row.value) in _MISSING:
            _question(report, field, f"Supply the missing value in {source.entry['id']}, line {row.line}.")
            facts[field].append(_add_fact(report, field, None, status="unknown", raw=row.value, source=where, scope=scope))
            continue
        if field in {"module.file_name", "inverter.file_name"} and source.format not in {"pan", "ond"}:
            continue
        if source.format in {"pan", "ond"}:
            status = "native_component"
        try:
            value, raw, unit, canonical = _value(source_field, row.value)
        except ValueError as exc:
            fact = _add_fact(report, field, None, status="invalid", raw=row.value, source=where, scope=scope)
            facts[field].append(fact)
            _issue(report, field, f"{source.entry['id']}, line {row.line}: {exc}")
            continue
        if row.original and facts[field]:
            previous = facts[field][-1]
            if (_same(previous["value"], value) and previous["scope"] == scope
                    and previous["source"] == {**where, "label": previous["source"]["label"]}):
                continue
        if "header_line" in where:
            unit = where.get("unit", unit)
        depends = ()
        if "basis_source" in where:
            status = "derived"
            depends = (facts["inverter.nominal_ac_kw"][-1]["id"],)
        if role in _EQUIPMENT and superseded(where):
            status = "superseded"
        if where.get("ambiguous_identity"):
            status = "ambiguous"
        facts[field].append(_add_fact(report, field, value, status=status, raw=raw, unit=unit, canonical_unit=canonical,
                                      source=where, scope=scope, depends=depends))
        if row.column and row.model and field != f"{role}.model" and role in _EQUIPMENT and not any(
            fact["source"]["source_id"] == source.entry["id"] for fact in facts[f"{role}.model"]
        ):
            facts[f"{role}.model"].append(_add_fact(report, f"{role}.model", model, status=status, raw=row.column, source=where, scope=scope))
    for role in sorted(selected_catalogues):
        nameplate = "module.pnom_wp" if role == "module" else "inverter.nominal_ac_kw"
        if not facts.get(nameplate):
            _question(report, nameplate, f"Supply the exact-model nameplate rating and unit for {selection[role]}.")
    return facts


def _resolve_facts(report, facts, config):
    values = {}
    choices = dict(config.get('select_sources') or {})
    if config.get('inverter_rating_source'):
        if choices.setdefault('inverter.nominal_ac_kw', config['inverter_rating_source']) != config['inverter_rating_source']:
            _issue(report, 'design_sources', 'Conflicting inverter rating selectors')
    for field, choice in choices.items():
        if field in _LINK_FIELDS | TERM_FIELDS or not any(f['source']['source_id'] == choice and f['source']['kind'] != 'assumption'
                and f['status'] not in {'invalid', 'unknown', 'ambiguous', 'superseded'} for f in facts.get(field, ())):
            if field == "module_count" and not facts.get(field) and any(
                fact["field"] == field and fact["source"]["source_id"] == choice and quantity_identifiers(fact)
                for fact in report["facts"]
            ):
                _issue(report, field, f"Selecting a local source cannot establish a project total. {COVERAGE_QUESTION}")
            else:
                _issue(report, 'design_sources.select_sources', f'No eligible source {choice} for {field}')
    for field, candidates in facts.items():
        if not candidates or field in _LINK_FIELDS | TERM_FIELDS or any(fact["status"] == "invalid" for fact in candidates):
            continue
        candidates = [fact for fact in candidates if fact["status"] != "unknown"]
        live = [fact for fact in candidates if fact["status"] not in {"superseded", "ambiguous"}]
        if not live:
            if candidates and any(not _same(candidates[0]["value"], fact["value"]) for fact in candidates):
                _conflict(report, field, candidates, "Conflicting inactive or ambiguous evidence cannot establish this rating.")
            continue
        preferred = [f for f in live if f['source']['source_id'] == choices.get(field) and f['source']['kind'] != 'assumption']
        first = (preferred or live)[0]
        mixed_grid_basis = False
        if field == "grid_export_limit_kw":
            explicit = [fact for fact in candidates if _key(fact["source"]["label"]) in _INJECTION_LIMITS]
            mixed_grid_basis = 0 < len(explicit) < len(candidates)
            if mixed_grid_basis and (not preferred or any(fact not in explicit for fact in preferred)):
                _conflict(report, field, candidates, "Select a separate source for the active grid injection limit; "
                          "an AC capacity approval is not an export control.")
                continue
        if not mixed_grid_basis and all(_same(first["value"], fact["value"]) for fact in candidates):
            values[field] = first
            continue
        locked = preferred[0] if preferred and all(_same(preferred[0]["value"], f["value"]) for f in preferred) else None
        message = ("Capacity approval and active injection limit have different meanings; review the selected source."
                   if mixed_grid_basis else "Sources disagree on the selected field; review the cited evidence.")
        _conflict(report, field, candidates, message, selected=locked)
        if locked:
            values[field] = locked
    return values


def _derive(report, values, facts, field, value, dependencies, *, unit="", status="derived"):
    if field not in values and any(fact["status"] != "unknown" for fact in facts.get(field, ())):
        return
    fact = _add_fact(report, field, value, status=status, canonical_unit=unit, depends=[item["id"] for item in dependencies])
    if field in values and not _same(values[field]["value"], value):
        _conflict(report, field, [values.pop(field), fact], "Derived value conflicts with the stated value.")
        facts[field].append(fact)
    elif field not in values:
        values[field] = fact


def _port_order(port):
    inverter, label = port
    return inverter, int(label) if label.isdigit() else 0, label


def _complete_feeder_registers(report, values, facts, connections):
    totals = {fact["source"]["source_id"]: fact for fact in facts.get("string_count", ()) if fact["scope"].get("feeder")}
    registers = defaultdict(dict)
    complete = True
    for key, string, fact in connections:
        source_id = fact["source"]["source_id"]
        register = registers[source_id]
        if previous := register.get(key):
            _conflict(report, "string_connection", [previous, fact], f"{source_id}: duplicate physical string {string} in the feeder register.")
            complete = False
        else:
            register[key] = fact
    for source_id, register in registers.items():
        total = totals.get(source_id)
        if not total:
            _question(report, "string_count", f"{source_id}: confirm the feeder total before using these connections as a complete register.")
            complete = False
        elif total["value"] != len(register):
            _conflict(report, "string_count", [total, *register.values()],
                      f"{source_id}: feeder total states {total['value']} strings but the register identifies {len(register)} distinct strings.")
            values.pop("string_count", None)
            values.pop("module_count", None)
            complete = False
    return complete and bool(registers) and not _topology_blocked(report)


def _topology(report, values, facts):
    feeders = {_key(fact["scope"]["feeder"]) for fact in facts.get("modules_per_string", ()) if fact["scope"].get("feeder")}
    if len(feeders) > 1:
        _issue(report, "feeder_summary", "Multiple physical feeders in one scope; select separate groups before using feeder totals or string tags.")
        for field in _TOPOLOGY:
            values.pop(field, None)
        return
    links = {}
    connections = []
    evidence = defaultdict(list)
    disputed_links = False
    for fact in facts.get("string_connection", []):
        if fact["status"] in ("unknown", "invalid"):
            continue
        string, inverter, mppt = _WIRE.fullmatch(fact["value"]).groups()
        key = _key(string)
        if feeders and fact["scope"].get("feeder"):
            connections.append((key, string, fact))
        port = (_key(inverter), _key(mppt))
        previous_port, previous = links.setdefault(key, (port, fact))
        if previous_port != port:
            _conflict(report, "string_connection", [previous, fact], f"String {string} is connected to more than one input.")
            disputed_links = True
            continue
        evidence[port].append(fact)
    if disputed_links or (feeders and not _complete_feeder_registers(report, values, facts, connections)):
        return
    ports = Counter(port for port, _ in links.values())
    register = []
    for fact in facts.get("feeder_summary", []):
        if fact["status"] in ("unknown", "invalid"):
            continue
        if "register" in fact["source"]:
            register.append(fact)
            continue
        inverter, mppt, count = _FEEDER.fullmatch(fact["value"]).groups()
        port = (_key(inverter), _key(mppt))
        if port in ports and ports[port] != int(count):
            _conflict(report, "feeder_summary", [*evidence[port], fact],
                      f"{inverter}/MPPT {mppt} has conflicting string counts: {ports[port]} and {count}.")
            return
        ports[port] = int(count)
        evidence[port].append(fact)
    if not merge_trackers(register, ports, evidence, report):
        return
    if ports:
        dependencies = [fact for records in evidence.values() for fact in records]
        _derive(report, values, facts, "string_count", sum(ports.values()), dependencies)
        if feeders and "string_count" not in values:
            return
        per_inverter = Counter(inverter for inverter, tracker in ports)
        _derive(report, values, facts, "inverter_count", len(per_inverter), dependencies)
        _derive(report, values, facts, "used_mppt_count", len(ports), dependencies)
        if "used_mppts_per_inverter" in values and len(set(per_inverter.values())) > 1:
            _conflict(report, "used_mppts_per_inverter", [values.pop("used_mppts_per_inverter"), *dependencies],
                      "Declared uniform MPPT count per inverter conflicts with the drawing.")
        if len(set(ports.values())) == 1:
            _derive(report, values, facts, "strings_per_mppt", next(iter(ports.values())), dependencies)
        elif "strings_per_mppt" in values:
            _conflict(report, "strings_per_mppt", [values.pop("strings_per_mppt"), *dependencies], "Declared uniform MPPT allocation conflicts with the drawing.")
        allocation = {f"{inv}/{port}": ports[inv, port] for inv, port in sorted(ports, key=_port_order)}
        _derive(report, values, facts, "mppt_allocation", allocation, dependencies)
    for local, total in (('strings_per_inverter', 'string_count'), ('used_mppts_per_inverter', 'used_mppt_count')):
        if local not in values:
            continue
        if 'inverter_count' not in values:
            _issue(report, 'inverter_count', f'Confirm the inverter count before using {local} as station wiring.')
        elif values[local]['value'] * values['inverter_count']['value'] > _FIELDS[total].maximum:
            _issue(report, total, 'Per-inverter wiring exceeds the supported project count.')
        else:
            _multiply(report, values, facts, total, local, 'inverter_count')
    if not ports and 'used_mppt_count' in values and 'strings_per_mppt' in values:
        if values['used_mppt_count']['value'] * values['strings_per_mppt']['value'] <= _FIELDS['string_count'].maximum:
            _multiply(report, values, facts, 'string_count', 'used_mppt_count', 'strings_per_mppt')
    if 'modules_per_string' not in values and 'module_count' in values and 'string_count' in values:
        a, b = (values[k] for k in ('module_count', 'string_count'))
        length, left = divmod(a['value'], b['value'])
        if not left and 1 <= length <= 200 and values.get('uniform_strings', {}).get('value') == 1:
            _derive(report, values, facts, 'modules_per_string', length, (a, b, values['uniform_strings']))
    _multiply(report, values, facts, "module_count", "modules_per_string", "string_count")
    if all(k in values for k in ("module_count", "modules_per_string")) and "string_count" not in values and not any(fact["status"] != "unknown" for fact in facts.get("string_count", ())):
        a, b = (values[k] for k in ("module_count", "modules_per_string"))
        quotient, remainder = divmod(a["value"], b["value"])
        if not remainder and 1 <= quotient <= _FIELDS["string_count"].maximum:
            _derive(report, values, facts, "string_count", quotient, (a, b))
        else:
            _conflict(report, "string_count", [a, b], "Module count is not a supported whole number of strings.")


def _check_ratings(spec, report, values, facts):
    """Evaluate equipment-dependent facts against the resolved wiring and its original citations."""
    if "module_count" in values and "module.pnom_wp" in values:
        count, rating = values["module_count"], values["module.pnom_wp"]
        power = float(Decimal(str(rating["value"])) * count["value"] / 1000)
        target = values.get("target_dc_kw")
        if not target or abs(power - target["value"]) > 0.00050001:
            if target and spec.get("purpose") == "new_design":
                difference = round(power - target["value"], 9)
                if report.get("capacity_difference_kw") != difference:
                    report["capacity_difference_kw"] = difference
                    _warn(report, "target_dc_kw", f"Nameplate inventory gives {power:g} kWp, different from the requested design target")
            else:
                _derive(report, values, facts, "target_dc_kw", power, (count, rating), unit="kWp")
    if "target_dc_kw" not in values:
        if ratio := values.pop("dc_ac_ratio", None):
            ratio.update(status="invalid", value=None)
        if "target_dc_kw" in report["applied"]:
            report["applied"].pop("target_dc_kw")
            spec.pop("target_dc_kw", None)
    if "inverter.total_nominal_ac_kw" not in values:
        _multiply(report, values, facts, "inverter.total_nominal_ac_kw", "inverter_count", "inverter.nominal_ac_kw", unit="kW")
    ceiling = values.get('inverter.max_ac_kw')
    if ceiling and 'inverter.total_continuous_ac_kw' not in values:
        source = ceiling.get('source') or {}
        if 'continuous' in _key(source.get('original_label') or source.get('label', '')):
            _multiply(report, values, facts, 'inverter.total_continuous_ac_kw', 'inverter_count', 'inverter.max_ac_kw', unit='kW')
    if "dc_ac_ratio" not in values and all(key in values for key in ("target_dc_kw", "inverter.total_nominal_ac_kw")):
        dc, ac = (values[key] for key in ("target_dc_kw", "inverter.total_nominal_ac_kw"))
        _derive(report, values, facts, "dc_ac_ratio", round(dc["value"] / ac["value"], 9), (dc, ac))
    _physical_checks(report, values)
    project = {**report, "facts": [fact for fact in report["facts"] if not quantity_identifiers(fact)]}
    analyze_conflict_impacts(spec, project, values)
    for key in ("issues", "warnings", "conflicts", "conflict_impacts"):
        report[key] = project[key]
    report["resolved"] = {field: fact["id"] for field, fact in values.items()}


def _multiply(report, values, facts, field, left, right, *, unit=""):
    if left in values and right in values:
        a, b = values[left], values[right]
        exact = Decimal(str(a["value"])) * Decimal(str(b["value"]))
        value = int(exact) if not unit else float(exact)
        _derive(report, values, facts, field, value, (a, b), unit=unit)


def _physical_checks(report, values):
    for left, right, relation in (
        ("module.voc_v", "module.vmp_v", "gt"), ("module.isc_a", "module.imp_a", "ge"),
        ("inverter.max_ac_kw", "inverter.nominal_ac_kw", "ge"),
        ("inverter.max_apparent_kva", "inverter.nominal_ac_kw", "ge"),
        ("inverter.max_apparent_kva", "inverter.max_ac_kw", "ge"),
        ("inverter.max_dc_voltage_v", "inverter.start_voltage_v", "ge"),
        ("inverter.full_power_max_v", "inverter.full_power_min_v", "gt"),
        ("inverter.port_max_short_circuit_current_a", "inverter.port_max_operating_current_a", "ge"),
        ("inverter.unit_max_short_circuit_current_a", "inverter.unit_max_operating_current_a", "ge"),
        ("inverter.mppt_max_v", "inverter.mppt_min_v", "gt"), ("inverter.max_dc_voltage_v", "inverter.mppt_max_v", "ge"),
        ("inverter.mppt_max_short_circuit_current_a", "inverter.mppt_max_operating_current_a", "ge"),
    ):
        if left in values and right in values:
            a, b = values[left]["value"], values[right]["value"]
            if (a <= b if relation == "gt" else a < b):
                _conflict(report, left, [values[left], values[right]], f"{left} must be {'greater than' if relation == 'gt' else 'at least'} {right}.")
    if all(field in values for field in ("module.vmp_v", "module.imp_a", "module.pnom_wp")):
        voltage, current, power = (values[field] for field in ("module.vmp_v", "module.imp_a", "module.pnom_wp"))
        if abs(voltage["value"] * current["value"] / power["value"] - 1) > 0.03:
            _conflict(report, "module.pnom_wp", [power, voltage, current], "STC power differs from Vmp × Imp by more than 3%.")
    if "used_mppt_count" in values and "inverter.mppt_count" in values and "inverter_count" in values:
        used, available, count = (values[key] for key in ("used_mppt_count", "inverter.mppt_count", "inverter_count"))
        per_inverter = Counter(key.rsplit("/", 1)[0] for key in values.get("mppt_allocation", {}).get("value", {}))
        if used["value"] > available["value"] * count["value"] or any(n > available["value"] for n in per_inverter.values()):
            _conflict(report, "used_mppt_count", [used, available, count], "Drawing uses more MPPT inputs than the inverter configuration provides.")

    slots = values.get("mppt_allocation", {}).get("value", {})
    parallel = max(slots.values()) if slots else values.get("strings_per_mppt", {}).get("value")
    sockets = values.get("inverter.ports_per_mppt")
    if sockets and parallel and parallel > sockets["value"]:
        _conflict(report, "strings_per_mppt", [values.get("mppt_allocation") or values["strings_per_mppt"], sockets],
                  "More parallel strings than available inverter sockets per MPPT. Confirm the physical terminations.")
    for quantity, multiplier, boundary, less in (
        ("module.voc_v", "modules_per_string", "inverter.max_dc_voltage_v", False),
        ("module.vmp_v", "modules_per_string", "inverter.mppt_max_v", False),
        ("module.vmp_v", "modules_per_string", "inverter.mppt_min_v", True),
        ("module.imp_a", None, "inverter.mppt_max_operating_current_a", False),
        ("module.isc_a", None, "inverter.mppt_max_short_circuit_current_a", False),
    ):
        count = values.get(multiplier, {}).get("value") if multiplier else parallel
        if quantity not in values or boundary not in values or count is None:
            continue
        actual, limit = values[quantity]["value"] * count, values[boundary]["value"]
        if (actual < limit if less else actual > limit):
            scale = values.get(multiplier) if multiplier else (values.get("mppt_allocation") or values.get("strings_per_mppt"))
            _conflict(report, boundary, [values[quantity], values[boundary], scale],
                      f"STC wiring implies {actual:.6g} {values[boundary]['unit']}, outside the declared limit of {limit:g}.")


def _get(spec, path):
    current = spec
    for key in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _put(spec, report, path, value):
    keys = path.split(".")
    current = spec
    for key in keys[:-1]:
        if current.get(key) is None:
            current[key] = {}
        current = current[key]
        if not isinstance(current, dict):
            _issue(report, path, "Explicit spec has an incompatible parent object")
            return
    old = current.get(keys[-1])
    if old is None:
        current[keys[-1]] = value
        report["applied"][path] = value
    elif not _same(old, value):
        _issue(report, path, "Explicit spec and source-derived value disagree; explicit value retained")


def _apply_equipment(spec, report, values):
    for role in _EQUIPMENT:
        filename = values.get(f"{role}.file_name")
        model = values.get(f"{role}.model", {}).get("value")
        maker = values.get(f"{role}.manufacturer", {}).get("value")
        old_model, old_maker = (_get(spec, f"{role}.{key}") for key in ("model", "manufacturer"))
        for key, old, new in (("model", old_model, model), ("manufacturer", old_maker, maker)):
            if old is not None and new is not None and not _same(old, new):
                _issue(report, f"{role}.{key}", "Explicit equipment identity disagrees with source evidence")
        if _get(spec, f"{role}.file_name") is not None:
            if filename:
                _put(spec, report, f"{role}.file_name", filename["value"])
            else:
                _question(report, f"{role}.file_name", "Verify the specified component file matches the document model and ratings.")
            continue
        if filename and old_model is None and old_maker is None:
            _put(spec, report, f"{role}.file_name", filename["value"])
        elif model and maker:
            _put(spec, report, f"{role}.model", model)
            _put(spec, report, f"{role}.manufacturer", maker)
        elif not (old_model and old_maker):
            _question(report, role, "Provide the exact manufacturer and model, or a matching workspace component filename.")


def _topology_blocked(report):
    fields = _TOPOLOGY | _LINK_FIELDS | {"subarrays"}
    return any(item["field"].split(".")[0] in fields for item in report["issues"])


def _apply_topology(spec, report, values):
    layout = {key: values[key]["value"] for key in sorted(_TOPOLOGY | {"mppt_allocation"}) if key in values}
    report["topology"] = layout
    length, strings, inverters, used, uniform = (layout.get(key) for key in (
        "modules_per_string", "string_count", "inverter_count", "used_mppt_count", "strings_per_mppt"))
    ports = layout.get("mppt_allocation", {})
    allocation = None
    if ports and inverters == 1:
        labels = [key.rsplit("/", 1)[1] for key in ports]
        if all(label == str(index) for index, label in enumerate(labels, 1)):
            allocation = list(ports.values())
        else:
            field = "physical_endpoints" if spec.get("subarrays") else "subarrays"
            _question(report, field, "Confirm physical MPPT order; input labels must run from 1 without gaps or ambiguity.")
    if spec.get("subarrays") is not None:
        existing = spec["subarrays"]
        if layout and existing:
            from pvsyst_auto.workflows._source_totals import verify_source_totals
            try:
                verify_source_totals(existing, layout, report)
            except (ValueError, KeyError, TypeError) as exc:
                _issue(report, 'subarrays', str(exc))
        if len(existing) == 1 and allocation is not None and existing[0].get('strings_per_mppt') is not None:
            if not _same(existing[0]['strings_per_mppt'], allocation):
                _issue(report, 'subarrays.0.strings_per_mppt', 'Explicit subarray disagrees with source wiring')
        return
    if ports and inverters == 1 and allocation is None:
        return
    if not ports and any((fact.get("source") or {}).get("feeder") for fact in report["facts"]):
        _question(report, "subarrays", "Confirm the complete, unique feeder register before applying physical wiring.")
        return
    if any(spec.get(key) is not None for key in ("capacity", "electrical_design", "template_project")) or spec.get("sizing_mode") == "auto_from_components":
        if strings:
            _question(report, "subarrays", "Reconcile the solved or template wiring with the source topology.")
        return
    if spec.get("scope") not in (None, "fixed_unshaded_grid", "ground_sheds", "ground_tracker"):
        _question(report, "subarrays", "Map the extracted wiring manually for this design scope.")
        return
    if not all(item is not None for item in (length, strings, inverters, used)) or (not ports and uniform is None):
        _question(report, "subarrays", "Confirm string length, string and inverter counts, and wiring per used MPPT.")
        return
    if inverters != 1:
        _question(report, "subarrays", "Provide an explicit plan for the source's multi-inverter wiring.")
        return
    if used > 256 or strings > 100000:
        _issue(report,'subarrays','Split aggregate counts into explicit native subarrays or use a network')
        return
    if not ports:
        allocation = [uniform] * used
    if sum(allocation) != strings or len(allocation) != used:
        _issue(report, "subarrays", "MPPT allocation does not agree with the supported string and input counts")
        return
    if report['issues']:
        return
    _put(spec, report, "subarrays", [{"label": "Array 1", "n_mod_serie": length, "n_string_ch": strings,
                                      "n_inverter": inverters, "n_inv_mppt": used, "strings_per_mppt": allocation}])


def _convert_azimuth(spec, report, values, facts):
    bearing = values.get("azimuth_bearing")
    if not bearing:
        return
    hemisphere = values.get("hemisphere")
    latitude = values.get("weather.latitude")
    explicit = _get(spec, "weather.latitude")
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and -90 <= explicit <= 90:
        if latitude and not _same(explicit, latitude["value"]):
            _issue(report, "azimuth", "Cannot convert north-based azimuth with conflicting source and explicit site latitude")
            return
        if latitude is None and explicit:
            latitude = _add_fact(report, "weather.latitude", explicit, status="explicit_spec", raw=explicit,
                                 unit="°", canonical_unit="°", source={"spec_field": "weather.latitude"})
    if any(item["field"] in {"weather.latitude", "hemisphere"} for item in report["issues"]):
        return
    if latitude and latitude["value"]:
        side = "north" if latitude["value"] > 0 else "south"
        if hemisphere and hemisphere["value"] != side:
            _conflict(report, "hemisphere", [hemisphere, latitude], "Declared hemisphere contradicts the signed site latitude.")
            return
        hemisphere = hemisphere or latitude
    elif hemisphere:
        side = hemisphere["value"]
    else:
        _question(report, "azimuth", "Provide the site hemisphere or a nonzero signed latitude for conversion from north-based bearing.")
        return
    angle = Decimal(str(bearing["value"]))
    angle = angle - 180 if side == "north" else -angle
    if angle <= -180:
        angle += 360
    if "azimuth" in values and abs(angle) == abs(values["azimuth"]["value"]) == 180:
        angle = values["azimuth"]["value"]
    _derive(report, values, facts, "azimuth", float(angle), (bearing, hemisphere), unit="°")


def _apply_target(spec, report, values):
    if "target_dc_kw" in values:
        _put(spec, report, "target_dc_kw", values["target_dc_kw"]["value"])
    for path in ("capacity.target_dc_kw", "electrical_design.target_dc_kw"):
        supplied, resolved = _get(spec, path), _get(spec, "target_dc_kw")
        if supplied is not None and resolved is not None and not _same(supplied, resolved):
            _issue(report, path, "Explicit nested target disagrees with source capacity")


def revalidate_equipment(spec, report):
    """Recheck the selected group's evidence after filling previously unknown ratings."""
    facts = defaultdict(list)
    values = {}
    for fact in report["facts"]:
        if quantity_identifiers(fact):
            continue
        field = fact["field"]
        facts[field].append(fact)
        if report["resolved"].get(field) == fact["id"]:
            values[field] = fact
    previous_target = values.get("target_dc_kw")
    _check_ratings(spec, report, values, facts)
    if not previous_target and "target_dc_kw" in values:
        _apply_target(spec, report, values)
    if "subarrays" in report["applied"] and _topology_blocked(report):
        report["applied"].pop("subarrays")
        spec.pop("subarrays", None)
        if "losses.dc_wiring" in report["applied"]:
            report["applied"].pop("losses.dc_wiring")
            spec["losses"].pop("dc_wiring")
            _apply_wiring_losses(spec, report, values)


def _apply_values(spec, config, report, values):
    if any(conflict["field"] in TERM_FIELDS for conflict in report["conflicts"]):
        return
    direct = {"year", "tilt", "azimuth", "losses.dc_wiring_loss_pct"}
    for field, fact in values.items():
        if field in direct or field.startswith("weather."):
            if field == "azimuth" and isinstance(spec.get("azimuth"), (int, float)) and abs(spec["azimuth"]) == abs(fact["value"]) == 180:
                continue
            if field == "losses.dc_wiring_loss_pct" and (_get(spec, "losses.dc_wiring") is not None or "dc_wiring_equivalent_mohm" in values):
                _issue(report, field, "Percentage and resistance descriptions of DC wiring need an explicit choice")
                continue
            _put(spec, report, field, fact["value"])
    if "weather.csv_name" in values:
        _put(spec, report, "weather.mode", "csv")
    _apply_equipment(spec, report, values)
    _apply_topology(spec, report, values)
    _apply_target(spec, report, values)
    _apply_wiring_losses(spec, report, values)
    _ask_missing_inputs(spec, config, report, values)


def _apply_wiring_losses(spec, report, values):
    if resistance := values.get("dc_wiring_equivalent_mohm"):
        subarrays = spec.get("subarrays") or []
        if (isinstance(subarrays, list) and len(subarrays) == 1 and isinstance(subarrays[0], dict)
                and subarrays[0].get("label") and _get(spec, "losses.dc_wiring_loss_pct") is None
                and "losses.dc_wiring_loss_pct" not in values):
            _put(spec, report, "losses.dc_wiring", {"mode": "resistance", "by_subarray": [
                {"label": subarrays[0]["label"], "equivalent_mohm": resistance["value"]}]})
        else:
            _question(report, "losses.dc_wiring", "Confirm which single labelled subarray the stated equivalent resistance applies to.")
    if "dc_wire_length_m" not in values and _get(spec, "losses.dc_wiring") is None:
        _question(report, "dc_wire_length_m", "Confirm DC route lengths and conductor details before deriving resistance.")


def _ask_missing_inputs(spec, config, report, values):
    has_ambiguous_capacity = "ambiguous_capacity_kw" in values or any(
        item["field"] == "ambiguous_capacity_kw"
        or "module STC DC (MWp), inverter nameplate AC (MWac), or grid export limit" in str(item.get("message", ""))
        for item in report["issues"]
    )
    for field, message in (
        ("new_project", "Supply the name of the new modelling project."), ("year", "Confirm the simulation year."),
        ("target_dc_kw", "Confirm installed STC capacity or provide module count and STC power."),
        ("tilt", "Confirm the array tilt in degrees."), ("azimuth", "Confirm the azimuth convention and array azimuth."),
    ):
        if field == "target_dc_kw" and has_ambiguous_capacity:
            continue
        if _get(spec, field) is None:
            _question(report, field, message)
    mode = _get(spec, "weather.mode") or "existing"
    for key in {"existing": ("sit_name", "met_name"), "synthetic_from_site": ("sit_name",),
                "csv": ("csv_name", "country_code", "time_basis")}.get(mode, ()):
        if _get(spec, f"weather.{key}") is None:
            _question(report, f"weather.{key}", f"Supply {key} for weather mode {mode}.")
    for field in ("module.imp_a", "module.isc_a", "inverter.mppt_max_operating_current_a", "inverter.mppt_max_short_circuit_current_a"):
        role = field.split(".")[0]
        if field not in values and (values.get(f"{role}.model") or config.get(f"{role}_model")):
            _question(report, field, "Confirm the exact-model current value before electrical sizing or limit checks.")


def resolve_design_facts(workspace: Path, spec: dict, *, collected=None) -> tuple[dict, dict]:
    """Consume an optional API-validated design_sources dict and return spec plus evidence.

    Precollected rows and sources may be followed by collection issues that block automatic wiring.
    """
    result = deepcopy(spec)
    raw = result.pop("design_sources", None)
    report = {"issues": [], "warnings": [], "facts": [], "questions": [], "conflicts": [],
              "conflict_impacts": [], "top_decision_question": None,
              "sources": [], "selection": {}, "applied": {}, "topology": {}, "resolved": {}, "review_required": False}
    if raw is None:
        return result, report
    if not isinstance(raw, dict) or not isinstance(raw.get("sources"), list):
        _issue(report, "design_sources", "Pass a validated design_sources dictionary from the API")
    else:
        try:
            if collected is None:
                rows = _collect(Path(workspace), raw, report)
            else:
                rows, sources, *issues = collected
                report.update(sources=sources, issues=issues)
            selection, rows = _selection(raw, result, report, rows)
            report["selection"] = selection
            facts = _records_to_facts(report, selection, rows)
            details = separate_quantities(facts)
            values = _resolve_facts(report, facts, raw)
            detect_intake_conflicts(report)
            _convert_azimuth(result, report, values, facts)
            _topology(report, values, facts)
            _check_ratings(result, report, values, facts)
            check_quantity_coverage(report, values, details)
            _apply_values(result, raw, report, values)
        except ValueError as exc:
            _issue(report, "design_sources", str(exc))
    if not report["facts"] and not report["issues"]:
        _question(report, "design_sources", "Provide material with labelled design values or located diagram transcriptions.")
    report["review_required"] = bool(report["issues"] or report["warnings"] or report["questions"] or any(
        fact["status"] in {"transcribed", "assumption", "native_component"} for fact in report["facts"]
    ))
    return result, report
