"""Explicit HTML report, draft email and opt-in SMTP delivery profiles."""
from __future__ import annotations

import hashlib
import html
import json
import math
import mimetypes
import os
import re
import shlex
import shutil
import subprocess
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path, PureWindowsPath

import pandas as pd
from alteryx2python.tools.dbfileoutput import (
    _file_attribute, _max_records, delimited_output_options, delivery_output_path,
    ensure_output_directory, write_delimited_frame, write_xlsx, xlsx_output_options,
)


PROFILE = 'html-draft-v1'
SMTP_PROFILE = 'html-smtp-v1'
XLSX_PROFILE = 'xlsx-table-v1'


def xlsx_report_table(frame, fields, group_fields, show_header):
    if 'Table' in group_fields:
        raise ValueError("Table cannot also be a group field")
    groups = frame.groupby(group_fields, sort=True, dropna=False) if group_fields else [((), frame)]
    records = []
    for keys, group in groups:
        if group_fields and not isinstance(keys, tuple):
            keys = (keys,)
        selected = group.loc[:, fields] if fields else group
        records.append({
            **dict(zip(group_fields, keys)),
            "Table": selected.to_json(orient="split", index=False, date_format="iso", double_precision=15),
        })
    result = pd.DataFrame(records, columns=[*group_fields, "Table"])
    result.attrs["xlsx_header"] = show_header
    return result


def xlsx_render_options(config):
    filename = PureWindowsPath(config.get("output_file") or "report.xlsx").name
    field = config.get("data_field") or "Table"
    if (Path(filename).suffix.lower() != ".xlsx" or (config.get("temp_file_type") or "").lower() not in {"", "xlsx"}
            or field not in {"Table", "Layout"} or config.get("show_header") or config.get("show_footer")):
        raise NotImplementedError("XLSX Render supports basic table workbooks without a page header or footer")
    group = config.get("group_field") if config.get("batch_mode") else None
    modifier = config.get("filename_modifier") if group else None
    if config.get("batch_mode") and (not group or modifier not in {"Prepend", "Append", "ReplacePath"}):
        raise NotImplementedError("Batched XLSX Render requires a group field and Prepend, Append or ReplacePath filename mode")
    return filename, field, group, modifier


def xlsx_layout_options(config):
    mode = config.get("grouping_mode") or "PerRecord"
    groups = config.get("grouping_fields", [])
    fields = config.get("layout_fields") or ["Table"]
    orientation = str(config.get("orientation", "")).lower()
    separator = str(config.get("separator", "")).lower()
    section_field = config.get("section_name_for_group") or None
    named_sections = separator == "breaking" or orientation == "breaking"
    if (mode not in {"PerRecord", "PerGroup"} or (mode == "PerGroup" and not groups)
            or orientation not in {"", "v", "vertical", "breaking"}
            or separator not in {"", "continuous", "breaking"}
            or any(field not in {"Table", "Layout"} for field in fields)
            or config.get("section_name_for_all_records")):
        raise NotImplementedError("XLSX Layout supports vertical Table fragments per record or group")
    if named_sections and (mode != "PerGroup" or not section_field or section_field not in groups):
        raise NotImplementedError("XLSX section breaks require a named section field among the grouping fields")
    if section_field and not named_sections:
        raise NotImplementedError("XLSX section names require the Breaking layout option")
    return groups if mode == "PerGroup" else [], fields, section_field


def _xlsx_fragments(cell):
    fragment = json.loads(cell)
    return fragment["tables"] if "tables" in fragment else [fragment]


def xlsx_report_layout(frame, groups, fields, section_field=None):
    if "Layout" in groups:
        raise ValueError("Layout cannot also be a group field")
    if not groups:
        result = frame.drop(columns=[field for field in fields if field in frame]).copy()
        result["Layout"] = [
            json.dumps({"tables": [table for field in fields for table in _xlsx_fragments(row[field])]})
            for row in frame.to_dict("records")
        ]
    else:
        records = []
        for keys, entries in frame.groupby(groups, sort=True, dropna=False):
            keys = keys if isinstance(keys, tuple) else (keys,)
            tables = [table for row in entries.to_dict("records")
                      for field in fields for table in _xlsx_fragments(row[field])]
            record = dict(zip(groups, keys))
            fragment = {"tables": tables}
            if section_field is not None:
                label = record[section_field]
                if pd.isna(label):
                    raise ValueError(f"XLSX Layout section field {section_field!r} contains a null value")
                fragment["section_name"] = str(label)
            records.append({**record, "Layout": json.dumps(fragment)})
        result = pd.DataFrame(records, columns=[*groups, "Layout"])
    result.attrs = frame.attrs.copy()
    return result


