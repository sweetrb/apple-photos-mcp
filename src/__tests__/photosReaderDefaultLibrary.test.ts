import { execFileSync } from "node:child_process";
import { mkdtempSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { afterEach, beforeEach, expect, it } from "vitest";

let dir: string;
beforeEach(() => {
  dir = realpathSync(mkdtempSync(join(tmpdir(), "photos-default-")));
});
afterEach(() => rmSync(dir, { recursive: true, force: true }));

function libraryInfo(extra: Record<string, string>) {
  const state = join(dir, "state.json");
  writeFileSync(state, JSON.stringify({ photos: { A: {} } }));
  const env = {
    ...process.env,
    PYTHONPATH: resolve(__dirname, "../../test/fixtures/pyfakes"),
    FAKE_PHOTOSCRIPT_STATE: state,
    FAKE_DEFAULT_LIBRARY_UNREADABLE: "1",
    ...extra,
  };
  try {
    return execFileSync("python3", [resolve(__dirname, "../utils/photos_reader.py"), "health"], {
      encoding: "utf8",
      env,
    });
  } catch (error) {
    return String((error as { stdout: string }).stdout);
  }
}

it("falls back to the system library when default discovery fails", () => {
  const result = JSON.parse(libraryInfo({ FAKE_SYSTEM_LIBRARY: dir }));
  expect(result).toMatchObject({ ok: true, photoCount: 1 });
});

it("reports the discovery error when there is no system library either", () => {
  const result = JSON.parse(libraryInfo({ FAKE_SYSTEM_LIBRARY: "" }));
  expect(result.error).toContain("Could not get path to photo library database");
});
