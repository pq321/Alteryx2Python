"""Differential checks for standalone, statically configured IO bodies."""
import ast
import builtins
from copy import deepcopy
from pathlib import Path
import textwrap
from types import SimpleNamespace

import pandas as pd
import pytest

from alteryx2python.generator.native_io import lower_io
from alteryx2python.generator.source_linker import SourceLinker, UnsupportedLowering
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.dbfileinput import dbfileinput_tool
from alteryx2python.tools.dbfileoutput import dbfileoutput_tool
from alteryx2python.tools.textinput import textinput_tool


def _compile(kind, config, frame=None):
    original = deepcopy(config)
    compiler = SimpleNamespace(linker=SourceLinker())
    lines = lower_io(kind, config, frame, compiler)
    assert lines is not None
    assert lower_io(kind, config, frame, compiler) == lines
    assert config == original
    source = "def run(source_frame=None, *, input_dir, output_dir, use_workflow_output_paths=False):\n" + textwrap.indent("\n".join(lines), "    ")
    tree = ast.parse(source)
    assert not any(isinstance(node, ast.Name) and node.id == "config" for node in ast.walk(tree))
    body = tree.body[0].body
    assert isinstance(body[-1], ast.Return)
    assert sum(isinstance(node, ast.Return) for node in ast.walk(tree)) == 1
    assert not any(isinstance(node, (ast.FunctionDef, ast.Lambda)) for statement in body for node in ast.walk(statement))

    def import_library(name, *args, **kwargs):
        assert not name.startswith(("alteryx2python", "alteryx_runtime"))
        return builtins.__import__(name, *args, **kwargs)

    namespace = {"pd": pd, "Path": Path, "__builtins__": {**vars(builtins), "__import__": import_library}}
    exec(compile(compiler.linker.render() + "\n\n" + source, "<native_io>", "exec"), namespace)
    return namespace["run"]


@pytest.mark.parametrize(
    "config",
    [
        {"fields": ["integer", "decimal", "mixed", "text"],
         "rows": [["1", "1.5", "2", "a"], ["-2", "2", "no", ""], ["3", "3.25", None, None]]},
        {"fields": ["integer", "decimal", "empty"],
         "rows": [["1", "1.5", ""], [None, None, None], ["", "", ""]]},
        {"fields": ["empty", "null"], "rows": [["", None], [None, ""]]},
        {"fields": ["integer", "text"], "rows": []},
        {"fields": ["special"], "rows": [["NaN"], ["inf"], ["-inf"], [None], [""]]},
        {"fields": ["literal", "number"], "rows": [["'\\\n", 2], ["plain", 4.5]]},
        {"fields": ["wide"], "rows": [[str(2**64)], ["-1"]]},
    ],
)
def test_text_input_matches_runtime(config, tmp_path):
    expected = textinput_tool({}, config, WorkflowContext())["Output"]
    actual = _compile("TextInput", config)(input_dir=tmp_path, output_dir=tmp_path)
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)
    if config == {"fields": ["empty", "null"], "rows": [["", None], [None, ""]]}:
        assert actual.iloc[0, 0] == ""
        assert actual.iloc[0, 1] is None


@pytest.mark.parametrize("delimiter", [",", ";", "\t"])
@pytest.mark.parametrize(
    "header_options, has_header",
    [
        ({}, True),
        ({"HeaderRow": {"text": "True"}}, True),
        ({"HeaderRow": {"attributes": {"value": "False"}}}, False),
        ({"FirstRowData": {"text": "True"}}, False),
        ({"HeaderRow": "True", "FirstRowData": "True"}, True),
    ],
)
@pytest.mark.parametrize("limit", [None, "0", "2"])
def test_csv_headers_delimiters_offsets_and_limits(tmp_path, delimiter, header_options, has_header, limit):
    path = tmp_path / "records.csv"
    records = [["alpha", "1"], ["beta", "2"], ["gamma", "3"]]
    rows = ["ignored", "ignored"]
    if has_header:
        rows.append(delimiter.join(["name", "amount"]))
    rows += [delimiter.join(row) for row in records]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    config = {
        "file": "records.csv|||ignored",
        "base_dir": str(tmp_path),
        "file_attributes": {"FileFormat": "0", "RecordLimit": limit},
        "format_specific_options": {
            **header_options, "Delimeter": {"text": delimiter}, "ImportLine": {"attributes": {"value": "3"}},
        },
    }
    columns = ["name", "amount"] if has_header else ["Field_1", "Field_2"]
    expected_rows = records if limit is None else records[:int(limit)]
    expected = pd.DataFrame(expected_rows, columns=columns, dtype=str)
    actual = _compile("DbFileInput", config)(input_dir=tmp_path, output_dir=tmp_path)
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)


