"""Discover configuration combinations in saved definitions without running workflows."""
from collections import Counter, defaultdict
import hashlib
import json
import re
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree as ET

from . import portfolio
from ._source_checkpoint import CheckpointCompatibilityError, atomic_json, atomic_text
from .config_scan import ScanProgress, scan_definitions
from .config_evidence import Evidence
from .config_patterns import KNOWN_TOOLS, extract_patterns, pattern_id
from .generator.macro_sources import MACRO_SUFFIXES, fingerprint_macro_sources, package_macro_roots, portfolio_macro_roots
from .parser.xml_parser import TOOL_PARSERS, XmlWorkflowParser
from .workflow_audit import audit_workflow


def _inspect(path, source, members, roots, owners, *, audit_enabled, data=None):
    row = {"source": str(source), "members": list(members),
           "kind": "macro" if path.suffix.lower() in MACRO_SUFFIXES else "workflow"}
    try:
        if data is None:
            data = portfolio._read_definition(path, members[-1] if members else None)
        root = ET.fromstring(data)
        if root.tag != "AlteryxDocument":
            raise ValueError("Unexpected workflow root")
        nodes = list(extract_patterns(root))
        if not nodes:
            raise ValueError("No saved nodes")
    except (ET.ParseError, OSError, ValueError, RecursionError, LookupError) as error:
        return {**row, "kind": "scan_error", "error": type(error).__name__}

    digest = hashlib.sha256(data).hexdigest()
    if not audit_enabled:
        return {**row, "nodes": nodes, "parser": "not_attempted", "compilation": "not_attempted",
                "_identity": [row["kind"], digest]}

    # Preserve raw inventory even when the current parser or compiler stops early.
    row.update(nodes=nodes, parser="failed", compilation="not_attempted")
    dependencies = ()
    with package_macro_roots(owners), portfolio_macro_roots(roots):
        try:
            workflow = XmlWorkflowParser().parse_xml(data, path)
            row["parser"] = "parsed"
            dependencies = fingerprint_macro_sources(workflow)
            if row["kind"] != "macro":
                audit = audit_workflow(workflow, staged_input_preflight=True, delivery_scan=True)
                row["compilation"] = audit["phase_two"]["status"]
                row["issues"] = [{"node": issue.get("node_id"), "code": issue.get("code"),
                                  "field": issue.get("field")} for issue in audit["inventory"]]
                row["compiler_nodes"] = sorted({str(issue["node_id"]) for issue in audit["phase_two"].get("issues", ())
                                                if issue.get("node_id") is not None})
        except Exception as error:
            row["error"] = type(error).__name__
            if row["parser"] == "parsed":
                row["compilation"] = "error"
    if dependencies is None:
        # Identical XML in different packages may bind to different missing macros.
        dependencies = (str(source), *members)
    row["_identity"] = [row["kind"], digest, dependencies, row["compilation"]]
    return row


def _rank(items):
    return sorted(items, key=lambda r: (-r["workflows"], -r["nodes"], r["tool"]))


