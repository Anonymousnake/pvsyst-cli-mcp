"""Dual-mode MCP tool-routing benchmark evaluator (--mode offline | --mode llm)."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.request
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES_PATH = REPO_ROOT / "tests" / "evals" / "tool_routing_cases.json"

# Bilingual (zh -> en) conceptual normalization used only by the deterministic offline scorer.
_ZH_CONCEPTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("可研", ("feasibility", "study", "orchestrator")),
    ("一站式", ("one-shot", "end-to-end", "feasibility")),
    ("全流程", ("one-shot", "end-to-end", "feasibility")),
    ("对比", ("compare", "comparison", "selector")),
    ("架构", ("architecture", "sheds", "tracker", "dome", "design")),
    ("场地", ("site", "polygon", "dxf", "area")),
    ("多边形", ("site_polygon", "polygon", "dxf")),
    ("固定棚架", ("ground_sheds", "sheds")),
    ("棚架", ("ground_sheds", "sheds")),
    ("单轴跟踪", ("ground_tracker", "tracker")),
    ("东西向双坡", ("ground_dome", "dome")),
    ("东西双坡", ("ground_dome", "dome")),
    ("存量", ("existing", "repowering", "revision")),
    ("改造", ("repowering", "revision", "swap", "existing")),
    ("升级", ("repowering", "revision", "swap", "upgrading")),
    ("替型", ("repowering", "swap", "existing")),
    ("更换", ("swap", "existing", "repowering")),
    ("户用", ("house", "rooftop", "pvc2")),
    ("屋顶", ("house", "rooftop", "pvc2")),
    ("树木遮挡", ("obstacles", "house", "module_layout")),
    ("逐组件", ("module_layout", "house")),
    ("离网", ("stand_alone", "off-grid", "genset")),
    ("柴油", ("stand_alone", "diesel", "genset")),
    ("微电网", ("stand_alone", "off-grid")),
    ("新建", ("new", "greenfield", "simulate_design")),
    ("固定倾角", ("fixed_unshaded_grid", "greenfield")),
    ("单方案", ("single", "greenfield", "simulate_design")),
    ("储能容量", ("bess", "kwh", "pcs", "bess_sizing")),
    ("配储规模", ("bess", "kwh", "pcs", "optimize_bess_sizing")),
    ("容量寻优", ("bess", "kwh", "pcs", "optimize_bess_sizing")),
    ("帕累托", ("pareto", "bess_sizing", "optimize_bess_sizing")),
    ("热力图", ("heatmap", "bess_sizing")),
    ("分时电价", ("tou", "powershift", "tariff")),
    ("峰平谷", ("tou", "powershift")),
    ("半小时", ("48-slot", "half-hourly", "powershift")),
    ("排程", ("schedule", "powershift", "tou")),
    ("时段表", ("schedule", "48-slot", "powershift")),
    ("接入", ("create_grid_storage_system", "battery", "grid")),
    ("弱电网", ("weakgrid", "grid", "storage")),
    ("停电", ("weakgrid", "outage", "grid_storage_system")),
    ("物理损耗", ("physics", "loss-chain", "diagnose")),
    ("诊断", ("diagnose", "anomalies", "diagnostics")),
    ("排查", ("diagnose", "audit", "anomalies")),
    ("过压", ("overvoltage", "diagnose", "optimize_variant")),
    ("根因", ("root-cause", "vc0", "diagnose")),
    ("克隆", ("clone", "optimize_variant", "remediate")),
    ("修补", ("patch", "remediate", "optimize_variant")),
    ("重跑", ("re-simulate", "optimize_variant")),
    ("告警清零", ("anomalies", "remediate", "optimize_variant")),
    ("批量扫描", ("batch", "sweep", "userbatch")),
    ("笛卡尔", ("cartesian", "batch", "sweep")),
    ("参数", ("parametric", "parameter")),
    ("规格书", ("datasheet", "sourced", "build_sourced_component")),
    ("单二极管", ("single-diode", "pan", "sourced")),
    ("合成", ("synthesize", "build_sourced_component")),
    ("下载", ("download", "acquire", "remote")),
    ("远程", ("remote", "open_meteo_era5", "pvgis_tmy")),
    ("本地实测", ("local", "csv", "prepare_weather")),
    ("亚小时", ("sub-hourly", "prepare_weather")),
    ("转换成", ("convert", "sit", "met", "prepare")),
    ("财务", ("financial", "economics", "npv", "irr", "lcoe")),
    ("报告", ("report", "html", "plotly")),
    ("瀑布图", ("waterfall", "report", "plotly")),
    ("打包", ("bundle", "zip", "delivery")),
    ("读取", ("read", "handoff")),
    ("缺失项", ("missing", "handoff")),
    ("推荐", ("recommended", "suggest_sizing")),
    ("串并联", ("series", "parallel", "strings", "sizing")),
    ("蒙特卡洛", ("monte_carlo", "economics", "npv", "irr", "tornado")),
    ("增值税", ("vat", "economics", "npv", "irr")),
    ("所得税", ("cit", "economics", "npv", "irr")),
)

_TOKEN_RE = re.compile(r"[a-z0-9_+-]+|[\u4e00-\u9fff]+")


def _extract_tokens(text: str) -> set[str]:
    lowered = text.lower()
    tokens = set(_TOKEN_RE.findall(lowered))
    expanded = set(tokens)
    for tok in tokens:
        if "_" in tok or "-" in tok:
            expanded.update(part for part in re.split(r"[_-]+", tok) if part)
    for zh_term, en_terms in _ZH_CONCEPTS:
        if zh_term in lowered:
            expanded.update(en_terms)
    return expanded


def load_cases(path: Path = DEFAULT_CASES_PATH) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"Expected non-empty JSON list in {path}")
    return raw


def load_tool_catalog(tool_groups: str | None = None) -> list[dict[str, Any]]:
    server = _import_create_mcp_server()(tool_groups=tool_groups)
    tools = asyncio.run(server.list_tools())
    out = []
    for tool in tools:
        schema = getattr(tool, "input_schema", None) or tool.model_dump().get("inputSchema") or {}
        props = list((schema.get("properties") or {}).keys())
        out.append(
            {
                "name": tool.name,
                "description": tool.description or "",
                "params": props,
                "inputSchema": schema,
            }
        )
    return out


def _import_create_mcp_server():
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from pvsyst_auto.api.context import create_mcp_server

    return create_mcp_server


def score_offline(prompt: str, catalog: list[dict[str, Any]]) -> list[tuple[float, str]]:
    prompt_tokens = _extract_tokens(prompt)
    scored: list[tuple[float, str]] = []
    # Split description on parenthetical disambiguation "(use <other> ...)" so negative hints aren't matched positively.
    for entry in catalog:
        name = entry["name"]
        desc = entry["description"]
        pos_desc = re.sub(r"\(use\s+[^)]*\)", " ", desc, flags=re.I)
        neg_refs = set(re.findall(r"\(use\s+([^)]*)\)", desc, flags=re.I))

        name_tokens = _extract_tokens(name.replace("pvsyst_", ""))
        desc_tokens = _extract_tokens(pos_desc)
        param_tokens = _extract_tokens(" ".join(entry.get("params") or ()))

        # Compute token overlap with emphasis on tool name and primary description sentence.
        first_sentence = pos_desc.split("\n", 1)[0]
        head_tokens = _extract_tokens(first_sentence)

        score = (
            4.5 * len(prompt_tokens & name_tokens)
            + 2.4 * len(prompt_tokens & head_tokens)
            + 1.0 * len(prompt_tokens & desc_tokens)
            + 0.8 * len(prompt_tokens & param_tokens)
        )
        # Disambiguation penalty when another tool's canonical token dominates the negative hint.
        if f"pvsyst_{name}" in name:
            pass
        for hint in neg_refs:
            hint_tools = re.findall(r"pvsyst_[a-z0-9_]+", hint)
            for alt in hint_tools:
                if alt != name and _extract_tokens(alt.replace("pvsyst_", "")) <= prompt_tokens:
                    score -= 1.5
        scored.append((round(score, 4), name))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored


def _format_llm_catalog(catalog: list[dict[str, Any]]) -> str:
    payload = [
        {
            "name": t["name"],
            "description": t["description"],
            "inputSchema": t.get("inputSchema") or {"type": "object", "properties": {}},
        }
        for t in catalog
    ]
    return json.dumps(payload, ensure_ascii=False)


_SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")


def _validate_cli_arg(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_ARG_RE.fullmatch(value):
        raise ValueError(f"Unsafe {label} value for codex CLI: {value!r}")
    return value


def _llm_pick_batch_codex(
    cases: list[dict[str, Any]],
    catalog: list[dict[str, Any]],
    model: str = "gpt-5.4",
    reasoning_effort: str | None = None,
) -> dict[str, str]:
    safe_model = _validate_cli_arg(model, "model")
    catalog_text = _format_llm_catalog(catalog)
    prompts_json = json.dumps([{"id": c["id"], "prompt": c["prompt"]} for c in cases], ensure_ascii=False, indent=2)
    full_prompt = (
        "You are an MCP router. Given these full MCP tool definitions (JSON):\n"
        f"{catalog_text}\n\n"
        "Pick the single best tool name for each user prompt below. Return ONLY valid JSON mapping id -> tool_name.\n\n"
        f"{prompts_json}\n"
    )
    exe = shutil.which("codex") or "codex"
    cmd = [exe, "exec", "-m", safe_model]
    if reasoning_effort is not None:
        safe_effort = _validate_cli_arg(reasoning_effort, "reasoning_effort")
        cmd.extend(["-c", f"model_reasoning_effort={safe_effort}"])
    cmd.extend(["-s", "read-only", "--ephemeral", "-"])
    proc = subprocess.run(
        cmd,
        input=full_prompt,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"codex exec failed ({proc.returncode}): {proc.stderr.strip()}")
    match = re.search(r"\{[\s\S]*\}", proc.stdout)
    if not match:
        raise RuntimeError(f"Could not parse JSON object from codex output: {proc.stdout[:400]!r}")
    parsed = json.loads(match.group(0))
    return {str(k): str(v) for k, v in parsed.items()}


def _llm_pick_batch_openai(
    cases: list[dict[str, Any]],
    catalog: list[dict[str, Any]],
    model: str | None = None,
) -> dict[str, str]:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("Set OPENAI_API_KEY to run --mode llm --provider openai")
    base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    chosen_model = model or os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
    catalog_text = _format_llm_catalog(catalog)
    prompts_json = json.dumps([{"id": c["id"], "prompt": c["prompt"]} for c in cases], ensure_ascii=False)
    body = json.dumps(
        {
            "model": chosen_model,
            "temperature": 0,
            "messages": [
                {
                    "role": "system",
                    "content": "Pick the single best MCP tool name for each item. Reply ONLY JSON {id: tool_name}.\n\nTools JSON:\n"
                    + catalog_text,
                },
                {"role": "user", "content": prompts_json},
            ],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    content = payload["choices"][0]["message"]["content"]
    match = re.search(r"\{[\s\S]*\}", content)
    if not match:
        raise RuntimeError(f"Non-JSON response from OpenAI endpoint: {content[:300]!r}")
    return {str(k): str(v) for k, v in json.loads(match.group(0)).items()}


def _llm_pick_batch_gemini(
    cases: list[dict[str, Any]],
    catalog: list[dict[str, Any]],
    model: str | None = None,
) -> dict[str, str]:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Set GEMINI_API_KEY to run --mode llm --provider gemini")
    chosen_model = model or os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    catalog_text = _format_llm_catalog(catalog)
    prompts_json = json.dumps([{"id": c["id"], "prompt": c["prompt"]} for c in cases], ensure_ascii=False)
    prompt_text = (
        "Pick the single best MCP tool name for each item. Reply ONLY JSON {id: tool_name}.\n\nTools JSON:\n"
        + catalog_text
        + "\n\nCases:\n"
        + prompts_json
    )
    body = json.dumps({"contents": [{"parts": [{"text": prompt_text}]}]}).encode("utf-8")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{chosen_model}:generateContent?key={api_key}"
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    parts = payload["candidates"][0]["content"]["parts"]
    content = "".join(part.get("text", "") for part in parts)
    match = re.search(r"\{[\s\S]*\}", content)
    if not match:
        raise RuntimeError(f"Non-JSON response from Gemini endpoint: {content[:300]!r}")
    return {str(k): str(v) for k, v in json.loads(match.group(0)).items()}


def evaluate(
    *,
    mode: str = "offline",
    provider: str = "codex",
    model: str | None = None,
    reasoning_effort: str | None = None,
    cases_path: Path = DEFAULT_CASES_PATH,
    tool_groups: str | None = None,
    min_accuracy: float = 0.95,
) -> dict[str, Any]:
    cases = load_cases(cases_path)
    catalog = load_tool_catalog(tool_groups=tool_groups)
    tool_names = {entry["name"] for entry in catalog}

    if reasoning_effort is not None and not (mode == "llm" and provider == "codex"):
        raise ValueError("reasoning_effort is only supported with --mode llm --provider codex")
    if mode == "llm":
        if provider == "codex":
            picks = _llm_pick_batch_codex(
                cases,
                catalog,
                model=model or "gpt-5.4",
                reasoning_effort=reasoning_effort,
            )
        elif provider == "openai":
            picks = _llm_pick_batch_openai(cases, catalog, model=model)
        elif provider == "gemini":
            picks = _llm_pick_batch_gemini(cases, catalog, model=model)
        else:
            raise ValueError(f"Unsupported LLM provider {provider!r}; use codex, openai, or gemini")
    elif mode != "offline":
        raise ValueError(f"Unsupported mode {mode!r}; use offline or llm")

    results = []
    hits = 0
    for case in cases:
        cid = case["id"]
        expected = case["expected_tool"]
        if expected not in tool_names:
            raise ValueError(f"Case {cid} expects {expected!r}, which is not active in tool catalog")
        if mode == "offline":
            ranked = score_offline(case["prompt"], catalog)
            predicted = ranked[0][1] if ranked else ""
            top3 = [name for _, name in ranked[:3]]
        else:
            predicted = picks.get(cid, "")
            top3 = [predicted]
        ok = predicted == expected
        hits += int(ok)
        results.append(
            {
                "id": cid,
                "lang": case.get("lang", "unknown"),
                "category": case.get("category", "general"),
                "expected": expected,
                "predicted": predicted,
                "top3": top3,
                "correct": ok,
            }
        )

    total = len(results)
    accuracy = hits / total if total else 0.0
    zh_rows = [r for r in results if r["lang"] == "zh"]
    en_rows = [r for r in results if r["lang"] == "en"]
    return {
        "mode": mode,
        "provider": provider if mode == "llm" else "lexical-bilingual-offline",
        "tool_count": len(catalog),
        "total_cases": total,
        "correct_cases": hits,
        "top1_accuracy": round(accuracy, 4),
        "zh_accuracy": round(sum(r["correct"] for r in zh_rows) / len(zh_rows), 4) if zh_rows else None,
        "en_accuracy": round(sum(r["correct"] for r in en_rows) / len(en_rows), 4) if en_rows else None,
        "threshold": min_accuracy,
        "passed": accuracy >= min_accuracy,
        "misses": [r for r in results if not r["correct"]],
        "cases": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("offline", "llm"), default="offline")
    parser.add_argument("--provider", choices=("codex", "openai", "gemini"), default="codex")
    parser.add_argument("--model", default=None)
    parser.add_argument("--reasoning-effort", default=None)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES_PATH)
    parser.add_argument("--tool-groups", default=None)
    parser.add_argument("--min-accuracy", type=float, default=0.95)
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args(argv)

    report = evaluate(
        mode=args.mode,
        provider=args.provider,
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        cases_path=args.cases,
        tool_groups=args.tool_groups,
        min_accuracy=args.min_accuracy,
    )
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(
        f"[eval_tool_routing] mode={report['mode']} tools={report['tool_count']} "
        f"score={report['correct_cases']}/{report['total_cases']} ({report['top1_accuracy']*100:.1f}%) "
        f"zh={report['zh_accuracy']} en={report['en_accuracy']} threshold={args.min_accuracy*100:.1f}%"
    )
    for miss in report["misses"]:
        print(f"  MISS {miss['id']}: expected={miss['expected']} predicted={miss['predicted']} top3={miss['top3']}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