def test_csv_encoding_and_format_override(tmp_path):
    path = tmp_path / "records.dat"
    path.write_bytes("name;amount\ncaf\xe9;3\n".encode("latin-1"))
    config = {
        "file": str(path), "base_dir": str(tmp_path), "file_attributes": {"FileFormat": "0"},
        "format_specific_options": {"Delimeter": ";", "CodePage": {"text": "28591"}},
    }
    expected = pd.DataFrame({"name": ["caf\xe9"], "amount": ["3"]}, dtype=str)
    actual = _compile("DbFileInput", config)(input_dir=tmp_path, output_dir=tmp_path)
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)


@pytest.mark.parametrize("absolute", [False, True])
def test_input_binding_relocates_files_and_avoids_cwd_shadow(tmp_path, monkeypatch, absolute):
    original, relocated, cwd = [tmp_path / name for name in ("original", "relocated", "cwd")]
    for directory, amount in ((original, 3), (relocated, 9), (cwd, 15)):
        (directory / "data").mkdir(parents=True)
        (directory / "data" / "input.csv").write_text(f"amount\n{amount}\n", encoding="utf-8")
    config = {
        "file": str(original / "data" / "input.csv") if absolute else "data/input.csv",
        "base_dir": str(original),
    }
    run = _compile("DbFileInput", config)
    monkeypatch.chdir(cwd)
    expected = pd.DataFrame({"amount": ["9"]}, dtype=str)
    actual = run(input_dir=relocated, output_dir=tmp_path)
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)


@pytest.mark.parametrize("selector", [None, "", "Data$", "`Data$`", " `Data$` "])
@pytest.mark.parametrize("header", [False, True])
def test_excel_sheet_headers_offsets_and_limits(tmp_path, selector, header):
    path = tmp_path / "input.xlsx"
    with pd.ExcelWriter(path) as writer:
        pd.DataFrame([["skip", "skip"], ["name", "amount"], ["alpha", 2], ["beta", 3], ["gamma", 4]]).to_excel(
            writer, sheet_name="Data", index=False, header=False,
        )
        pd.DataFrame({"other": [8]}).to_excel(writer, sheet_name="Other", index=False)
    config = {
        "file": "input.xlsx" + ("|||" + selector if selector is not None else ""),
        "base_dir": str(tmp_path), "file_attributes": {"FileFormat": "25", "RecordLimit": "2"},
        "format_specific_options": {"FirstRowData": {"text": str(not header)}, "ImportLine": {"text": "2"}},
    }
    expected = dbfileinput_tool({}, config, WorkflowContext())["Output"]
    actual = _compile("DbFileInput", config)(input_dir=tmp_path, output_dir=tmp_path)
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)


def test_excel_selects_nonfirst_sheet(tmp_path):
    path = tmp_path / "input.xlsx"
    with pd.ExcelWriter(path) as writer:
        pd.DataFrame({"unused": [1]}).to_excel(writer, sheet_name="First", index=False)
        pd.DataFrame({"selected": [7]}).to_excel(writer, sheet_name="Target Sheet", index=False)
    config = {"file": str(path) + "|||`Target Sheet$`", "base_dir": str(tmp_path)}
    expected = dbfileinput_tool({}, config, WorkflowContext())["Output"]
    actual = _compile("DbFileInput", config)(input_dir=tmp_path, output_dir=tmp_path)
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)


def test_excel_range_names_blank_headers_by_selected_position(tmp_path):
    path = tmp_path / 'input.xlsx'
    pd.DataFrame([['skip', 'Label', 'Unnamed: 0', None, None], ['skip', 'a', 'b', 3, 4]]).to_excel(
        path, sheet_name='Data', startrow=1, header=False, index=False,
    )
    settings = {'file': 'input.xlsx|||Data$B2:E3', 'base_dir': str(tmp_path)}
    expected = dbfileinput_tool({}, settings, WorkflowContext())['Output']
    actual = _compile('DbFileInput', settings)(input_dir=tmp_path, output_dir=tmp_path)
    assert actual.columns.tolist() == ['Label', 'Unnamed: 0', 'F3', 'F4']
    assert actual.iloc[0].tolist() == ['a', 'b', 3, 4]
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)


