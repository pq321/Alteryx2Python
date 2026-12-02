"""Audit checked-in Alteryx support without running workflows or Designer.

The inventory is canonical tool types, with every known plugin/macro ID retained
as an alias. The Phase 2 column describes the modular package compiler. A native
route or registry template can still reject particular configurations.
"""

from __future__ import annotations

import ast
import argparse
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass, field
import inspect
import json
from pathlib import Path
import textwrap

from alteryx2python.generator import ir_optimizer, parameters, readable
from alteryx2python.input_bindings import STAGEABLE_INPUT_SUFFIXES
from alteryx2python.parity import runner
from alteryx2python.parity.scope import PALETTE_SCOPE
from alteryx2python.parser import xml_parser
from alteryx2python.parser.tool_catalog import CATALOG, CATALOG_BY_PLUGIN
from alteryx2python.runtime.app_config import INTERFACE
from alteryx2python.tools.dynamicinput import READ_LIST_ACTIONS
from alteryx2python.tools.multirowformula import OTHER_ROWS_MODES
from alteryx2python.tools.registry import TOOL_REGISTRY
from alteryx2python.tools.summarize import SPATIAL_ACTIONS
from alteryx2python.unsupported import DEFERRED_OUTPUT_LIMITS, classify_tool


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "alteryx2python"
REPORT = ROOT / "docs/tool_coverage_report.csv"
FIELDS = (
    "tool_type", "category", "plugin_or_macro", "common_tier", "parser_status",
    "phase1_runtime_status", "phase2_compiler_status", "designer_capture_adapter",
    "native_parity_evidence", "overall_status", "completed_details",
    "missing_or_gap_details", "priority", "has_gap",
)
PALETTE_CATEGORY = {
    tool: category for category, tools in PALETTE_SCOPE.items() for tool in tools.split()
}
CORE_CATEGORIES = {"In/Out", "Preparation", "Join", "Parse", "Transform"}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


@dataclass
class InventoryEntry:
    categories: set[str] = field(default_factory=set)
    official_categories: set[str] = field(default_factory=set)
    aliases: set[str] = field(default_factory=set)
    unmapped: set[str] = field(default_factory=set)
    gui_only: bool = False


def inventory():
    entries = defaultdict(InventoryEntry)
    for entry in CATALOG:
        item = entries[entry.tool_type]
        item.categories.add(entry.category)
        item.aliases.update(filter(None, (entry.plugin_id, entry.engine_macro)))
        item.gui_only |= entry.gui_only
    for kind in set(TOOL_REGISTRY.list_tool_types()) | xml_parser.TOOL_PARSERS.keys() | PALETTE_CATEGORY.keys():
        entries[kind]
    registered_kinds = set(entries)
    for official in read_json(ROOT / "docs/tools/official_inventory.json")["tools"]:
        identifier = official["plugin_id"]
        mapped = CATALOG_BY_PLUGIN.get(identifier) or xml_parser.catalog_entry_for_plugin(identifier)
        if mapped:
            kind = mapped.tool_type
        elif identifier.casefold().endswith(".yxmc"):
            kind = xml_parser._normalize_macro_tool_type(identifier) or identifier
        else:
            kind = xml_parser._normalize_tool_type(identifier)
        if not mapped and kind not in registered_kinds:
            entries[kind].unmapped.add(identifier)
        item = entries[kind]
        item.official_categories.add(official["category"])
        item.aliases.add(identifier)
    return entries


def tier_for(category, kind, gui_only):
    # Priority policy uses the project's selected Designer palette, not measured usage.
    if gui_only:
        return "gui_only"
    if "in-database" in category.casefold() or "cloud" in category.casefold() or kind.startswith("CloudML"):
        return "in_db_or_cloud"
    if kind in PALETTE_CATEGORY:
        return "core_common" if category in CORE_CATEGORIES else "enterprise_common"
    return "specialized"


def parser_for(kind):
    parser = xml_parser.TOOL_PARSERS.get(kind)
    if parser is None:
        return "missing", ""
    if parser.__qualname__.startswith("_merged_local_parser."):
        parser = inspect.getclosurevars(parser).nonlocals["specific"]
    identity = f"{parser.__module__.split('.')[-1]}.{parser.__qualname__}"
    if parser is xml_parser.parse_catalog_config or parser.__qualname__.startswith("make_catalog_parser."):
        return "generic_only", identity
    return "dedicated", identity


