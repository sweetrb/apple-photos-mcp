import { execFileSync } from "node:child_process";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

const reader = resolve("src/utils/photos_reader.py");
const firstUuid = "052EBBD4-6213-4D31-9442-F43F2ED202FE";
const secondUuid = "86C5C292-EE8B-4C63-9242-678658B0C0FF";
const python = `
import argparse
import json
import os
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

bridge = runpy.run_path(sys.argv[1])
scenario = sys.argv[2]
first_uuid, second_uuid = sys.argv[3:5]
cmd_export = bridge["cmd_export"]
batch_timeout = scenario in {"batch-timeout", "batch-timeout-cached"}

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    dest = root / "export"
    dest.mkdir()
    still = root / "local.jpeg"
    still.write_bytes(b"original still")
    target = dest / "IMG_0001.jpeg"
    if scenario == "collision":
        target.write_bytes(b"existing")
    first = SimpleNamespace(
        uuid=first_uuid, original_filename="IMG_0001.HEIC",
        shared=scenario not in {"modern-shared-album", "ordinary-live-photo"},
        live_photo=True, path=str(still), path_live_photo=None,
    )
    def ordinary_export(dest, **options):
        assert options["live_photo"] and not options["use_photos_export"]
        return [str(target)]

    first.export = ordinary_export
    if scenario in {"independent-deadlines", "both-fail"}:
        first.path = None
    elif scenario == "cached":
        first.path_live_photo = str(root / "local.mov")
    assets = {first.uuid: first}
    attempts = []
    if batch_timeout or scenario == "budget":
        second_still = root / "second.jpeg"
        second_still.write_bytes(b"second still")

        def cached_export(dest, **options):
            assert options["live_photo"] and not options["overwrite"]
            assert (Path(dest) / "IMG_0002.jpeg").exists()
            raise FileExistsError("the still already exists")

        assets[second_uuid] = SimpleNamespace(
            uuid=second_uuid, original_filename="IMG_0002.HEIC",
            shared=True, live_photo=True, path=None if scenario == "budget" else str(second_still),
            path_live_photo=None, export=cached_export,
        )

    clock = [0]

    def run(args, **kwargs):
        clock[0] += kwargs["timeout"] if scenario == "budget" else 0
        assert args[0:4] == ["/usr/bin/open", "-g", "-n", "-W"]
        work, uuid, component, network, limit = args[-5:]
        assert network == "network"
        if scenario == "budget":
            assert kwargs["timeout"] == 30 and float(limit) == 29
            attempts.append([uuid, component])
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        assert kwargs["timeout"] == 75 and float(limit) == 65
        assert component == "motion" or scenario in {"independent-deadlines", "both-fail"}
        assert uuid in assets
        attempts.append([uuid, component])
        dest_stage = Path(work)
        assert not dest_stage.is_relative_to(dest)
        if scenario in {"denied", "both-fail"}:
            response = {"status": "denied"}
        elif scenario == "independent-deadlines" and component == "still":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        elif batch_timeout and uuid == second_uuid and attempts.count([uuid, component]) == 1:
            (dest_stage / "motion.mov").write_bytes(b"partial data")
            if scenario == "batch-timeout":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            response = {"status": "timeout", "errors": {"request": "PhotoKit timed out"}}
        else:
            (dest_stage / "motion.mov").write_bytes(b"downloaded motion")
            response = {"status": "authorized", "files": {"motion": "motion.mov"}}
        (dest_stage / "result.json").write_text(json.dumps(response))
        return SimpleNamespace(returncode=0)

    def export(uuids):
        response = cmd_export(argparse.Namespace(
            library=None, uuid=uuids, dest=str(dest), live=True,
            raw=False, edited=False, overwrite=False,
        ))
        response["exported"] = sorted(Path(p).name for p in response["exported"])
        return response

    def snapshot():
        return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                for p in dest.iterdir()}

    library = root / ("other" if scenario == "other-library" else "system")
    def get_assets(uuid, **filters):
        if scenario == "budget":
            clock[0] = bridge["_PHOTOKIT_BATCH_SECONDS"] - 30
        return [assets[u] for u in uuid]

    db = SimpleNamespace(
        library_path=library, photos=get_assets,
        album_info_shared=[SimpleNamespace(photos=[first])] if scenario == "modern-shared-album" else [],
    )
    env = {
        "APPLE_PHOTOS_MCP_ENABLE_PHOTOKIT": "0" if scenario == "disabled" else "1",
        "FAKE_SYSTEM_LIBRARY": str(root / "system"),
    }
    with patch.dict(os.environ, env), patch.dict(cmd_export.__globals__, {
        "_open_db": lambda _: db,
        "_photokit_helper": lambda: root / "Helper.app",
        "_photokit_stage": tempfile.TemporaryDirectory,
        "monotonic": lambda: clock[0],
    }), patch("subprocess.run", side_effect=run):
        response = export(list(assets))
        if batch_timeout:
            before = snapshot()
            if scenario == "batch-timeout-cached":
                cached_motion = root / "second.mov"
                cached_motion.write_bytes(b"downloaded motion")
                assets[second_uuid].path_live_photo = str(cached_motion)
            retry = export([entry["uuid"] for entry in response["incomplete"]])
            after = snapshot()
            print(json.dumps({
                "batch": response,
                "filesAfterBatch": sorted(before),
                "retry": retry,
                "attempts": attempts,
                "existingFilesPreserved": all(after[name] == saved for name, saved in before.items()),
                "retriedMotion": (dest / "IMG_0002.mov").read_text()
                    if (dest / "IMG_0002.mov").exists() else None,
            }))
        else:
            print(json.dumps({
                "exported": response["exported"],
                "skippedCount": response["skippedCount"],
                "skipped": response["skipped"],
                "incomplete": response["incomplete"],
                "attempts": attempts,
                "still": target.read_text() if target.exists() else None,
            }))
`;