def _xlsx_sheet_data(tables):
    columns = tables[0]["columns"]
    if any(table["columns"] != columns for table in tables):
        raise ValueError("XLSX Render received tables with different columns in one worksheet")
    return pd.DataFrame([row for table in tables for row in table["data"]], columns=columns)


def _xlsx_workbook_sheets(cells):
    fragments = [json.loads(cell) for cell in cells]
    if not any("section_name" in fragment for fragment in fragments):
        tables = [table for fragment in fragments for table in fragment.get("tables", [fragment])]
        return {"sheet1": _xlsx_sheet_data(tables)} if tables else {}

    sheets, used = {}, set()
    for fragment in fragments:
        name = fragment.get("section_name")
        if (not isinstance(name, str) or not name.strip() or len(name) > 31
                or any(char in name for char in ":\\/?*[]\r\n") or name.startswith("'") or name.endswith("'")):
            raise ValueError(f"Invalid XLSX section worksheet name: {name!r}")
        if name.casefold() in used:
            raise ValueError(f"Duplicate XLSX section worksheet name: {name!r}")
        used.add(name.casefold())
        sheets[name] = _xlsx_sheet_data(fragment["tables"])
    return sheets


def render_xlsx_tables(frame, destination, data_field, group=None, modifier=None, *, workflow_base=None):
    groups = frame.groupby(group, sort=False, dropna=False) if group else [(None, frame)]
    outputs = {}
    for label, rows in groups:
        name = destination.name
        path = destination
        if modifier == "ReplacePath":
            if not isinstance(label, str) or not label.strip() or label.endswith(("/", "\\")):
                raise ValueError(f"Invalid XLSX Render replacement path: {label!r}")
            name = PureWindowsPath(label).name
            if Path(name).suffix.lower() != ".xlsx" or any(char in name for char in ':*?"<>|\r\n'):
                raise ValueError(f"XLSX Render replacement requires an .xlsx filename: {label!r}")
            path = delivery_output_path(label, destination.parent, workflow_base, workflow_base is not None)
        elif group:
            fragment = str(label).strip()
            if pd.isna(label) or not fragment or any(char in fragment for char in '/\\:*?"<>|\r\n') or fragment in {".", ".."}:
                raise ValueError(f"Invalid XLSX Render filename group: {label!r}")
            name = destination.stem + fragment + destination.suffix if modifier == "Append" else fragment + name
            path = destination.with_name(name)
        identity = str(path).casefold()
        if identity in outputs:
            raise ValueError(f"Duplicate XLSX Render target: {path}")
        sheets = _xlsx_workbook_sheets(rows[data_field])
        if sheets:
            outputs[identity] = (path, sheets, label)
    header = frame.attrs.get("xlsx_header", True)
    for path, sheets, _ in outputs.values():
        ensure_output_directory(path.parent)
        with pd.ExcelWriter(path, engine="openpyxl") as writer:
            for name, table in sheets.items():
                table.to_excel(writer, sheet_name=name, index=False, header=header)
    return {path.name: str(label) if group else None for path, _, label in outputs.values()}


def report_table(frame, fields, show_header=True, group_fields=()):
    group_fields = list(group_fields)
    if {'Report', 'Table'}.intersection(group_fields):
        raise ValueError('HTML table output cannot also be a group field')
    groups = frame.groupby(group_fields, sort=True, dropna=False, observed=True) if group_fields else [((), frame)]
    records = []
    for keys, group in groups:
        if not isinstance(keys, tuple):
            keys = (keys,)
        selected = group.loc[:, fields] if fields else group
        report = selected.to_html(index=False, border=0, header=show_header, escape=True)
        records.append({**dict(zip(group_fields, keys)), 'Report': report})
    return pd.DataFrame(records, columns=[*group_fields, 'Report'])


def html_report_field(frame, field):
    # Native Table snippets are named Table. The HTML profile historically
    # exposes that snippet as Report on its Python checkpoints.
    if field == 'Table' and 'Table' not in frame and 'Report' in frame:
        return 'Report'
    return field