def selected_tools(test, names):
    """Read positive tool dispatch guards, including configuration-gated routes."""
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        for condition in test.values:
            if tools := selected_tools(condition, names):
                return tools
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or ast.unparse(test.left) not in names:
        return ()
    operator, value = test.ops[0], test.comparators[0]
    if isinstance(operator, ast.Eq) and isinstance(value, ast.Constant) and isinstance(value.value, str):
        return (value.value,)
    if isinstance(operator, ast.In) and isinstance(value, (ast.Set, ast.Tuple, ast.List)):
        return tuple(
            item.value for item in value.elts
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        )
    return ()


def functions(path):
    return {
        node.name: node for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig")))
        if isinstance(node, ast.FunctionDef)
    }


def dispatch(statements, names):
    """Yield each named branch without attributing its elif/else to the first tool."""
    for statement in statements:
        if isinstance(statement, ast.If):
            kinds = selected_tools(statement.test, names)
            if kinds:
                for kind in kinds:
                    yield kind, statement.body
            else:
                yield from dispatch(statement.body, names)
            yield from dispatch(statement.orelse, names)
        elif isinstance(statement, (ast.For, ast.With)):
            yield from dispatch(statement.body, names)


def reachable_nodes(body, kind, dispatch_names):
    for node in body:
        yield node
        if isinstance(node, ast.If) and (selected := selected_tools(node.test, dispatch_names)):
            yield from reachable_nodes(node.body if kind in selected else node.orelse, kind, dispatch_names)
        else:
            yield from reachable_nodes(ast.iter_child_nodes(node), kind, dispatch_names)


def explicit_limits(body, exception_names, kind=""):
    messages = []
    names = {"kind", "node.tool_type"} if kind else set()
    for node in reachable_nodes(body, kind, names):
        if not isinstance(node, ast.Raise) or not isinstance(node.exc, ast.Call):
            continue
        if ast.unparse(node.exc.func) not in exception_names or not node.exc.args:
            continue
        message = node.exc.args[0]
        if isinstance(message, ast.Constant) and isinstance(message.value, str):
            messages.append(message.value)
        elif isinstance(message, ast.JoinedStr):
            messages.append("".join(
                part.value if isinstance(part, ast.Constant)
                else {"kind": kind, "node.tool_type": kind, "node.node_id": "ID",
                      "exc": "configuration error"}.get(ast.unparse(part.value), "{configured value}")
                for part in message.values
            ))
    return sorted(set(messages))


def compiler_routes():
    directory = PACKAGE / "generator"
    package = functions(directory / "package_compiler.py")
    names = {"kind", "node.tool_type"}
    modular = defaultdict(set)
    gaps = defaultdict(set)
    helpers = {}
    for filename, name in (
        ("native_io", "lower_io"), ("native_relational", "lower_relational"),
        ("native_reshape", "lower_reshape"), ("native_tabular", "lower_tabular"),
        ("native_document", "lower_document"),
    ):
        helper = functions(directory / f"{filename}.py")[name]
        helpers[name] = (filename, dict(dispatch(helper.body, names)))
    for name in ("_lower_pure_node", "_lower_special_stateful", "compile_pipeline"):
        for kind, body in dispatch(package[name].body, names):
            # The pipeline also inspects anchors and metadata for other tools.
            # A boundary route emits its node mapping and continues the loop.
            if name == "compile_pipeline" and not any(isinstance(node, ast.Continue) for node in body):
                continue
            if name != "compile_pipeline" and not any(
                isinstance(node, ast.Return) for stmt in body for node in ast.walk(stmt)
            ):
                continue
            modular[kind].add(f"package_compiler.{name}")
            gaps[kind].update(explicit_limits(body, {"UnsupportedLowering"}, kind))
            calls = {
                node.func.id for stmt in body for node in ast.walk(stmt)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            }
            for call in calls & helpers.keys():
                filename, branches = helpers[call]
                modular[kind].add(f"{filename}.{call}")
                gaps[kind].update(explicit_limits(branches.get(kind, []), {"UnsupportedLowering"}, kind))
            if any(
                isinstance(node, ast.Attribute) and node.attr == "_scalar_expression"
                for stmt in body for node in ast.walk(stmt)
            ):
                gaps[kind].update(explicit_limits(package["_scalar_expression"].body, {"UnsupportedLowering"}))
    for kind, body in dispatch(functions(directory / "config_extractor.py")["extract_config"].body, names):
        gaps[kind].update(explicit_limits(body, {"UnsupportedLowering"}, kind))
    return modular, gaps


