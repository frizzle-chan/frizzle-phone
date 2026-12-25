"""Pack davey as a wheel: make_wheel.py <wheel> <PKG-INFO> <path in wheel>=<file>..."""

import base64
import hashlib
import sys
import zipfile
from pathlib import Path

# What maturin puts in davey/__init__.py.
INIT = """\
from .davey import *

__doc__ = davey.__doc__
if hasattr(davey, "__all__"):
    __all__ = davey.__all__
"""

wheel, metadata = Path(sys.argv[1]), Path(sys.argv[2])
name, version, tag = wheel.stem.split("-", 2)
info = f"{name}-{version}.dist-info"

files = {
    f"{name}/__init__.py": INIT.encode(),
    f"{name}/py.typed": b"",
    f"{info}/METADATA": metadata.read_bytes(),
    f"{info}/WHEEL": (
        f"Wheel-Version: 1.0\nGenerator: Bazel\nRoot-Is-Purelib: false\nTag: {tag}\n"
    ).encode(),
}
for argument in sys.argv[3:]:
    target, _, source = argument.partition("=")
    files[target] = Path(source).read_bytes()

record = "".join(
    f"{target},sha256={digest.rstrip(b'=').decode()},{len(content)}\n"
    for target, content in files.items()
    for digest in [base64.urlsafe_b64encode(hashlib.sha256(content).digest())]
)
files[f"{info}/RECORD"] = f"{record}{info}/RECORD,,\n".encode()

with zipfile.ZipFile(wheel, "w") as archive:
    for target, content in files.items():
        # Zip files start in 1980: a fixed time, so builds are reproducible.
        entry = zipfile.ZipInfo(target, (1980, 1, 1, 0, 0, 0))
        entry.external_attr = 0o644 << 16
        entry.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(entry, content)
