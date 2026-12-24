"""Check the JSON schemas against Claude structured-output constraints and validate the examples.

Usage, from the repository: uv run python schemas/check_schemas.py
(needs the project's environment: jsonschema, and the app's own package for the checks of the map's answers)

The business checks below must also run on every real model output (goulot/llm/validate.py).
Turn this script into tests/test_schemas.py during phase 1.
"""

import json
import re
import sys
from datetime import date
from pathlib import Path

from jsonschema import Draft202012Validator

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # the map's checks are the app's own: run as a script, the repository is not on it

from goulot.atlas import structuring as atlas_structuring  # noqa: E402

UNSUPPORTED = {
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "maxItems", "uniqueItems", "patternProperties",
    "minProperties", "maxProperties", "if", "then", "else", "not", "dependentRequired",
}
MAX_OPTIONAL, MAX_UNION = 24, 16
DATE = re.compile(r"^\d{4}-\d{2}(-\d{2})?$")
ISO2 = re.compile(r"^[A-Z]{2}$")
errors: list[str] = []


def fail(where: str, msg: str) -> None:
    errors.append(f"{where}: {msg}")


def words(text: str) -> int:
    return len([w for w in re.split(r"\s+", text.strip()) if w not in {"", ":", ";", "—", "-"}])


def check_compat(name: str, schema: dict) -> None:
    optional = unions = 0
    defs = schema.get("$defs", {})

    def walk(node, path):
        nonlocal optional, unions
        if isinstance(node, dict):
            for key in node:
                if key in UNSUPPORTED:
                    fail(name, f"{path}: unsupported keyword {key}")
            if node.get("minItems", 0) not in (0, 1):
                fail(name, f"{path}: minItems must be 0 or 1")
            ref = node.get("$ref")
            if ref and not (ref.startswith("#/$defs/") and ref.split("/")[-1] in defs):
                fail(name, f"{path}: unresolved $ref {ref}")
            if node.get("type") == "object" or "properties" in node:
                if node.get("additionalProperties") is not False:
                    fail(name, f"{path}: additionalProperties must be false")
                props = node.get("properties", {})
                required = set(node.get("required", []))
                if required - set(props):
                    fail(name, f"{path}: required lists unknown fields {sorted(required - set(props))}")
                optional += len([p for p in props if p not in required])
                unions += sum(1 for sub in props.values() if isinstance(sub.get("type"), list) or "anyOf" in sub)
            for key, value in node.items():
                walk(value, f"{path}/{key}")
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{path}/{i}")

    walk(schema, "#")
    if optional > MAX_OPTIONAL:
        fail(name, f"{optional} optional fields (limit {MAX_OPTIONAL})")
    if unions > MAX_UNION:
        fail(name, f"{unions} union-type fields (limit {MAX_UNION})")
    print(f"{name}: optional fields {optional}/{MAX_OPTIONAL}, union fields {unions}/{MAX_UNION}")


def check_triage(ex: dict, chain_ids: set[str]) -> None:
    w = "triage example"
    if words(ex["title_fr"]) > 12:
        fail(w, "title_fr longer than 12 words")
    if words(ex["summary_fr"]) > 30:
        fail(w, "summary_fr longer than 30 words")
    if ex["country_iso2"] != "unknown" and not ISO2.match(ex["country_iso2"]):
        fail(w, "bad country_iso2")
    if ex["event_date"] != "unknown" and not DATE.match(ex["event_date"]):
        fail(w, "bad event_date")
    for d in ex["future_dates"]:
        if not DATE.match(d["date"]):
            fail(w, f"bad future date {d['date']}")
    unknown = set(ex["matched_node_ids"]) - chain_ids
    if unknown:
        fail(w, f"matched_node_ids not in the chain: {sorted(unknown)}")
    if ex.get("link") in ("other_site", "none") and (ex["relevant"] or ex["matched_node_ids"]):
        fail(w, "relevant or matched nodes without a link to the chain")