def html_render_filename(config):
    output_file = PureWindowsPath(config.get('output_file') or '')
    # Designer uses TempFileType for temporary output and the file extension
    # when the workflow specifies a destination.
    file_type = (config.get('temp_file_type') or output_file.suffix.lstrip('.')).lower()
    if file_type not in {'html', 'htm'} or config.get('batch_mode'):
        raise NotImplementedError('Only non-batched HTML rendering is supported')
    return output_file.name or 'report.html'


def report_text(message, output_field='Report'):
    return pd.DataFrame({output_field: [f'<p>{html.escape(message)}</p>']})


def report_layout(frame, fields):
    fields = fields or ['Report']
    fragments = [str(row[field]) for row in frame.to_dict('records') for field in fields]
    return pd.DataFrame({'Report': ['\n'.join(fragments)]})


def render_html(frame, data_field, destination):
    data_field = html_report_field(frame, data_field)
    body = '\n'.join(str(value) for value in frame[data_field])
    document = '<!doctype html>\n<html><head><meta charset="utf-8"></head><body>\n' + body + '\n</body></html>\n'
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(document, encoding='utf-8', newline='')


def smtp_security(value):
    token = str(value or "").strip().lower()
    aliases = {"": "", "none": "plain", "plain": "plain", "ssl": "ssl", "ssl/tls": "ssl",
               "tls": "starttls", "starttls": "starttls"}
    if token not in aliases:
        raise ValueError("Unsupported SMTP encryption; use None, SSL/TLS or STARTTLS")
    return aliases[token]


def build_email_message(sender, recipient, subject, body, attachments=(), *, cc="", bcc="",
                        is_html=False, draft=False):
    """Build deterministic MIME; Bcc is saved in drafts only."""
    message = EmailMessage(policy=SMTP)
    message["From"], message["To"], message["Subject"] = sender, recipient, subject
    if cc:
        message["Cc"] = cc
    if draft:
        if bcc:
            message["Bcc"] = bcc
        message["X-Unsent"] = "1"
    if is_html:
        message.set_content("This message contains an HTML report.")
        message.add_alternative(body, subtype="html")
    else:
        message.set_content(body)
    for attachment in attachments:
        path = Path(attachment)
        media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        main, sub = media.split("/", 1)
        message.add_attachment(path.read_bytes(), maintype=main, subtype=sub, filename=path.name)
    for index, part in enumerate(message.walk()):
        if part.is_multipart():
            part.set_boundary("migration-" + hashlib.sha256((subject + str(index)).encode()).hexdigest()[:24])
    return message


