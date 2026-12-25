"""Describe component origin and the evidence behind values used for diagnostics."""
from __future__ import annotations

import re
import json
from typing import Any
from pvsyst_auto.project.paths import is_reparse_point, workspace_file
from collections.abc import Sequence


_RECONSTRUCTIONS = ("exact_model_reconstruction", "series_proxy", "unverified")
_PROXY = re.compile(r"\b(?:proxy|surrogate|substitute)\b", re.IGNORECASE)
_POLY = re.compile(r"\b(?:poly|polycrystalline|multicrystalline)\b", re.IGNORECASE)
_MONO = re.compile(r"\b(?:mono|monocrystalline)\b", re.IGNORECASE)
_CIS = re.compile(
    r"\b(?:CIS|CIGS|CuInSe2|copper[\s-]+indium(?:[\s-]+gallium)?[\s-]+(?:di)?selenide)\b"
    r"|\bCu\(In\s*,\s*Ga\)Se[2₂]\b", re.IGNORECASE,
)
_CDTE = re.compile(r"\b(?:CdTe|CdS/CdTe|mtCdTe|cadmium[\s-]+telluride)\b|碲化镉", re.IGNORECASE)
_OND_LIMITS = ("phases", "PNomConv", "PMaxOUT", "VOutConv", "VMppMin", "VMPPMax", "VAbsMax",
               "NbMPPT", "NbInputs", "IDCMax", "IMaxDC", "NbInputsMain", "NbInputsSec", "IscMaxMain", "IscMaxSec")


def _exact_model(record: dict, model: str) -> bool:
    source_model = record.get("model")
    return (record.get("reference_match") is True and isinstance(source_model, str) and bool(source_model.strip())
            and " ".join(source_model.casefold().split()) == " ".join(model.casefold().split()))


def cited_pan_technology(provenance: list[dict], sources: dict, model: str) -> tuple[str | None, list[str]]:
    """Use explicit material wording from a cited document bound to the full model."""
    matches: dict[str, set[str]] = {}
    material_claim = False
    unsupported = False
    for record in provenance:
        if record.get("kind") != "manufacturer":
            continue
        source_id = record["sourceID"]
        source = sources[source_id]
        citation = f"{source.get('title', '')}\n{source.get('text', '')}"
        if re.search(
            r"(?i)\b(?:cell (?:type|technology|material)|thin[- ]film|semiconductor|CIS|CIGS|CdTe|CdS/CdTe|mtCdTe|cadmium[\s-]+telluride|amorphous|perovskite|GaAs|polycrystalline|multicrystalline)\b|薄膜|电池材料|电池类型|碲化镉",
            citation,
        ):
            material_claim = True
        if re.search(r"(?i)\b(?:amorphous|perovskite|GaAs|unverified semiconductor)\b|非晶硅", citation):
            unsupported = True
        if not _exact_model(record, model):
            continue
        for pattern, value in ((_POLY, "mtSiPoly"), (_MONO, "mtSiMono"), (_CIS, "mtCIS"), (_CDTE, "mtCdTe")):
            if pattern is _MONO and re.search(r"(?i)\bTOPCon\b", citation) and not _POLY.search(citation):
                matches.setdefault(value, set()).add(source_id)
            if pattern.search(citation):
                matches.setdefault(value, set()).add(source_id)
    if unsupported:
        return None, []
    if len(matches) == 1:
        value, source_ids = next(iter(matches.items()))
        return value, sorted(source_ids)
    # Preserve the pre-existing, explicitly disclosed provisional model only when material is absent.
    return (None if matches or material_claim else "mtSiMono"), []