def runtime_limits(function):
    """Follow same-module calls and the registered callable's delegated closure."""
    module = inspect.getmodule(function)
    stack = [function]
    seen = set()
    limits = set()
    while stack:
        fn = inspect.unwrap(stack.pop())
        if fn in seen:
            continue
        seen.add(fn)
        if fn.__name__ == "<lambda>":
            source = ast.parse(Path(inspect.getfile(fn)).read_text(encoding="utf-8-sig"))
            body = [
                node for node in ast.walk(source)
                if isinstance(node, ast.Lambda) and node.lineno == fn.__code__.co_firstlineno
            ]
        else:
            body = ast.parse(textwrap.dedent(inspect.getsource(fn))).body
        limits.update(explicit_limits(body, {"NotImplementedError"}))
        closure = inspect.getclosurevars(fn).nonlocals
        for statement in body:
            for node in ast.walk(statement):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    called = getattr(module, node.func.id, None)
                    if inspect.isfunction(called) and inspect.getmodule(called) is module:
                        stack.append(called)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    owner = closure.get(ast.unparse(node.func.value))
                    called = getattr(owner, node.func.attr, None)
                    if inspect.isfunction(called) and inspect.getmodule(called) is module:
                        stack.append(called)
    return limits


# Explain scope apparent from the implementation where there is no dedicated error string.
# These annotations supplement the discovered routes and retained evidence.
BEHAVIOR_NOTES = {
    "Select": (
        "Projects, reorders, renames and casts saved field selections",
        "Duplicate output names and unsupported dtype conversions are rejected (tools/select.py)",
    ),
    "Formula": (
        "Creates or updates fields in expression order with declared type/size coercion",
        "Expression functions outside the evaluator/compiler catalog require implementation",
    ),
    "Join": (
        "Supports field and record-position joins with Join, Left and Right anchors",
        "Recorded output comparisons cover selected configurations. Physical schema parity remains open",
    ),
    "Union": (
        "Combines streams by name, position or saved manual mapping",
        "Manual mappings must cover each connected input (tools/union.py)",
    ),
    "Sort": (
        "Applies configured sort keys and directions with Windows dictionary collation for locale-aware text",
        "",
    ),
    "Summarize": (
        "Groups records and applies configured aggregations",
        "Deferred spatial aggregation actions: " + ", ".join(sorted(SPATIAL_ACTIONS)),
    ),
    "BlobInput": ("Reads fixed or field-derived paths and supports chunked output", ""),
    "BlobOutput": ("Writes binary rows to fixed or field-derived filenames", ""),
    "DynamicInput": (
        "ReadList file actions: " + ", ".join(sorted(READ_LIST_ACTIONS)),
        "Query modification and other non-ReadList modes are outside the local implementation",
    ),
    "Directory": (
        "Enumerates local files using FileSpec and IncludeSubDirs and emits filesystem metadata",
        "The Phase 1 adapter uses host filesystem timestamps. Exact Designer metadata parity remains open",
    ),
    "CrossTab": ("Pivots configured headers and values using supported aggregations", ""),
    "Transpose": (
        "Expands selected fields into Name/Value rows with repeated key fields",
        "Warn and Ignore both skip missing selected data fields without emitting a distinct Warn diagnostic",
    ),
    "RegEx": ("Lowers Match, Parse, Replace and supported Tokenize configurations", ""),
    "MultiRowFormula": (
        "Evaluates grouped row windows with supported OtherRows modes: " + ", ".join(OTHER_ROWS_MODES),
        "OtherRows values outside those supported modes are rejected",
    ),
    "RunCommand": (
        "Supports allowlisted executables and optional Write Source and Read Results files",
        "Write Source formats outside those accepted by delivery.command_source_options are rejected",
    ),
}