class Inventory:
    def __init__(self, evidence):
        self.evidence = evidence
        self.definitions = {}
        self.errors = []
        self.tools = {}
        self.patterns = {}
        self.topologies = {}
        self.options = {}
        self.aliases = defaultdict(dict)
        self.examples = defaultdict(list)
        self.combinations = Counter()

    def _alias(self, group, private_name):
        names = self.aliases[group]
        return names.setdefault(private_name, f"{group}_{len(names) + 1}")

    def add(self, row):
        if row["kind"] == "skipped_asset":
            return
        if row["kind"] == "scan_error":
            finding = next(iter(row.get("findings", ())), {})
            self.errors.append({"source": row["source"], "members": row["members"],
                                "error": row.get("error") or finding.get("code", "scan_error")})
            return
        identity = json.dumps(row.pop("_identity"))
        if identity in self.definitions:
            self.definitions[identity]["duplicates"].append({"source": row["source"], "members": row["members"]})
            return
        self.definitions[identity] = row
        row["duplicates"] = []
        seen = set()
        contexts = set()
        compiler_nodes = set(row.get("compiler_nodes", ()))

        def count(table, key, payload):
            group = table.setdefault(key, {**payload, "nodes": 0, "workflows": 0, "macros": 0})
            group["nodes"] += 1
            if (id(table), key) not in seen:
                group[row["kind"] + "s"] += 1
                seen.add((id(table), key))
            return group

        for node in row["nodes"]:
            pattern, topology = node.pop("pattern"), node.pop("topology")
            tool = pattern["tool"]
            if tool in {"UnknownTool", "CustomMacro"}:
                tool = self._alias(tool, node["plugin"])
                pattern["tool"] = topology["tool"] = tool
            # Aliases distinguish unknown keys without putting their names or hashes outside internal/.
            mapping = {alias: self._alias("unknown", (tool, path)) for path, alias in node["unknown_paths"].items()}
            for pair in pattern["settings"]:
                pair[0] = mapping.get(pair[0], pair[0])
            node["unknown_paths"] = {path: mapping[a] for path, a in node["unknown_paths"].items()}
            pid, tid = pattern_id(pattern), pattern_id(topology)
            node.update(pattern_id=pid, topology_id=tid)
            count(self.tools, tool, {"tool": tool, "parser_registered": tool in TOOL_PARSERS})
            count(self.topologies, tid, {**topology, "id": tid})
            group = count(self.patterns, pid, {**pattern, "id": pid, "contexts": {}, "parser": Counter(),
                                                "compilation": Counter(), "compiler_findings": 0,
                                                "unknown_keys": bool(mapping)})
            group["parser"][row["parser"]] += 1
            group["compilation"][row["compilation"]] += 1
            group["compiler_findings"] += node["id"] in compiler_nodes
            context = group["contexts"].setdefault(tid, {"nodes": 0, "workflows": 0, "macros": 0})
            context["nodes"] += 1
            if (pid, tid) not in contexts:
                context[row["kind"] + "s"] += 1
                contexts.add((pid, tid))
            for path, encoded in sorted({(path, json.dumps(value)) for path, value in pattern["settings"]}):
                count(self.options, (tool, path, encoded), {"tool": tool, "path": path, "value": json.loads(encoded)})
            if len(self.examples[pid]) < 3:
                self.examples[pid].append({"source": row["source"], "members": row["members"], "node": node["id"]})
        if row["kind"] == "workflow":
            self.combinations[tuple(sorted(contexts))] += 1

    def write(self, directory, mode):
        internal, public = directory / "internal", directory / "aggregate"
        public.mkdir(exist_ok=True)
        for key, group in self.patterns.items():
            group["parser_registered"] = group["tool"] in TOOL_PARSERS
            group["ledger_axes"] = self.evidence.ledger_matches(group)
            for tid, context in group["contexts"].items():
                context["evidence"] = ("difference" if (key, tid) in self.evidence.differences else
                                       "matched" if (key, tid) in self.evidence.receipts else "unverified")
        definitions = list(self.definitions.values())
        totals = {
            "workflows": sum(self.combinations.values()),
            "macros": sum(d["kind"] == "macro" for d in definitions),
            "duplicate_definitions": sum(len(d["duplicates"]) for d in definitions),
            "scan_errors": len(self.errors),
            "parser_failures": sum(d["parser"] == "failed" for d in definitions),
            "compiler_errors": sum(d["compilation"] == "error" for d in definitions),
            "blocked_workflows": sum(d["compilation"] == "blocked" for d in definitions),
            "unknown_key_patterns": sum(g["unknown_keys"] for g in self.patterns.values()),
            "tools": len(self.tools), "nodes": sum(t["nodes"] for t in self.tools.values()),
            "patterns": len(self.patterns), "topologies": len(self.topologies),
            "ledger_available": self.evidence.ledger_available, "invalid_evidence": len(self.evidence.errors),
        }
        atomic_json(internal / "workflow-details.json", {"definitions": definitions, "errors": self.errors,
                    "evidence_errors": self.evidence.errors})
        atomic_json(internal / "configuration-examples.json", {"examples": self.examples,
                    "receipts": [{"pattern_id": pid, "topology_id": tid, "files": files, "result": result}
                                 for result, index in (("match", self.evidence.receipts),
                                                       ("difference", self.evidence.differences))
                                 for (pid, tid), files in index.items()]})
        atomic_json(public / "tool-frequency.json", _rank(self.tools.values()))
        atomic_json(public / "option-frequency.json", _rank(self.options.values()))
        atomic_json(public / "topology-patterns.json", _rank(self.topologies.values()))
        profile = {"schema_version": 1, "scan_mode": mode, "totals": totals, "patterns": _rank(self.patterns.values()),
                   "workflow_groups": [{"contexts": keys, "count": count} for keys, count in self.combinations.items()]}
        atomic_json(public / "configuration-patterns.json", profile)
        return summarize(profile, self.evidence, public)