@pytest.mark.parametrize(
    "selector,labels,values,names,missing",
    [
        ("Data$", ["A", "Unnamed: 1", None, "D"], ["a", "literal", "keep", "d"],
         ["A", "Unnamed: 1", "F3", "D"], []),
        ("Data$", ["F2", None, "F3", None], ["a", "b", "c", "d"],
         ["F2", "F5", "F3", "F4"], []),
        ("Data$", ["A", None, "C", None], ["a", None, "c", None],
         ["A", "F2", "C"], [1]),
        ("Data$A1:D2", ["A", None, "C"], ["a", None, "c"],
         ["A", "F2", "C", "F4"], [1, 3]),
    ],
)
def test_excel_blank_header_names_and_explicit_range_width(tmp_path, selector, labels, values, names, missing):
    path = tmp_path / "input.xlsx"
    pd.DataFrame([labels, values]).to_excel(path, sheet_name="Data", header=False, index=False)
    settings = {"file": f"input.xlsx|||{selector}", "base_dir": str(tmp_path)}
    phase_one = dbfileinput_tool({}, settings, WorkflowContext())["Output"]
    phase_two = _compile("DbFileInput", settings)(input_dir=tmp_path, output_dir=tmp_path)
    for frame in (phase_one, phase_two):
        assert frame.columns.tolist() == names
        assert len(frame) == 1
        for index in range(len(names)):
            if index in missing:
                assert pd.isna(frame.iloc[0, index])
            else:
                assert frame.iloc[0, index] == values[index]


def test_excel_missing_engine_retains_runtime_blocker(tmp_path, monkeypatch):
    from openpyxl import Workbook

    book = Workbook()
    book.save(tmp_path / "input.xlsx")
    book.close()

    def missing_engine(*args, **kwargs):
        raise ImportError("missing optional engine")

    config = {"file": "input.xlsx|||<List of Sheet Names>", "base_dir": str(tmp_path)}
    run = _compile("DbFileInput", config)
    monkeypatch.setattr(pd, "ExcelFile", missing_engine)
    with pytest.raises(NotImplementedError, match="optional Excel engine"):
        run(input_dir=tmp_path, output_dir=tmp_path)


@pytest.mark.parametrize("header", ["True", "False"])
@pytest.mark.parametrize("code_page", ["28591", "65001", "1200", "1252"])
@pytest.mark.parametrize("ending", ["LF", "CRLF"])
@pytest.mark.parametrize("limit", [None, "0", "2", "-1"])
def test_csv_output_matches_runtime_bytes(tmp_path, header, code_page, ending, limit):
    frame = pd.DataFrame({"name": ["caf\xe9", "a;\"b", None], "amount": [2.0, 1.25, None]})
    original = frame.copy(deep=True)
    expected_path = tmp_path / "expected.csv"
    config = {
        "file": str(expected_path), "file_attributes": {"FileFormat": "0", "MaxRecords": limit},
        "format_specific_options": {
            "HeaderRow": {"text": header}, "Delimeter": {"text": ";"},
            "CodePage": {"text": code_page}, "LineEndStyle": {"text": ending},
        },
    }
    dbfileoutput_tool({"Input": frame}, config, WorkflowContext())
    output_dir = tmp_path / "relocated" / "nested"
    result = _compile("DbFileOutput", config, "source_frame")(
        frame, input_dir=tmp_path, output_dir=output_dir,
    )
    assert result is None
    assert (output_dir / expected_path.name).read_bytes() == expected_path.read_bytes()
    pd.testing.assert_frame_equal(frame, original, check_exact=True)