# Explain constraints that are expressed by control flow, rather than an exception message.
CAPTURE_CONTRACTS = {
    "DbFileInput": (
        "Stages local files and wildcard matches with content hashes",
        "Designer capture requires local stageable files ({suffixes})",
    ),
    "DbFileOutput": (
        "Relocates output artifacts and seeds existing Excel workbooks for sheet writes",
        "Designer capture requires fixed destinations. MultiFile is rejected, and shared "
        "Excel sinks require distinct sheets and sheet-level modes",
    ),
    "BlobInput": (
        "Snapshots resolvable Blob files and binds dynamic row-driven paths relative to the source workflow",
        "Unresolvable dynamic row-driven BlobInput paths rely on source directory availability during Designer replay",
    ),
    "BlobOutput": (
        "Relocates fixed and dynamic BlobOutput writes into an isolated native/ directory and verifies binary artifacts",
        "Automatic Step 3 multi-file Blob sink delivery acceptance still needs multi-file target verifier wiring",
    ),
    "DynamicInput": (
        "Migration stages upstream ReadList files and passes their isolated bindings into prepare",
        "Designer capture requires preflight bindings from one supported upstream file list. "
        "App Actions that change the Dynamic Input configuration cannot be frozen",
    ),
    "RunCommand": (
        "Resolves a fixed executable, rebases command files and uses an isolated working directory",
        "Designer capture requires a fixed executable, a non-App workflow and case-relative command files "
        "(subject to the native Windows delay special case)",
    ),
    "PortfolioComposerRender": (
        "Isolates and collects one basic XLSX Render per case",
        "Designer capture requires explicit XLSX isolation and a basic table workbook without page headers "
        "or footers. Batched output requires a group field and Prepend or ReplacePath",
    ),
}


def capture_routes():
    body = functions(PACKAGE / "parity/runner.py")["prepare"].body
    guards = set()
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.If):
            guards.update(selected_tools(node.test, {"node.tool_type"}))
        if isinstance(node, ast.comprehension):
            for condition in node.ifs:
                guards.update(selected_tools(condition, {"node.tool_type"}))
    migration = functions(PACKAGE / "parity/migration.py").get("_stage_dynamic_inputs")
    if migration and any(
        isinstance(node, ast.Name) and node.id == "dynamic_inputs" for statement in body for node in ast.walk(statement)
    ):
        guards.add("DynamicInput")
    return guards.intersection(CAPTURE_CONTRACTS)


@dataclass
class Evidence:
    matches: set[str] = field(default_factory=set)
    fixtures: set[str] = field(default_factory=set)
    differences: set[str] = field(default_factory=set)
    values_only: set[str] = field(default_factory=set)
    unit: set[str] = field(default_factory=set)
    stress: set[str] = field(default_factory=set)


def workflow_nodes(path):
    if not path.is_file():
        return {}
    return {node.node_id: node.tool_type for node in xml_parser.XmlWorkflowParser().parse(path).nodes}


def receipt_evidence(path, receipt, evidence):
    """Attribute native-vs-Python comparisons to the node IDs of the saved workflow."""
    label = path.relative_to(ROOT).as_posix()
    if isinstance(receipt.get("comparisons"), list):
        native_path = path.with_name("native.json")
        if not native_path.is_file():
            return
        native = read_json(native_path)
        if native.get("producer") != "alteryx" or not native.get("source_sha256"):
            return
        native_nodes = native.get("nodes", {})
        python_path = path.with_name("python.json")
        python = read_json(python_path) if python_path.is_file() else {}
        paired = python.get("source_sha256") == native["source_sha256"]
        for comparison in receipt["comparisons"]:
            node = native_nodes.get(str(comparison.get("node_id")), {})
            kind = node.get("tool_type")
            anchor = comparison.get("anchor")
            if not kind or comparison.get("direction") != "outputs" or anchor not in (node.get("outputs") or {}):
                continue
            evidence[kind].fixtures.add(label)
            if (paired and receipt.get("status") == "match" and native.get("status") == "success"
                    and comparison.get("status") == "match" and comparison.get("values_match") is True):
                evidence[kind].matches.add(label)
                if comparison.get("schema_verified") is not True:
                    evidence[kind].values_only.add(label)
            elif comparison.get("status") == "mismatch":
                evidence[kind].differences.add(label)
    elif receipt.get("designer_version") or receipt.get("designer"):
        for run in receipt.get("runs", [receipt]):
            reference = run.get("portable_workflow") or run.get("designer_workflow") or run.get("workflow")
            if not reference:
                continue
            nodes = workflow_nodes(path.parent / reference)
            cases = run.get("cases", [])
            for case in cases.values() if isinstance(cases, dict) else cases:
                kind = nodes.get(str(case.get("tool_id")))
                if not kind or not any(case.get(key) for key in (
                    "native_sha256", "native_probe_sha256", "sha256",
                )):
                    continue
                evidence[kind].fixtures.add(label)
                verdict = case.get("designer_vs_python") or case.get("designer_vs_phase_one")
                if verdict == "ordered_values_match" or case.get("designer_phase_one_match") is True:
                    evidence[kind].matches.add(label)
                    evidence[kind].values_only.add(label)
                elif verdict == "values_differ" or case.get("designer_phase_one_match") is False:
                    evidence[kind].differences.add(label)


