from __future__ import annotations

from alteryx2python.file_capabilities import option_has_content, option_text
from alteryx2python.parser.tool_parsers.common import ToolParserResult, as_list, attributes, child


EMAIL_FIELDS = {"From", "To", "Cc", "Bcc", "Subject", "Body"}
_PASSWORD_TAGS = {"password", "passwd", "pwd", "smtppassword", "emailpassword", "encryptedpassword", "smtpauthpassword"}


def is_email_password_key(name):
    local_name = name.rsplit("}", 1)[-1].rsplit(":", 1)[-1]
    return local_name.casefold().replace("_", "").replace("-", "") in _PASSWORD_TAGS


def _strip_passwords(node):
    if isinstance(node, dict):
        for key in list(node):
            if is_email_password_key(key):
                del node[key]
            else:
                _strip_passwords(node[key])
    elif isinstance(node, list):
        for child_node in node:
            _strip_passwords(child_node)


def _bool(node, key, default=False):
    return option_text(node.get(key), str(default)).strip().casefold() in {"true", "1", "t", "yes"}


def _field_flag(node, key):
    attrs = {name.casefold(): value for name, value in attributes(node.get(key)).items()}
    return _bool(node, key + "IsField", any(_bool(attrs, name) for name in ("field", "isfield", "fromfield")))


def parse_email_config(raw_config):
    _strip_passwords(raw_config)
    native = bool(set(raw_config) & {"SMTPServerName", "BodyIsField", "BodyEnabled", "Port", "Encryption", "SMTPAuth"})
    supported = EMAIL_FIELDS | {key + "IsField" for key in EMAIL_FIELDS} | {
        "Enabled", "BodyEnabled", "PlainBody", "BodyMode", "IsHTML", "Attachments", "SMTPServer", "SMTPServerName",
        "Port", "SMTPPort", "Encryption", "SMTPAuth", "UserName", "Username", "UsernameEnv", "PasswordEnv",
        "SMTPUsernameEnv", "SMTPPasswordEnv", "Connection", "container_id", "child_node_ids", "annotation",
    }
    attachments = []
    for attachment in as_list(child(raw_config, "Attachments").get("Attachment")):
        if isinstance(attachment, dict) and "Value" in attachment:
            value = option_text(attachment["Value"])
            is_field = _field_flag(attachment, "Value")
        else:
            value = option_text(attachment)
            is_field = _field_flag({"Attachment": attachment}, "Attachment")
        if value:
            attachments.append({"value": value, "is_field": True} if is_field else value)
    values = {key.casefold(): option_text(raw_config.get(key), "Report" if key == "Body" and not native else "")
              for key in EMAIL_FIELDS}
    flags = {key.casefold() + "_is_field": _field_flag(raw_config, key) for key in EMAIL_FIELDS}
    body_mode = option_text(raw_config.get("BodyMode")).casefold()
    if not native and not body_mode and not _bool(raw_config, "IsHTML") and "BodyIsField" not in raw_config:
        flags["body_is_field"] = not _bool(raw_config, "PlainBody")
    inactive_mip = {name for name in ("MipSensitivity", "MipTenantId")
                    if not option_has_content(raw_config.get(name))}
    return ToolParserResult(normalized_config={
        **values, **flags,
        "enabled": _bool(raw_config, "Enabled", True),
        "body_enabled": _bool(raw_config, "BodyEnabled", True),
        "plain_body": _bool(raw_config, "PlainBody", body_mode not in {"html", "report"} if body_mode else native)
        and not _bool(raw_config, "IsHTML"),
        "attachments": attachments,
        "smtp_server": option_text(raw_config.get("SMTPServerName") or raw_config.get("SMTPServer")),
        "smtp_port": option_text(raw_config.get("Port") or raw_config.get("SMTPPort")),
        "encryption": option_text(raw_config.get("Encryption"), "None" if native else ""),
        "use_auth": _bool(raw_config, "SMTPAuth") or bool(option_text(raw_config.get("UserName") or raw_config.get("Username"))),
        "smtp_username_env": option_text(raw_config.get("SMTPUsernameEnv") or raw_config.get("UsernameEnv"), "SMTP_USERNAME"),
        "smtp_password_env": option_text(raw_config.get("SMTPPasswordEnv") or raw_config.get("PasswordEnv"), "SMTP_PASSWORD"),
        "dcm": "Connection" in raw_config,
        "unsupported_options": sorted(set(raw_config) - supported - inactive_mip),
    })
