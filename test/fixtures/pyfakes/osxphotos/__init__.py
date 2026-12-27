"""Fake osxphotos for the hermetic sidecar tests.

Historically just enough for photos_reader.py to import (the write commands
never touch the read path). get-selected-photos additionally projects the GUI
selection through PhotosDB.photos(), so PhotosDB now constructs against the
same FAKE_PHOTOSCRIPT_STATE JSON the fake photoscript uses and serves minimal
PhotoInfo objects carrying exactly the attributes _photo_summary reads. With
no state file configured, construction still refuses (preserving the original
"reads are unavailable" contract for pure write tests).
"""

import json
import os
import sqlite3
import time
from datetime import datetime

__version__ = "0.0.0-fake"


class _FakePhotoInfo:
    def __init__(self, uuid, rec):
        raw_date = rec.get("date")
        self.uuid = uuid
        self.original_filename = rec.get("filename", f"{uuid}.jpg")
        self.date = datetime.fromisoformat(raw_date) if raw_date else None
        self.title = rec.get("title") or None
        self.favorite = bool(rec.get("favorite", False))
        self.hidden = bool(rec.get("hidden", False))
        self.ismissing = bool(rec.get("ismissing", False))
        self.intrash = rec.get("intrash", False)
        self.fingerprint = rec.get("fingerprint")
        self.burst = bool(rec.get("siblings"))
        self.burst_photos = [
            _FakePhotoInfo(u, other) for u, other in rec.get("siblings", {}).items()
        ]
        self.path = rec.get("path")
        self.original_filesize = rec.get("size")
        self.hasadjustments = "edited" in rec
        self.path_edited = rec.get("edited")
        self.live_photo = "live" in rec
        self.path_live_photo = rec.get("live")
        self.path_edited_live_photo = rec.get("editedLive")
        self.has_raw = "raw" in rec
        self.path_raw = rec.get("raw")
        self.isphoto = bool(rec.get("isphoto", True))
        self.ismovie = bool(rec.get("ismovie", False))
        self.width = rec.get("width")
        self.height = rec.get("height")
        self.albums = list(rec.get("albums", []))
        self.keywords = list(rec.get("keywords", []))
        self.persons = list(rec.get("persons", []))


class PhotosDB:
    def __init__(self, dbfile=None):
        state_path = os.environ.get("FAKE_PHOTOSCRIPT_STATE")
        if not state_path:
            raise RuntimeError("fake osxphotos: reads are unavailable in this test harness")
        # An unreadable "last opened library" plist breaks default discovery.
        if dbfile is None and os.environ.get("FAKE_DEFAULT_LIBRARY_UNREADABLE"):
            raise FileNotFoundError("Could not get path to photo library database")
        # Simulated parse cost. The PhotosDB cache exists to amortize exactly
        # this, so the cache tests need it to be observably non-zero.
        delay = os.environ.get("FAKE_PHOTOSDB_PARSE_DELAY_S")
        if delay:
            time.sleep(float(delay))
        with open(state_path) as f:
            self._photos = json.load(f).get("photos", {})
        # _open_db only caches when it can stat <library_path>/database/
        # Photos.sqlite, so a fake library path is what makes the cache
        # reachable from tests. Unset (the default) keeps the historical
        # "uncacheable" behavior every other fixture relies on.
        self.library_path = os.environ.get("FAKE_PHOTOS_LIBRARY_PATH") or None
        # Minimal stat surface so library-info — the cheapest command that
        # goes through _open_db, and so the natural probe for cache tests —
        # can run against the fake.
        self.dbfile = dbfile
        self.db_version = "0-fake"
        self.photos_version = "0-fake"
        self.albums = []
        self.folders = []
        self.keywords = []
        self.persons = []

    def execute(self, sql):
        # Exercise the actual resource query, including the asset join and
        # handling of older catalogs without a resource table.
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE ZASSET (Z_PK, ZUUID)")
        if any("resources" in rec for rec in self._photos.values()):
            db.execute("""CREATE TABLE ZINTERNALRESOURCE
                (ZASSET, ZRESOURCETYPE, ZVERSION, ZDATASTORESUBTYPE, ZFINGERPRINT, ZTRASHEDSTATE)""")
            for pk, (uuid, rec) in enumerate(self._photos.items()):
                db.execute("INSERT INTO ZASSET VALUES (?,?)", (pk, uuid))
                for resource in rec.get("resources", []):
                    db.execute("INSERT INTO ZINTERNALRESOURCE VALUES (?,?,?,?,?,?)", (pk, *resource))
        return db.execute(sql)

    def photos(self, uuid=None, intrash=False):
        if intrash:
            return []
        uuids = uuid if uuid is not None else list(self._photos)
        # A photo record can opt out of the "library index" with
        # inLibraryIndex: false — simulating a just-imported item Photos.app
        # knows but hasn't checkpointed to Photos.sqlite yet.
        return [
            _FakePhotoInfo(u, self._photos[u])
            for u in uuids
            if u in self._photos and self._photos[u].get("inLibraryIndex", True)
        ]


class QueryOptions:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