def evidence_index(kinds):
    evidence = defaultdict(Evidence)
    tool_names = set(kinds.values())
    for directory in (ROOT / "docs/tools/evidence", ROOT / "reports/rea_evidence"):
        for path in sorted(directory.rglob("*.json")):
            receipt = read_json(path)
            if isinstance(receipt, dict):
                receipt_evidence(path, receipt, evidence)
                if receipt.get("producer") == "alteryx" and receipt.get("source_sha256"):
                    for node in receipt.get("nodes", {}).values():
                        if node.get("tool_type") and node.get("outputs"):
                            evidence[node["tool_type"]].fixtures.add(path.relative_to(ROOT).as_posix())
    for path in sorted((ROOT / "tests/fixtures/tool_matrix").rglob("*.json")):
        matrix = read_json(path)
        if matrix.get("tool_type") and matrix.get("cases"):
            evidence[matrix["tool_type"]].fixtures.add(path.relative_to(ROOT).as_posix())
    for path in sorted((ROOT / "tests/fixtures/native_contracts").glob("*.json")):
        contract = read_json(path)
        label = path.relative_to(ROOT).as_posix()
        for canvas in contract.get("canvases", []):
            for anchor in canvas.get("anchors", []):
                if anchor.get("tool") and anchor.get("snapshot_sha256"):
                    evidence[anchor["tool"]].fixtures.add(label)
        # Some contracts key their fixture sets by tool name.
        for key in contract:
            if kind := kinds.get(key.replace("_", "").casefold()):
                evidence[kind].fixtures.add(label)
        # Other contracts take their scope from a neighboring workflow or a tool-specific filename.
        tool_prefix = path.stem.split("_classic_")[0].split("_full_")[0].split("_2025_")[0]
        if kind := kinds.get(tool_prefix.replace("_", "").casefold()):
            evidence[kind].fixtures.add(label)
    for path in sorted((ROOT / "tests").rglob("test_*.py")):
        if path.name == "test_tool_coverage_report.py":
            continue
        label = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        found = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                words = node.name[5:].split("_")
                for end in range(1, len(words) + 1):
                    if kind := kinds.get("".join(words[:end]).casefold()):
                        found.add(kind)
            if isinstance(node, ast.Call):
                for argument in node.args:
                    if isinstance(argument, ast.Constant) and argument.value in tool_names:
                        found.add(argument.value)
                for argument in node.keywords:
                    if argument.arg == "tool_type" and isinstance(argument.value, ast.Constant):
                        if kind := kinds.get(str(argument.value.value).casefold()):
                            found.add(kind)
        filename = path.stem[5:].replace("_", "").casefold()
        if kind := kinds.get(filename) or kinds.get(filename.removesuffix("failures")):
            found.add(kind)
        for kind in found:
            (evidence[kind].stress if path.stem.startswith("test_stress_") else evidence[kind].unit).add(label)
    for path in sorted((ROOT / "tests/fixtures").glob("stress*/**/*")):
        if path.suffix.lower() in {".yxmd", ".yxwz", ".yxmc"}:
            for kind in set(workflow_nodes(path).values()):
                evidence[kind].stress.add(path.relative_to(ROOT).as_posix())
    return evidence


def summarize_paths(paths):
    ordered = sorted(paths)
    return ", ".join(ordered[:2]) + (f" (+{len(ordered) - 2} more)" if len(ordered) > 2 else "")


