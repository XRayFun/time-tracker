from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
from pathlib import Path
import tarfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "time_tracker_build_linux_installer", ROOT / "scripts" / "build_linux_installer.py"
)
assert SPEC is not None and SPEC.loader is not None
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


def test_payload_inputs_are_allowlisted_and_include_packaged_icons() -> None:
    files = builder.payload_files()
    names = {path.relative_to(ROOT).as_posix() for path in files}
    assert "src/time_tracker/assets/time-tracker.ico" in names
    assert "src/time_tracker/assets/time-tracker.png" in names
    assert "src/time_tracker/ui/__main__.py" in names
    assert "assets/time-tracker.png" in names
    assert names.isdisjoint({"data", "dist", "build"})
    for name in names:
        relative = Path(name)
        assert "data" not in relative.parts
        assert "dist" not in relative.parts
        assert "build" not in relative.parts
        assert not any(part.endswith(".egg-info") for part in relative.parts)
        assert relative.suffix not in {".sqlite", ".sqlite3", ".db", ".env", ".token"}


def test_archive_is_reproducible_safe_and_free_of_runtime_data() -> None:
    first = builder.make_source_archive(builder.payload_files())
    second = builder.make_source_archive(builder.payload_files())
    assert first == second
    with tarfile.open(fileobj=io.BytesIO(first), mode="r:gz") as archive:
        members = archive.getmembers()
        names = {member.name for member in members}
        assert "pyproject.toml" in names
        assert "installer/linux-launcher.sh" in names
        assert "installer/linux-uninstall.sh" in names
        assert "src/time_tracker/api/app.py" in names
        for member in members:
            assert member.isfile()
            assert not member.issym() and not member.islnk()
            assert member.mtime == 0
            assert member.uid == member.gid == 0
            assert not member.name.startswith("/")
            assert ".." not in Path(member.name).parts
            assert "data" not in Path(member.name).parts


def test_generated_sh_has_verifiable_payload_and_versioned_name(tmp_path: Path) -> None:
    output = builder.build_linux_installer(tmp_path)
    version = builder.read_version()
    assert output.name == f"TimeTracker-{version}-install.sh"
    raw = output.read_bytes()
    assert b"\r" not in raw
    assert b"@@VERSION@@" not in raw
    assert b"@@PAYLOAD_SHA256@@" not in raw
    header, encoded = raw.decode("utf-8").split("\n__TIME_TRACKER_PAYLOAD_BELOW__\n", 1)
    payload = base64.b64decode("".join(encoded.split()), validate=True)
    assert hashlib.sha256(payload).hexdigest() in header
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        assert archive.getmember("src/time_tracker/assets/time-tracker.ico").isfile()


def test_packaged_and_source_icons_are_byte_identical() -> None:
    for extension in ("ico", "png"):
        source = ROOT / "assets" / f"time-tracker.{extension}"
        packaged = ROOT / "src" / "time_tracker" / "assets" / source.name
        assert packaged.read_bytes() == source.read_bytes()


def test_packaging_build_does_not_replace_running_dist_installation() -> None:
    orchestrator = (ROOT / "scripts" / "build-installers.ps1").read_text(encoding="utf-8")
    builder_script = (ROOT / "scripts" / "build.ps1").read_text(encoding="utf-8")
    assert 'installer-payload\\dist' in orchestrator
    assert "-DistDirectory $PayloadDir" in orchestrator
    assert "/DPayloadDir=$PayloadDir" in orchestrator
    assert "[string]$DistDirectory" in builder_script
    assert "--distpath $DistDir" in builder_script


def test_windows_installer_is_per_user_offline_and_does_not_own_data() -> None:
    script = (ROOT / "installer" / "windows.iss").read_text(encoding="utf-8")
    lowered = script.lower()
    assert "PrivilegesRequired=lowest" in script
    assert 'Source: "{#PayloadDir}\\backend\\*"' in script
    assert 'Source: "{#PayloadDir}\\ui\\*"' in script
    assert "[Registry]" not in script
    assert "[UninstallDelete]" not in script
    assert "RegDeleteValue" in script  # только команда, указывающая на удаляемый UI
    assert "InstalledExe" in script
    assert "h:\\" not in lowered


@pytest.mark.parametrize(
    "filename",
    ["linux-installer.sh", "linux-launcher.sh", "linux-uninstall.sh"],
)
def test_linux_templates_are_posix_sh_with_unix_endings(filename: str) -> None:
    raw = (ROOT / "installer" / filename).read_bytes()
    assert raw.startswith(b"#!/bin/sh\n")
    assert b"\r" not in raw


def test_linux_uninstall_requires_marker_and_preserves_runtime() -> None:
    script = (ROOT / "installer" / "linux-uninstall.sh").read_text(encoding="utf-8")
    assert ".time-tracker-installation" in script
    assert "installation marker mismatch" in script
    assert 'rm -rf -- "$PREFIX"' in script
    assert 'rm -rf -- "$RUNTIME_DIR"' not in script
    assert "Runtime data preserved" in script
    assert "--purge" not in script


def test_launcher_uses_xdg_runtime_but_respects_explicit_override() -> None:
    script = (ROOT / "installer" / "linux-launcher.sh").read_text(encoding="utf-8")
    assert '${TIME_TRACKER_HOME:-}' in script
    assert '${XDG_DATA_HOME:-"$HOME/.local/share"}' in script
    assert 'TIME_TRACKER_HOME=$DATA_HOME/TimeTracker' in script
    assert 'exec "$PYTHON" -m "@@MODULE@@" "$@"' in script
