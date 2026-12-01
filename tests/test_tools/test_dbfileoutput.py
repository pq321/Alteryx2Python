from openpyxl import Workbook, load_workbook
import pandas as pd
import pytest

from alteryx2python.tools.dbfileoutput import dbfileoutput_tool


def test_dbfileoutput_writes_csv_file(workflow_context, tmp_path):
    output_path = tmp_path / "out.csv"
    frame = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})

    result = dbfileoutput_tool(
        {"Input": frame},
        {"file": str(output_path), "file_attributes": {"FileFormat": "0"}},
        workflow_context,
    )

    assert result == {}
    assert output_path.read_text(encoding="utf-8").splitlines() == ["a,b", "1,x", "2,y"]
    assert workflow_context.traces[-1].outputs == {}


def test_dbfileoutput_honors_utf8_code_page_without_losing_unicode(workflow_context, tmp_path):
    output = tmp_path / "unicode.csv"
    dbfileoutput_tool({"Input": pd.DataFrame({"文字": ["中文", "🙂"]})},
                      {"file": str(output), "file_attributes": {"FileFormat": "0"},
                       "format_specific_options": {"CodePage": {"text": "65001"}}}, workflow_context)
    assert pd.read_csv(output, encoding="utf-8")["文字"].tolist() == ["中文", "🙂"]


def test_dbfileoutput_quotes_leading_and_trailing_ascii_whitespace(workflow_context, tmp_path):
    output = tmp_path / "whitespace.csv"
    frame = pd.DataFrame({"text": [" lead", "trail\t", "in\tside", "\u00a0text"]})
    config = {"file": str(output), "format_specific_options": {"CodePage": {"text": "65001"}}}
    dbfileoutput_tool({"Input": frame}, config, workflow_context)
    assert output.read_bytes() == 'text\r\n" lead"\r\n"trail\t"\r\nin\tside\r\n\u00a0text\r\n'.encode()


def test_dbfileoutput_honors_cr_line_ending(workflow_context, tmp_path):
    output = tmp_path / "legacy.csv"
    dbfileoutput_tool({"Input": pd.DataFrame({"field": [1, 2]})},
                      {"file": str(output), "format_specific_options": {"LineEndStyle": "CR"}},
                      workflow_context)
    assert output.read_bytes() == b"field\r1\r2\r"


def test_dbfileoutput_writes_single_column_text_without_header(workflow_context, tmp_path):
    output_path = tmp_path / "DraftEmail.eml"
    frame = pd.DataFrame({"Field1": ["MIME-Version: 1.0", "<tr><td>x</td></tr>"]})

    dbfileoutput_tool(
        {"Input": frame},
        {
            "file": str(output_path),
            "file_attributes": {"FileFormat": "0"},
            "format_specific_options": {"HeaderRow": {"text": "False"}, "LineEndStyle": {"text": "CRLF"}},
        },
        workflow_context,
    )

    assert output_path.read_bytes() == b"MIME-Version: 1.0\r\n<tr><td>x</td></tr>\r\n"


def test_dbfileoutput_writes_basic_workbook(workflow_context, tmp_path):
    path = tmp_path / "out.xlsx"
    dbfileoutput_tool({"Input": pd.DataFrame({"a": [1]})},
                      {"file": f"{path}|||Data", "file_attributes": {"FileFormat": "25"}}, workflow_context)
    assert pd.read_excel(path, sheet_name="Data")["a"].tolist() == [1]


def test_dbfileoutput_remove_file_replaces_all_old_sheets(workflow_context, tmp_path):
    path = tmp_path / "out.xlsx"
    old = Workbook()
    old.active.title = "Previous"
    old.create_sheet("Another")
    old.save(path)
    options = {"OutputOption": {"text": "RemoveFile"}, "SkipFieldNames": {"text": "True"}}
    dbfileoutput_tool(
        {"Input": pd.DataFrame({"a": [1]})},
        {"file": f"{path}|||Data", "format_specific_options": options},
        workflow_context,
    )
    with path.open("rb") as handle:
        result = load_workbook(handle, read_only=True)
        assert result.sheetnames == ["Data"]
        assert list(result["Data"].values) == [(1,)]
        result.close()


def test_dbfileoutput_suppresses_blank_excel(workflow_context, tmp_path):
    path = tmp_path / "out.xlsx"
    options = {"OutputOption": {"text": "RemoveFile"}, "SuppressBlankFile": {"attributes": {"value": "True"}}}
    dbfileoutput_tool(
        {"Input": pd.DataFrame({"a": []})},
        {"file": f"{path}|||Data", "format_specific_options": options},
        workflow_context,
    )
    assert not path.exists()


def test_dbfileoutput_expands_alteryx_temp_token(workflow_context, tmp_path, monkeypatch):
    monkeypatch.setenv("TEMP", str(tmp_path))

    dbfileoutput_tool(
        {"Input": pd.DataFrame({"a": [1]})},
        {"file": "%temp%token-output.csv", "file_attributes": {"FileFormat": "0"}},
        workflow_context,
    )

    assert (tmp_path / "token-output.csv").read_text(encoding="utf-8").splitlines() == ["a", "1"]
