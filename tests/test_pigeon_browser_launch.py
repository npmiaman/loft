"""Every agent window opens through Pigeon Browser's launcher (engine.pigeon_browser)."""
import sys

import pytest

from pigeon import engine
from pigeon.client import PigeonError


def test_off_switch(monkeypatch):
    monkeypatch.setenv("PIGEON_BROWSER", "0")
    assert engine.pigeon_browser() is None


def test_found_and_does_not_shadow_please(monkeypatch, tmp_path):
    pkg = tmp_path / "pigeon_browser"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "camoufox.py").write_text("MARK = 'pb'\n")
    monkeypatch.setenv("PIGEON_BROWSER", "1")
    monkeypatch.setenv("PIGEON_BROWSER_DIR", str(tmp_path))
    for m in ("pigeon_browser", "pigeon_browser.camoufox"):
        monkeypatch.delitem(sys.modules, m, raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    assert engine.pigeon_browser().MARK == "pb"
    assert sys.path[-1] == str(tmp_path)  # appended, so `pigeon` is still Please's
    import pigeon
    assert "loft" in pigeon.__file__


def test_missing_is_an_error_not_a_silent_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("PIGEON_BROWSER", "1")
    monkeypatch.setenv("PIGEON_BROWSER_DIR", str(tmp_path / "nowhere"))
    for m in ("pigeon_browser", "pigeon_browser.camoufox"):
        monkeypatch.delitem(sys.modules, m, raising=False)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if "untitled folder 6" not in p])
    with pytest.raises(PigeonError, match="Pigeon Browser not found"):
        engine.pigeon_browser()
