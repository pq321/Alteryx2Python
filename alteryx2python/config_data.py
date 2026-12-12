"""Configuration decoding shared by onboarding and standalone packages."""


def parse_settings(raw: bytes, filename: str) -> dict:
    import json
    import tomllib

    text = raw.decode("utf-8-sig")
    suffix = filename.rsplit(".", 1)[-1].lower()
    if suffix == "toml":
        data = tomllib.loads(text)
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as error:
            if suffix not in {"yaml", "yml"}:
                raise
            try:
                import yaml
            except ImportError:
                raise ValueError(f"Use JSON syntax or install PyYAML to read {filename}") from error
            try:
                data = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                raise ValueError(f"Invalid YAML in {filename}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Expected a configuration object in {filename}")
    return data
