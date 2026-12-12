from __future__ import annotations

from pathlib import Path

from time_tracker import paths


def test_source_project_uses_environment_root(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TIME_TRACKER_HOME", str(tmp_path))
    assert paths.project_root() == tmp_path.resolve()
    assert paths.data_dir() == tmp_path.resolve() / "data"


def test_packaged_components_share_dist_runtime(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("TIME_TRACKER_HOME", raising=False)
    executable = tmp_path / "dist" / "backend" / "backend.exe"
    monkeypatch.setattr(paths.sys, "frozen", True, raising=False)
    monkeypatch.setattr(paths.sys, "executable", str(executable))
    (tmp_path / "dist" / "data").mkdir(parents=True)
    assert paths.project_root() == tmp_path / "dist"


def test_fresh_standalone_executable_defaults_to_documents(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("TIME_TRACKER_HOME", raising=False)
    monkeypatch.setattr(paths.sys, "frozen", True, raising=False)
    monkeypatch.setattr(paths.sys, "executable", str(tmp_path / "backend.exe"))
    assert paths.project_root() == Path.home() / "Documents" / "TimeTracker"


def test_fresh_source_root_defaults_to_documents(monkeypatch, tmp_path: Path) -> None:
    from time_tracker.storage import config

    monkeypatch.delenv("TIME_TRACKER_HOME", raising=False)
    monkeypatch.setattr(config, "_legacy_runtime_root", lambda: tmp_path / "fresh-repo")
    assert paths.project_root() == Path.home() / "Documents" / "TimeTracker"
    assert not (tmp_path / "fresh-repo").exists()