def check_chain(ex: dict, allowed_sources: set[str], expected_cas: str) -> set[str]:
    w = "supply_chain example"
    nodes = {n["node_id"]: n for n in ex["nodes"]}
    if len(nodes) != len(ex["nodes"]):
        fail(w, "duplicate node_id")
    if ex["material"]["cas"] != expected_cas:
        fail(w, "material.cas differs from the requested CAS")
    out_edges: dict[str, list[str]] = {nid: [] for nid in nodes}
    for e in ex["edges"]:
        if e["from_id"] not in nodes or e["to_id"] not in nodes:
            fail(w, f"edge {e['from_id']} -> {e['to_id']} uses an unknown node")
            continue
        if e["from_id"] == e["to_id"]:
            fail(w, f"self-loop on {e['from_id']}")
        out_edges[e["from_id"]].append(e["to_id"])
        if e["share_pct"] is not None and not 0 <= e["share_pct"] <= 100:
            fail(w, "edge share_pct out of 0-100")
        if e["lead_time_days"] is not None and e["lead_time_days"] < 0:
            fail(w, "negative lead_time_days")
    sinks = [nid for nid, outs in out_edges.items() if not outs]
    tier0 = [nid for nid, n in nodes.items() if n["tier"] == 0]
    if len(tier0) != 1 or nodes[tier0[0]]["node_type"] != "material":
        fail(w, "there must be exactly one tier-0 node, of type material")
    elif sinks != tier0:
        fail(w, f"the purchased material must be the only node without outgoing edge (sinks: {sinks})")
    else:
        sink = tier0[0]
        for nid in nodes:  # every node must reach the purchased material
            seen, stack = set(), [nid]
            while stack:
                cur = stack.pop()
                if cur == sink:
                    break
                if cur not in seen:
                    seen.add(cur)
                    stack.extend(out_edges[cur])
            else:
                fail(w, f"{nid} has no path to {sink}")
    state: dict[str, int] = {}

    def has_cycle(nid: str) -> bool:
        state[nid] = 1
        for nxt in out_edges.get(nid, []):
            if state.get(nxt) == 1 or (state.get(nxt) is None and has_cycle(nxt)):
                return True
        state[nid] = 2
        return False

    if any(state.get(nid) is None and has_cycle(nid) for nid in nodes):
        fail(w, "the graph has a cycle (flag the chain for review)")
    for n in ex["nodes"]:
        nid = n["node_id"]
        if not re.match(r"^[a-z0-9_]+$", nid):
            fail(w, f"bad node_id {nid}")
        if (n["lat"] is None) != (n["lon"] is None):
            fail(w, f"{nid}: lat and lon must both be set or both null")
        if n["lat"] is not None and not (-90 <= n["lat"] <= 90 and -180 <= n["lon"] <= 180):
            fail(w, f"{nid}: coordinates out of range")
        if n["node_type"] == "country" and n["lat"] is not None:
            fail(w, f"{nid}: no coordinates for a whole country")
        if n["global_share_pct"] is not None and not 0 <= n["global_share_pct"] <= 100:
            fail(w, f"{nid}: global_share_pct out of 0-100")
        if n["country_iso2"] != "unknown" and not ISO2.match(n["country_iso2"]):
            fail(w, f"{nid}: bad country_iso2")
    for item in ex["nodes"] + ex["edges"]:
        if item["confidence"] in ("high", "medium") and not item["source_ids"]:
            fail(w, f"{item.get('node_id') or item['from_id']}: high or medium confidence without source")
    referenced = [s for part in ("routes", "nodes", "edges", "substitutes", "structural_risks", "upcoming_dates")
                  for item in ex[part] for s in item["source_ids"]]
    if set(referenced) - allowed_sources:
        fail(w, f"source_ids not provided in the input: {sorted(set(referenced) - allowed_sources)}")
    for part in ("routes", "structural_risks", "upcoming_dates"):
        for item in ex[part]:
            missing = set(item["node_ids"]) - set(nodes)
            if missing:
                fail(w, f"{part} references unknown nodes {sorted(missing)}")
    for d in ex["upcoming_dates"]:
        if not DATE.match(d["date"]):
            fail(w, f"bad upcoming date {d['date']}")
    for r in ex["routes"]:
        if r["global_share_pct"] is not None and not 0 <= r["global_share_pct"] <= 100:
            fail(w, "route global_share_pct out of 0-100")
    for n in ex["nodes"]:  # since supply_chain_v3: a share has a basis, and only a share has one
        if "share_basis" not in n:
            continue
        if n["status"] not in ("operating", "idled", "closed", "project", "unknown"):
            fail(w, f"{n['node_id']}: bad status")
        if (n["global_share_pct"] is None) != (n["share_basis"] == "unknown"):
            fail(w, f"{n['node_id']}: share_basis must be set exactly when global_share_pct is")
        if n["global_share_pct"] is None and n["share_year"] is not None:
            fail(w, f"{n['node_id']}: share_year without share")
    return set(nodes)


