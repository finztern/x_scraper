#!/usr/bin/env python3
"""Image build step: download a pinned sing-box release, verify its sha256, install to /usr/local/bin."""
from __future__ import annotations

import hashlib
import io
import os
import sys
import tarfile
import urllib.request

# (version, arch) -> sha256 of the official glibc release tarball
SHA256 = {
    ("1.14.10", "amd64"): "d3d8e6ae8dc5051e69266dbd07e8109e14ef9b612ae73542dfbfe10d65577e91",
    ("1.14.10", "arm64"): "2a169072eb9a7e20f160ca6bc2d41f0ccb9aa5a3430bf2bc1abd8933921f5ab2",
}


def main(version: str, arch: str) -> None:
    expected = SHA256.get((version, arch))
    if not expected:
        raise SystemExit(f"no pinned sha256 for sing-box {version} {arch}")
    name = f"sing-box-{version}-linux-{arch}-glibc"
    url = f"https://github.com/SagerNet/sing-box/releases/download/v{version}/{name}.tar.gz"
    with urllib.request.urlopen(url, timeout=300) as resp:
        blob = resp.read()
    actual = hashlib.sha256(blob).hexdigest()
    if actual != expected:
        raise SystemExit(f"sha256 mismatch for {name}: {actual}")
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        binary = tar.extractfile(f"{name}/sing-box").read()
    with open("/usr/local/bin/sing-box", "wb") as fh:
        fh.write(binary)
    os.chmod("/usr/local/bin/sing-box", 0o755)


if __name__ == "__main__":
    main(*sys.argv[1:3])
