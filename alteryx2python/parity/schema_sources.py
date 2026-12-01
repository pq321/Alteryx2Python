"""Extract configuration domains from installed Designer serializers."""

from collections import defaultdict
from html.parser import HTMLParser
import re
import subprocess

from .runner import file_hash


NAMESPACE = re.compile(r"(?ms)^namespace (\S+)\s*(.*?)(?=^namespace |\Z)")
BINDING = re.compile(
    r'new (SimpleBool|FieldSelectorSingle)\([^;\n]*?, "(\w+)"'
)
CHECKED = re.compile(r'SaveAsXml\(eConfig, "(\w+)", [^;\n]*?\.Checked(?:\s*\?\s*"True"\s*:\s*"False")?\);')
SELECTOR = re.compile(r'(\w+)\s*=\s*new StringSelector\([^;\n]*?, "(\w+)"[^;\n]*;')
SERIALIZED_ENUM = re.compile(r'SaveAsXml\(eConfig, "(\w+)", (\w+)\.ToString\(\)\);')
SAVED_DROPDOWN = re.compile(r'SaveAsXml\(eConfig, "(\w+)", GetDropDownSelectedItemValue\((\w+)\)\);')
TAGGED_DROPDOWN = re.compile(
    r'\(\(RadDropDownList\)(\w+)\)\.Items\.AddRange\([^;]*?new RadListDataItem\[(\d+)\]\s*\{(.*?)\}\s*\);',
    re.S,
)
TAGGED_VALUE = re.compile(r'Tag\s*=\s*new TNameValuePair<string>\([^{}]*?,\s*"([\w .+-]+)"\)\s*(?=\})')
OBJECT_DROPDOWN = re.compile(
    r'\(\(RadDropDownList\)(\w+)\)\.Items\.AddRange\([^;]*?new List<RadListDataItem>\s*\{([^{}]*)\}',
)
OBJECT_VALUE = re.compile(r',\s*\(object\)"([\w .+-]+)"\)\s*(?=,|\Z)')
SAVED_SELECTED_VALUE = re.compile(
    r'SaveAsXml\(eConfig, "(\w+)", \(\(RadDropDownList\)(\w+)\)\.SelectedValue\.ToString\(\)\);',
)


def _axis(schema, key, *, boolean=False):
    path = "Configuration/" + key
    candidates = (path + "/@value", path) if boolean else (path, path + "/@value")
    return next((candidate for candidate in candidates if candidate in schema.axes), candidates[0])


