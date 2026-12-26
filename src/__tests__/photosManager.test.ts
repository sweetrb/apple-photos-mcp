import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../utils/python.js", () => ({
  runPhotosReader: vi.fn(),
  checkDependencies: vi.fn(),
  sidecarBusy: vi.fn(() => false),
  isVenvReady: vi.fn(() => true),
}));

// node:fs is mocked so the metadata cache's mtime stat and the export-dest
// symlink resolution are deterministic (no dependence on the machine's real
// Photos library or /tmp contents). Defaults set in beforeEach: statSync
// throws (=> caching disabled), existsSync true + realpathSync identity
// (=> resolveExportDest is a pure normalization).
vi.mock("node:fs", () => ({
  statSync: vi.fn(),
  existsSync: vi.fn(),
  realpathSync: vi.fn(),
}));

import { statSync, existsSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { PhotosManager } from "../services/photosManager.js";
import { runPhotosReader, checkDependencies, sidecarBusy, isVenvReady } from "../utils/python.js";

const runMock = vi.mocked(runPhotosReader);
const checkMock = vi.mocked(checkDependencies);
const busyMock = vi.mocked(sidecarBusy);
const venvReadyMock = vi.mocked(isVenvReady);
const statMock = vi.mocked(statSync);
const existsMock = vi.mocked(existsSync);
const realpathMock = vi.mocked(realpathSync);

describe("PhotosManager", () => {
  let manager: PhotosManager;

  beforeEach(() => {
    manager = new PhotosManager();
    runMock.mockReset();
    checkMock.mockReset();
    busyMock.mockReset();
    busyMock.mockReturnValue(false);
    venvReadyMock.mockReset();
    venvReadyMock.mockReturnValue(true);
    statMock.mockReset();
    statMock.mockImplementation(() => {
      throw new Error("ENOENT: no such file");
    });
    existsMock.mockReset();
    existsMock.mockReturnValue(true);
    realpathMock.mockReset();
    realpathMock.mockImplementation(((p: unknown) => String(p)) as typeof realpathSync);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  describe("healthCheck", () => {
    it("surfaces a missing-dep failure from the health command itself (no separate probe)", async () => {
      // The sidecar layer classifies missing deps and attaches the setup hint;
      // healthCheck just relays it. No upfront checkDependencies spawn.
      runMock.mockResolvedValue({ error: "osxphotos not installed. Install it with: ..." });
      const result = await manager.healthCheck();
      expect(result.ok).toBe(false);
      expect(result.message).toContain("osxphotos not installed");
      expect(checkMock).not.toHaveBeenCalled();
    });

    it("returns success summary when osxphotos works", async () => {
      runMock.mockResolvedValue({
        data: {
          ok: true,
          osxphotosVersion: "0.69.0",
          libraryPath: "/Library.photoslibrary",
          photoCount: 1234,
        },
      });
      const result = await manager.healthCheck();
      expect(result.ok).toBe(true);
      expect(result.message).toContain("0.69.0");
      expect(result.message).toContain("1234");
    });

    it("optimistic-first (PERF-6): a healthy call never spawns the import probe", async () => {
      runMock.mockResolvedValue({
        data: { ok: true, osxphotosVersion: "0.69.0", libraryPath: "/L", photoCount: 1 },
      });
      await manager.healthCheck();
      expect(checkMock).not.toHaveBeenCalled();
      expect(runMock).toHaveBeenCalledTimes(1);
      expect(runMock.mock.calls[0][0]).toBe("health");
    });

    it("answers immediately from the pure-TS liveness path while a sidecar operation is in flight", async () => {
      busyMock.mockReturnValue(true);
      venvReadyMock.mockReturnValue(true);

      const result = await manager.healthCheck();

      expect(result.ok).toBe(true);
      expect(result.message).toMatch(/in flight/i);
      expect(result.message).toContain("venv ready");
      // The fast path must not spawn anything: no dependency probe, no sidecar.
      expect(checkMock).not.toHaveBeenCalled();
      expect(runMock).not.toHaveBeenCalled();
    });

    it("reports unverified deps on the liveness path when the venv isn't ready", async () => {
      busyMock.mockReturnValue(true);
      venvReadyMock.mockReturnValue(false);

      const result = await manager.healthCheck();

      expect(result.ok).toBe(true);
      expect(result.message).toContain("not verified");
    });

    it("resolves while a slow sidecar call is still pending (responsiveness contract)", async () => {
      // Simulate the real gate: a slow query marks the sidecar busy until it
      // resolves. The health-check issued mid-flight must resolve FIRST.
      let releaseQuery!: (v: { data: unknown }) => void;
      const slow = new Promise<{ data: unknown }>((r) => {
        releaseQuery = r;
      });
      let busy = false;
      busyMock.mockImplementation(() => busy);
      runMock.mockImplementation(() => {
        busy = true;
        return slow as never;
      });

      const order: string[] = [];
      const queryPromise = manager.query({ favorite: true }).then((r) => {
        order.push("query");
        return r;
      });
      const healthResult = await manager.healthCheck().then((r) => {
        order.push("health");
        return r;
      });

      // Health-check answered while the query was still pending.
      expect(order).toEqual(["health"]);
      expect(healthResult.ok).toBe(true);
      expect(healthResult.message).toMatch(/in flight/i);

      releaseQuery({ data: { count: 0, returned: 0, photos: [] } });
      busy = false;
      await queryPromise;
      expect(order).toEqual(["health", "query"]);
    });
  });

  describe("query", () => {
    it("translates filters to CLI flags", async () => {
      runMock.mockResolvedValue({ data: { count: 0, photos: [] } });
      await manager.query({
        album: ["Vacation", "Family"],
        keyword: ["sunset"],
        favorite: true,
        fromDate: "2025-01-01",
        limit: 50,
      });
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual([
        "--album=Vacation",
        "--album=Family",
        "--keyword=sunset",
        "--from-date=2025-01-01",
        "--favorite",
        "--limit=50",
      ]);
    });

    it("includes --library when provided", async () => {
      runMock.mockResolvedValue({ data: { count: 0, photos: [] } });
      await manager.query({}, "/tmp/Other.photoslibrary");
      const [, args] = runMock.mock.calls[0];
      expect(args.slice(0, 1)).toEqual(["--library=/tmp/Other.photoslibrary"]);
    });

    it("rejects when the python script returns an error", async () => {
      runMock.mockResolvedValue({ error: "library locked" });
      await expect(manager.query({})).rejects.toThrow("library locked");
    });

    it("passes leading-dash filter values safely via the joined --flag=value form", async () => {
      // argparse would reject ["--keyword", "-summer"] with "expected one
      // argument"; the joined form survives values that start with a dash.
      runMock.mockResolvedValue({ data: { count: 0, returned: 0, photos: [] } });
      await manager.query({ keyword: ["-summer"], title: "-2020" });
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual(["--keyword=-summer", "--title=-2020"]);
    });

    it("forwards date filters in ISO 8601 form", async () => {
      runMock.mockResolvedValue({ data: { count: 0, photos: [] } });
      await manager.query({ fromDate: "2025-01-01", toDate: "2025-12-31T23:59:59" });
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual(["--from-date=2025-01-01", "--to-date=2025-12-31T23:59:59"]);
    });

    it("forwards mutually-exclusive media type flags", async () => {
      runMock.mockResolvedValue({ data: { count: 0, photos: [] } });
      await manager.query({ movies: true });
      expect(runMock.mock.calls[0][1]).toEqual(["--movies"]);

      runMock.mockClear();
      await manager.query({ photos: true });
      expect(runMock.mock.calls[0][1]).toEqual(["--photos"]);
    });

    it("translates the expanded 1.5.0 filters to CLI flags in sidecar argv order", async () => {
      runMock.mockResolvedValue({ data: { count: 0, returned: 0, photos: [] } });
      await manager.query({
        label: ["Dog"],
        folder: ["Trips"],
        place: ["Chicago"],
        year: [2024, 2025],
        addedAfter: "2026-06-01",
        addedBefore: "2026-07-01",
        addedInLast: "7d",
        minSize: 1024,
        maxSize: 5_000_000,
        noKeyword: true,
        burst: true,
        screenshot: true,
        screenRecording: true,
        selfie: true,
        panorama: true,
        live: true,
        portrait: true,
        timelapse: true,
        slowMo: true,
        newestFirst: true,
        limit: 10,
      });
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual([
        "--label=Dog",
        "--folder=Trips",
        "--place=Chicago",
        "--year=2024",
        "--year=2025",
        "--added-after=2026-06-01",
        "--added-before=2026-07-01",
        "--added-in-last=7d",
        "--min-size=1024",
        "--max-size=5000000",
        "--no-keyword",
        "--burst",
        "--screenshot",
        "--screen-recording",
        "--selfie",
        "--panorama",
        "--live",
        "--portrait",
        "--time-lapse",
        "--slow-mo",
        "--newest-first",
        "--limit=10",
      ]);
    });

    it("maps the hasLocation tri-state to --has-location / --no-location / no flag", async () => {
      runMock.mockResolvedValue({ data: { count: 0, returned: 0, photos: [] } });
      await manager.query({ hasLocation: true });
      expect(runMock.mock.calls[0][1]).toEqual(["--has-location"]);

      runMock.mockClear();
      await manager.query({ hasLocation: false });
      expect(runMock.mock.calls[0][1]).toEqual(["--no-location"]);

      runMock.mockClear();
      await manager.query({});
      expect(runMock.mock.calls[0][1]).toEqual([]);
    });

    it("treats video as a pure alias of movies (never a duplicate --movies token)", async () => {
      runMock.mockResolvedValue({ data: { count: 0, returned: 0, photos: [] } });
      await manager.query({ video: true });
      expect(runMock.mock.calls[0][1]).toEqual(["--movies"]);

      runMock.mockClear();
      await manager.query({ video: true, movies: true });
      expect(runMock.mock.calls[0][1]).toEqual(["--movies"]);
    });

    it("translates the 2.1.0 post-filters (near, minScore, detectedText) to CLI flags", async () => {
      runMock.mockResolvedValue({ data: { count: 0, returned: 0, photos: [] } });
      await manager.query({
        near: "46.5, -87.4, 5",
        minScore: 0.7,
        detectedText: "receipt",
        limit: 10,
      });
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual([
        "--near=46.5,-87.4,5", // canonicalized (whitespace stripped)
        "--min-score=0.7",
        "--detected-text=receipt",
        "--limit=10",
      ]);
    });

    it("rejects malformed and out-of-range near filters before spawning", async () => {
      for (const near of [
        "46.5,-87.4", // two parts
        "a,b,c", // not numbers
        "95,-87.4,5", // latitude out of range
        "46.5,-190,5", // longitude out of range
        "46.5,-87.4,0", // zero radius
        "46.5,-87.4,-5", // negative radius
      ]) {
        await expect(manager.query({ near })).rejects.toThrow(/near/i);
      }
      expect(runMock).not.toHaveBeenCalled();
    });
  });

  describe("getPhotos (batch)", () => {
    it("rejects an empty uuid list before invoking python", async () => {
      await expect(manager.getPhotos([])).rejects.toThrow(/at least one uuid/i);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("fetches N uuids in ONE sidecar call and returns the batch result verbatim", async () => {
      const data = {
        count: 2,
        photos: [{ uuid: "AAAA-1111" }, { uuid: "BBBB-2222" }],
        notFound: ["CCCC-3333"],
      };
      runMock.mockResolvedValue({ data });
      const result = await manager.getPhotos(["AAAA-1111", "BBBB-2222", "CCCC-3333"]);
      expect(runMock).toHaveBeenCalledTimes(1);
      const [command, args] = runMock.mock.calls[0];
      expect(command).toBe("get-photos");
      expect(args).toEqual(["--uuid=AAAA-1111", "--uuid=BBBB-2222", "--uuid=CCCC-3333"]);
      expect(result).toEqual(data);
    });

    it("includes --library before the uuid flags when provided", async () => {
      runMock.mockResolvedValue({ data: { count: 0, photos: [], notFound: [] } });
      await manager.getPhotos(["AAAA-1111"], "/tmp/Other.photoslibrary");
      expect(runMock.mock.calls[0][1]).toEqual([
        "--library=/tmp/Other.photoslibrary",
        "--uuid=AAAA-1111",
      ]);
    });
  });

  describe("getThumbnail", () => {
    const thumb = {
      uuid: "AAAA-1111",
      path: "/derivatives/x.jpeg",
      width: 360,
      height: 480,
      mimeType: "image/jpeg",
      byteSize: 3,
      isDerivative: true,
      base64: "aGVsbG8=",
    };

    it("forwards the uuid and --min-size and returns the thumbnail", async () => {
      runMock.mockResolvedValue({ data: thumb });
      const result = await manager.getThumbnail("AAAA-1111", 720);
      const [command, args] = runMock.mock.calls[0];
      expect(command).toBe("get-thumbnail");
      expect(args).toEqual(["--uuid=AAAA-1111", "--min-size=720"]);
      expect(result).toEqual(thumb);
    });

    it("omits --min-size when not given (sidecar default applies)", async () => {
      runMock.mockResolvedValue({ data: thumb });
      await manager.getThumbnail("AAAA-1111");
      expect(runMock.mock.calls[0][1]).toEqual(["--uuid=AAAA-1111"]);
    });

    it("rejects when the sidecar returns a payload with no image data", async () => {
      runMock.mockResolvedValue({ data: { uuid: "AAAA-1111" } });
      await expect(manager.getThumbnail("AAAA-1111")).rejects.toThrow(/no image data/i);
    });
  });

  describe("findDuplicates", () => {
    it("passes --limit and a 5-minute sidecar timeout", async () => {
      runMock.mockResolvedValue({
        data: { groupCount: 0, unverifiedCount: 0, returned: 0, groups: [] },
      });
      await manager.findDuplicates(50);
      const [command, args, timeout] = runMock.mock.calls[0];
      expect(command).toBe("find-duplicates");
      expect(args).toEqual(["--limit=50"]);
      expect(timeout).toBe(5 * 60 * 1000);
    });

    it("passes no args by default and returns groups verbatim", async () => {
      const data = {
        groupCount: 1,
        unverifiedCount: 2,
        returned: 1,
        groups: [{ uuids: ["AAAA-1111", "BBBB-2222"], count: 2, photos: [] }],
      };
      runMock.mockResolvedValue({ data });
      const result = await manager.findDuplicates();
      expect(runMock.mock.calls[0][1]).toEqual([]);
      expect(result).toEqual(data);
    });
  });

  describe("exportPhotos", () => {
    it("rejects empty uuid list before invoking python", async () => {
      await expect(manager.exportPhotos([], "/tmp")).rejects.toThrow(/at least one uuid/i);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("forwards each uuid as a repeated --uuid flag", async () => {
      runMock.mockResolvedValue({
        data: {
          destination: "/tmp/out",
          exportedCount: 2,
          skippedCount: 0,
          exported: ["a.jpg", "b.jpg"],
          skipped: [],
        },
      });
      await manager.exportPhotos(["A", "B"], "/tmp/out", { edited: true });
      const [, args] = runMock.mock.calls[0];
      expect(args.filter((a) => a.startsWith("--uuid="))).toHaveLength(2);
      expect(args).toContain("--uuid=A");
      expect(args).toContain("--uuid=B");
      expect(args).toContain("--edited");
    });

    it("returns the skipped list when the python sidecar reports missing photos", async () => {
      runMock.mockResolvedValue({
        data: {
          destination: "/tmp/out",
          exportedCount: 1,
          skippedCount: 1,
          exported: ["a.jpg"],
          skipped: [{ uuid: "MISSING-UUID", error: "original not downloaded from iCloud" }],
        },
      });
      const result = await manager.exportPhotos(["A", "MISSING-UUID"], "/tmp/out");
      expect(result.exportedCount).toBe(1);
      expect(result.skippedCount).toBe(1);
      expect(result.skipped[0]).toEqual({
        uuid: "MISSING-UUID",
        error: "original not downloaded from iCloud",
      });
    });

    it("uses a 30-minute subprocess timeout to allow on-demand iCloud downloads", async () => {
      runMock.mockResolvedValue({
        data: {
          destination: "/tmp/out",
          exportedCount: 1,
          skippedCount: 0,
          exported: ["a.jpg"],
          skipped: [],
        },
      });
      await manager.exportPhotos(["A"], "/tmp/out");
      const [, , timeout] = runMock.mock.calls[0];
      expect(timeout).toBe(30 * 60 * 1000);
    });
  });

  describe("listKeywords", () => {
    it("passes --limit when supplied", async () => {
      runMock.mockResolvedValue({ data: { count: 0, keywords: [] } });
      await manager.listKeywords(20);
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual(["--limit=20"]);
    });
  });

  describe("getLibraryInfo", () => {
    it("returns the library info data and passes no library args by default", async () => {
      const info = { photoCount: 100, movieCount: 5, albumCount: 3 };
      runMock.mockResolvedValue({ data: info });
      const result = await manager.getLibraryInfo();
      expect(result).toBe(info);
      const [command, args] = runMock.mock.calls[0];
      expect(command).toBe("library-info");
      expect(args).toEqual([]);
    });

    it("passes --library when a library path is given", async () => {
      runMock.mockResolvedValue({ data: { photoCount: 0 } });
      await manager.getLibraryInfo("/tmp/Other.photoslibrary");
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual(["--library=/tmp/Other.photoslibrary"]);
    });
  });

  describe("getPhoto", () => {
    it("returns the inner photo object and forwards the uuid", async () => {
      const photo = { uuid: "ABC-123", filename: "a.jpg" };
      runMock.mockResolvedValue({ data: { photo } });
      const result = await manager.getPhoto("ABC-123");
      expect(result).toBe(photo);
      const [command, args] = runMock.mock.calls[0];
      expect(command).toBe("get-photo");
      expect(args).toEqual(["--uuid=ABC-123"]);
    });

    it("includes --library before the uuid flag when provided", async () => {
      runMock.mockResolvedValue({ data: { photo: { uuid: "X" } } });
      await manager.getPhoto("X", "/tmp/Other.photoslibrary");
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual(["--library=/tmp/Other.photoslibrary", "--uuid=X"]);
    });

    it("passes --burst-photos only when burst expansion is requested", async () => {
      runMock.mockResolvedValue({ data: { photo: { uuid: "X" } } });
      await manager.getPhoto("X", undefined, true);
      expect(runMock.mock.calls[0][1]).toEqual(["--uuid=X", "--burst-photos"]);

      runMock.mockClear();
      await manager.getPhoto("X");
      expect(runMock.mock.calls[0][1]).toEqual(["--uuid=X"]);
    });
  });

  describe("getSelectedPhotos", () => {
    it("runs the get-selected-photos command with no args and a 2-minute timeout", async () => {
      const data = { count: 1, photos: [{ uuid: "SEL1" }], notFound: [] };
      runMock.mockResolvedValue({ data });
      const result = await manager.getSelectedPhotos();
      const [command, args, timeout] = runMock.mock.calls[0];
      expect(command).toBe("get-selected-photos");
      expect(args).toEqual([]);
      expect(timeout).toBe(2 * 60 * 1000);
      expect(result).toEqual(data);
    });

    it("surfaces the sidecar's no-selection error verbatim", async () => {
      runMock.mockResolvedValue({ error: "No photos are selected in Photos.app." });
      await expect(manager.getSelectedPhotos()).rejects.toThrow(/No photos are selected/);
    });
  });

  describe("listAlbums", () => {
    it("returns count and albums and passes no args by default", async () => {
      const data = { count: 2, albums: [{ title: "Vacation" }, { title: "Family" }] };
      runMock.mockResolvedValue({ data });
      const result = await manager.listAlbums();
      expect(result).toBe(data);
      const [command, args] = runMock.mock.calls[0];
      expect(command).toBe("list-albums");
      expect(args).toEqual([]);
    });

    it("passes --library when provided", async () => {
      runMock.mockResolvedValue({ data: { count: 0, albums: [] } });
      await manager.listAlbums("/tmp/Other.photoslibrary");
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual(["--library=/tmp/Other.photoslibrary"]);
    });
  });

  describe("listFolders", () => {
    it("returns count and folders and passes no args by default", async () => {
      const data = { count: 1, folders: [{ title: "Trips" }] };
      runMock.mockResolvedValue({ data });
      const result = await manager.listFolders();
      expect(result).toBe(data);
      const [command, args] = runMock.mock.calls[0];
      expect(command).toBe("list-folders");
      expect(args).toEqual([]);
    });

    it("passes --library when provided", async () => {
      runMock.mockResolvedValue({ data: { count: 0, folders: [] } });
      await manager.listFolders("/tmp/Other.photoslibrary");
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual(["--library=/tmp/Other.photoslibrary"]);
    });
  });

  describe("listPersons", () => {
    it("returns count and persons and passes no args without a limit", async () => {
      const data = { count: 1, persons: [{ name: "Alice", count: 9 }] };
      runMock.mockResolvedValue({ data });
      const result = await manager.listPersons();
      expect(result).toBe(data);
      const [command, args] = runMock.mock.calls[0];
      expect(command).toBe("list-persons");
      expect(args).toEqual([]);
    });

    it("appends --limit when supplied", async () => {
      runMock.mockResolvedValue({ data: { count: 0, persons: [] } });
      await manager.listPersons(15);
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual(["--limit=15"]);
    });

    it("combines --library and --limit when both are given", async () => {
      runMock.mockResolvedValue({ data: { count: 0, persons: [] } });
      await manager.listPersons(15, "/tmp/Other.photoslibrary");
      const [, args] = runMock.mock.calls[0];
      expect(args).toEqual(["--library=/tmp/Other.photoslibrary", "--limit=15"]);
    });
  });

  describe("export destination allowlist", () => {
    const okResult = {
      data: {
        destination: "/tmp/out",
        exportedCount: 1,
        skippedCount: 0,
        exported: ["a.jpg"],
        skipped: [],
      },
    };

    it("rejects a destination outside the allowed roots without spawning the sidecar", async () => {
      await expect(manager.exportPhotos(["A"], "/etc/photos")).rejects.toThrow(
        /home directory, \/tmp, \/private\/tmp, or \/Volumes/
      );
      expect(runMock).not.toHaveBeenCalled();
    });

    it("rejects a /Volumes prefix-sharing sibling (segment boundary)", async () => {
      await expect(manager.exportPhotos(["A"], "/Volumesx/evil")).rejects.toThrow(
        /allowed export roots/
      );
      expect(runMock).not.toHaveBeenCalled();
    });

    it("rejects a ..-escape from an allowed root", async () => {
      await expect(manager.exportPhotos(["A"], "/tmp/../etc/photos")).rejects.toThrow(
        /allowed export roots/
      );
      expect(runMock).not.toHaveBeenCalled();
    });

    it("expands ~ and passes the resolved destination to the sidecar", async () => {
      runMock.mockResolvedValue(okResult);
      await manager.exportPhotos(["A"], "~/Desktop/exports");
      const [, args] = runMock.mock.calls[0];
      expect(args).toContain(`--dest=${homedir()}/Desktop/exports`);
    });

    it("accepts destinations under /tmp and /Volumes", async () => {
      runMock.mockResolvedValue(okResult);
      await manager.exportPhotos(["A"], "/tmp/out");
      expect(runMock.mock.calls[0][1]).toContain("--dest=/tmp/out");

      runMock.mockClear();
      runMock.mockResolvedValue(okResult);
      await manager.exportPhotos(["A"], "/Volumes/USB/exports");
      expect(runMock.mock.calls[0][1]).toContain("--dest=/Volumes/USB/exports");
    });
  });

  describe("metadata cache", () => {
    const fakeStat = (mtimeMs: number) => ({ mtimeMs }) as unknown as ReturnType<typeof statSync>;
    const albums = { count: 1, albums: [{ title: "Vacation" }] };

    it("serves a repeat catalog call from the cache (no second sidecar spawn)", async () => {
      statMock.mockReturnValue(fakeStat(1111));
      runMock.mockResolvedValue({ data: albums });

      const first = await manager.listAlbums();
      const second = await manager.listAlbums();

      expect(runMock).toHaveBeenCalledTimes(1);
      expect(second).toEqual(first);
    });

    it("stats the library DB file that backs the cache key", async () => {
      statMock.mockReturnValue(fakeStat(1111));
      runMock.mockResolvedValue({ data: albums });

      await manager.listAlbums();

      const statted = String(statMock.mock.calls[0]?.[0]);
      expect(statted).toContain("Photos Library.photoslibrary/database/Photos.sqlite");
      expect(statted.startsWith(homedir())).toBe(true);
    });

    it("busts the cache when the library DB mtime changes", async () => {
      statMock.mockReturnValueOnce(fakeStat(1111)).mockReturnValue(fakeStat(2222));
      runMock.mockResolvedValue({ data: albums });

      await manager.listAlbums();
      await manager.listAlbums();

      expect(runMock).toHaveBeenCalledTimes(2);
    });

    it("does not cache when the DB file cannot be stat'ed", async () => {
      // beforeEach default: statSync throws.
      runMock.mockResolvedValue({ data: albums });

      await manager.listAlbums();
      await manager.listAlbums();

      expect(runMock).toHaveBeenCalledTimes(2);
    });

    it("caches per (command, args, library): different libraries don't collide", async () => {
      statMock.mockReturnValue(fakeStat(1111));
      runMock.mockResolvedValue({ data: albums });

      await manager.listAlbums();
      await manager.listAlbums("/tmp/Other.photoslibrary");

      expect(runMock).toHaveBeenCalledTimes(2);
    });

    it("covers all five catalog commands", async () => {
      statMock.mockReturnValue(fakeStat(1111));
      runMock.mockResolvedValue({
        data: { count: 0, albums: [], folders: [], keywords: [], persons: [] },
      });

      await manager.getLibraryInfo();
      await manager.getLibraryInfo();
      await manager.listFolders();
      await manager.listFolders();
      await manager.listKeywords(5);
      await manager.listKeywords(5);
      await manager.listPersons();
      await manager.listPersons();

      // 4 distinct calls, each repeated once from cache.
      expect(runMock).toHaveBeenCalledTimes(4);
    });

    it("does NOT cache query or get-photo", async () => {
      statMock.mockReturnValue(fakeStat(1111));
      runMock.mockResolvedValue({ data: { count: 0, returned: 0, photos: [] } });
      await manager.query({ favorite: true });
      await manager.query({ favorite: true });
      expect(runMock).toHaveBeenCalledTimes(2);

      runMock.mockClear();
      runMock.mockResolvedValue({ data: { photo: { uuid: "A" } } });
      await manager.getPhoto("A");
      await manager.getPhoto("A");
      expect(runMock).toHaveBeenCalledTimes(2);
    });

    it("does not cache error results", async () => {
      statMock.mockReturnValue(fakeStat(1111));
      runMock.mockResolvedValueOnce({ error: "library locked" });
      await expect(manager.listAlbums()).rejects.toThrow("library locked");

      runMock.mockResolvedValueOnce({ data: albums });
      await expect(manager.listAlbums()).resolves.toEqual(albums);
      expect(runMock).toHaveBeenCalledTimes(2);
    });

    it("keeps a different limit as a different cache entry", async () => {
      statMock.mockReturnValue(fakeStat(1111));
      runMock.mockResolvedValue({ data: { count: 0, keywords: [] } });

      await manager.listKeywords(10);
      await manager.listKeywords(20);
      await manager.listKeywords(10);

      expect(runMock).toHaveBeenCalledTimes(2);
    });
  });

  describe("in-flight coalescing", () => {
    const fakeStat = (mtimeMs: number) => ({ mtimeMs }) as unknown as ReturnType<typeof statSync>;
    const albums = { count: 1, albums: [{ title: "Vacation" }] };

    it("coalesces two concurrent same-key catalog calls into ONE sidecar spawn", async () => {
      statMock.mockReturnValue(fakeStat(1111));
      let release!: (v: { data: unknown }) => void;
      runMock.mockImplementation(
        () =>
          new Promise((r) => {
            release = r;
          }) as never
      );

      const p1 = manager.listAlbums();
      const p2 = manager.listAlbums();
      expect(runMock).toHaveBeenCalledTimes(1);

      release({ data: albums });
      const [r1, r2] = await Promise.all([p1, p2]);
      expect(r1).toEqual(albums);
      expect(r2).toEqual(albums);

      // And a THIRD call after settling is served by the mtime cache — still
      // exactly one spawn total.
      const r3 = await manager.listAlbums();
      expect(r3).toEqual(albums);
      expect(runMock).toHaveBeenCalledTimes(1);
    });

    it("does not coalesce different keys", async () => {
      statMock.mockReturnValue(fakeStat(1111));
      const pending: Array<(v: { data: unknown }) => void> = [];
      runMock.mockImplementation(
        () =>
          new Promise((r) => {
            pending.push(r);
          }) as never
      );

      const p1 = manager.listAlbums();
      const p2 = manager.listFolders();
      expect(runMock).toHaveBeenCalledTimes(2);

      pending[0]({ data: albums });
      pending[1]({ data: { count: 0, folders: [] } });
      await Promise.all([p1, p2]);
    });

    it("does not join an in-flight call when the library mtime changed in between", async () => {
      statMock.mockReturnValueOnce(fakeStat(1111)).mockReturnValue(fakeStat(2222));
      const pending: Array<(v: { data: unknown }) => void> = [];
      runMock.mockImplementation(
        () =>
          new Promise((r) => {
            pending.push(r);
          }) as never
      );

      const p1 = manager.listAlbums(); // sees mtime 1111
      const p2 = manager.listAlbums(); // sees mtime 2222 — must not join
      expect(runMock).toHaveBeenCalledTimes(2);

      pending[0]({ data: albums });
      pending[1]({ data: albums });
      await Promise.all([p1, p2]);
    });

    it("propagates a failure to every joined caller and does not poison later calls", async () => {
      statMock.mockReturnValue(fakeStat(1111));
      let reject!: (e: Error) => void;
      runMock.mockImplementationOnce(
        () =>
          new Promise((_r, rej) => {
            reject = rej;
          }) as never
      );

      const p1 = manager.listAlbums();
      const p2 = manager.listAlbums();
      expect(runMock).toHaveBeenCalledTimes(1);

      reject(new Error("sidecar exploded"));
      await expect(p1).rejects.toThrow("sidecar exploded");
      await expect(p2).rejects.toThrow("sidecar exploded");

      // The failed in-flight entry is cleared: a fresh call spawns again.
      runMock.mockResolvedValueOnce({ data: albums });
      await expect(manager.listAlbums()).resolves.toEqual(albums);
      expect(runMock).toHaveBeenCalledTimes(2);
    });

    it("does not coalesce when the DB file cannot be stat'ed (caching disabled)", async () => {
      // beforeEach default: statSync throws => no cache key, no dedup.
      const pending: Array<(v: { data: unknown }) => void> = [];
      runMock.mockImplementation(
        () =>
          new Promise((r) => {
            pending.push(r);
          }) as never
      );

      const p1 = manager.listAlbums();
      const p2 = manager.listAlbums();
      expect(runMock).toHaveBeenCalledTimes(2);

      pending[0]({ data: albums });
      pending[1]({ data: albums });
      await Promise.all([p1, p2]);
    });
  });

  describe("run error paths", () => {
    it("rejects with the python error message when one is returned", async () => {
      runMock.mockResolvedValueOnce({ error: "unable to open database" });
      await expect(manager.listAlbums()).rejects.toThrow("unable to open database");
    });

    it("rejects when the python script returns no data and no error", async () => {
      runMock.mockResolvedValueOnce({});
      await expect(manager.listAlbums()).rejects.toThrow("Python script returned no data");
    });
  });
});

// ---------------------------------------------------------------------------
// Write tools (opt-in, gated behind APPLE_PHOTOS_MCP_ENABLE_WRITES)
// ---------------------------------------------------------------------------
describe("PhotosManager write tools", () => {
  let manager: PhotosManager;
  let savedGate: string | undefined;

  beforeEach(() => {
    manager = new PhotosManager();
    runMock.mockReset();
    statMock.mockReset();
    statMock.mockImplementation(() => {
      throw new Error("ENOENT: no such file");
    });
    // importPhotos resolves + existence-checks source paths via node:fs —
    // default to "everything exists, symlink-free" like the outer suite.
    existsMock.mockReset();
    existsMock.mockReturnValue(true);
    realpathMock.mockReset();
    realpathMock.mockImplementation(((p: unknown) => String(p)) as typeof realpathSync);
    savedGate = process.env.APPLE_PHOTOS_MCP_ENABLE_WRITES;
    process.env.APPLE_PHOTOS_MCP_ENABLE_WRITES = "1";
  });

  afterEach(() => {
    if (savedGate === undefined) {
      delete process.env.APPLE_PHOTOS_MCP_ENABLE_WRITES;
    } else {
      process.env.APPLE_PHOTOS_MCP_ENABLE_WRITES = savedGate;
    }
  });

  describe("the gate (writes disabled)", () => {
    const gatedError = /read-only by default/;

    beforeEach(() => {
      delete process.env.APPLE_PHOTOS_MCP_ENABLE_WRITES;
    });

    it("createAlbum is refused before anything spawns", async () => {
      await expect(manager.createAlbum("X")).rejects.toThrow(gatedError);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("addToAlbum is refused before anything spawns", async () => {
      await expect(manager.addToAlbum("X", ["A1B2"])).rejects.toThrow(gatedError);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("removeFromAlbum is refused before anything spawns", async () => {
      await expect(manager.removeFromAlbum("X", ["A1B2"])).rejects.toThrow(gatedError);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("setPhotoMetadata is refused before anything spawns", async () => {
      await expect(manager.setPhotoMetadata("A1B2", { title: "t" })).rejects.toThrow(gatedError);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("setKeywords is refused before anything spawns", async () => {
      await expect(manager.setKeywords("A1B2", { add: ["k"] })).rejects.toThrow(gatedError);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("setPhotoDate is refused before anything spawns — even a dry run", async () => {
      await expect(manager.setPhotoDate("A1B2", { shiftSeconds: 60 })).rejects.toThrow(gatedError);
      await expect(
        manager.setPhotoDate("A1B2", { shiftSeconds: 60, dryRun: true })
      ).rejects.toThrow(gatedError);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("setLocation is refused before anything spawns — even a dry run", async () => {
      await expect(manager.setLocation(["A1B2"], { latitude: 1, longitude: 2 })).rejects.toThrow(
        gatedError
      );
      await expect(manager.setLocation(["A1B2"], { clear: true, dryRun: true })).rejects.toThrow(
        gatedError
      );
      expect(runMock).not.toHaveBeenCalled();
    });

    it("importPhotos is refused before anything spawns", async () => {
      await expect(manager.importPhotos(["/tmp/scan.jpg"])).rejects.toThrow(gatedError);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("the gated error names the env var and the config file", async () => {
      await expect(manager.createAlbum("X")).rejects.toThrow(/APPLE_PHOTOS_MCP_ENABLE_WRITES=1/);
      await expect(manager.createAlbum("X")).rejects.toThrow(/config\.json/);
    });

    it("APPLE_PHOTOS_MCP_ENABLE_WRITES=0 and =false keep the gate closed", async () => {
      process.env.APPLE_PHOTOS_MCP_ENABLE_WRITES = "0";
      await expect(manager.createAlbum("X")).rejects.toThrow(gatedError);
      process.env.APPLE_PHOTOS_MCP_ENABLE_WRITES = "false";
      await expect(manager.createAlbum("X")).rejects.toThrow(gatedError);
      expect(runMock).not.toHaveBeenCalled();
    });
  });

  describe("createAlbum", () => {
    it("builds the sidecar command (name only)", async () => {
      const data = { album: { uuid: "AL1", name: "Trailcam", path: "Trailcam" }, created: true };
      runMock.mockResolvedValue({ data });
      const result = await manager.createAlbum("Trailcam");
      expect(runMock).toHaveBeenCalledWith(
        "create-album",
        ["--name=Trailcam"],
        expect.any(Number),
        undefined
      );
      expect(result).toEqual(data);
    });

    it("passes the folder path and handles leading-dash names via --flag=value", async () => {
      runMock.mockResolvedValue({
        data: {
          album: { uuid: "AL1", name: "-Archive", path: "Trips/2026/-Archive" },
          created: true,
        },
      });
      await manager.createAlbum("-Archive", "Trips/2026");
      expect(runMock).toHaveBeenCalledWith(
        "create-album",
        ["--name=-Archive", "--folder=Trips/2026"],
        expect.any(Number),
        undefined
      );
    });
  });

  describe("addToAlbum", () => {
    it("builds one --uuid token per photo", async () => {
      runMock.mockResolvedValue({
        data: {
          album: { uuid: "AL1", name: "T", path: "T" },
          addedCount: 2,
          added: ["U1", "U2"],
          alreadyPresent: [],
          notFound: [],
        },
      });
      await manager.addToAlbum("Trailcam", ["U1", "U2"]);
      expect(runMock).toHaveBeenCalledWith(
        "add-to-album",
        ["--album=Trailcam", "--uuid=U1", "--uuid=U2"],
        expect.any(Number),
        undefined
      );
    });

    it("rejects an empty uuid batch without spawning", async () => {
      await expect(manager.addToAlbum("Trailcam", [])).rejects.toThrow(/at least one/i);
      expect(runMock).not.toHaveBeenCalled();
    });
  });

  describe("removeFromAlbum", () => {
    it("builds the sidecar command and returns the rebuild metadata", async () => {
      const data = {
        album: { uuid: "AL2", name: "T", path: "T" },
        removedCount: 1,
        removed: ["U1"],
        notInAlbum: ["U9"],
        albumRecreated: true,
        previousAlbumUuid: "AL1",
      };
      runMock.mockResolvedValue({ data });
      const result = await manager.removeFromAlbum("AL1", ["U1", "U9"]);
      expect(runMock).toHaveBeenCalledWith(
        "remove-from-album",
        ["--album=AL1", "--uuid=U1", "--uuid=U9"],
        expect.any(Number),
        undefined
      );
      expect(result.albumRecreated).toBe(true);
      expect(result.previousAlbumUuid).toBe("AL1");
    });

    it("rejects an empty uuid batch without spawning", async () => {
      await expect(manager.removeFromAlbum("T", [])).rejects.toThrow(/at least one/i);
      expect(runMock).not.toHaveBeenCalled();
    });
  });

  describe("setPhotoMetadata", () => {
    it("passes only the fields provided", async () => {
      runMock.mockResolvedValue({
        data: {
          uuid: "U1",
          updated: ["title"],
          before: { title: "", description: "", favorite: false },
          after: { title: "New", description: "", favorite: false },
        },
      });
      await manager.setPhotoMetadata("U1", { title: "New" });
      expect(runMock).toHaveBeenCalledWith(
        "set-photo-metadata",
        ["--uuid=U1", "--title=New"],
        expect.any(Number),
        undefined
      );
    });

    it("serializes favorite=false as --favorite=false (not omitted)", async () => {
      runMock.mockResolvedValue({
        data: { uuid: "U1", updated: ["favorite"], before: {}, after: {} },
      });
      await manager.setPhotoMetadata("U1", { favorite: false });
      expect(runMock).toHaveBeenCalledWith(
        "set-photo-metadata",
        ["--uuid=U1", "--favorite=false"],
        expect.any(Number),
        undefined
      );
    });

    it("passes an empty string through (clearing a title)", async () => {
      runMock.mockResolvedValue({
        data: { uuid: "U1", updated: ["title"], before: {}, after: {} },
      });
      await manager.setPhotoMetadata("U1", { title: "" });
      expect(runMock).toHaveBeenCalledWith(
        "set-photo-metadata",
        ["--uuid=U1", "--title="],
        expect.any(Number),
        undefined
      );
    });

    it("rejects when no field is provided, without spawning", async () => {
      await expect(manager.setPhotoMetadata("U1", {})).rejects.toThrow(/nothing to update/i);
      expect(runMock).not.toHaveBeenCalled();
    });
  });

  describe("setKeywords", () => {
    it("builds --add/--remove tokens (dash-safe)", async () => {
      runMock.mockResolvedValue({
        data: { uuid: "U1", before: [], after: [], added: [], removed: [], changed: false },
      });
      await manager.setKeywords("U1", { add: ["Trailcam", "-archive"], remove: ["Reveal"] });
      expect(runMock).toHaveBeenCalledWith(
        "set-keywords",
        ["--uuid=U1", "--add=Trailcam", "--add=-archive", "--remove=Reveal"],
        expect.any(Number),
        undefined
      );
    });

    it("rejects when neither add nor remove is provided, without spawning", async () => {
      await expect(manager.setKeywords("U1", {})).rejects.toThrow(/nothing to do/i);
      expect(runMock).not.toHaveBeenCalled();
    });
  });

  describe("setPhotoDate", () => {
    const dryResult = {
      data: {
        uuid: "U1",
        before: "2026-01-01T12:00:00",
        after: "2026-01-01T13:00:00",
        shiftSeconds: 3600,
        applied: false,
        dryRun: true,
      },
    };

    it("is a DRY RUN by default — no --apply token", async () => {
      runMock.mockResolvedValue(dryResult);
      await manager.setPhotoDate("U1", { shiftSeconds: 3600 });
      expect(runMock).toHaveBeenCalledWith(
        "set-photo-date",
        ["--uuid=U1", "--shift-seconds=3600"],
        expect.any(Number),
        undefined
      );
    });

    it("dryRun: true (explicit) also omits --apply", async () => {
      runMock.mockResolvedValue(dryResult);
      await manager.setPhotoDate("U1", { shiftSeconds: 3600, dryRun: true });
      expect(runMock.mock.calls[0][1]).toEqual(["--uuid=U1", "--shift-seconds=3600"]);
    });

    it("only dryRun: false adds --apply (and negative shifts stay dash-safe)", async () => {
      runMock.mockResolvedValue({
        data: { ...dryResult.data, applied: true, dryRun: false },
      });
      await manager.setPhotoDate("U1", { shiftSeconds: -86400, dryRun: false });
      expect(runMock.mock.calls[0][1]).toEqual(["--uuid=U1", "--shift-seconds=-86400", "--apply"]);
    });

    it("passes an absolute date through", async () => {
      runMock.mockResolvedValue(dryResult);
      await manager.setPhotoDate("U1", { date: "2026-05-14T06:32:00" });
      expect(runMock.mock.calls[0][1]).toEqual(["--uuid=U1", "--date=2026-05-14T06:32:00"]);
    });

    it("rejects BOTH date and shiftSeconds without spawning", async () => {
      await expect(
        manager.setPhotoDate("U1", { date: "2026-01-01T00:00:00", shiftSeconds: 60 })
      ).rejects.toThrow(/exactly one/i);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("rejects NEITHER date nor shiftSeconds without spawning", async () => {
      await expect(manager.setPhotoDate("U1", {})).rejects.toThrow(/exactly one/i);
      expect(runMock).not.toHaveBeenCalled();
    });
  });

  describe("setLocation", () => {
    const dryResult = {
      data: {
        latitude: 32.803,
        longitude: -79.743,
        cleared: false,
        applied: false,
        dryRun: true,
        updatedCount: 0,
        photos: [],
        notFound: [],
        failed: [],
      },
    };

    it("is a DRY RUN by default — no --apply token; negative coords stay dash-safe", async () => {
      runMock.mockResolvedValue(dryResult);
      await manager.setLocation(["U1", "U2"], { latitude: 32.803, longitude: -79.743 });
      expect(runMock).toHaveBeenCalledWith(
        "set-location",
        ["--uuid=U1", "--uuid=U2", "--latitude=32.803", "--longitude=-79.743"],
        expect.any(Number),
        undefined
      );
    });

    it("only dryRun: false adds --apply", async () => {
      runMock.mockResolvedValue({ data: { ...dryResult.data, applied: true, dryRun: false } });
      await manager.setLocation(["U1"], { latitude: 0, longitude: 0, dryRun: false });
      expect(runMock.mock.calls[0][1]).toEqual([
        "--uuid=U1",
        "--latitude=0",
        "--longitude=0",
        "--apply",
      ]);
    });

    it("clear: true sends --clear and no coordinates", async () => {
      runMock.mockResolvedValue(dryResult);
      await manager.setLocation(["U1"], { clear: true, dryRun: false });
      expect(runMock.mock.calls[0][1]).toEqual(["--uuid=U1", "--clear", "--apply"]);
    });

    it("rejects coordinates together with clear without spawning", async () => {
      await expect(
        manager.setLocation(["U1"], { latitude: 1, longitude: 2, clear: true })
      ).rejects.toThrow(/not both/);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("rejects a missing latitude or longitude without spawning", async () => {
      await expect(manager.setLocation(["U1"], { latitude: 1 })).rejects.toThrow(/both latitude/);
      await expect(manager.setLocation(["U1"], { longitude: 1 })).rejects.toThrow(/both latitude/);
      await expect(manager.setLocation(["U1"], {})).rejects.toThrow(/both latitude/);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("rejects out-of-range or non-finite coordinates without spawning", async () => {
      await expect(manager.setLocation(["U1"], { latitude: 91, longitude: 0 })).rejects.toThrow(
        /latitude must be/
      );
      await expect(manager.setLocation(["U1"], { latitude: 0, longitude: -180.5 })).rejects.toThrow(
        /longitude must be/
      );
      await expect(
        manager.setLocation(["U1"], { latitude: Number.NaN, longitude: 0 })
      ).rejects.toThrow(/latitude must be/);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("requires at least one UUID", async () => {
      await expect(manager.setLocation([], { latitude: 0, longitude: 0 })).rejects.toThrow(
        /At least one UUID/
      );
      expect(runMock).not.toHaveBeenCalled();
    });
  });

  describe("importPhotos", () => {
    const okResult = {
      data: {
        requestedCount: 1,
        importedCount: 1,
        imported: [{ uuid: "IMP001", filename: "scan.jpg" }],
      },
    };

    it("resolves sources and builds --path tokens (duplicate check on by default)", async () => {
      runMock.mockResolvedValue(okResult);
      await manager.importPhotos(["/tmp/scan.jpg", "~/Pictures/scan2.jpg"]);
      const [command, args, timeout] = runMock.mock.calls[0];
      expect(command).toBe("import-photos");
      expect(args).toEqual(["--path=/tmp/scan.jpg", `--path=${homedir()}/Pictures/scan2.jpg`]);
      expect(args).not.toContain("--skip-duplicate-check");
      expect(timeout).toBe(10 * 60 * 1000);
    });

    it("passes --album and --skip-duplicate-check when requested", async () => {
      runMock.mockResolvedValue(okResult);
      await manager.importPhotos(["/tmp/scan.jpg"], {
        album: "Scans 1970s",
        skipDuplicateCheck: true,
      });
      expect(runMock.mock.calls[0][1]).toEqual([
        "--path=/tmp/scan.jpg",
        "--album=Scans 1970s",
        "--skip-duplicate-check",
      ]);
    });

    it("rejects an empty path list without spawning", async () => {
      await expect(manager.importPhotos([])).rejects.toThrow(/at least one/i);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("rejects relative paths without spawning", async () => {
      await expect(manager.importPhotos(["relative/scan.jpg"])).rejects.toThrow(
        /must be absolute/i
      );
      expect(runMock).not.toHaveBeenCalled();
    });

    it("rejects sources outside the allowed roots without spawning", async () => {
      await expect(manager.importPhotos(["/etc/passwd"])).rejects.toThrow(/allowed roots/);
      expect(runMock).not.toHaveBeenCalled();
    });

    it("rejects missing source files (canonical path) without spawning", async () => {
      existsMock.mockReturnValue(false);
      await expect(manager.importPhotos(["/tmp/missing.jpg"])).rejects.toThrow(/not found/i);
      expect(runMock).not.toHaveBeenCalled();
    });
  });

  describe("metadata-cache invalidation on write", () => {
    const fakeStat = (mtimeMs: number) => ({ mtimeMs }) as unknown as ReturnType<typeof statSync>;
    const albums = { count: 1, albums: [{ title: "Vacation" }] };

    it("a successful write force-clears the catalog cache even when the DB mtime is unchanged (WAL)", async () => {
      // Same mtime throughout — simulating Photos' WAL commit not touching
      // Photos.sqlite. Without the force-clear, the third call would be a hit.
      statMock.mockReturnValue(fakeStat(4242));
      runMock.mockResolvedValue({ data: albums });

      await manager.listAlbums();
      await manager.listAlbums(); // cache hit
      expect(runMock).toHaveBeenCalledTimes(1);

      runMock.mockResolvedValueOnce({
        data: { album: { uuid: "AL1", name: "X", path: "X" }, created: true },
      });
      await manager.createAlbum("X");

      runMock.mockResolvedValue({ data: albums });
      await manager.listAlbums(); // must re-spawn, NOT serve the stale cache
      expect(runMock).toHaveBeenCalledTimes(3);
    });

    it("a FAILED write also clears the cache (it may have partially mutated)", async () => {
      statMock.mockReturnValue(fakeStat(4242));
      runMock.mockResolvedValue({ data: albums });
      await manager.listAlbums();
      expect(runMock).toHaveBeenCalledTimes(1);

      runMock.mockResolvedValueOnce({ error: "AppleScript error mid-rebuild" });
      await expect(manager.removeFromAlbum("T", ["U1"])).rejects.toThrow(/mid-rebuild/);

      runMock.mockResolvedValue({ data: albums });
      await manager.listAlbums();
      expect(runMock).toHaveBeenCalledTimes(3);
    });

    it("a gated-off write does NOT clear the cache (nothing ran)", async () => {
      statMock.mockReturnValue(fakeStat(4242));
      runMock.mockResolvedValue({ data: albums });
      await manager.listAlbums();

      delete process.env.APPLE_PHOTOS_MCP_ENABLE_WRITES;
      await expect(manager.createAlbum("X")).rejects.toThrow(/read-only/);
      process.env.APPLE_PHOTOS_MCP_ENABLE_WRITES = "1";

      await manager.listAlbums(); // still a cache hit
      expect(runMock).toHaveBeenCalledTimes(1);
    });
  });
});