def check_update(ex: dict, chain_ids: set[str], allowed_sources: set[str], today: str) -> None:
    w = "chain_update example"
    for c in ex["changes"]:
        kind = c["change_type"]
        if kind not in ("status", "share", "capacity", "new_producer", "date", "note"):
            fail(w, f"bad change_type {kind}")
        if not c["source_ids"] or set(c["source_ids"]) - allowed_sources:
            fail(w, f"{kind}: missing or unknown source")
        if kind in ("status", "share", "capacity") and c["node_id"] not in chain_ids:
            fail(w, f"{kind}: unknown node {c['node_id']}")
        if kind == "new_producer" and (c["node_id"] in chain_ids or c["feeds_node_id"] not in chain_ids):
            fail(w, "new_producer: id already used or unknown product")
        if kind == "share" and (c["share_pct"] is None or not 0 <= c["share_pct"] <= 100
                                or c["share_basis"] not in ("production", "capacity", "exports")):
            fail(w, "share: bad share or basis")
        if kind == "date" and (not DATE.match(c["date"]) or c["date"][:7] < today[:7]):
            fail(w, f"date: bad or past date {c['date']}")


def check_impact(ex: dict, dossier: dict[str, set[str]]) -> None:
    """dossier: identifiers actually sent in the request (event, sources, references, instruments, commodities)."""
    w = "impact example"
    if ex["event_id"] not in dossier["events"]:
        fail(w, "event_id not in the dossier")
    if len(ex["hypotheses"]) > 4:
        fail(w, "more than 4 hypotheses")
    for h in ex["hypotheses"]:
        if not 0 <= h["probability"] <= 1 or h["move_p10"] > h["move_p90"]:
            fail(w, f"hypothesis {h['hypothesis_id']} inconsistent")
        if h["instrument_id"] not in dossier["instruments"]:
            fail(w, f"unknown instrument {h['instrument_id']}")
    if not 0 <= ex["confidence"]["analysis_confidence"] <= 1:
        fail(w, "analysis_confidence out of 0-1")
    understanding = ex["event_understanding"]
    cited = [s for item in understanding["facts"] + understanding["contradictions"] for s in item["source_ids"]]
    if set(cited) - dossier["sources"]:
        fail(w, f"unknown source ids {sorted(set(cited) - dossier['sources'])}")
    refs = [e["reference_id"] for e in understanding["affected_entities"] if e["reference_id"] != "unmapped"]
    refs += [r for ci in ex["commodity_impacts"] for r in ci["supply_at_risk"]["reference_ids"]]
    if set(refs) - dossier["references"]:
        fail(w, f"unknown reference ids {sorted(set(refs) - dossier['references'])}")
    for ci in ex["commodity_impacts"]:
        if ci["commodity"] not in dossier["commodities"]:
            fail(w, f"unknown commodity {ci['commodity']}")
        d = ci["expected_duration_days"]
        if d["low"] is not None and d["high"] is not None and d["low"] > d["high"]:
            fail(w, "duration low > high")
        share = ci["supply_at_risk"]["global_share_pct"]
        if share is not None and not 0 <= share <= 100:
            fail(w, "global_share_pct out of 0-100")
    severities = [ci["severity"] for ci in ex["commodity_impacts"]]
    if ex["assessment_status"] == "no_material_impact" and any(severities):
        fail(w, "no_material_impact requires severity 0 everywhere")
    if ex["assessment_status"] == "impact_assessed" and not any(severities):
        fail(w, "impact_assessed with every severity at 0 should be no_material_impact")


def check_digest(ex: dict) -> None:
    w = "digest example"
    if words(ex["headline"]) > 12:
        fail(w, "headline longer than 12 words")
    if not 1 <= len(ex["what_changed"]) <= 3 or any(words(x) > 25 for x in ex["what_changed"]):
        fail(w, "what_changed must have 1 to 3 items of 25 words at most")
    if words(ex["verdict_explanation"]) > 50:
        fail(w, "verdict_explanation longer than 50 words")
    if len(ex["watch_next"]) > 3:
        fail(w, "more than 3 watch_next items")
    for item in ex["watch_next"]:
        if item["date"] != "unknown" and not DATE.match(item["date"]):
            fail(w, f"bad watch_next date {item['date']}")
    if ex["disagrees_with_verdict"] != bool(ex["disagreement_reason"].strip()):
        fail(w, "disagreement_reason must be filled if and only if disagrees_with_verdict is true")