def _managed_domains(source, schema, emit, *, typed_binders):
    bindings = defaultdict(set)
    for kind, key in BINDING.findall(source):
        bindings[key].add(kind)
    for key, kinds in bindings.items():
        if len(kinds) != 1:
            continue
        kind = next(iter(kinds))
        if typed_binders and kind == "SimpleBool":
            emit(_axis(schema, key, boolean=True), "boolean", ("False", "True"))
        elif typed_binders and kind == "FieldSelectorSingle":
            emit(_axis(schema, key), "input_field")
    if typed_binders:
        for key in CHECKED.findall(source):
            emit(_axis(schema, key, boolean=True), "boolean", ("False", "True"))

    for variable, key in SELECTOR.findall(source):
        # Consume the adjacent fluent Add calls belonging to this declaration.
        pattern = re.escape(variable) + r"\.StringList\.Add\(([^;]+)\);"
        lists = re.findall(pattern, source)
        if len(lists) != 1:
            continue
        values = re.findall(r',\s*"([\w .+-]+)"(?:,\s*(?:true|false))?\)\s*(?=\.Add|\Z)', lists[0] + ")")
        if values and len(values) == 1 + lists[0].count(".Add("):
            emit(_axis(schema, key), "enum", values)

    for key, variable in SERIALIZED_ENUM.findall(source):
        types = set(re.findall(r"\b(\w+)\s+" + re.escape(variable) + r"\s*;", source))
        if len(types) != 1:
            continue
        definition = re.search(r"\benum\s+" + re.escape(types.pop()) + r"\s*\{([^{}]+)\}", source)
        if not definition:
            continue
        values = [member.split("=")[0].strip() for member in definition[1].strip().rstrip(",").split(",")]
        if values and all(member.isidentifier() for member in values):
            emit(_axis(schema, key), "enum", values)

    dropdowns = defaultdict(list)
    for variable, count, declaration in TAGGED_DROPDOWN.findall(source):
        values = TAGGED_VALUE.findall(declaration)
        if values and len(values) == int(count):
            dropdowns[variable].append(values)
    for key, variable in SAVED_DROPDOWN.findall(source):
        if len(dropdowns[variable]) == 1:
            emit(_axis(schema, key), "enum", dropdowns[variable][0])

    value_dropdowns = defaultdict(list)
    for variable, declaration in OBJECT_DROPDOWN.findall(source):
        values = OBJECT_VALUE.findall(declaration.strip())
        if values and len(values) == declaration.count("new RadListDataItem("):
            value_dropdowns[variable].append(values)
    for key, variable in SAVED_SELECTED_VALUE.findall(source):
        if len(value_dropdowns[variable]) == 1:
            emit(_axis(schema, key), "enum", value_dropdowns[variable][0])

    # The file browse widget uses the workflow's path directly. Its free text
    # storage is independent of the input-field filename modifier.
    for variable, key in re.findall(
        r'(\w+) = new SimpleString\([^;\n]*?, "(\w+)"[^;\n]*;', source,
    ):
        if key == "FileName" and f".BindToData({variable});" in source:
            emit(_axis(schema, key), "file_path")

    if re.search(r'CreateElement\("Mode", [^;\n]+?\)\.SetAttribute\("value", "Ordinal"\)', source):
        values = re.findall(r'CreateElement\("Mode", [^;\n]+?\)\.SetAttribute\("value", "(\w+)"\)', source)
        if values:
            emit("Configuration/RankingModes/Mode/@value", "enum", values)
    if 'SetAttribute("order", value);' in source and "dictSortOptions[" in source:
        values = re.findall(r'dictSortOptions\.Add\([^\n]+?, "(\w+)"\);', source)
        if values:
            emit("Configuration/SortInfo/Field/@order", "enum", values)
            emit("Configuration/SortInfo/Field/@field", "input_field")
    if 'GetOrCreateChildNode(eConfig, "Mode")' not in source:
        modes = re.findall(r'SaveAsXml\(eConfig, "Mode", "(ReadList|ModifySQL)"\);', source)
        if set(modes) == {"ReadList", "ModifySQL"}:
            emit("Configuration/Mode", "enum", modes)


