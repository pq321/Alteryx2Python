"""Replay aggregate configuration patterns on independent synthetic branches."""
from __future__ import annotations

from collections import Counter

from .._source_checkpoint import atomic_json, atomic_text
from ..config_discovery import _read_profile
from .config_context import choose_context, neighborhoods
from .config_fixtures import _PORTS, reproducible, write_canvas
from .designer_evidence import record_designer_evidence
from .migration import launch_designer, prepare_migration
from .runner import content_stable_hash, file_hash, verify_manifest
from .target_delivery import verify_target_delivery


def batches(patterns, size):
    for engine in ("classic", "amp"):
        groups = {"data": [], "excel": [], "macros": []}
        for p in patterns:
            if p["engine"] != engine:
                continue
            group = "data"
            if p["tool"] in ("DbFileOutput", "DbFileInput"):
                group = "excel"
            elif p["tool"] in ("SelectRecords", "CountRecords"):
                group = "macros"
            groups[group].append(p)
        for group, rows in groups.items():
            for offset in range(0, len(rows), size):
                yield f"{engine}-{group}-{1 + offset // size:03}", rows[offset:offset + size]


def compare(source, case, folder, designer_pid, timeout):
    if designer_pid:
        prepare_migration(source, case, include_probes=False, target_backend=True)
        receipt = launch_designer(case, "auto", designer_pid, timeout=timeout)
        record_designer_evidence(case / "native", verify_manifest(case / "native"), receipt,
                                 receipt_path=case / "designer-run.json")
    manifest = verify_manifest(case / "native")
    if manifest["original_source_sha256"] != file_hash(source):
        raise ValueError("Different synthetic workflow in saved Designer case")
    seed = source.with_name("seed.xlsx")
    if seed.exists():
        staged = list((case / "inputs").glob("*/seed.xlsx"))
        if not staged or any(content_stable_hash(path) != content_stable_hash(seed) for path in staged):
            raise ValueError("Different synthetic workbook in saved Designer case")
    return verify_target_delivery(case, folder / "comparison", timeout=timeout)


def classify(cases, report):
    sinks = {str(s["node_id"]): s["targets"]["o2"] for s in report["sinks"]}
    complete = (report["native_status"] == "success" and not report.get("comparison_scope")
                and not report.get("unverified_native_sinks")
                and not report["targets"].get("o2", {}).get("unexpected_files")
                and report["targets"].get("o2", {}).get("status") == "success"
                and report["status"] in ("match", "mismatch", "coarse_match"))
    for case in cases:
        outputs = {anchor: sinks.get(node, {}).get("status", "missing") for node, anchor in case["sinks"].items()}
        reasons = [f"{anchor} — {sinks[node]['reason']}" for node, anchor in case["sinks"].items()
                   if outputs[anchor] != "match" and sinks.get(node, {}).get("reason")]
        results = set(outputs.values())
        if not complete or not results or results - {"match", "mismatch", "coarse_match"}:
            status = "incomplete"
        elif "mismatch" in results:
            status = "mismatch"
        elif "coarse_match" in results:
            status = "coarse_match"
        else:
            status = "match"
        case.update(status=status, outputs=outputs)
        if reasons:
            case["detail"] = ", ".join(reasons)


def _summarize(profile, results, directory):
    rows = []
    for p in profile["patterns"]:
        item = {k: p[k] for k in ("id", "tool", "engine", "nodes", "workflows")}
        case = results.get(p["id"])
        if case:
            item.update(case)
            item["same_context_nodes"] = p["contexts"].get(case.get("topology"), {}).get("nodes", 0)
        else:
            item["status"] = "unknown_keys" if p.get("unknown_keys") else "no_fixture"
        rows.append(item)

    counts = Counter(r["status"] for r in rows)
    matched = {r["id"] for r in rows if r["status"] in {"match", "coarse_match"}}
    total = profile["totals"]
    touched = sum(g["count"] for g in profile["workflow_groups"] if any(pid in matched for pid, _ in g["contexts"]))
    scope = {
        "workflow_count": total["workflows"], "node_count": total["nodes"], "scan_errors": total["scan_errors"],
        "pattern_count": len(rows), "statuses": counts, "business_passes": len(matched),
        "workflows_with_any_matching_pattern": touched,
        "nodes_with_matching_pattern": sum(r["nodes"] for r in rows if r["id"] in matched),
        "nodes_with_matching_pattern_and_context": sum(r["same_context_nodes"] for r in rows if r["id"] in matched),
    }
    atomic_json(directory / "results.json", {"summary": scope, "patterns": rows})
    lines = ["# Synthetic configuration replay", "",
             f"Workflows in profile — {total['workflows']}. Source scan errors — {total['scan_errors']}.",
             f"Business passes — {len(matched)} ({counts['match']} exact, {counts['coarse_match']} tolerated).",
             "Each pass covers one synthetic example with the same projected settings and engine.",
             "Redacted literals, upstream data, side effects and end-to-end parity remain unverified.", "",
             "| Status | Patterns |", "| --- | ---: |",
             *(f"| {key} | {counts[key]} |" for key in sorted(counts)), "",
             f"Observed nodes sharing a matching pattern — {scope['nodes_with_matching_pattern']} of {total['nodes']}",
             f"\nObserved nodes also sharing local topology — {scope['nodes_with_matching_pattern_and_context']}",
             f"\nWorkflows containing at least one such pattern — {touched} of {total['workflows']}", "",
             "## Comparison details (coarse matches pass)", "",
             "| Tool | Engine | Workflows | Result | Pattern | Evidence | Detail |", "|---|---|---:|---|---|---|---|"]
    for r in rows:
        if r["status"] in {"mismatch", "coarse_match", "incomplete"}:
            label = r["batch"]
            detail = str(r.get("detail") or r.get("error", "")).replace("|", " / ").replace("\n", " ")[:320]
            lines.append(f"| {r['tool']} | {r['engine']} | {r['workflows']} | {r['status']} | "
                         f"{r['id']} | [{label}]({label}/cases.json) | {detail} |")
    lines += ["", "## Next patterns by workflow count", "",
              "| Tool | Engine | Workflows | Reason | Pattern |", "|---|---|---:|---|---|"]
    for r in [r for r in rows if r["status"] in {"unknown_keys", "no_fixture", "no_context_fixture", "deferred"}][:30]:
        lines.append(f"| {r['tool']} | {r['engine']} | {r['workflows']} | {r['status']} | {r['id']} |")
    atomic_text(directory / "summary.md", "\n".join(lines) + "\n")
    return counts


