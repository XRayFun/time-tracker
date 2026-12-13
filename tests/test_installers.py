from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import shutil
import subprocess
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


def test_archive_normalizes_shell_line_endings(tmp_path: Path) -> None:
    source = tmp_path / "launcher.sh"
    source.write_bytes(b"#!/bin/sh\r\nexit 0\r\n")
    payload = builder.make_source_archive([source], tmp_path)
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        member = archive.getmember("launcher.sh")
        assert archive.extractfile(member).read() == b"#!/bin/sh\nexit 0\n"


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


def _shell() -> str:
    configured = os.environ.get("TIME_TRACKER_TEST_SHELL")
    candidates = [configured] if configured else []
    if os.name == "nt":
        candidates.extend([r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"])
    else:
        candidates.append(shutil.which("sh"))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    pytest.skip("POSIX shell is not available for installer behavioral tests")


def _shell_environment(home: Path) -> tuple[dict[str, str], str]:
    shell = _shell()
    subprocess.run([shell, "-n", "installer/linux-uninstall.sh"], cwd=ROOT, check=True)
    posix_home = subprocess.check_output([shell, "-c", "pwd"], cwd=home, text=True).strip()
    env = os.environ.copy()
    env.update(
        {
            "HOME": posix_home,
            "XDG_DATA_HOME": f"{posix_home}/.local/share",
            "XDG_CONFIG_HOME": f"{posix_home}/.config",
            "TIME_TRACKER_HOME": "",
            "MSYS": "winsymlinks:lnk",
        }
    )
    return env, posix_home


def _fake_installation(prefix: Path, runtime: Path) -> Path:
    script = prefix / "uninstall.sh"
    runtime.mkdir(parents=True, exist_ok=True)
    prefix.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "installer" / "linux-uninstall.sh", script)
    (prefix / ".time-tracker-installation").write_text("time-tracker-sh-v1 version=0.1.0\n", encoding="utf-8")
    (runtime / "user-data.txt").write_text("must survive\n", encoding="utf-8")
    return script


@pytest.mark.parametrize(
    ("prefix_name", "runtime_name"),
    [
        (".local/share/TimeTracker", ".local/share/TimeTracker"),
        (".local/share", ".local/share/TimeTracker"),
        (".local/share/TimeTracker/application", ".local/share/TimeTracker"),
        ("custom-runtime", "custom-runtime/data"),
        (".local/lib/time-tracker", "/"),
        (".local/lib/time-tracker", "//"),
        (".local/lib/time-tracker", "/nonexistent/.."),
    ],
)
def test_uninstall_rejects_overlapping_paths_before_any_deletion(
    tmp_path: Path, prefix_name: str, runtime_name: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env, posix_home = _shell_environment(home)
    prefix = home / prefix_name
    is_absolute_runtime = runtime_name.startswith("/")
    # Даже при ошибке скрипта нечего удалять за пределами временного prefix.
    runtime = prefix if is_absolute_runtime else home / runtime_name
    script = _fake_installation(prefix, runtime)
    env["TIME_TRACKER_HOME"] = runtime_name if is_absolute_runtime else f"{posix_home}/{runtime_name}"
    result = subprocess.run(
        [_shell(), script.name, "--yes"], cwd=script.parent, env=env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "paths overlap" in result.stderr
    assert script.is_file()
    assert (prefix / ".time-tracker-installation").is_file()
    assert (runtime / "user-data.txt").read_text(encoding="utf-8") == "must survive\n"


def test_uninstall_allows_disjoint_paths_and_preserves_runtime(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env, _ = _shell_environment(home)
    prefix = home / ".local/lib/time-tracker"
    runtime = home / ".local/share/TimeTracker"
    script = _fake_installation(prefix, runtime)
    unowned = home / "unrelated.txt"
    unowned.write_text("keep too\n", encoding="utf-8")
    result = subprocess.run(
        [_shell(), script.relative_to(home).as_posix(), "--yes"],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert not prefix.exists()
    assert (runtime / "user-data.txt").read_text(encoding="utf-8") == "must survive\n"
    assert unowned.is_file()


def _fake_ui_launcher(home: Path) -> tuple[Path, Path]:
    app = home / ".local/lib/time-tracker"
    bin_dir = app / "bin"
    python_dir = app / "venv" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    python_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "time-tracker-ui"
    template = (ROOT / "installer" / "linux-launcher.sh").read_text(encoding="utf-8")
    script.write_text(template.replace("@@MODULE@@", "time_tracker.ui.__main__"), encoding="utf-8")
    (python_dir / "python").write_text("#!/bin/sh\nprintf '%s' \"$TIME_TRACKER_HOME\" > \"$HOME/python-called.txt\"\n", encoding="utf-8")
    return script, app


@pytest.mark.parametrize("runtime_kind", ["inside-app", "/"])
def test_launcher_rejects_runtime_inside_application_before_execution(
    tmp_path: Path, runtime_kind: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env, posix_home = _shell_environment(home)
    script, app = _fake_ui_launcher(home)
    relative_app = app.relative_to(home).as_posix()
    env["TIME_TRACKER_HOME"] = "/" if runtime_kind == "/" else f"{posix_home}/{relative_app}/runtime"
    result = subprocess.run(
        [_shell(), str(script.relative_to(home))], cwd=home, env=env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "must be disjoint" in result.stderr
    assert not (home / "python-called.txt").exists()


def test_launcher_canonicalizes_safe_runtime_before_execution(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env, posix_home = _shell_environment(home)
    script, _ = _fake_ui_launcher(home)
    env["TIME_TRACKER_HOME"] = f"{posix_home}/.local/share/../safe-runtime"
    result = subprocess.run(
        [_shell(), str(script.relative_to(home))], cwd=home, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert (home / "python-called.txt").read_text(encoding="utf-8") == f"{posix_home}/.local/safe-runtime"


def test_installer_rejects_root_runtime_before_uninstall_dispatch(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env, posix_home = _shell_environment(home)
    env["TIME_TRACKER_HOME"] = "/"
    result = subprocess.run(
        [
            _shell(),
            "installer/linux-installer.sh",
            "--uninstall",
            "--prefix",
            f"{posix_home}/application-prefix",
            "--yes",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "must be disjoint" in result.stderr
    assert not (home / "application-prefix").exists()
