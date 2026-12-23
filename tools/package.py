"""Assemble a deterministic, source-only ZIP from a closed list of paths."""
from hashlib import sha256
from pathlib import Path
import re
import zipfile

ROOT = Path(__file__).resolve().parents[1]
NAME = "codex-relay-switcher-0.1.0-alpha.1"
FILES = """
.gitattributes .gitignore .github/workflows/windows.yml
LICENSE README.md README.zh-CN.md SECURITY.md
build.cmd check.cmd setup.cmd start.cmd
docs/comparison.zh-CN.md docs/testing.md
src/PickerHost.cs src/launch.py src/vault.py src/picker.py src/frontend.py src/inline_images.py
tests/lab.py tests/test_menu.py tests/test_profile.py tests/test_next.py tests/stress.py
tools/build.py tools/package.py
""".split()


def sources():
    for relative in sorted(FILES):
        path = ROOT / relative
        if path.resolve() != path or not path.is_file():
            raise ValueError("Missing or redirected source: " + relative)
        text = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
        if re.search(r"(?i)(?:[a-z]:[\\/]+Users[\\/]|[a-z]:[\\/]+codex[\\/]|"
                     r"\bsk-[A-Za-z0-9_-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
                     r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b)", text):
            raise ValueError("Review sensitive pattern in " + relative)
        if relative.endswith(".py"):
            compile(text, relative, "exec")
        if relative.endswith(".cmd"):
            text = text.replace("\n", "\r\n")
        yield NAME + "/" + relative, text.encode("utf-8")


def package():
    data = dict(sources())
    target = ROOT / "dist"
    if target.resolve() != target:
        raise ValueError("Redirected output directory")
    target.mkdir(exist_ok=True)
    archive = target / (NAME + "-source.zip")
    checksum = archive.with_suffix(".zip.sha256")
    if any(p.resolve() != p for p in (archive,checksum)):
        raise ValueError("Redirected output file")
    with zipfile.ZipFile(archive, "w") as f:
        for name, body in data.items():
            info = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            f.writestr(info, body, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    with zipfile.ZipFile(archive) as f:
        if f.namelist() != list(data) or any(f.read(k) != v for k, v in data.items()):
            raise ValueError("Archive verification failed")
    digest = sha256(archive.read_bytes()).hexdigest()
    checksum.write_text(digest + "  " + archive.name + "\n", encoding="ascii")
    print(len(data), "source files", digest, archive.name)


if __name__ == "__main__":
    package()
