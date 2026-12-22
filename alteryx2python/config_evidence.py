"""Match discovery patterns to local evidence without promoting a tool-wide claim."""

from collections import defaultdict
import csv
import json
from pathlib import Path
from xml.etree import ElementTree as ET

from .audit_contracts import contract_root
from .config_patterns import extract_patterns, pattern_id


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _keys(source, ids, tool=None):
    for node in extract_patterns(ET.parse(source).getroot()):
        if node["id"] in ids and not node["unknown_paths"] and (not tool or node["pattern"]["tool"] == tool):
            yield (pattern_id(node["pattern"]), pattern_id(node["topology"]))


def _fixture_keys(receipt, ledger):
    from .parity.ledger import _verify_receipt

    cases, _ = _verify_receipt(receipt, ledger)
    if cases:
        checks = _read(receipt.with_name("check-tool.json"))
        for check in checks["checks"]:
            if check["dataset"] == "base":
                yield from _keys(check["workflow"], set(map(str, check["case_nodes"].values())), checks["tool_type"])


def _probe_keys(source, cases, matched):
    """Recover target nodes only from reproducible, independently observed synthetic branches."""
    from .parity.config_fixtures import canvas

    nodes = {node["id"]: node for node in extract_patterns(ET.parse(source).getroot())}
    patterns = []
    for case in cases:
        node = nodes[case["node"]]
        pattern = node["pattern"]
        if node["unknown_paths"] or pattern_id(pattern) != case["id"]:
            raise ValueError("Synthetic probe configuration changed")
        patterns.append({**pattern, "id": case["id"]})
    if not patterns:
        return
    xml, expected = canvas(patterns, patterns[0]["engine"])
    if xml != source.read_bytes():
        for p, case in zip(patterns, cases):
            p["_context"] = nodes[case["node"]]["topology"]
        xml, expected = canvas(patterns, patterns[0]["engine"])
    if xml != source.read_bytes() or len(expected) != len(cases):
        raise ValueError("Saved probe differs from its synthetic recipe")
    for item in expected:
        if item["exact"] and set(item["sinks"]) <= matched:
            yield item["id"], item["topology"]


def _output_keys(receipt):
    from .parity.runner import file_hash, verify_manifest
    from .parity.target_delivery import verify_target_receipt

    report = _read(receipt)
    status = report.get("status")
    probes = receipt.parent.parent / "cases.json"
    if (report.get("verification") != "designer-target" or status not in {"match", "mismatch", "coarse_match"}
            or report.get("native_status") != "success" or report.get("comparison_scope")
            or report["targets"]["o2"]["status"] != "success"):
        return
    if status == "coarse_match" and not probes.is_file():
        return
    case = receipt.parent.parent
    if not (case / "native/manifest.json").is_file():
        case = case / "case"  # check-outputs keeps the comparison next to the case.
    cases = _read(probes) if probes.is_file() and probes.with_name("probe.yxmd").is_file() else []
    if cases and not (case / "native/manifest.json").is_file():
        case = Path(cases[0]["capture"])
    manifest = verify_manifest(case / "native")
    if manifest.get("answers"):
        return  # Saved configuration may differ from the effective App configuration.
    if status in {"match", "coarse_match"}:
        verify_target_receipt(case, report)
    elif file_hash(case / "native/manifest.json") != report["native_manifest_sha256"]:
        raise ValueError("Comparison manifest changed")
    source = Path(manifest["original_source"])
    if file_hash(source) != manifest["original_source_sha256"]:
        raise ValueError("Original workflow changed")
    if cases and source.name == "probe.yxmd" and status in {"match", "coarse_match"}:
        matched = {sink["node_id"] for sink in report["sinks"] if sink["targets"]["o2"]["status"] == "match"}
        for key in _probe_keys(source, cases, matched):
            yield key, "match"
        return
    if status == "coarse_match":
        return
    ids = set()
    for sink in report["sinks"]:
        target = sink["targets"]["o2"]
        if target["status"] != status:
            continue
        if status == "mismatch":
            # A historical difference is a review signal. Never grant positive coverage from it.
            if not target.get("path"):
                continue
            if (file_hash(Path(target["path"])) != target["sha256"]
                    or file_hash(Path(sink["native"])) != sink["native_sha256"]):
                raise ValueError("Comparison files changed")
        ids.add(sink["node_id"])
    if status == "match":
        ids.update(key for key, result in report.get("empty_outputs", {}).items() if result == "match")
    for key in _keys(source, ids, "DbFileOutput"):
        yield key, status


class Evidence:
    def __init__(self, roots):
        self.axes = defaultdict(set)
        self.receipts = defaultdict(list)
        self.differences = defaultdict(list)
        self.errors = []
        ledger = {}
        matrix = contract_root() / "coverage/tool_configuration_matrix.csv"
        self.ledger_available = matrix.is_file()
        if self.ledger_available:
            with matrix.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    ledger[row["case_id"]] = row
                    if row["xml_path"]:
                        self.axes[row["tool_type"], row["xml_path"]].add(row["option_scenario"].casefold())
        # Only follow machine-specific receipt paths from explicitly selected trusted reports.
        for root in roots:
            if not root.is_dir():
                raise ValueError("Evidence directory is unavailable")
            for name in ("verify-tool.json", "acceptance.json"):
                for receipt in sorted(root.rglob(name)):
                    try:
                        keys = ({(key, "match") for key in _fixture_keys(receipt, ledger)}
                                if name == "verify-tool.json" else set(_output_keys(receipt)))
                    except (KeyError, OSError, ValueError, TypeError, ET.ParseError, RuntimeError) as exc:
                        self.errors.append({"receipt": str(receipt), "error": type(exc).__name__})
                        continue
                    for key, status in keys:
                        index = self.receipts if status == "match" else self.differences
                        index[key].append(str(receipt))
        for key in self.differences:
            self.receipts.pop(key, None)

    def ledger_matches(self, pattern):
        tool = pattern["tool"]
        return sorted({path for path, value in pattern["settings"]
                       if str(value).casefold() in self.axes.get((tool, path), ())})