ANALYST_WORDS = {"headline": 14, "situation": 80, "change": 30, "main": 60, "why_aside": 25, "counter": 30,
                 "why_watch": 25, "basis": 50, "weak": 20, "doubt": 40}
URL = re.compile(r"(?i)\b(?:https?|hxxps?|ftp)://|\bwww\.")
DOMAIN = re.compile(r"(?i)\b[a-z0-9][a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b")


def check_analyst(ex: dict, refs: set[str], publishers: set[str], today: str) -> None:
    """Same rules as goulot/pipeline/analyst.check_note, at the exact lengths asked by the prompt."""
    w = "analyst example"
    lw = ANALYST_WORDS
    for text, key in [(ex["headline"], "headline"), (ex["situation"], "situation"),
                      (ex["main_signal"]["text"], "main"), (ex["confidence"]["basis"], "basis"),
                      (ex["verdict_doubt"]["reason"], "doubt"),
                      *((c["text"], "change") for c in ex["changes"]),
                      *((s["why"], "why_aside") for s in ex["set_aside"]),
                      *((c["text"], "counter") for c in ex["counter_evidence"]),
                      *((x["why"], "why_watch") for x in ex["watch"]),
                      *((p, "weak") for p in ex["confidence"]["weak_points"])]:
        if words(text) > lw[key]:
            fail(w, f"{key} longer than {lw[key]} words")
        if URL.search(text) or any(d.lower() not in publishers for d in DOMAIN.findall(text)):
            fail(w, f"{key}: URL or domain not among the publishers sent")
    for key, most in (("changes", 3), ("set_aside", 6), ("counter_evidence", 3), ("watch", 4)):
        if len(ex[key]) > most:
            fail(w, f"more than {most} {key}")
    if not ex["changes"] or len(ex["confidence"]["weak_points"]) > 3:
        fail(w, "changes must have 1 item at least, weak_points 3 at most")
    cited = {r for part in ("changes", "counter_evidence", "watch") for item in ex[part] for r in item["event_refs"]}
    cited |= set(ex["main_signal"]["event_refs"]) | {s["event_ref"] for s in ex["set_aside"]}
    if cited - refs:
        fail(w, f"events not provided in the input: {sorted(cited - refs)}")
    if (ex["main_signal"]["novelty"] == "none") != (not ex["main_signal"]["event_refs"]):
        fail(w, "main_signal: novelty none if and only if no event is cited")
    end = f"{int(today[:4]) + 1}-{int(today[5:7]) + 6:02d}" if int(today[5:7]) <= 6 else \
        f"{int(today[:4]) + 2}-{int(today[5:7]) - 6:02d}"
    for item in ex["watch"]:
        d = item["date"]
        if d != "unknown" and (not re.match(r"^\d{4}(-\d{2}(-\d{2})?)?$", d) or d < today[:len(d)]
                               or d[:7] > end[:len(d)]):
            fail(w, f"watch date {d} not between today and 18 months ahead")
    if ex["verdict_doubt"]["doubts"] != bool(ex["verdict_doubt"]["reason"].strip()):
        fail(w, "verdict_doubt.reason must be filled if and only if doubts is true")


