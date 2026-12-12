"""Read delimited files with the workflow's Windows code page."""

import codecs
import csv
from io import StringIO
from itertools import chain, islice
import re

import pandas as pd


def detect_legacy_encoding(sample, decode_error, source):
    from charset_normalizer import from_bytes

    if len(sample) == 65536 and b'\n' in sample:
        sample = sample.rsplit(b'\n', 1)[0]
    if sample.isascii():
        sample = decode_error.object[max(0, decode_error.start - 1024):decode_error.start + 4096]
    matches = list(from_bytes(sample, cp_isolation=['cp932', 'gb18030', 'big5', 'cp949', 'cp1251', 'cp1252']))
    if matches:
        best = matches[0]
        ambiguous = any(str(match) != str(best) and match.chaos - best.chaos < 0.02
                        and best.coherence - match.coherence < 0.10 for match in matches[1:])
        if not ambiguous:
            return best.encoding
    raise ValueError(f"Cannot determine the CSV encoding for {source}. Set the Input Data CodePage explicitly.") from decode_error


def input_field_names(labels, prefix):
    """Name blank headers and disambiguate duplicates in input order."""
    names = [
        str(label) if label is not None and str(label).strip() else f"{prefix}{index}"
        for index, label in enumerate(labels, 1)
    ]
    reserved = {name.casefold() for name in names}
    seen = set()
    for index, name in enumerate(names):
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            continue
        single_digit = re.fullmatch(r"(.*?)(?<![0-9])([2-8])", name)
        if single_digit:
            stem, digit = single_digit.groups()
            candidates = (f"{stem}{n}" for n in range(int(digit) + 1, 10))
            replacement = next((value for value in candidates if value.casefold() not in reserved), None)
            suffix = f"{stem}9_"
        else:
            replacement = None
            suffix = name + ("_" if name[-1] in "0123456789" else "")
        if replacement is None:
            number = 2
            while f"{suffix}{number}".casefold() in reserved:
                number += 1
            replacement = f"{suffix}{number}"
        names[index] = replacement
        reserved.add(replacement.casefold())
        seen.add(replacement.casefold())
    return names


def _csv_rows(source, options):
    return csv.reader(
        source, delimiter=options["delimiter"], quoting=options.get("quoting", csv.QUOTE_MINIMAL),
        quotechar=options.get("quotechar", '"'),
    )


def _csv_headers(source, options):
    start = options.get("skiprows") or 0
    lines = islice(source, start, None)
    for index, line in enumerate(lines, start):
        if line.strip():
            labels = next(_csv_rows(chain((line,), lines), options))
            return input_field_names([label.replace("\t", " ") for label in labels], "Field_"), index
    return [], start


def _preserve_integer_text(frame, data, options, separators):
    if options.get("dtype") is not None:
        return
    numeric_columns = frame.select_dtypes(include="number").columns
    integer_text = r"[+-]?(?:0[0-9]+|[0-9]{16,})"
    if numeric_columns.empty or not re.search(rf'(?:^|[{separators}])"?{integer_text}"?(?=[{separators}]|$)', data):
        return
    text = pd.read_csv(StringIO(data, newline=""), **{**options, "dtype": str})
    for column in numeric_columns:
        if text[column].str.fullmatch(integer_text, na=False).any():
            frame[column] = text[column]


def protect_quoted_empty_fields(data, delimiter):
    """Mark quoted empty fields so a CSV parser can distinguish them from nulls."""
    if '""' not in data:
        return data, None
    separators = re.escape(delimiter) + r"\r\n"
    fields = re.compile(rf'(^|[{separators}])("(?:[^"]|"")*"|[^{separators}]*)(?=[{separators}]|$)')
    token = "__a2p_quoted_empty__"
    while token in data:
        token += "_"
    return fields.sub(lambda field: field[1] + token if field[2] == '""' else field[0], data), token


def _end_quotes_at_record_breaks(lines, delimiter, quotechar):
    for line in lines:
        if quotechar in line:
            try:
                next(csv.reader([line], delimiter=delimiter, quotechar=quotechar, strict=True))
            except csv.Error as exc:
                if str(exc) == "unexpected end of data":
                    record = line.rstrip("\r\n")
                    line = record + quotechar + line[len(record):]
        yield line