def collect_managed(root, schemas, namespaces, inspector):
    scanned = {}
    paths = {path.name: path for folder in (root / "bin" / "Plugins", root / "bin")
             for path in sorted(folder.glob("*Gui*.dll")) if path.is_file()}
    for name, path in sorted(paths.items()):
        try:
            result = subprocess.run([inspector, str(path)], capture_output=True, encoding="utf-8",
                                    errors="replace", timeout=90, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            scanned[name] = (path, result.stdout)
    toolkit = scanned.get("AlteryxGuiToolkit.dll")
    typed_binders = bool(toolkit and "public class SimpleBool : DataItem" in toolkit[1]
                         and "public class FieldSelectorSingle : FieldSelectorBase" in toolkit[1])
    for path, code in scanned.values():
        reference = path.relative_to(root).as_posix()
        digest = file_hash(path)
        for namespace, block in NAMESPACE.findall(code):
            schema = schemas.get(namespaces.get(namespace))
            if not schema:
                continue

            def emit(axis, kind, values=()):
                schema.define(axis, kind, values, source="managed_serializer",
                              path=reference, sha256=digest, symbol=namespace)

            _managed_domains(block, schema, emit, typed_binders=typed_binders)
    if toolkit:
        _collect_shared_controls(root, schemas, *toolkit)


def _collect_shared_controls(root, schemas, path, code):
    evidence = {"source": "managed_serializer", "path": path.relative_to(root).as_posix(),
                "sha256": file_hash(path)}
    if schema := schemas.get("Action"):
        table = re.search(r"\bMappings DynamicActions\s*\{(.*?)return mappings;", code, re.S)
        mappings = re.findall(r'new Mapping\("([^"]+)"', table[1]) if table else []
        if mappings:
            schema.define("RuntimeProperties/Actions/Action/Mapping", "enum", mappings,
                          symbol="ActionHelper.DynamicActions", **evidence)

    declaration = re.search(r"\bMultiFileTypes\s*=>\s*new MultiFileType\[(\d+)\]\s*\{([^{}]+)\}", code)
    if not declaration:
        return
    modes = re.findall(r'new MultiFileType\([^;\n]+?, "(\w+)", bRequiresChangeFileName:', declaration[2])
    if len(modes) != int(declaration[1]):
        return
    for tool, axis in (("DbFileOutput", "MultiFileType"), ("DynamicInput", "ReadList_Type")):
        if schema := schemas.get(tool):
            schema.define("Configuration/" + axis, "enum", modes, symbol="MultiFileTypes", **evidence)
    if schema := schemas.get("DbFileOutput"):
        for key in ("MultiFile", "KeepField"):
            if re.search(rf'SaveAsXml\(e, "{key}", checkBox_\w+\.Checked\);', code):
                schema.define(_axis(schema, key, boolean=True), "boolean", ("False", "True"),
                              symbol="MultiFile.SaveConfig", **evidence)


# Anchor each extraction to its serializer's binding and control declaration.
HTML_ENUMS = (
    ("Transpose", "ErrorWarn", '("errorWarn","ErrorWarn")',
     r'\[\{name:"error",value:"Error"\},\{name:"warn",value:"Warn"\},\{name:"ignore",value:"Ignore"\}\]',
     r'value:"(\w+)"'),
    ("Tile", "Method", '("method","Method")',
     r'\{EQUAL_SUM:"\w+",EQUAL_RECORDS:"\w+",SMART_TILE:"\w+",UNIQUE:"\w+",MANUAL:"\w+"\}',
     r':"(\w+)"'),
    ("RegEx", "Method", '("regExExpression","RegExExpression")',
     r'\[(?:\{value:"\w+",name:"(?:replace|tokenize|parse|match)"\},?){4}\]', r'value:"(\w+)"'),
    ("RegEx", "ParseSimple/ErrorHandling", '("errorHandling","ErrorHandling")',
     r'\[(?:\{value:"\w+",name:"(?:warn|ignore|error)"\},?){3}\]', r'value:"(\w+)"'),
)
HTML_BINDINGS = {
    "Transpose": ('("keyColumns","KeyFields.Field")', {
        "KeyFields/Field/@field": "input_field", "DataFields/Field/@field": "input_field",
        "DataFields/Field/@selected": "boolean",
    }),
    "CrossTab": ('("retainSpecialCharacter","RetainSpecChars")', {
        "GroupFields/Field/@field": "input_field", "HeaderField/@field": "input_field",
        "DataField/@field": "input_field", "Methods/RetainSpecChars/@value": "boolean",
    }),
}


class _LegacyGui(HTMLParser):
    def __init__(self):
        super().__init__()
        self.controls = []
        self.scripts = []
        self.in_template = False

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if tag == "ayx" and attributes.get("data-item-props"):
            self.controls.append(attributes["data-item-props"])
        if tag == "script":
            if source := attributes.get("src"):
                self.scripts.append(source)
            self.in_template = attributes.get("type") == "text/x-handlebars-template"

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_template = False

    def handle_data(self, data):
        if self.in_template:
            template = _LegacyGui()
            template.feed(data)
            self.controls.extend(template.controls)


_XML_BINDING = re.compile(r'''\bdataName\s*:\s*(['"])([\w>]+)\1''')
_OPTIONS = r"\[\s*((?:\{[^{}]*\}\s*(?:,\s*)?)+)\]"
_OPTION_VALUE = re.compile(r'''\{\s*value\s*:\s*(['"])([\w .+-]+)\1\s*(?=[,}])''')


def collect_legacy_html(root, schema, manifest_path, gui):
    reference = (gui.get("Html") or "").replace("\\", "/")
    path = (manifest_path.parent / reference).resolve()
    if path.suffix.lower() != ".html" or not path.is_relative_to(root) or not path.is_file():
        return
    document = path.read_text(encoding="utf-8-sig", errors="replace")
    parser = _LegacyGui()
    parser.feed(document)
    sources = {path: document}
    for reference in parser.scripts:
        script = (path.parent / reference).resolve()
        if script.suffix.lower() == ".js" and script.is_relative_to(root) and script.is_file():
            sources[script] = script.read_text(encoding="utf-8-sig", errors="replace")

    digests = {}
    for control in parser.controls:
        binding = _XML_BINDING.search(control)
        if not binding or re.search(r"\bsuppressed\s*:\s*true\b", control):
            continue
        fields = binding[2].split(">")
        if len(fields) > 1 and re.search(r"\bpersistAsAttribute\s*:\s*true\b", control):
            fields[-1] = "@" + fields[-1]
        axis = "Configuration/" + "/".join(fields)
        option = re.search(r"\boptionList\s*:\s*" + _OPTIONS, control)
        evidence = path
        if not option:
            reference = re.search(r"\boptionList\s*:\s*(window\.ayx\.\w+)", control)
            if reference:
                registry = re.compile(re.escape(reference[1]) + r"\s*=\s*" + _OPTIONS)
                declarations = [(file, match) for file, source in sources.items()
                                for match in registry.finditer(source)]
                if len(declarations) == 1:
                    evidence, option = declarations[0]
        kind, values = None, ()
        if option:
            values = tuple(value for _, value in _OPTION_VALUE.findall(option[1]))
            if values and len(values) == option[1].count("{"):
                kind = "enum"
        elif re.search(r'''\bdataType\s*:\s*['"]FieldSelector['"]''', control):
            kind = "input_field"
        if kind:
            if evidence not in digests:
                digests[evidence] = file_hash(evidence)
            binding_source = {}
            if evidence != path:
                if path not in digests:
                    digests[path] = file_hash(path)
                binding_source = {"binding_path": path.relative_to(root).as_posix(), "binding_sha256": digests[path]}
            schema.define(axis, kind, values, source="html_control", path=evidence.relative_to(root).as_posix(),
                          sha256=digests[evidence], symbol=binding[2], **binding_source)


def collect_html(root, schemas):
    bundles = root / "bin" / "HtmlPlugins" / "_buildDist" / "static" / "js"
    pending = [item for item in HTML_ENUMS if item[0] in schemas]
    for path in sorted(bundles.glob("*.chunk.js")):
        source = path.read_text(encoding="utf-8-sig", errors="replace")
        for tool, key, binding, declaration, member in pending:
            if binding not in source:
                continue
            match = re.search(declaration, source)
            if match:
                schemas[tool].define("Configuration/" + key, "enum", re.findall(member, match[0]),
                                     source="html_control", path=path.relative_to(root).as_posix(),
                                     sha256=file_hash(path), symbol=key)
        for tool, (binding, paths) in HTML_BINDINGS.items():
            if tool not in schemas or binding not in source:
                continue
            for axis, kind in paths.items():
                # Versions can use different XML shapes for the same control.
                axis = "Configuration/" + axis
                if axis not in schemas[tool].axes:
                    continue
                schemas[tool].define(axis, kind, ("False", "True") if kind == "boolean" else (),
                                     source="html_control", path=path.relative_to(root).as_posix(),
                                     sha256=file_hash(path), symbol=binding)