def check_cases(ex: dict, allowed_sources: set[str], expected_cas: str) -> None:
    w = "historical_case example"
    if ex["material_cas"] != expected_cas:
        fail(w, "material_cas differs from the requested CAS")
    ids = [c["case_id"] for c in ex["cases"]]
    if len(ids) != len(set(ids)):
        fail(w, "duplicate case_id")
    for c in ex["cases"]:
        cid = c["case_id"]
        if not re.match(r"^[a-z0-9_]+$", cid):
            fail(w, f"bad case_id {cid}")
        if not DATE.match(c["first_report_date"]):
            fail(w, f"{cid}: bad first_report_date")
        if c["end_date"] != "unknown" and not DATE.match(c["end_date"]):
            fail(w, f"{cid}: bad end_date")
        if len(c["first_report_date"]) == 10 and len(c["end_date"]) == 10 and c["end_date"] < c["first_report_date"]:
            fail(w, f"{cid}: end_date before first_report_date")
        if c["country_iso2"] != "unknown" and not ISO2.match(c["country_iso2"]):
            fail(w, f"{cid}: bad country_iso2")
        if c["capacity_share_pct"] is not None and not 0 <= c["capacity_share_pct"] <= 100:
            fail(w, f"{cid}: capacity_share_pct out of 0-100")
        if c["capacity_share_pct"] is not None and c["capacity_share_basis"] == "unknown":
            fail(w, f"{cid}: capacity_share_pct without basis")
        if c["duration_days"] is not None and c["duration_days"] < 0:
            fail(w, f"{cid}: negative duration_days")
        unknown = set(c["source_ids"]) - allowed_sources
        if unknown:
            fail(w, f"{cid}: source_ids not provided in the input: {sorted(unknown)}")


def check_atlas_sites(ex: dict, refs: set[str], known_ids: set[int], today: str) -> None:
    """The rules the map's import applies item by item (goulot/atlas/structuring.py)."""
    year = date.fromisoformat(today).year
    found = []
    for site in ex["sites"]:
        found.append(("site", atlas_structuring.site_problem(site, known_ids, refs, year)))
        found += [("capacity", atlas_structuring.capacity_problem(c, refs, year)) for c in site["capacities"]]
    if ex["world_total"]["value"] is not None:
        found.append(("world_total", atlas_structuring.world_total_problem(ex["world_total"], refs, year)))
    found += [("input", atlas_structuring.input_problem(i, refs)) for i in ex["inputs"]]
    found += [("substitute", atlas_structuring.substitute_problem(i, refs)) for i in ex["substitutes"]]
    found += [("country_share", atlas_structuring.share_problem(i, refs, year)) for i in ex["country_shares"]]
    for what, problem in found:
        if problem:
            fail("atlas_sites example", f"{what}: {problem}")
    for over in atlas_structuring.years_over_total([s for s in ex["country_shares"] if s["year"] is not None]):
        fail("atlas_sites example", f"country shares of {over} add up to more than 105 %")


def main() -> int:
    schemas, examples = {}, {}
    for path in sorted(HERE.glob("*.json")):
        name = path.stem
        schemas[name] = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schemas[name])
        check_compat(name, schemas[name])
        ex_path = HERE / "examples" / f"{name}.example.json"
        if not ex_path.exists():
            fail(name, "missing example")
            continue
        examples[name] = json.loads(ex_path.read_text(encoding="utf-8"))
        for err in Draft202012Validator(schemas[name]).iter_errors(examples[name]):
            fail(f"{name} example", f"{list(err.path)} {err.message}")
    if errors:  # stop before business checks if the examples do not even match their schemas
        print("\n".join(errors))
        return 1
    chain_ids = check_chain(examples["supply_chain_v1"], {f"src{i}" for i in range(1, 5)}, "107-13-1")
    check_chain(examples["supply_chain_v2"], {f"src{i}" for i in range(1, 5)}, "107-13-1")
    v3_ids = check_chain(examples["supply_chain_v3"], {f"src{i}" for i in range(1, 5)}, "107-13-1")
    check_update(examples["chain_update_v1"], v3_ids, {f"src{i}" for i in range(1, 7)}, "2026-11-11")
    check_triage(examples["triage_v1"], chain_ids)
    check_triage(examples["triage_v2"], chain_ids)
    check_impact(examples["impact_assessment_v1"], {
        "events": {"EVT-2026-10-03-0142"},
        "sources": {"S1", "S2", "S3"},
        "references": {f"R{i}" for i in range(1, 7)},
        "instruments": {"LME_CU_3M", "LME_CU_CASH_3M"},
        "commodities": {"copper"},
    })
    check_atlas_sites(examples["atlas_sites_v1"], {"src1", "src2"}, {42}, "2026-12-23")
    check_digest(examples["digest_v1"])
    check_analyst(examples["analyst_v1"], {"E1", "E2", "X1"}, set(), "2026-11-08")
    check_cases(examples["historical_case_v1"], {"src1", "src2", "src3"}, "107-13-1")
    print("\n".join(errors) if errors else "All schemas and examples OK")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
