import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { afterEach, beforeEach, expect, it } from "vitest";
import type { DuplicateGroupsResult } from "../types.js";

let dir: string;
beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "photos-files-"));
});
afterEach(() => rmSync(dir, { recursive: true, force: true }));

function file(name: string, contents: string) {
  const path = join(dir, name);
  writeFileSync(path, contents);
  return path;
}

function runReader<T>(photos: Record<string, unknown>, ...args: string[]): T {
  const state = file("state.json", JSON.stringify({ photos }));
  const output = execFileSync(
    "python3",
    [resolve(__dirname, "../utils/photos_reader.py"), ...args],
    {
      encoding: "utf8",
      env: {
        ...process.env,
        PYTHONPATH: resolve(__dirname, "../../test/fixtures/pyfakes"),
        FAKE_PHOTOSCRIPT_STATE: state,
        APPLE_PHOTOS_MCP_FAKE_AE_STATUS: "0",
      },
    }
  );
  return JSON.parse(output);
}

it("matches iCloud originals across dates and dimensions but not equal metadata alone", () => {
  const first = { date: "2021-01-01", width: 640, resources: [[0, 0, 1, "same", 0]] };
  const result = runReader<DuplicateGroupsResult>(
    {
      A: first,
      B: { ...first, date: "2024-01-01", width: 480 },
      C: { ...first, resources: [[0, 0, 1, "different", 0]] },
      D: { resources: [[0, 0, 1, "same", 1]] },
      E: {
        resources: [
          [0, 0, 1, "same", 0],
          [0, 0, 1, "conflict", 0],
        ],
      },
    },
    "find-duplicates"
  );
  expect(result).toMatchObject({
    groupCount: 1,
    unverifiedCount: 2,
    groups: [{ uuids: ["B", "A"] }],
  });
});

it("compares full edited, Live Photo and RAW resources rather than previews", () => {
  const resources = [
    [0, 0, 1, "still", 0],
    [0, 2, 2, "edit", 0],
    [3, 0, 18, "movie", 0],
    [3, 2, 19, "edited movie", 0],
  ];
  const live = { live: null, edited: null, resources };
  const raw = { fingerprint: "still", raw: null, resources: [[4, 0, 17, "raw", 0]] };
  const result = runReader<DuplicateGroupsResult>(
    {
      A: live,
      B: { ...live, resources: [...resources, [0, 0, 5, "preview", 0]] },
      C: { ...live, resources: [...resources.slice(0, 3), [3, 2, 19, "other", 0]] },
      D: { ...live, resources: resources.slice(0, 3) },
      E: raw,
      F: { ...raw, resources: [[4, 0, 17, "other raw", 0]] },
      G: {
        ...live,
        resources: [
          ...resources.slice(0, 1),
          [0, 2, 2, "different edit", 0],
          ...resources.slice(2),
        ],
      },
    },
    "find-duplicates"
  );
  expect(result).toMatchObject({
    groupCount: 1,
    unverifiedCount: 1,
    groups: [{ uuids: ["A", "B"] }],
  });
});

it("uses the video edit, not its still preview, and keeps totals before limiting", () => {
  const movie = (edit: string, date: string) => ({
    ismovie: true,
    edited: null,
    date,
    resources: [
      [1, 0, 1, "original", 0],
      [0, 2, 2, "poster", 0],
      [1, 2, 16, edit, 0],
    ],
  });
  const result = runReader<DuplicateGroupsResult>(
    {
      A: movie("first cut", "2020-01-01"),
      B: movie("first cut", "2021-01-01"),
      C: movie("second cut", "2022-01-01"),
      D: movie("second cut", "2023-01-01"),
    },
    "find-duplicates",
    "--limit=1"
  );
  expect(result).toMatchObject({
    groupCount: 2,
    returned: 1,
    unverifiedCount: 0,
    groups: [{ uuids: ["D", "C"] }],
  });
});

it("matches local fallback against stored fingerprints and includes unseen burst frames once", () => {
  const frame = { fingerprint: "same" };
  const result = runReader<DuplicateGroupsResult>(
    {
      A: {
        path: file("a.jpg", "same"),
        siblings: { B: frame, C: { ...frame, hidden: true }, D: frame },
      },
      D: frame,
    },
    "find-duplicates"
  );
  expect(result).toMatchObject({
    groupCount: 1,
    unverifiedCount: 0,
    groups: [{ uuids: ["A", "B", "D"] }],
  });
});

it("falls back to local contents without including hidden or deleted copies", () => {
  const path = file("a.jpg", "same");
  const result = runReader<DuplicateGroupsResult>(
    {
      A: { path },
      B: { path: file("b.jpg", "same") },
      C: { path: file("c.jpg", "else") },
      D: { path, hidden: true },
      E: { path, intrash: true },
      F: { path: null },
      G: { path: join(dir, "missing") },
      H: { path: null, hidden: true },
    },
    "find-duplicates"
  );
  expect(result).toMatchObject({
    groupCount: 1,
    unverifiedCount: 2,
    groups: [{ count: 2, uuids: ["A", "B"] }],
  });
});

it("includes mixed and hidden-only iCloud pairs on request, never Recently Deleted copies", () => {
  const mixed = { resources: [[0, 0, 1, "first", 0]] };
  const hidden = { resources: [[0, 0, 1, "second", 0]], hidden: true };
  const photos = {
    A: mixed,
    B: { ...mixed, hidden: true },
    C: hidden,
    D: hidden,
    E: { ...mixed, intrash: true },
    F: { ...hidden, intrash: true },
    G: { hidden: true },
  };
  expect(runReader(photos, "find-duplicates")).toMatchObject({
    groupCount: 0,
    unverifiedCount: 0,
  });
  expect(runReader(photos, "find-duplicates", "--include-hidden")).toMatchObject({
    groupCount: 2,
    unverifiedCount: 1,
    groups: [
      { uuids: ["A", "B"], photos: [{ hidden: false }, { hidden: true }] },
      { uuids: ["C", "D"], photos: [{ hidden: true }, { hidden: true }] },
    ],
  });
});

it("does not match a hidden sibling by default, a different edit, or different companion media", () => {
  const path = file("original", "same");
  const one = file("one", "one");
  const two = file("two", "two");
  const result = runReader<DuplicateGroupsResult>(
    {
      A: { path },
      B: { path, hidden: true },
      C: { path, edited: one },
      D: { path, edited: two },
      E: { path, live: one },
      F: { path, live: two },
      G: { path, raw: one },
      H: { path, raw: null },
    },
    "find-duplicates"
  );
  expect(result).toEqual({ groupCount: 0, returned: 0, groups: [], unverifiedCount: 1 });
});
