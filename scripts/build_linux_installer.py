"""Build the self-contained POSIX SH installer with an embedded source archive."""

from __future__ import annotations

import argparse
import base64
from collections.abc import Iterable
import gzip
import hashlib
import io
from pathlib import Path
import tarfile
import textwrap
import tomllib

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = PROJECT_ROOT / "installer" / "linux-installer.sh"
ARCHIVE_PLACEHOLDER = "@@ARCHIVE@@"


def read_version(project_root: Path = PROJECT_ROOT) -> str:
    with (project_root / "pyproject.toml").open("rb") as handle:
        return str(tomllib.load(handle)["project"]["version"])


def payload_files(project_root: Path = PROJECT_ROOT) -> list[Path]:
    """Allowlist release inputs; runtime data and arbitrary extras are excluded."""
    files = [
        project_root / "pyproject.toml",
        project_root / "README.md",
        project_root / "LICENSE",
        project_root / "installer" / "linux-launcher.sh",
        project_root / "installer" / "linux-uninstall.sh",
    ]
    for name in ("time-tracker.ico", "time-tracker.png", "time-tracker.svg"):
        files.append(project_root / "assets" / name)
    package_root = project_root / "src" / "time_tracker"
    for path in package_root.rglob("*"):
        if path.is_dir() or "__pycache__" in path.parts:
            continue
        relative = path.relative_to(package_root)
        if path.suffix == ".py" or relative.parts[0] == "assets":
            files.append(path)
    for path in files:
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError(f"Unsafe or missing installer input: {path}")
    return sorted(set(files), key=lambda item: item.relative_to(project_root).as_posix())


def make_source_archive(files: Iterable[Path], project_root: Path = PROJECT_ROOT) -> bytes:
    """Create a deterministic tar.gz without timestamps, owners or absolute paths."""
    raw = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for path in files:
                arcname = path.relative_to(project_root).as_posix()
                if arcname.startswith("/") or ".." in Path(arcname).parts:
                    raise ValueError(f"Unsafe archive path: {arcname}")
                info = archive.gettarinfo(str(path), arcname=arcname)
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mtime = 0
                info.mode = 0o644
                if path.suffix == ".sh":
                    # Windows checkout не должен превращать Linux launcher в CRLF-скрипт.
                    content = path.read_bytes().replace(b"\r\n", b"\n")
                    info.size = len(content)
                    archive.addfile(info, io.BytesIO(content))
                else:
                    with path.open("rb") as handle:
                        archive.addfile(info, handle)
    return raw.getvalue()


def build_linux_installer(
    output_dir: Path | str,
    *,
    project_root: Path = PROJECT_ROOT,
) -> Path:
    version = read_version(project_root)
    payload = make_source_archive(payload_files(project_root), project_root)
    template = (project_root / "installer" / "linux-installer.sh").read_text(encoding="utf-8")
    for placeholder, value in (
        ("@@VERSION@@", version),
        ("@@PAYLOAD_SHA256@@", hashlib.sha256(payload).hexdigest()),
    ):
        if template.count(placeholder) != 1:
            raise ValueError(f"Expected one {placeholder} placeholder")
        template = template.replace(placeholder, value)
    if template.count(ARCHIVE_PLACEHOLDER) != 1:
        raise ValueError(f"Expected one {ARCHIVE_PLACEHOLDER} placeholder")
    encoded = "\n".join(textwrap.wrap(base64.b64encode(payload).decode("ascii"), 76))
    script = template.replace(ARCHIVE_PLACEHOLDER, encoded).replace("\r\n", "\n")
    if not script.endswith("\n"):
        script += "\n"

    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    output = destination / f"TimeTracker-{version}-install.sh"
    with output.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(script)
    output.chmod(0o755)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=PROJECT_ROOT / "dist" / "installers")
    args = parser.parse_args()
    print(build_linux_installer(args.output_dir))


if __name__ == "__main__":
    main()