@pytest.mark.parametrize("empty", [False, True])
def test_headerless_single_column_output_matches_runtime(tmp_path, empty):
    frame = pd.DataFrame({"value": pd.Series([] if empty else ["a,b", "one\ntwo", 3.0, None, ""], dtype=object)})
    expected_path = tmp_path / "plain.eml"
    config = {
        "file": str(expected_path) + "|||ignored", "format_specific_options": {"HeaderRow": "False"},
    }
    dbfileoutput_tool({"Input": frame}, config, WorkflowContext())
    output_dir = tmp_path / "output"
    _compile("DbFileOutput", config, "source_frame")(frame, input_dir=tmp_path, output_dir=output_dir)
    assert (output_dir / expected_path.name).read_bytes() == expected_path.read_bytes()


@pytest.mark.parametrize("header", ["True", "False"])
@pytest.mark.parametrize(
    "frame",
    [
        pd.DataFrame({"value": pd.Series([1.2, None, 3.0], dtype="float32")}),
        pd.DataFrame({"value": pd.Series([1.2, None, 3.0], dtype="Float32")}),
        pd.DataFrame({"value": pd.Series([1.2, None, 3.0], dtype="Float64")}),
        pd.DataFrame({"value": pd.Series([1, None, 3], dtype="Int64")}),
        pd.DataFrame({"value": pd.Series(["a,b", None, ""], dtype="string")}),
        pd.DataFrame({"value": pd.Series(["a,b", None, ""], dtype="category")}),
        pd.DataFrame({"value": pd.to_datetime(["2024-01-01", None])}),
        pd.DataFrame({"value": pd.to_timedelta(["1 day", None])}),
        pd.DataFrame([[1.0, None], [2.5, "quoted,cell"]], columns=["same", "same"]),
        pd.DataFrame({"value": [1e15, 1e14, -3.0]}, index=[3, 3, 8]),
    ],
)
def test_output_scalar_formatting_matches_runtime(tmp_path, frame, header):
    config = {
        "file": str(tmp_path / "expected.csv"),
        "format_specific_options": {"HeaderRow": {"text": header}},
    }
    original = frame.copy(deep=True)
    dbfileoutput_tool({"Input": frame}, config, WorkflowContext())
    output_dir = tmp_path / "output"
    _compile("DbFileOutput", config, "source_frame")(frame, input_dir=tmp_path, output_dir=output_dir)
    assert (output_dir / "expected.csv").read_bytes() == (tmp_path / "expected.csv").read_bytes()
    pd.testing.assert_frame_equal(frame, original, check_exact=True)


def test_delimited_output_uses_native_quote_modes(tmp_path):
    frame = pd.DataFrame({"Item": ['a"b', None, "a,b"], "Amount": [1, 2, 3]})
    config = {"file": "quoted.csv", "format_specific_options": {"ForceQuotes": "True"}}
    compiled = _compile("DbFileOutput", config, "source_frame")
    compiled(frame, input_dir=tmp_path, output_dir=tmp_path)
    assert (tmp_path / "quoted.csv").read_bytes() == b'"Item","Amount"\r\n"a""b","1"\r\n,"2"\r\n"a,b","3"\r\n'

    config = {"file": "never.csv", "format_specific_options": {"ForceQuotes": "Never"}}
    compiled = _compile("DbFileOutput", config, "source_frame")
    with pytest.raises(ValueError, match="cannot contain a delimiter"):
        compiled(frame, input_dir=tmp_path, output_dir=tmp_path)
    assert (tmp_path / "never.csv").read_bytes() == b'Item,Amount\r\na"b,1\r\n,2\r\n'


@pytest.mark.parametrize(
    "kind, file, attributes, message",
    [
        ("DbFileInput", "input.yxdb", {"FileFormat": "0"}, r"FileFormat 0 .*requires a \.csv source"),
        ("DbFileInput", "input.csv", {"FileFormat": "19"}, r"FileFormat 19 .*requires a \.yxdb source"),
        ("DbFileInput", "input.yxdb|||Sheet1", {"FileFormat": "19"}, "sheet or range selector"),
        ("DbFileInput", "input.unsupported", {}, "Unsupported DbFileInput"),
        ("DbFileOutput", "output.xlsx|||Bad/Sheet", {}, "single worksheet"),
        ("DbFileOutput", "output.dat", {"FileFormat": "25"}, r"FileFormat 25 .*requires a \.xlsx destination"),
        ("DbFileOutput", "output.unsupported", {"FileFormat": "19"}, r"FileFormat 19 .*requires a \.yxdb destination"),
    ],
)
def test_unsupported_formats_block_at_compile_time(kind, file, attributes, message):
    with pytest.raises(UnsupportedLowering, match=message):
        lower_io(kind, {"file": file, "file_attributes": attributes}, "source_frame" if kind == "DbFileOutput" else None)