def summarize(profile, evidence, directory):
    """Rank unverified combinations by distinct workflows, then by tool occurrences."""
    totals = {key: int(profile["totals"][key]) for key in (
        "workflows", "macros", "duplicate_definitions", "scan_errors", "parser_failures",
        "compiler_errors", "blocked_workflows", "unknown_key_patterns", "tools", "nodes", "patterns", "topologies")}
    patterns = profile["patterns"]
    stats = defaultdict(Counter)
    backlog = []
    known = set()
    affected = Counter()
    for group in profile["workflow_groups"]:
        pending = {pid for pid, tid in group["contexts"] if (pid, tid) not in evidence.receipts}
        for pid in pending:
            affected[pid] += group["count"]
    for pattern in patterns:
        pid = pattern["id"]
        missing = [tid for tid in pattern["contexts"] if (pid, tid) not in evidence.receipts]
        known.update((pid, tid) for tid in pattern["contexts"])
        tool = pattern["tool"]
        counts = stats[tool]
        counts["patterns"] += 1
        counts["nodes"] += pattern["nodes"]
        counts["matched_patterns"] += not missing
        differences = [tid for tid in missing if (pid, tid) in evidence.differences]
        counts["difference_patterns"] += bool(differences)
        remaining = sum(pattern["contexts"][t]["nodes"] for t in missing)
        counts["matched_nodes"] += pattern["nodes"] - remaining
        if missing:
            backlog.append({"tool": tool, "id": pid, "workflows": affected[pid], "nodes": remaining,
                            "missing_topologies": missing, "differences": differences, "unknown_keys": pattern["unknown_keys"],
                            "compiler_findings": pattern["compiler_findings"],
                            "ledger_axes": evidence.ledger_matches(pattern),
                            "parser_registered": tool in TOOL_PARSERS})
    totals["matched_patterns"] = sum(c["matched_patterns"] for c in stats.values())
    totals["difference_patterns"] = sum(c["difference_patterns"] for c in stats.values())
    totals["matched_nodes"] = sum(c["matched_nodes"] for c in stats.values())
    totals["matched_workflows"] = sum(group["count"] for group in profile["workflow_groups"]
                                      if all(tuple(key) in evidence.receipts for key in group["contexts"]))
    totals["invalid_evidence"] = len(evidence.errors)
    totals["ledger_available"] = evidence.ledger_available
    backlog.sort(key=lambda p: (-p["workflows"], not p["differences"], -p["compiler_findings"], p["parser_registered"],
                                not p["unknown_keys"], -p["nodes"], p["id"]))
    mode = profile.get("scan_mode", "audit")
    atomic_json(directory / "coverage.json", {"scan_mode": mode, "totals": totals, "by_tool": stats, "backlog": backlog,
                "matched_contexts": sorted(known.intersection(evidence.receipts))})

    def rate(key):
        total = totals[key]
        matched = totals["matched_" + key]
        return f"{matched}/{total} ({matched / total:.1%})" if total else "no observations"

    lines = ["# Configuration discovery", "",
             "Saved XML only. Parser and compiler checks were skipped." if mode == "xml" else "Static audit requested.",
             "", f"- Patterns with evidence for every observed context — {rate('patterns')}",
             f"- Nodes with evidence in the same context — {rate('nodes')}",
             f"- Workflows with evidence for all saved nodes — {rate('workflows')}", "",
             "A match links a normalized pattern and its local topology to an exact historical comparison. "
             "It does not verify the scanned workflow, runtime inputs or current converter.", "",
             f"Scan errors {totals['scan_errors']}, parser failures {totals['parser_failures']}, "
             f"invalid evidence {totals['invalid_evidence']}.", "",
             "## Evidence by tool", "", "| Tool | Patterns | Matched | Differences | Nodes | Matched nodes |",
             "|---|---:|---:|---:|---:|---:|"]
    for tool, counts in sorted(stats.items(), key=lambda item: -item[1]["nodes"]):
        lines.append(f"| {tool} | {counts['patterns']} | {counts['matched_patterns']} | "
                     f"{counts['difference_patterns']} | {counts['nodes']} | {counts['matched_nodes']} |")
    lines.extend(["", "## Patterns to investigate", "", "| Tool | Pattern ID | Workflows | Nodes | Review |",
                  "|---|---|---:|---:|---|"])
    for p in backlog[:30]:
        flags = [name for key, name in (("differences", "Output differs"), ("compiler_findings", "Compiler finding"),
                                        ("unknown_keys", "Unknown key")) if p[key]]
        if not p["parser_registered"]:
            flags.append("No registered parser")
        reason = ", ".join(flags) or "Missing evidence"
        lines.append(f"| {p['tool']} | {p['id']} | {p['workflows']} | {p['nodes']} | {reason} |")
    atomic_text(directory / "coverage-summary.md", "\n".join(lines) + "\n")
    return totals


