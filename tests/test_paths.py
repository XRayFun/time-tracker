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
    assert paths.project_root() == tmp_path / "dist"


def test_standalone_packaged_executable_uses_its_directory(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("TIME_TRACKER_HOME", raising=False)
    monkeypatch.setattr(paths.sys, "frozen", True, raising=False)
    monkeypatch.setattr(paths.sys, "executable", str(tmp_path / "backend.exe"))
    assert paths.project_root() == tmp_path
