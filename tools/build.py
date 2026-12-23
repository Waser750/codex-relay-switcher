"""Compile the small Windows launcher from source without NuGet."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def build(destination):
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not compiler.is_file():
        raise SystemExit("Missing 64-bit .NET Framework 4.x C# compiler")
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        binary = Path(temp) / "PickerHost.exe"
        subprocess.run([compiler, "/nologo", "/target:exe", "/optimize+", "/out:"+str(binary),
                        ROOT/"src/PickerHost.cs"], check=True)
        if binary.read_bytes()[:2] != b"MZ":
            raise RuntimeError("Missing launcher")
        os.replace(binary, destination)


if __name__ == "__main__":
    if sys.platform != "win32" or sys.version_info < (3, 11):
        raise SystemExit("Windows and Python 3.11+ required")
    build(ROOT/"src/PickerHost.exe")
    print("Compiled src/PickerHost.exe")
