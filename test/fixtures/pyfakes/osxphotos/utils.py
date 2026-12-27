"""Fake of the osxphotos.utils helpers the reader imports."""

import os


def get_system_library_path():
    return os.environ.get("FAKE_SYSTEM_LIBRARY") or None