def _aggregate_json(path, filename):
    if path.suffix.lower() == ".zip":
        with ZipFile(path) as archive:
            members = [info for info in archive.infolist()
                       if info.filename.rsplit("/", 1)[-1] == filename]
            if len(members) != 1:
                raise ValueError(f"Expected one {filename} in the aggregate ZIP")
            with archive.open(members[0]) as stream:
                return json.load(stream)
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _read_profile(path):
    profile = _aggregate_json(path, "configuration-patterns.json")
    if profile["schema_version"] != 1 or profile.get("scan_mode", "audit") not in {"audit", "xml"}:
        raise ValueError("Unknown configuration profile version")
    contexts = set()
    seen = set()
    for pattern in profile["patterns"]:
        tool = pattern["tool"]
        if tool not in KNOWN_TOOLS and not re.fullmatch(r"(UnknownTool|CustomMacro)_[0-9]+", tool):
            raise ValueError("Invalid tool alias")
        if pattern["id"] != pattern_id({key: pattern[key] for key in ("tool", "engine", "settings")}):
            raise ValueError("Changed configuration profile")
        if pattern["id"] in seen:
            raise ValueError("Duplicate configuration pattern")
        seen.add(pattern["id"])
        for tid in pattern["contexts"]:
            if not re.fullmatch("[a-f0-9]{24}", tid):
                raise ValueError("Invalid topology identifier")
            contexts.add((pattern["id"], tid))
    if any(tuple(key) not in contexts for g in profile["workflow_groups"] for key in g["contexts"]):
        raise ValueError("Missing configuration context")
    return profile


def discover(args):
    if not 1 <= args.jobs <= 64 or bool(args.sources) == bool(args.profile) or (args.profile and args.macro_root):
        return {"command": "discover-configs", "status": "invalid_arguments",
                "hint": "Provide sources or --profile, use --macro-root only with sources and set --jobs from 1 to 64."}, 2
    directory = args.output_dir
    if args.profile and (args.resume or args.cache_dir or args.audit or args.include_zip):
        return {"command": "discover-configs", "status": "invalid_arguments",
                "hint": "Use source scan options only when scanning workflow files."}, 2
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        if not args.resume or not (directory / "internal/checkpoint-metadata.json").is_file():
            return {"command": "discover-configs", "status": "output_exists",
                    "hint": "Use --resume with an existing discovery checkpoint or choose a new --output-dir."}, 2
    directory.mkdir(parents=True, exist_ok=True)
    try:
        profile = _read_profile(args.profile) if args.profile else None
    except (BadZipFile, OSError, ValueError, TypeError, KeyError, AttributeError):
        return {"command": "discover-configs", "status": "invalid_profile",
                "hint": "Use an unchanged aggregate/configuration-patterns.json from this scanner version."}, 2
    try:
        with ScanProgress(args) as progress:
            if any(not root.is_dir() for root in (*args.macro_root, *args.evidence_dir)):
                progress.update(status="invalid_directory")
                return {"command": "discover-configs", "status": "invalid_directory",
                        "hint": "Check each --macro-root and --evidence-dir directory."}, 2
            if args.evidence_dir:
                progress.update(stage="checking evidence")
            evidence = Evidence(args.evidence_dir)
            if profile:
                totals = summarize(profile, evidence, directory)
                atomic_json(directory / "evidence-errors.json", evidence.errors)
            else:
                inventory = Inventory(evidence)
                for row in scan_definitions(args, progress, _inspect):
                    inventory.add(row)
                progress.update(stage="writing reports")
                totals = inventory.write(directory, progress.mode)
            incomplete = not totals["nodes"] or any(totals[k] for k in (
                "scan_errors", "parser_failures", "compiler_errors", "invalid_evidence"))
            status = "incomplete" if incomplete else "completed"
            progress.update(status=status, stage="finished")
    except CheckpointCompatibilityError:
        return {"command": "discover-configs", "status": "incompatible_checkpoint",
                "hint": "Use the original sources and scan options with --resume or select a new directory."}, 2
    mode = profile.get("scan_mode", "audit") if profile else progress.mode
    if mode == "xml":
        for field in ("blocked_workflows", "compiler_errors", "parser_failures"):
            totals.pop(field)
    return {"command": "discover-configs", "status": status, "scan_mode": mode, **totals}, int(incomplete)
