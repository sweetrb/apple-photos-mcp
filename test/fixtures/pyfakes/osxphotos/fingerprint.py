"""Use file contents as deterministic fingerprints in the tiny test fixtures."""

from pathlib import Path


def fingerprint(path):
    return Path(path).read_text()
