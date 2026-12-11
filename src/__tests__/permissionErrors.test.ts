import { describe, expect, it } from "vitest";

import { looksLikeAutomationError, looksLikePermissionError } from "../utils/permissionErrors.js";

describe("looksLikePermissionError", () => {
  it("recognizes explicit macOS denials", () => {
    expect(looksLikePermissionError("Operation not permitted")).toBe(true);
    expect(looksLikePermissionError("unable to open database file")).toBe(true);
    expect(looksLikePermissionError("access denied")).toBe(true);
    expect(looksLikePermissionError("Full Disk Access required")).toBe(true);
  });

  it("recognizes osxphotos' 'Error copying …/Photos.sqlite' as an FDA denial", () => {
    expect(
      looksLikePermissionError(
        "Error copying/Users/x/Pictures/Photos Library.photoslibrary/database/Photos.sqlite " +
          "to /tmp/osxphotos_abcd1234/Photos.sqlite"
      )
    ).toBe(true);
    // Space after "Error copying" and mixed casing still match.
    expect(
      looksLikePermissionError("error copying /path/Photos.sqlite to /tmp/x/Photos.sqlite")
    ).toBe(true);
  });

  it("does not misclassify unrelated errors", () => {
    expect(looksLikePermissionError("library locked")).toBe(false);
    expect(looksLikePermissionError("timeout after 60000ms")).toBe(false);
    // A copy error that is not about Photos.sqlite is not FDA-flagged.
    expect(looksLikePermissionError("Error copying export.jpg to /tmp/out.jpg")).toBe(false);
  });
});

describe("looksLikeAutomationError (#147)", () => {
  const sidecarMessage =
    "macOS denied Automation access to Photos (Apple Events error -1743, " +
    "errAEEventNotPermitted) for this server's Python process: /x/venv/bin/python3.";
  const raw =
    "run_script 'photoExists' failed: Not authorized to send Apple events to Photos. (-1743) app='Photos'";

  it("recognizes the sidecar's Automation message and raw -1743 failures", () => {
    expect(looksLikeAutomationError(sidecarMessage)).toBe(true);
    expect(looksLikeAutomationError(raw)).toBe(true);
    expect(looksLikeAutomationError("Photo not found: X")).toBe(false);
  });

  it("is never treated as a Full Disk Access problem (FDA can't fix it)", () => {
    expect(looksLikePermissionError(sidecarMessage)).toBe(false);
    expect(looksLikePermissionError(raw)).toBe(false);
  });
});