def test_native_yxdb_input_matches_runtime():
    pytest.importorskip("yxdb")
    directory = Path(__file__).resolve().parents[1] / "fixtures" / "parity"
    config = {"file": "native_textinput.yxdb", "base_dir": str(directory),
              "file_attributes": {"FileFormat": "19", "RecordLimit": "2"}}
    expected = dbfileinput_tool({}, config, WorkflowContext())["Output"]
    actual = _compile("DbFileInput", config)(input_dir=directory, output_dir=directory)
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)
    assert len(actual) == 2
    assert [{key: field[key] for key in ("name", "type", "size", "scale")}
            for field in actual.attrs["alteryx_schema"]] == expected.attrs["alteryx_schema"]


def test_single_field_csv_distinguishes_null_record_and_quoted_empty(tmp_path):
    path = tmp_path / "input.csv"
    path.write_bytes(b'\r\n"text"\r\n\r\n""\r\n"next"\r\n')
    frame = _compile("DbFileInput", {"file": path.name})(input_dir=tmp_path, output_dir=tmp_path)
    assert frame.columns.tolist() == ["text"]
    assert pd.isna(frame.iloc[0, 0])
    assert frame.iloc[1:, 0].tolist() == ["", "next"]


def test_limited_csv_keeps_leading_zeroes_in_identifiers(tmp_path):
    path = tmp_path / "input.csv"
    path.write_bytes(b'account,amount\r\n"0012",4\r\n12,5\r\nABC,6\r\n')
    config = {"file": path.name, "file_attributes": {"RecordLimit": "2"}}
    frame = _compile("DbFileInput", config)(input_dir=tmp_path, output_dir=tmp_path)
    assert frame.to_dict("records") == [{"account": "0012", "amount": "4"}, {"account": "12", "amount": "5"}]


@pytest.mark.parametrize(
    "kind, config, frame",
    [
        ("TextInput", {"fields": [], "rows": []}, None),
        ("TextInput", {"fields": ["x", "x"], "rows": [["1", "2"]]}, None),
        ("TextInput", {"fields": ["x"], "rows": "dynamic"}, None),
        ("TextInput", {"fields": ["x", "y"], "rows": [["1"]]}, None),
        ("TextInput", {"fields": ["x"], "rows": ["invalid"]}, None),
        ("DbFileInput", {"file": "input.csv", "file_attributes": {"RecordLimit": "invalid"}}, None),
        ("DbFileInput", {"file": "input.csv", "format_specific_options": {"ImportLine": "invalid"}}, None),
        ("DbFileOutput", {"file": "output.csv", "file_attributes": {"MaxRecords": "invalid"}}, "source_frame"),
        ("DbFileInput", {}, None),
        ("DbFileOutput", {}, "source_frame"),
        ("DbFileOutput", {"file": "output.csv"}, None),
        ("DbFileInput", {"file": "input.csv"}, "source_frame"),
        ("TextInput", {"fields": ["x"], "rows": []}, "source_frame"),
    ],
)
def test_invalid_static_config_is_an_explicit_blocker(kind, config, frame):
    with pytest.raises(UnsupportedLowering):
        lower_io(kind, config, frame)


def test_external_absolute_input_is_resolved_at_runtime(tmp_path):
    path = tmp_path / "outside.csv"
    run = _compile("DbFileInput", {"file": str(path), "base_dir": str(tmp_path / "base")})
    path.write_text("code\n001\n", encoding="utf-8")
    result = run(input_dir=tmp_path / "base", output_dir=tmp_path)
    assert result.to_dict("records") == [{"code": "001"}]