def check_configs(args):
    if min(args.batch_size, args.timeout, args.limit if args.limit is not None else 1) < 1:
        raise ValueError("Batch size, timeout and limit must be positive")
    directory = args.work_dir.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    print("Reading aggregate configuration profile", flush=True)
    profile = _read_profile(args.profile)
    available = neighborhoods(args.profile) if args.observed_context else None
    profile["patterns"].sort(key=lambda p: (-p["workflows"], -p["nodes"], p["tool"]))
    selected = []
    results = {}
    for p in profile["patterns"]:
        if args.limit and len(selected) >= args.limit:
            results[p["id"]] = {"status": "deferred"}
        elif reproducible(p):
            if available is not None:
                context = choose_context(p, available, len(_PORTS.get(p["tool"], ("Output",))))
                if not context:
                    results[p["id"]] = {"status": "no_context_fixture"}
                    continue
                p = {**p, "_context": context}
            selected.append(p)
    plan = list(batches(selected, args.batch_size))
    print(f"{len(selected)} patterns in {len(plan)} batches", flush=True)
    run = bool(args.native_runs or args.designer_pid)
    for i, (label, patterns) in enumerate(plan, 1):
        folder = directory / label
        print(f"[{i}/{len(plan)}] {label} ({len(patterns)} patterns)", flush=True)
        source, cases = write_canvas(folder, patterns, patterns[0]["engine"])
        for item in cases:
            item.update(batch=label, status="incomplete" if run else "prepared")
        atomic_json(folder / "cases.json", cases)
        if run:
            try:
                case = next((base.resolve() / label / "case" for base in args.native_runs
                             if (base / label / "case/native/manifest.json").is_file()
                             and (base / label / source.name).is_file()
                             and file_hash(base / label / source.name) == file_hash(source)), None)
                if case is None and not args.designer_pid:
                    raise ValueError("No saved Designer case for this exact synthetic workflow")
                capture = case or folder / "case"
                report = compare(source, capture, folder, None if case else args.designer_pid, args.timeout)
                classify(cases, report)
                print(f"  Designer {report['native_status']} / Python comparison {report['status']}", flush=True)
                for item in cases:
                    item["capture"] = str(capture)
            except Exception as exc:
                # Preserve other independent batches after an engine or compiler failure.
                print(f"  FAILED {label} — {exc}", flush=True)
                for item in cases:
                    item["error"] = str(exc)
            atomic_json(folder / "cases.json", cases)
        results.update({item["id"]: item for item in cases})
    counts = _summarize(profile, results, directory)
    failed = not selected or any(counts[key] for key in ("incomplete", "mismatch"))
    status = "NEEDS REVIEW" if failed else ("PASSED" if run else "PREPARED ONLY")
    if run:
        print(f"{status} — {counts['match'] + counts['coarse_match']} passed ({counts['coarse_match']} tolerated), "
              f"{counts['mismatch']} different, {counts['incomplete']} incomplete.")
    else:
        print(f"{status} — {len(selected)} synthetic configurations. No Designer or Python execution.")
    print(f"Not selected — {len(profile['patterns']) - len(selected)}. Source scan errors — "
          f"{profile['totals']['scan_errors']}. See {directory / 'summary.md'}")
    return int(failed)