def describe_evidence(evidence, done, gaps):
    if evidence.matches:
        status = "verified"
        done.append(f"Recorded native output match in selected cases ({summarize_paths(evidence.matches)})")
    elif evidence.fixtures:
        status = "fixture_recorded"
        gaps.append("No matching native/Python output receipt found for the recorded cases")
    elif evidence.unit or evidence.stress:
        status = "unit_tested_only"
        gaps.append("No recorded native/Python output match")
    else:
        status = "untested"
        gaps.append("No attributed test or matching Designer receipt found")
    if evidence.fixtures and not evidence.matches:
        done.append(f"Retained cases/fixtures ({summarize_paths(evidence.fixtures)})")
    if evidence.unit:
        done.append(f"Targeted test references ({summarize_paths(evidence.unit)})")
    if evidence.stress:
        done.append(f"Stress cases/tests ({summarize_paths(evidence.stress)})")
    if evidence.differences:
        gaps.append(f"Historical native/Python output differences ({summarize_paths(evidence.differences)})")
    if evidence.matches and evidence.matches == evidence.values_only:
        gaps.append("Matching receipts cover observed values without verifying physical schema")
    return status


def build_rows():
    entries = inventory()
    kinds = {kind.replace("_", "").casefold(): kind for kind in entries}
    evidence = evidence_index(kinds)
    modular, compiler_gaps = compiler_routes()
    capture = capture_routes()
    local_tools = runner._dynamic_local_tools()
    registered = set(TOOL_REGISTRY.list_tool_types())
    native_questions = parameters.BOOLEAN_QUESTIONS | parameters.TEXT_QUESTIONS
    rows = []
    for kind, item in entries.items():
        metadata = TOOL_REGISTRY.get(kind) if kind in registered else None
        palette = PALETTE_CATEGORY.get(kind)
        categories = item.categories - {"Macro"} or item.categories or item.official_categories
        category = palette or min(categories or {"Uncategorized"})
        if "In-Database" in item.official_categories or (metadata and metadata.execution_profile == "local-indb"):
            category = "In-Database"
        tier = tier_for(category, kind, item.gui_only)
        done, gaps = [], []
        if item.aliases - item.unmapped:
            done.append("Plugin/macro identifiers inventoried")
        if item.unmapped:
            gaps.append("No catalog entry or tool dispatch for official ID " + ", ".join(sorted(item.unmapped)))
        parser_status, parser = parser_for(kind)
        if parser:
            done.append(f"XML parser {parser}")
        if parser_status == "generic_only":
            gaps.append("Configuration uses generic XML normalization")
        elif parser_status == "missing":
            gaps.append("No tool parser dispatch. Identified XML nodes retain raw configuration")

        function = inspect.unwrap(metadata.function) if metadata else None
        module = function.__module__.split(".")[-1] if function else ""
        limits = runtime_limits(function) if function and module not in {"baseline", "unavailable", "reporting"} else set()
        if metadata is None:
            runtime_status = "missing"
            gaps.append("No Phase 1 registry entry")
        elif metadata.execution_profile == "unavailable" or module == "unavailable":
            runtime_status = "unavailable"
            gaps.append("Phase 1 routes to the unavailable implementation")
        elif kind in ir_optimizer.UI_NOOP_TOOLS or module in {"baseline", "reporting"}:
            runtime_status = "passthrough"
            if module == "reporting" and kind in modular:
                runtime_status = "partial"
                gaps.append("Phase 1 emits report metadata outside explicit delivery profiles")
            elif module == "reporting":
                gaps.append("Phase 1 emits report metadata only")
        else:
            runtime_status = "partial" if limits else "supported"
        if metadata and runtime_status not in {"unavailable", "missing"}:
            done.append(f"Phase 1 {module}.{function.__name__} ({metadata.tool_class.__name__}, {metadata.execution_profile})")
        if module == "indb":
            runtime_status = "partial"
            gaps.append("In-Database runs locally via pandas/SQLite. Designer database pushdown is unavailable")
        if kind in BEHAVIOR_NOTES and runtime_status in {"partial", "supported"}:
            behavior, limitation = BEHAVIOR_NOTES[kind]
            done.append(behavior)
            if limitation:
                gaps.append(limitation)
        gaps.extend(f"Runtime: {limit}" for limit in sorted(limits))

        if kind in ir_optimizer.UI_NOOP_TOOLS:
            compiler_status = "passthrough"
            done.append("Phase 2 optimizer prunes this canvas node")
        elif kind == "ToolContainer":
            compiler_status = "passthrough"
            done.append("Phase 2 handles container membership when generating child guards")
        elif kind in INTERFACE:
            compiler_status = "passthrough"
            done.append("Phase 2 App binding consumes interface nodes before generating the data graph")
            if kind in native_questions or kind in {"Action", "ControlParam", "ListBox", "NumericUpDown"}:
                done.append("Phase 2 parameter preparation supports configured question/action bindings")
            else:
                gaps.append("No dedicated modular data-stage lowering for this interface node")
        elif kind in modular:
            compiler_status = "native_lowered"
            done.append("Phase 2 native route in " + ", ".join(sorted(modular[kind])))
        elif metadata and runtime_status not in {"missing", "unavailable", "passthrough"}:
            compiler_status = "registry_template"
            done.append("Phase 2 has a registry AST specialization route")
            gaps.append("No dedicated modular lowering. Registry specialization is configuration-dependent")
        else:
            compiler_status = "unsupported"
            gaps.append("No executable modular lowering or eligible registry template")
        if kind in readable.SOURCE_TEMPLATES or kind in readable.SPECIAL_TEMPLATES:
            done.append("Readable generator lists a source or special template")
        gaps.extend(f"Compiler: {limit}" for limit in sorted(compiler_gaps[kind]))

        if item.gui_only:
            capture_status = "gui_noop"
            done.append("Runner skips Designer data probes for GUI-only nodes")
        elif kind in capture:
            capture_status = "partial_fixed_only"
            supported, limitation = CAPTURE_CONTRACTS[kind]
            done.append(supported)
            gaps.append(limitation.format(suffixes=", ".join(sorted(STAGEABLE_INPUT_SUFFIXES))))
        elif kind in local_tools:
            capture_status = "supported"
            done.append("Eligible for automatic local Designer probes")
        else:
            capture_status = "missing"
            gaps.append("No per-tool automatic Designer capture adapter")
        native_status = describe_evidence(evidence[kind], done, gaps)
        triage = classify_tool(kind)
        if triage.classification == "owner_review_required":
            gaps.append(f"Unsupported triage: {triage.reason}")
        if triage.classification == "safe_to_attempt" and runtime_status in {"missing", "unavailable"}:
            gaps.append("Static safe-to-attempt triage disagrees with the live registry")
        if kind in DEFERRED_OUTPUT_LIMITS:
            gaps.append("Listed as a deferred output capability in unsupported.py")

        if item.gui_only:
            overall = "gui_only"
        elif runtime_status in {"missing", "unavailable", "passthrough"} and compiler_status == "unsupported":
            overall = "not_implemented"
        else:
            overall = "partial_gap" if gaps else "complete"
        has_gap = overall in {"not_implemented", "partial_gap"}
        priority = {"core_common": "P0", "enterprise_common": "P1"}.get(tier, "P2") if has_gap else ""
        rows.append(dict(zip(FIELDS, (
            kind, category, " | ".join(sorted(item.aliases)), tier, parser_status, runtime_status,
            compiler_status, capture_status, native_status, overall,
            " | ".join(done) or "Inventory entry only", " | ".join(gaps), priority, has_gap,
        ), strict=True)))
    return sorted(rows, key=lambda row: (row["category"], row["tool_type"]))