def reconstruction_evidence(kind: str, model: str, result: dict, electrical: dict | None,
                            technology_source_ids: Sequence[str] = ()) -> dict:
    provenance = result["provenance"]
    template = result.get("template")
    if _PROXY.search(model):
        classification = "series_proxy"
    elif any(_exact_model(record, model) and record.get("kind") in ("manufacturer", "site") for record in provenance):
        classification = "exact_model_reconstruction"
    else:
        classification = "unverified"

    status = {}
    for record in provenance:
        if record.get("kind") == "assumption":
            value = "assumed"
        elif _exact_model(record, model):
            value = "cited_exact_model"
        else:
            value = "cited_unverified_model"
        status[record["field"]] = value
    status.update(dict.fromkeys(result.get("defaulted_fields", {}), "defaulted"))
    native = electrical["fields"] if electrical is not None else {}
    inherited = result.get("inherited_fields", {})
    fields_to_check = _OND_LIMITS if kind == "OND" else ("Technol",) if kind == "PAN" else ()
    for field in fields_to_check:
        if field not in status:
            declared = native.get(field, {}).get("status") == "declared"
            source_key = "MonoTri" if field == "phases" else field
            recorded = any(source_key in inherited.get(owner, {}) for owner in ("root", "Converter"))
            status[field] = "inherited" if template and (declared or recorded) else "unverified"
    if technology_source_ids:
        status["Technol"] = "cited_exact_model"
    if (status.get("IDCMax") == "cited_exact_model" and electrical is not None
            and native.get("IDCMax", {}).get("status") != "declared"):
        status["IDCMax"] = "unverified"

    limitations = ["Model generated from cited inputs. Citation binding establishes applicability within the supplied text."]
    if template:
        limitations.append("Unedited values and model curves are inherited from the template.")
    else:
        limitations.append("Model curves are synthesized from selected parameters.")
    if kind == "OND":
        limitations.append("NbMPPT and NbInputs are device counts. Converter IDCMax is the simulated DC clipping limit. "
                           "They do not establish current limits or short-circuit ratings per tracker, or actual string allocation.")
    if kind == "PAN":
        defaulted = result.get("defaulted_fields", {})
        if any(field in defaulted for field in ("NCelS", "NCelP", "NDiode")):
            limitations.append("NCelS, NCelP and NDiode are defaults unless separately cited by the manufacturer; review before sign-off.")
        if "VMaxUL" in defaulted:
            limitations.append("VMaxUL is not separately cited. A 1500 V maximum system limit is not UL certification.")
        synthesized = result.get("synthesized_metadata") or {}
        fitted = synthesized.get("cell_technology")
        fitted_source = synthesized.get("cell_technology_source")
        if fitted:
            limitations.append(
                f"Fitted cell technology is {fitted} ({fitted_source or 'unspecified'}); it is distinct from cited PAN Technol evidence."
            )
            result_evidence = {"fitted": fitted, "fitted_source": fitted_source}
        else:
            result_evidence = {}
    else:
        result_evidence = {}
    return {"classification": classification, "artifact_origin": "template_reconstruction" if template else "synthesis",
            "engineering_grade_eligible": False, "field_status": status, "limitations": limitations,
            **({"technology_fit": result_evidence} if result_evidence else {}),
            **({"technology_source_ids": technology_source_ids} if technology_source_ids else {})}


def _legacy_reconstruction_evidence(record: dict, kind: str) -> dict | None:
    template = record.get("template")
    template = template if isinstance(template, dict) and isinstance(template.get("name"), str) and template["name"] else None
    if record.get("synthesized") is not True and template is None:
        return None
    identity = record.get("identity")
    model = identity.get("model") if isinstance(identity, dict) else None
    refs = record.get("provenance")
    provenance = [item for item in refs if isinstance(item, dict)
                  and all(isinstance(item.get(key), str) and item[key].strip()
                          for key in ("field", "sourceID", "locator", "excerpt"))] if isinstance(refs, list) else []
    defaults = record.get("defaulted_fields")
    default_fields = [key for key in defaults if isinstance(key, str) and key] if isinstance(defaults, (dict, list)) else []
    inherited = record.get("inherited_fields")
    inherited_fields = {key: value for key, value in inherited.items() if isinstance(value, dict)} if isinstance(inherited, dict) else {}
    result = {"template": template, "provenance": provenance, "defaulted_fields": default_fields,
              "inherited_fields": inherited_fields}
    evidence = reconstruction_evidence(kind, model if isinstance(model, str) else "", result, None)
    evidence["limitations"].append("Evidence reconstructed from the legacy sidecar bound to these component bytes.")
    return evidence


def inspected_source_evidence(store, name: str, library: str, sha256: str) -> dict:
    if library == "workspace":

        try:
            record = read_sources_sidecar(store, name)
        except UnicodeError:
            record = {}
        if sha256 and record.get("sha256") == sha256:
            evidence = record.get("source_evidence")
            if (isinstance(evidence, dict) and evidence.get("classification") in _RECONSTRUCTIONS
                    and evidence.get("engineering_grade_eligible") is False):
                return evidence
            if "source_evidence" not in record:
                legacy = _legacy_reconstruction_evidence(record, name.rsplit(".", 1)[-1].upper())
                if legacy is not None:
                    return legacy
    builtin = library == "builtin"
    return {"classification": "original_file" if builtin else "unverified",
            "artifact_origin": "installed_loose_file" if builtin else "workspace_loose_file",
            "engineering_grade_eligible": False, "field_status": {},
            "limitations": ["Installed loose file is available for byte and field inspection. Manufacturer origin and site applicability are unverified."
                            if builtin else "Workspace loose file has no matching component source evidence."]}


def read_sources_sidecar(comp_store, filename: str) -> dict[str, Any]:
    try:
        sidecar = workspace_file(comp_store.workspace, "Results", f"{filename}.sources.json", ".json")
    except ValueError:
        return {}
    if not sidecar.is_file() or is_reparse_point(sidecar):
        return {}
    try:
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}
