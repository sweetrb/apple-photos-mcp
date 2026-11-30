# Contributing to Apple Photos MCP Server

Thank you for your interest in contributing! This document provides guidelines for contributing to the project.

## Development Setup

1. **Clone the repository**

   ```bash
   git clone https://github.com/sweetrb/apple-photos-mcp.git
   cd apple-photos-mcp
   ```

2. **Install dependencies**

   ```bash
   corepack enable && pnpm install --frozen-lockfile
   ```

   This repo pins pnpm via `packageManager` in `package.json` — `corepack enable` provides it. Development needs Node >= 22.13 (CI tests on Node 22 and 24); the published server itself runs on Node >= 20. npm and yarn are blocked by a guard at the start of the `prepare` script in git checkouts: they resolve dependencies off-lockfile, so the committed bundle would mismatch CI. (The guard lives in `prepare`, not `preinstall`, because npm never runs `prepare` for a registry-tarball install — so the published package ships no install-time scripts and installs cleanly under npm's `strict-allow-scripts`.)

3. **Set up the Python sidecar** (creates a project-local venv with `osxphotos`)

   ```bash
   pnpm run setup       # requires Python 3.11+ (macOS ships 3.9 — install a newer one)
   ```

4. **Build the project**

   ```bash
   pnpm run build
   ```

5. **Run tests**

   ```bash
   pnpm test                 # unit tests (fast; mock the sidecar, no Photos library needed)
   pnpm run test:integration # live tests; self-skip when no Photos library is available
   ```

   Reading the Photos library requires the host process to have **Full Disk Access** (System Settings → Privacy & Security → Full Disk Access).

## Code Style

This project uses ESLint and Prettier for code quality and formatting.

```bash
pnpm run lint        # check
pnpm run lint:fix    # auto-fix
pnpm run format      # format
pnpm run format:check
```

## Testing

All new features should include tests. We use Vitest.

### Testing Guidelines

- Unit tests mock the Python bridge (`execFileSync`), since `osxphotos` and the Photos library are only available on macOS.
- The integration suite exercises the real `osxphotos` sidecar and self-skips on machines without a readable Photos library (e.g. CI).
- Test both success and failure paths, including the permission-denied / Full Disk Access path.
- Enforced coverage thresholds run in CI (`pnpm run test:coverage`); keep new code above the floor.

## Before you open a PR

Review time is the bottleneck here, so a few ground rules keep it moving:

- **One open PR at a time per contributor.** Further PRs from the same author
  wait unreviewed until the current one is merged or closed. A tight series is
  fine. Land it one PR at a time.
- **Open an issue first** for anything that changes:
  - the skill in `skills/`. It ships to every host (Claude, Codex,
    Antigravity), so a change for one host changes default behaviour for all
    of them.
  - a security boundary: allowed path roots, permission or Full Disk Access
    handling, or any check on what the server may read, write or send.

  Agree the approach in the issue before writing the code.

- **AI-assisted PRs are welcome, and you own the diff.** Green CI is not
  evidence that a change is right. Say how you verified it against real data,
  and keep each PR to one concern.

## Pull Request Process

1. Create a feature branch (`git checkout -b feature/your-feature-name`).
2. Make your changes — follow the existing style, add JSDoc, add tests.
3. Run all checks: `pnpm run lint && pnpm run typecheck && pnpm run format:check && pnpm test && pnpm run build`.
4. Satisfy everything in "What CI requires of your PR" below.
5. Commit with clear messages referencing any related issues.
6. Push and open a PR describing what it does and linking related issues.

## What CI requires of your PR

- **A version bump + CHANGELOG entry for shipped code.** If your PR changes shipped bytes — `src/**` (excluding tests), the runtime `dependencies` in `package.json`, `requirements.txt`, or the committed `build/` bundle — bump the version at least a patch (`pnpm version patch --no-git-tag-version`) and add a CHANGELOG.md entry in the same PR. The `require-version-bump` check fails the PR otherwise (docs-only and test-only PRs are exempt), and also rejects a bump to a version that is already published on npm.
- **A rebuilt, committed `build/index.js`.** Run `pnpm run build` and commit the bundle alongside your source changes — CI rebuilds and fails on any byte difference, and separately boots the committed bundle standalone on Node 20.
- **Prettier-clean formatting** (`pnpm run format:check`) and a clean ESLint run (`pnpm run lint`).
- **Green tests with coverage above the enforced thresholds** (`pnpm run test:coverage`), plus the integration suite (`pnpm run test:integration`).
- **Plugin manifests in sync** — `node scripts/sync-plugin-version.mjs --check` must pass (`pnpm version` keeps them synced automatically).

## Adding New Tools

When adding a new MCP tool:

1. **Add the schema + registration** in `src/index.ts` (with a structured `Use when: / Returns: / Do not use when:` description, plus `Safety:` for any write/side-effecting tool).
2. **Implement the method** in `src/services/photosManager.ts`.
3. **Add the command** to the Python sidecar `src/utils/photos_reader.py`.
4. **Add type definitions** in `src/types.ts`.
5. **Write tests** and **update** `README.md` + `CHANGELOG.md`. If the skill guidance changed, edit `skills/apple-photos/SKILL.md` (the canonical copy) and run `pnpm run sync:skills` — the `codex/` and `.antigravity-plugin/` copies are generated from it and CI fails if they drift.

## Sidecar Guidelines

- All Photos access goes through the Python sidecar (`photos_reader.py`). Reads use `osxphotos` against the library database; the opt-in write commands use `photoscript` → AppleScript → Photos.app — see [`docs/WRITE-BACKEND.md`](https://github.com/sweetrb/apple-photos-mcp/blob/main/docs/WRITE-BACKEND.md); don't collapse the split.
- New write tools sit behind the `APPLE_PHOTOS_MCP_ENABLE_WRITES` gate (`src/utils/writeGate.ts`) and omit the `library` parameter (writes always target the library open in Photos.app).
- Surface sidecar failures as the JSON `{"error": ...}` envelope; keep stdout pure JSON.
- Permission/Full-Disk-Access failures should point users at the `doctor` tool and the remediation in `docs/FULL-DISK-ACCESS.md`.

## Tool schemas are normalized to JSON Schema 2020-12

`src/index.ts` wraps the stdio transport in `withJsonSchema2020_12()` (`src/utils/jsonSchemaDialect.ts`), which rewrites every `inputSchema`/`outputSchema` in the outgoing `tools/list` payload to declare JSON Schema 2020-12. **Do not remove that wrapper.** The MCP SDK calls its zod converter without a target, so both its zod v3 and v4 branches emit `"$schema": "http://json-schema.org/draft-07/schema#"` — and clients now refuse any tool that advertises a dialect other than 2020-12, which makes the whole server unusable. Upgrading zod does not fix it. New tools need nothing special; the normalizer is generic and `test/output-schema.test.ts` asserts the contract against the real built server.

## Questions?

Open an issue for any questions about contributing.