def _write_email_draft(message, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(message.as_bytes())
    return path


def email_message(frame, sender, recipient, subject, body_field, attachments, draft=True):
    if len(frame.index) != 1:
        raise ValueError("Email profile requires exactly one message record")
    body = str(frame.iloc[0][html_report_field(frame, body_field)])
    return build_email_message(sender, recipient, subject, body, attachments, is_html=True, draft=draft)


def draft_email(frame, sender, recipient, subject, body_field, attachments, destination):
    spec = {"from": sender, "to": recipient, "subject": subject, "body": body_field,
              "body_is_field": True, "attachments": attachments}
    return deliver_native_email(frame, spec, PROFILE, Path("."), Path(destination).parent, destination=destination)


def send_email(frame, sender, recipient, subject, body_field, attachments):
    spec = {"from": sender, "to": recipient, "subject": subject, "body": body_field,
              "body_is_field": True, "attachments": attachments}
    return deliver_native_email(frame, spec, SMTP_PROFILE, Path("."), Path("."))


def smtp_send(message, host="", port="", security="", authentication=None, username="", *,
              username_env="SMTP_USERNAME", password_env="SMTP_PASSWORD", bcc="", explicit_settings=False):
    from email.utils import getaddresses

    if "Bcc" in message:
        bcc = ", ".join(filter(None, (bcc, str(message["Bcc"]))))
        del message["Bcc"]
    server = (host if explicit_settings else "") or os.environ.get("SMTP_HOST") or host
    secure = (security if explicit_settings else "") or os.environ.get("SMTP_SECURITY") or security or "starttls"
    security = smtp_security(secure)
    if not server or not security:
        raise ValueError("SMTP_HOST and a supported SMTP_SECURITY are required")
    configured_port = (port if explicit_settings else "") or os.environ.get("SMTP_PORT") or port
    port = int(configured_port or {"ssl": "465", "starttls": "587", "plain": "25"}[security])
    if not 1 <= port <= 65535:
        raise ValueError("SMTP_PORT must be between 1 and 65535")
    username = (os.environ.get(username_env) or username) if authentication is not False else None
    password = os.environ.get(password_env) if authentication is not False else None
    if bool(username) != bool(password) or (authentication is True and not username):
        raise ValueError(f"SMTP credentials require both {username_env} and {password_env}")
    tls = ssl.create_default_context()
    connection = smtplib.SMTP_SSL(server, port, timeout=30, context=tls) if security == "ssl" else smtplib.SMTP(server, port, timeout=30)
    private_recipients = [value for _, value in getaddresses([bcc]) if value]
    envelope = [value for _, value in getaddresses([str(message.get("To", "")), str(message.get("Cc", "")), bcc]) if value]
    with connection as client:
        if security == "starttls":
            client.starttls(context=tls)
        if username:
            try:
                client.login(username, password)
            except smtplib.SMTPException:
                raise RuntimeError("SMTP authentication failed") from None
        try:
            refused = client.send_message(message, to_addrs=envelope) if private_recipients else client.send_message(message)
        except smtplib.SMTPException:
            if private_recipients:
                raise RuntimeError("SMTP delivery failed for a message with blind recipients") from None
            raise
        if refused:
            if private_recipients:
                raise RuntimeError("SMTP rejected recipients for a message with blind recipients")
            raise smtplib.SMTPRecipientsRefused(refused)


def deliver_event_email(sender, recipient, subject, body, attachments, destination=None,
                        host="", port="", security="", authentication=False, username="", *, is_html=False):
    message = build_email_message(sender, recipient, subject, body, attachments,
                                  is_html=is_html, draft=destination is not None)
    if destination is None:
        smtp_send(message, host, port, security, authentication, username)
    else:
        _write_email_draft(message, destination)


def _email_field_value(row, value, is_field, label):
    if is_field:
        if value not in row:
            raise ValueError(f"Email {label} field is missing: {value!r}")
        return row[value]
    return value


def _email_text(value):
    return "" if value is None or pd.isna(value) else str(value)


def _email_attachment_paths(row, attachments, input_dir, output_paths, attachment_aliases):
    for item in attachments:
        if isinstance(item, dict):
            item = _email_field_value(row, item.get("value", ""), item.get("is_field", False), "attachment")
        for value in item if isinstance(item, (list, tuple)) else [item]:
            filename = _email_text(value)
            if not filename:
                continue
            if filename.startswith("output:"):
                key = filename[7:]
                if not output_paths.get(key):
                    raise FileNotFoundError(f"Email attachment output was not produced in this run: {key!r}")
                yield Path(output_paths[key])
            else:
                normalized = os.path.normcase(os.path.normpath(filename))
                yield Path(attachment_aliases.get(normalized) or input_dir / filename.replace("\\", "/"))


def deliver_native_email(frame, spec, profile, input_dir, output_dir, *, destination=None,
                         output_paths=None, attachment_aliases=None):
    """Resolve one message per row, then deliver drafts or SMTP messages."""
    if not spec.get("enabled", True) or len(frame.index) == 0:
        return []
    if profile not in {PROFILE, SMTP_PROFILE}:
        raise NotImplementedError("Email requires an explicit html-draft-v1 or html-smtp-v1 delivery profile")
    if not frame.columns.is_unique:
        raise ValueError("Email input requires unique field names")
    draft = profile == PROFILE
    input_dir, output_dir = Path(input_dir), Path(output_dir)
    destination = Path(destination or output_dir / f"email-{spec.get('node_id', 'unknown')}.eml")
    messages = []
    plain = spec.get("plain_body", False)
    for values in frame.itertuples(index=True, name=None):
        row = dict(zip(frame.columns, values[1:], strict=True))
        settings = {}
        for name in ("from", "to", "cc", "bcc", "subject", "body"):
            if name == "body" and not spec.get("body_enabled", True):
                settings[name] = ""
                continue
            value = spec.get(name, "Report" if name == "body" and not plain else "")
            is_field = spec.get(name + "_is_field", name == "body" and not plain)
            if name == "body" and is_field and not plain:
                value = html_report_field(frame, value)
            settings[name] = _email_text(_email_field_value(row, value, is_field, name))
        if not settings["from"] or not any(settings[name] for name in ("to", "cc", "bcc")):
            raise ValueError("Email requires a sender and at least one recipient per row")
        paths = _email_attachment_paths(row, spec.get("attachments", ()), input_dir,
                                        output_paths or {}, attachment_aliases or {})
        message = build_email_message(settings["from"], settings["to"], settings["subject"], settings["body"],
                                      paths, cc=settings["cc"], bcc=settings["bcc"],
                                      is_html=not plain and spec.get("body_enabled", True), draft=draft)
        messages.append((message, settings["bcc"]))
    if draft:
        return [
            _write_email_draft(message, destination if len(messages) == 1 else
                               destination.with_name(f"{destination.stem}-{index}{destination.suffix}"))
            for index, (message, _) in enumerate(messages)
        ]
    for message, bcc in messages:
        smtp_send(message, spec.get("smtp_server", ""), spec.get("smtp_port", ""),
                  smtp_security(spec.get("encryption", "")), spec.get("use_auth"),
                  username_env=spec.get("smtp_username_env", "SMTP_USERNAME"),
                  password_env=spec.get("smtp_password_env", "SMTP_PASSWORD"),
                  bcc=bcc, explicit_settings=bool(spec.get("encryption")))
    return []


def queue_email_delivery(queue, callback):
    """Append a callback to a run-owned queue; do not resolve attachments or send yet."""
    queue.append(callback)


def flush_email_deliveries(queue):
    """Consume the queue once. A delivery failure is not retried automatically."""
    pending = list(queue)
    queue.clear()
    return [deliver() for deliver in pending]


def command_arguments(arguments):
    if not isinstance(arguments, str):
        return list(arguments)
    if os.name != 'nt':
        return shlex.split(arguments)
    import ctypes
    from ctypes import wintypes
    parse = ctypes.windll.shell32.CommandLineToArgvW
    parse.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    parse.restype = ctypes.POINTER(wintypes.LPWSTR)
    release = ctypes.windll.kernel32.LocalFree
    release.argtypes = [ctypes.c_void_p]
    release.restype = ctypes.c_void_p
    count = ctypes.c_int()
    pointer = parse('command ' + arguments, ctypes.byref(count))
    if not pointer:
        raise OSError('Cannot parse Windows command arguments')
    try:
        return [pointer[index] for index in range(1, count.value)]
    finally:
        release(pointer)


def _strip_delay_redirections(arguments):
    return re.sub(r'(?:[ \t]+(?:[12]?>[ \t]*nul|2>&1)|>[ \t]*nul)+[ \t]*$', '',
                  arguments, flags=re.IGNORECASE).strip(' \t')


def command_delay_seconds(program, arguments) -> int | float | None:
    if not isinstance(arguments, str) or re.search(r'[\r\n]', arguments):
        return None
    program_base = PureWindowsPath(str(program).strip('"')).name.casefold()
    arguments = _strip_delay_redirections(arguments)
    wrapped = program_base in {'cmd', 'cmd.exe', '%comspec%'}
    if wrapped:
        match = re.fullmatch(r'(?:/[dsq][ \t]+)*/c[ \t]+(.+)', arguments, re.IGNORECASE)
        if not match:
            return None
        inner = match[1]
        if inner.startswith('"') and inner.endswith('"'):
            inner = inner[1:-1]
        inner = _strip_delay_redirections(inner)
        tokens = inner.split(None, 1)
        if len(tokens) != 2:
            return None
        program_base, arguments = tokens[0].casefold(), tokens[1]
        if program_base not in {'timeout', 'timeout.exe', 'ping', 'ping.exe',
                                'powershell', 'powershell.exe', 'pwsh', 'pwsh.exe'}:
            return None
    if re.search(r'[&|;<>]', arguments):
        return None

    if program_base in {'timeout', 'timeout.exe'}:
        flag = r'(?:/t[ \t]+)?' if wrapped else r'/t[ \t]+'
        match = re.fullmatch(rf'{flag}([0-9]+)(?:[ \t]+/nobreak)?|/nobreak[ \t]+{flag}([0-9]+)',
                             arguments, re.IGNORECASE)
        return int(match[1] or match[2]) if match else None

    if program_base in {'ping', 'ping.exe'}:
        loopback = r'(?:127\.0\.0\.1|localhost)'
        wait = r'-w[ \t]+[0-9]+'
        count = r'-n[ \t]+([0-9]+)'
        match = re.fullmatch(
            rf'(?:{wait}[ \t]+)?(?:{count}(?:[ \t]+{wait})?[ \t]+{loopback}|'
            rf'{loopback}[ \t]+{count})(?:[ \t]+{wait})?', arguments, re.IGNORECASE,
        )
        return max(int(match[1] or match[2]) - 1, 0) if match else None

    number = r'(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)'
    divisor = 1
    if program_base == 'sleep':
        match = re.fullmatch(rf'({number})s?', arguments)
        if not match:
            return None
        value = match[1]
    elif program_base in {'powershell', 'powershell.exe', 'pwsh', 'pwsh.exe'}:
        flags = (r'(?:-noprofile|-noninteractive|-windowstyle[ \t]+(?:normal|minimized|maximized|hidden)|'
                 r'-executionpolicy[ \t]+(?:allSigned|bypass|default|remoteSigned|restricted|undefined|unrestricted))')
        prefix = re.match(rf'(?:{flags}[ \t]+)*(?:-(?:command|c)[ \t]+)?', arguments, re.IGNORECASE)
        script = arguments[prefix.end():]
        if script[:1] in {'"', "'"} and script.endswith(script[0]):
            script = script[1:-1].strip(' \t')
        match = re.fullmatch(rf'Start-Sleep[ \t]+(?:(-Seconds|-s|-Milliseconds|-m)[ \t]+)?({number})',
                             script, re.IGNORECASE)
        if not match:
            return None
        divisor = 1000 if (match[1] or '').casefold() in {'-milliseconds', '-m'} else 1
        value = match[2]
    else:
        return None
    if divisor == 1 and value.isdecimal():
        return int(value)
    seconds = float(value) / divisor
    if math.isfinite(seconds):
        return int(seconds) if seconds.is_integer() else seconds
    return None


def command_source_options(filename, options):
    if not filename or not options:
        return None
    raw, _, selector = filename.partition('|||')
    suffix = PureWindowsPath(raw).suffix.lower()
    file_format = _file_attribute(options, "FileFormat")
    limit = _max_records(options)
    if file_format == "21":
        if selector or suffix not in {".bat", ".cmd", ".txt"} or options.get("flat_file_xml"):
            raise NotImplementedError("Flat Run Command Write Source supports a layout-free script/text destination")
        _, _, ending, encoding, _ = delimited_output_options(options)
        return "flat_text", limit, (False, "", ending, encoding, "false")
    if file_format == "0" or suffix in {".csv", ".eml", ".txt"}:
        return "delimited", limit, delimited_output_options(options)
    if suffix == ".xlsx":
        return "xlsx", limit, xlsx_output_options(options, selector)
    raise NotImplementedError(f"Unsupported Run Command Write Source format: {file_format or suffix}")


def run_checked_command(program, arguments, working_dir, input_frame, input_file, output_file, allowed_programs,
                        timeout=30, *, write_source_options=None, isolate_write_source=False, skip_delays=False,
                        flatten_write_source=False):
    """Execute allowed external programs and handle recognized pure delays in Python."""
    flat_write = write_source_options and write_source_options[0] == "flat_text"
    if flat_write and not allowed_programs:
        raise PermissionError(f'Command is not explicitly allowed: {program}')
    candidate = Path(working_dir) / program
    if not Path(program).is_absolute() and candidate.is_file():
        program = str(candidate.resolve())
    seconds = command_delay_seconds(program, arguments) if not output_file else None
    if seconds is None:
        executable = shutil.which(program) or program
        resolved = Path(executable).resolve()
        if allowed_programs is not None:
            allowed = {Path(shutil.which(value) or value).resolve() for value in allowed_programs}
            if resolved not in allowed:
                raise PermissionError(f'Command is not explicitly allowed: {program}')
    directory = Path(working_dir)
    directory.mkdir(parents=True, exist_ok=True)
    if input_file:
        if input_frame is None:
            raise KeyError('Run Command Write Source requires Input')
        location = input_file.partition('|||')[0]
        path = PureWindowsPath(location)
        flatten = flatten_write_source or (seconds is not None and isolate_write_source)
        if flatten and (path.anchor or '..' in path.parts or (flatten_write_source and '\\' in location)):
            location = path.name
            if location in {'', '..'}:
                raise ValueError(f'Run Command Write Source requires a filename: {input_file}')
        destination = directory / location
        if write_source_options:
            file_kind, limit, options = write_source_options
            output_frame = input_frame if limit is None else input_frame.head(limit)
            if file_kind in {"delimited", "flat_text"}:
                write_delimited_frame(destination, output_frame, *options)
            else:
                sheet, header = options
                write_xlsx(destination, output_frame, sheet, header=header)
        else:
            ensure_output_directory(destination.parent)
            input_frame.to_csv(destination, index=False)
    if seconds is not None:
        if not (isolate_write_source or skip_delays):
            time.sleep(seconds)
    else:
        executable = None
        if os.name == 'nt' and resolved.suffix.lower() in {'.bat', '.cmd'}:
            argv = command_arguments(arguments)
            if any(any(char in value for char in '&|<>^%\r\n') for value in [str(resolved), *argv]):
                raise ValueError('Batch command arguments contain unsupported shell metacharacters')
            command = subprocess.list2cmdline([os.environ.get('COMSPEC', 'cmd.exe'), '/d', '/s', '/c']) + ' "' + subprocess.list2cmdline([str(resolved), *argv]) + '"'
        elif os.name == 'nt' and isinstance(arguments, str):
            # CMD and other Windows programs can parse their full command line.
            executable = str(resolved)
            command = f'{subprocess.list2cmdline([executable])} {arguments}'
        else:
            command = [str(resolved), *command_arguments(arguments)]
        subprocess.run(command, executable=executable, cwd=directory, check=True, timeout=timeout,
                       capture_output=True, text=True,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    if output_file:
        return pd.read_csv(directory / output_file)
    return input_frame.copy() if input_frame is not None else pd.DataFrame()


def email_tool(inputs, config, context):
    runtime = context.runtime_config or {}
    profile = runtime.get("delivery_profile")
    frame = inputs.get("Input")
    if frame is None:
        raise KeyError("Email requires Input")
    enabled = config.get("enabled", True)
    node_id = str(config.get("node_id", "unknown"))
    if enabled and len(frame.index):
        base = Path(runtime.get("input_dir") or config.get("base_dir") or ".")
        output_dir = Path(runtime.get("output_dir") or base / "output")
        queued_frame = frame.copy()
        first_trace = len(context.traces)

        def deliver():
            if context.continuing_errors:
                return
            if config.get("unsupported_options"):
                raise NotImplementedError(f"Email configuration needs a template: {config['unsupported_options']}")
            if config.get("dcm") and profile == SMTP_PROFILE:
                raise NotImplementedError("Email DCM connection needs an explicit SMTP adapter")
            output_paths, aliases = {}, {}
            for trace in context.traces:
                if trace.status != "success" or trace.tool_type not in {"DbFileOutput", "PortfolioComposerRender"}:
                    continue
                filename = str(trace.config.get("file", "")).partition("|||")[0]
                produced = trace.config.get("resolved_path") or trace.config.get("output_file")
                if produced:
                    output_paths[trace.node_id] = produced
                    output_paths[f"output_{trace.node_id}"] = produced
                    output_paths[Path(produced).name] = produced
                    if filename:
                        aliases[os.path.normcase(os.path.normpath(filename))] = produced
            paths = deliver_native_email(queued_frame, config, profile, base, output_dir,
                                         output_paths=output_paths, attachment_aliases=aliases)
            context.traces[first_trace].config.update(sent=profile == SMTP_PROFILE,
                draft_file=str(paths[0]) if len(paths) == 1 else None, draft_files=[str(path) for path in paths])

        if "_native_email_queue" in runtime:
            queue_email_delivery(runtime["_native_email_queue"], deliver)
        else:
            # The graph's unfiltered flush runs after all nodes. No control
            # container contains the sentinel, so local flushes cannot send.
            context.deferred_messages.append((None, deliver))
    context.record_node(node_id=node_id, tool_type="Email", source_tool_id=config.get("source_tool_id"),
                        inputs=inputs, outputs={}, status="success",
                        config={"delivery_profile": profile, "scheduled": len(frame) if enabled else 0, "sent": False})
    return {}
