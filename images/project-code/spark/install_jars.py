"""Download the jars jars.txt pins into a directory, refusing any whose SHA-256 differs. Standard library only."""

import hashlib
import sys
import urllib.request
from pathlib import Path


def main(pins: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for line in pins.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        digest, url = line.split()
        with urllib.request.urlopen(url, timeout=300) as response:
            body = response.read()
        actual = hashlib.sha256(body).hexdigest()
        if actual != digest:
            raise SystemExit(f"{url}: SHA-256 {actual}, expected {digest}")
        (destination / url.rsplit("/", 1)[1]).write_bytes(body)
        print(f"Installed {url.rsplit('/', 1)[1]}")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
