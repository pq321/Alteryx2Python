import os
from pathlib import Path

import pytest


@pytest.fixture
def demo_reports_dir(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    if os.name == "nt":
        return profile / "Downloads" / "Alteryx2Python"
    return tmp_path / "reports"