def main():
    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument("--output", type=Path, default=REPORT, help="CSV destination")
    output = arguments.parse_args().output
    rows = build_rows()
    with output.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    counts = Counter(row["overall_status"] for row in rows)
    output_path = output.resolve()
    label = output_path.relative_to(ROOT).as_posix() if output_path.is_relative_to(ROOT) else output_path
    print(f"{len(rows)} tool rows written to {label}")
    print(f"{'Overall status':<18} Count")
    for status in ("complete", "partial_gap", "not_implemented", "gui_only"):
        print(f"{status:<18} {counts[status]:>5}")
    for priority, tier in (("P0", "core_common"), ("P1", "enterprise_common")):
        gaps = [row for row in rows if row["priority"] == priority]
        gaps.sort(key=lambda row: (
            row["overall_status"] != "not_implemented",
            row["designer_capture_adapter"] not in {"missing", "partial_fixed_only"},
            row["phase1_runtime_status"] != "partial",
            row["tool_type"],
        ))
        print(f"Top {tier} gaps ({priority}, {len(gaps)} total)")
        for row in gaps[:8]:
            print(f"  {row['tool_type']:<24} {row['phase1_runtime_status']:<12} "
                  f"{row['phase2_compiler_status']:<18} {row['designer_capture_adapter']}")


if __name__ == "__main__":
    main()