def _parse_delimited_file(path, encoding, options, *, text_fields=False):
    options = {"keep_default_na": False, "na_values": [""], **options}
    quote_record_break = options.pop("quote_record_break", True)
    if text_fields:
        options.setdefault("dtype", str)
    delimiter = options.get("delimiter", options.get("sep", ","))
    if delimiter == r"\0":
        # Alteryx stores the no-delimiter setting as a two-character escape.
        delimiter = "\0"
    if not isinstance(delimiter, str) or len(delimiter) != 1:
        try:
            return pd.read_csv(path, encoding=encoding, **options)
        except pd.errors.EmptyDataError:
            return pd.DataFrame()
    options.pop("sep", None)
    options["delimiter"] = delimiter
    if options.get("engine") in {None, "c"} and "float_precision" not in options:
        options["float_precision"] = "round_trip"

    end_quotes_at_break = not quote_record_break and options.get("quoting") != csv.QUOTE_NONE
    has_header = options.get("header", "infer") is not None
    schema_only = options.get("nrows") == 0
    if schema_only and (has_header or "names" in options) and not end_quotes_at_break:
        try:
            frame = pd.read_csv(path, encoding=encoding, **options)
        except pd.errors.EmptyDataError:
            return pd.DataFrame()
        if has_header:
            with open(path, encoding=encoding, newline="") as source:
                names, _ = _csv_headers(source, options)
            if len(names) == len(frame.columns):
                frame.columns = names
        return frame
    with open(path, encoding=encoding, newline="") as source:
        data = (
            "".join(_end_quotes_at_record_breaks(source, delimiter, options.get("quotechar", '"')))
            if end_quotes_at_break else source.read()
        )
    names = None
    if has_header:
        names, header_line = _csv_headers(StringIO(data, newline=""), options)
        if len(names) == 1:
            # In a one-field file an empty record represents a null, not a missing row.
            options.setdefault("skip_blank_lines", False)
            options["skiprows"] = header_line
    else:
        lines = islice(StringIO(data, newline=""), options.get("skiprows") or 0, None)
        rows = _csv_rows(lines, options)
        first = next(rows, None)
        has_lines = first is not None
        if not first:
            first = next((row for row in rows if row), [])
        if len(first) == 1 or (not first and has_lines):
            # Pandas needs the field count when keeping a leading blank record.
            options.setdefault("skip_blank_lines", False)
            options.setdefault("names", [0])
        elif first and (schema_only or options.get("skip_blank_lines") is False):
            options.setdefault("names", list(range(len(first))))
    token = None
    if options.get("quoting") != csv.QUOTE_NONE and options.get("quotechar", '"') == '"':
        data, token = protect_quoted_empty_fields(data, delimiter)
    try:
        frame = pd.read_csv(StringIO(data, newline=""), **options)
    except pd.errors.EmptyDataError:
        return pd.DataFrame()
    _preserve_integer_text(frame, data, options, re.escape(delimiter) + r"\r\n")
    if names is not None and len(names) == len(frame.columns):
        frame.columns = names
    return frame.replace(token, "") if token else frame


def read_delimited_file(path, *, encoding=None, **options):
    if encoding == "cp932":
        return _parse_delimited_file(path, encoding, options, text_fields=True)
    if encoding not in {None, "utf-8", "utf-8-sig", "utf8"}:
        return _parse_delimited_file(path, encoding, options)

    with open(path, 'rb') as source:
        prefix = source.read(4)
    if prefix.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return _parse_delimited_file(path, 'utf-32', options)
    if prefix.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return _parse_delimited_file(path, 'utf-16', options)
    try:
        return _parse_delimited_file(path, 'utf-8-sig', options)
    except UnicodeDecodeError as error:
        with open(path, 'rb') as source:
            detected = detect_legacy_encoding(source.read(65536), error, path)
    return _parse_delimited_file(path, detected, options, text_fields=True)


def read_csv_input(path, *, header=0, **options):
    """Read an Alteryx delimited input with its positional field names."""
    frame = read_delimited_file(path, header=header, **options)
    if header is None:
        frame.columns = [f"Field_{index}" for index in range(1, len(frame.columns) + 1)]
    return frame


def read_csv_text_table(path, *, field_length, **options):
    if field_length is None:
        return read_csv_input(path, **options)
    frame = read_csv_input(path, dtype=str, **options)
    output = frame.apply(lambda column: column.str.slice(stop=field_length))
    output.attrs["alteryx_schema"] = [
        {"name": name, "type": "V_WString", "size": field_length} for name in output.columns
    ]
    return output
