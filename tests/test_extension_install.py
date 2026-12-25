"""Installing the Pigeon extension: npm is started by its full path (npm.cmd on Windows), and a packaged build ships it built."""
import os
import subprocess
from pathlib import Path

import pytest

from pigeon import extension
from pigeon.client import PigeonError


@pytest.fixture
def no_build(monkeypatch, tmp_path):
    monkeypatch.setenv("PIGEON_EXTENSION_HOME", str(tmp_path / "ext"))
    monkeypatch.delenv("PIGEON_EXTENSION_SRC", raising=False)
    monkeypatch.setattr(extension, "source", lambda: None)


def test_npm_is_started_by_its_full_path(monkeypatch, no_build, tmp_path):
    full = str(tmp_path / ("npm.cmd" if os.name == "nt" else "npm"))
    monkeypatch.setattr(extension.shutil, "which", lambda name: full if name in ("npm", "npm.cmd") else None)
    repo = tmp_path / "extension"  # a source checkout with no node_modules yet
    repo.mkdir()
    (repo / "package.json").write_text("{}")
    monkeypatch.setattr(extension, "REPO_EXT", repo)
    calls = []
    monkeypatch.setattr(extension.subprocess, "run", lambda cmd, **k: calls.append(cmd))
    with pytest.raises(PigeonError):  # the fake build makes nothing, so there is still no source afterwards
        extension.install()
    assert calls == [[full, "ci"], [full, "run", "build:firefox"]]


def test_a_failed_build_says_why(monkeypatch, no_build):
    monkeypatch.setattr(extension, "_npm", lambda: "npm")
    monkeypatch.setattr(extension, "REPO_EXT", Path(__file__).resolve().parent.parent / "extension")
    def boom(cmd, **k):
        raise subprocess.CalledProcessError(1, cmd, stderr=b"line 1\nnpm ERR! missing script: build:firefox\n")
    monkeypatch.setattr(extension.subprocess, "run", boom)
    with pytest.raises(PigeonError) as e:
        extension.install()
    assert "missing script: build:firefox" in e.value.detail


def test_without_npm_the_error_says_to_install_node(monkeypatch, no_build):
    monkeypatch.setattr(extension, "_npm", lambda: None)
    with pytest.raises(PigeonError) as e:
        extension.install()
    assert "Node.js" in e.value.detail


def test_installs_from_a_built_folder(monkeypatch, tmp_path):
    src = tmp_path / "built"
    src.mkdir()
    (src / "manifest.json").write_text('{"version": "9.9.9"}')
    monkeypatch.setenv("PIGEON_EXTENSION_HOME", str(tmp_path / "ext"))
    monkeypatch.setenv("PIGEON_EXTENSION_SRC", str(src))
    st = extension.install()
    assert st["installed"] and st["version"] == "9.9.9"
    assert (Path(st["path"]) / "loft.json").exists()


def test_the_packaged_app_bundles_the_extension():
    spec = (Path(__file__).resolve().parent.parent / "packaging" / "pigeon.spec").read_text()
    assert '"../extension/.output/firefox-mv3", "pigeon/ext_assets"' in spec
    assert "build:firefox" in (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "desktop.yml").read_text()


def test_scan_runs_without_crashing():
    """run_browser_op("scan") used an undefined name and crashed unless no_score was set."""
    from types import SimpleNamespace
    from pigeon.agent.ops import run_browser_op
    seen = []
    agent = SimpleNamespace(st=SimpleNamespace(settings={"writer": "claude"}),
                            scan_page=lambda no_score, url: seen.append((no_score, url)) or 3)
    assert run_browser_op(agent, "scan", {"url": "https://www.reddit.com/r/x"})["added"] == 3
    agent.st.settings["writer"] = "deepseek"
    run_browser_op(agent, "scan", {})
    assert seen == [(True, "https://www.reddit.com/r/x"), (False, None)]