@pytest.mark.parametrize(("encoding", "csv_text"), [
    ("utf-8", "Record,担当者,姓名,이름\nA,検証,北京,서울\n"),
    ("utf-16", "Record,担当者,姓名,이름\nA,検証,北京,서울\n"),
    ("cp932", "部店コード,取引番号\n0010,T001\n0050,T002\n"),
    ("gb18030", "客户编号,交易金额\n0010,中国上海\n0050,跨境结算\n"),
    ("big5", "客戶編號,交易金額\n0010,臺北台灣\n0050,跨境結算\n"),
    ("cp949", "거래번호,계좌번호\n0010,대한민국 서울\n0050,계좌 이체\n"),
    ("cp1252", "Référence,Prénom\n0010,François\n0050,Élodie\n"),
    ("cp1251", "Название,Количество\n0010,Москва\n0050,Санкт-Петербург\n"),
])
def test_csv_auto_encoding_preserves_multilingual_headers(tmp_path, encoding, csv_text):
    (tmp_path / "input.csv").write_text(csv_text, encoding=encoding)
    config = {"file": "input.csv", "base_dir": str(tmp_path), "file_attributes": {"FileFormat": "0"}}
    expected = [line.split(',') for line in csv_text.splitlines()]
    first = dbfileinput_tool({}, config, WorkflowContext())["Output"]
    second = _compile("DbFileInput", config)(input_dir=tmp_path, output_dir=tmp_path)
    pd.testing.assert_frame_equal(first, second)
    assert list(second.columns) == expected[0]
    assert second.values.tolist() == expected[1:]


def test_windows_paths_are_portable(tmp_path):
    lines = lower_io("DbFileInput", {"file": "C:\\workflow\\data\\input.csv", "base_dir": "C:\\workflow"}, None)
    assert lines[0] == "path = input_dir / 'data/input.csv'"
    write_output = _compile("DbFileOutput", {"file": "C:\\workflow\\results\\output.csv"}, "source_frame")
    write_output(pd.DataFrame({"value": [1]}), input_dir=tmp_path, output_dir=tmp_path)
    assert (tmp_path / "output.csv").is_file()


def test_csv_quoted_empty_fields_preserve_headers_and_multiline_text(tmp_path):
    path = tmp_path / "input.csv"
    path.write_bytes(
        b'ignored row\r\n"";Name;Note\r\n'
        b'"";NA;"line one;""\r\nline two"\r\n'
        b';NULL;""\r\n'
        b'__a2p_quoted_empty__;" ";end\r\n'
    )
    config = {"file": path.name, "base_dir": str(tmp_path), "file_attributes": {"FileFormat": "0"},
              "format_specific_options": {"Delimeter": ";", "ImportLine": "2"}}
    first = dbfileinput_tool({}, config, WorkflowContext())["Output"]
    second = _compile("DbFileInput", config)(input_dir=tmp_path, output_dir=tmp_path)
    pd.testing.assert_frame_equal(first, second)
    assert list(second.columns) == ["Field_1", "Name", "Note"]
    assert second.iloc[0].tolist() == ["", "NA", 'line one;"\r\nline two']
    assert pd.isna(second.iloc[1, 0])
    assert second.iloc[1, 1:].tolist() == ["NULL", ""]
    assert second.iloc[2].tolist() == ["__a2p_quoted_empty__", " ", "end"]


@pytest.mark.parametrize("limit", [None, "0"])
@pytest.mark.parametrize(
    "header,names",
    [
        ("Robot,Key,Path,", ["Robot", "Key", "Path", "Field_4"]),
        ('Name,"", ,Unnamed: 1', ["Name", "Field_2", "Field_3", "Unnamed: 1"]),
        (",Field_1,,field_3", ["Field_1", "Field_1_2", "Field_3", "field_4"]),
        ("Field_2,,Field_3,", ["Field_2", "Field_5", "Field_3", "Field_4"]),
    ],
)
def test_csv_blank_headers_use_original_positions_and_native_duplicate_names(tmp_path, limit, header, names):
    (tmp_path / "input.csv").write_text(f"{header}\na,b,c,d\n", encoding="utf-8")
    config = {"file": "input.csv", "base_dir": str(tmp_path), "file_attributes": {"RecordLimit": limit}}
    phase_one = dbfileinput_tool({}, config, WorkflowContext())["Output"]
    phase_two = _compile("DbFileInput", config)(input_dir=tmp_path, output_dir=tmp_path)
    for frame in (phase_one, phase_two):
        assert frame.columns.tolist() == names
        assert frame.values.tolist() == ([] if limit == "0" else [["a", "b", "c", "d"]])


def test_other_tools_are_not_claimed():
    assert lower_io("Filter", {}, "source_frame") is None