function run(scenario: string) {
  return JSON.parse(
    execFileSync("python3", ["-c", python, reader, scenario, firstUuid, secondUuid], {
      encoding: "utf8",
      env: { ...process.env, PYTHONPATH: resolve("test/fixtures/pyfakes") },
    })
  );
}

describe("Shared Album Live Photo export", () => {
  it("requests an uncached companion over PhotoKit and exports the local still", () => {
    expect(run("download")).toEqual({
      exported: ["IMG_0001.jpeg", "IMG_0001.mov"],
      skippedCount: 0,
      skipped: [],
      incomplete: [],
      attempts: [[firstUuid, "motion"]],
      still: "original still",
    });
  });

  it("uses Shared Album membership when the legacy shared flag is false", () => {
    expect(run("modern-shared-album")).toMatchObject({
      exported: ["IMG_0001.jpeg", "IMG_0001.mov"],
      skipped: [],
      incomplete: [],
      attempts: [[firstUuid, "motion"]],
    });
  });

  it("exports the missing motion file when a retry encounters an existing still", () => {
    expect(run("collision")).toMatchObject({
      exported: ["IMG_0001.mov"],
      skippedCount: 0,
      skipped: [],
      incomplete: [],
      still: "existing",
    });
  });

  it("reports a PhotoKit permission failure without dropping the local still", () => {
    expect(run("denied")).toMatchObject({
      exported: ["IMG_0001.jpeg"],
      skipped: [],
      incomplete: [
        { uuid: firstUuid, missing: expect.stringContaining("motion: PhotoKit access is denied") },
      ],
      still: "original still",
    });
  });

  it.each([
    [
      "batch-timeout",
      [
        [firstUuid, "motion"],
        [secondUuid, "motion"],
        [secondUuid, "motion"],
      ],
    ],
    [
      "batch-timeout-cached",
      [
        [firstUuid, "motion"],
        [secondUuid, "motion"],
      ],
    ],
  ])(
    "reports the exact timed-out component and supports a targeted retry (%s)",
    (scenario, attempts) => {
      expect(run(scenario)).toMatchObject({
        batch: {
          exported: ["IMG_0001.jpeg", "IMG_0001.mov", "IMG_0002.jpeg"],
          exportedCount: 3,
          skippedCount: 0,
          skipped: [],
          incomplete: [{ uuid: secondUuid, missing: "motion: PhotoKit timed out" }],
        },
        filesAfterBatch: ["IMG_0001.jpeg", "IMG_0001.mov", "IMG_0002.jpeg"],
        retry: {
          exported: ["IMG_0002.mov"],
          exportedCount: 1,
          skippedCount: 0,
          skipped: [],
          incomplete: [],
        },
        attempts,
        existingFilesPreserved: true,
        retriedMotion: "downloaded motion",
      });
    }
  );
  it("counts a photo with two failed resources as skipped and incomplete", () => {
    const result = run("both-fail");
    const reason = expect.stringMatching(
      /still: .*PhotoKit access is denied.*motion: .*PhotoKit access is denied/
    );
    expect(result).toMatchObject({
      exported: [],
      skippedCount: 1,
      skipped: [{ uuid: firstUuid, error: reason }],
      incomplete: [{ uuid: firstUuid, missing: reason }],
    });
  });

  it("caps the last fetch at the remaining batch budget and reports the remaining assets", () => {
    expect(run("budget")).toMatchObject({
      exported: ["IMG_0001.jpeg"],
      skippedCount: 1,
      skipped: [
        {
          uuid: secondUuid,
          error: "still: PhotoKit batch deadline reached; motion: PhotoKit batch deadline reached",
        },
      ],
      incomplete: [
        { uuid: firstUuid, missing: "motion: PhotoKit timed out" },
        {
          uuid: secondUuid,
          missing:
            "still: PhotoKit batch deadline reached; motion: PhotoKit batch deadline reached",
        },
      ],
      attempts: [[firstUuid, "motion"]],
    });
  });

  it("gives each missing resource its own deadline", () => {
    expect(run("independent-deadlines")).toMatchObject({
      exported: ["IMG_0001.mov"],
      incomplete: [{ uuid: firstUuid, missing: "still: PhotoKit timed out" }],
      attempts: [
        [firstUuid, "still"],
        [firstUuid, "motion"],
      ],
    });
  });

  it.each(["disabled", "other-library", "cached", "ordinary-live-photo"])(
    "keeps the normal export path without launching PhotoKit (%s)",
    (scenario) => {
      expect(run(scenario)).toMatchObject({
        exported: ["IMG_0001.jpeg"],
        attempts: [],
      });
    }
  );
});
