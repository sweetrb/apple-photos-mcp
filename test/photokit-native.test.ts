import { execFileSync, spawnSync } from "node:child_process";
import {
  chmodSync,
  cpSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { dirname, join, resolve } from "node:path";
import { expect, it } from "vitest";

const swiftAvailable =
  process.platform === "darwin" && spawnSync("/usr/bin/xcrun", ["--find", "swiftc"]).status === 0;

function temporary(prefix: string): string {
  const root = execFileSync("/usr/bin/getconf", ["DARWIN_USER_TEMP_DIR"], {
    encoding: "utf8",
  }).trim();
  return mkdtempSync(join(root, prefix));
}

it.skipIf(!swiftAvailable)(
  "confines native helper writes to new files in a private workspace",
  () => {
    const fixture = temporary("photokit-fixture-");
    const workspace = temporary("apple-photos-photokit-");
    const publicWorkspace = temporary("apple-photos-photokit-");
    const alias = workspace + "-alias";
    try {
      const harness = join(fixture, "main.swift");
      const binary = join(fixture, "workspace-check");
      writeFileSync(
        harness,
        `import Foundation
do {
    let workspace = try PhotoKitWorkspace(path: CommandLine.arguments[1])
    let output = try workspace.create("result.json")
    try output.write(contentsOf: Data("synthetic result".utf8))
    try output.close()
} catch {
    exit(1)
}
`
      );
      execFileSync("/usr/bin/swiftc", [
        resolve("scripts/photokit/PhotoKitWorkspace.swift"),
        harness,
        "-o",
        binary,
      ]);

      const check = (directory: string) => spawnSync(binary, [directory]).status;
      chmodSync(publicWorkspace, 0o755);
      expect(check(fixture)).toBe(1);
      expect(check(publicWorkspace)).toBe(1);

      symlinkSync(fixture, alias, "dir");
      expect(check(alias)).toBe(1);

      const sentinel = join(fixture, "sentinel");
      const receipt = join(workspace, "result.json");
      writeFileSync(sentinel, "existing bytes");
      symlinkSync(sentinel, receipt);
      expect(check(workspace)).toBe(1);
      expect(readFileSync(sentinel, "utf8")).toBe("existing bytes");

      rmSync(receipt);
      expect(check(workspace)).toBe(0);
      expect(readFileSync(receipt, "utf8")).toBe("synthetic result");
      expect(check(workspace)).toBe(1);
    } finally {
      for (const path of [alias, fixture, workspace, publicWorkspace]) {
        rmSync(path, { recursive: true, force: true });
      }
    }
  }
);

it.skipIf(!swiftAvailable)(
  "reuses an unchanged helper and rebuilds it when the source changes",
  () => {
    const fixture = temporary("photokit-setup-fixture-");
    try {
      const setup = join(fixture, "setup-photokit.sh");
      const app = join(fixture, "Installed PhotoKit.app");
      cpSync(resolve("scripts/setup-photokit.sh"), setup);
      cpSync(resolve("scripts/photokit"), join(dirname(setup), "photokit"), { recursive: true });

      const install = () =>
        execFileSync("bash", [setup, "--install-only"], {
          encoding: "utf8",
          env: { ...process.env, APPLE_PHOTOS_MCP_PHOTOKIT_APP: app },
        });
      const buildHash = () =>
        execFileSync(
          "/usr/libexec/PlistBuddy",
          ["-c", "Print ApplePhotosMCPBuildHash", join(app, "Contents", "Info.plist")],
          { encoding: "utf8" }
        ).trim();

      install();
      const initial = buildHash();
      expect(initial).toMatch(/^[a-f0-9]{64}$/);
      expect(install()).toBe(`Installed ${app}\n`);
      expect(buildHash()).toBe(initial);

      const source = join(fixture, "photokit", "PhotoKitExport.swift");
      writeFileSync(source, readFileSync(source, "utf8") + "\n// Synthetic installer upgrade.\n");
      expect(install()).toContain("Helper rebuilt and re-signed");
      expect(buildHash()).not.toBe(initial);
      execFileSync("/usr/bin/codesign", ["--verify", app]);
    } finally {
      rmSync(fixture, { recursive: true, force: true });
    }
  }
);
