import pytest

from alteryx2python.generator.macro_sources import resolve_macro_path


def _macro(folder):
    path = folder / "sample.yxmc"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("<AlteryxDocument />", encoding="utf-8")
    return path


@pytest.mark.parametrize("explicit_bin", [False, True])
def test_explicit_macro_install_follows_workflow_directory(tmp_path, monkeypatch, explicit_bin):
    install = tmp_path / "custom-install"
    macro = _macro(install / "bin" / "HtmlPlugins")
    monkeypatch.setenv("ALTERYX_INSTALL_DIR", str(install / "bin" if explicit_bin else install))

    assert resolve_macro_path(macro.name, tmp_path) == macro
    adjacent = _macro(tmp_path)
    assert resolve_macro_path(macro.name, tmp_path) == adjacent


@pytest.mark.parametrize("metadata_env", ["APPDATA", "PROGRAMDATA"])
def test_missing_explicit_install_falls_back_to_install_info(tmp_path, monkeypatch, metadata_env):
    for name in ("APPDATA", "PROGRAMDATA", "LOCALAPPDATA", "ProgramFiles"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ALTERYX_INSTALL_DIR", str(tmp_path / "missing"))
    monkeypatch.setenv(metadata_env, str(tmp_path / "appdata"))
    macro = _macro(tmp_path / "recorded-install" / "bin" / "RuntimeData" / "Macros")
    info = tmp_path / "appdata" / "Alteryx" / "Engine" / "2025.1" / "InstallInfo.xml"
    info.parent.mkdir(parents=True)
    info.write_text(
        f"<Settings><InstallDir64>{tmp_path / 'recorded-install'}</InstallDir64></Settings>",
        encoding="utf-8",
    )

    assert resolve_macro_path(macro.name, tmp_path) == macro
    macro.unlink()
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "programs"))
    fallback = _macro(tmp_path / "programs" / "Alteryx" / "bin" / "RuntimeData" / "Macros")
    assert resolve_macro_path(fallback.name, tmp_path) == fallback
