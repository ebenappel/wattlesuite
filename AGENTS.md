# AGENTS.md — Wattle Suite Hub (`ebenappel/wattlesuite`)

## Overview
Pure static GitHub Pages hub (`https://ebenappel.github.io/wattlesuite/`) serving the **Wattle Suite** installation/download centre (`/install/`), animated 3D avatar landing page (`/avatar/`), release checksums, and brand/logo downloads.

### Related Repositories
Wattle Suite (currently **1.1.0**) links out to GitHub Pages apps and GitHub Releases across:
- `ebenappel/wattlewrite` — WattleWrite (`1.1.0`), plus Windows signing kit releases (`wattle-signing-1.0.1`) and shared platform sources (`platform/`).
- `ebenappel/iris` — Iris (`3.3.0`) and FileWorks (`3.6.0`).
- `ebenappel/cinevault` — CineVault (`v195`).

`wattlewrite/install/index.html` and `cinevault/install/index.html` both redirect here (`https://ebenappel.github.io/wattlesuite/install/`).

## Tech Stack & Layout
- **Stack**: Static HTML5 + inline CSS (`lang="en-AU"`). **Zero JavaScript**, zero build tools, zero package managers, no CI workflows.
- **Files**:
  - `index.html`: Meta-refresh redirect to `./install/` with Open Graph / Twitter Card metadata.
  - `install/index.html`: Main download centre listing Android APKs, portable Windows ZIPs, and "Open online" links for all four suite apps, plus Publisher Tools (Windows signing kit), checksums, and email signature download.
  - `install/SHA256SUMS.txt`: Authoritative GNU `sha256sum` list for all 12 suite release artifacts (`{WattleWrite-1.1.0, Iris-3.3.0, FileWorks-3.6.0, CineVault-v195}` × `{.apk, -Windows.zip, -Android.zip}`).
  - `install/Wattle-Windows-Signing-1.0.1.zip.sha256`: SHA-256 checksum for the Windows signing kit release asset (kept identical to `wattlewrite/install/Wattle-Windows-Signing-1.0.1.zip.sha256`).
  - `install/Wattle-Suite-Email-Signature-1.1.0.zip`, `install/Wattle-Suite-Logo.zip`, `install/wattle-suite-preview-1.jpg`: Downloadable brand/social assets.
  - `avatar/index.html`, `avatar/Wattle-Suite.gif`, `avatar/cover.png`, `avatar/logo-3d.webp`: Animated avatar page and media (with static fallback).
  - `Wattle-Suite.png`, `wattle.svg`, `icon.png`, `README.md`: Root brand assets (`wattle.svg` is kept identical to `wattlewrite/wattle.svg`).

## Commands
There is no install, build, lint, format, or test step.

```bash
# Preview the static site locally
python3 -m http.server 8000

# Verify downloaded release artifacts against checksums (from the download directory)
sha256sum -c /path/to/wattlesuite/install/SHA256SUMS.txt
```

- **Deployment**: Pushing to `main` deploys directly to GitHub Pages.

## Conventions & Gotchas
1. **Locale**: Use Australian English (`lang="en-AU"`, `og:locale="en_AU"`, e.g. `Download centre`, `organiser`, `authorisation`, `colourful`).
2. **Accessibility & reduced motion**: Wrap animated media (`logo-3d.webp`, `Wattle-Suite.gif`) in `<picture>` with `<source media="(prefers-reduced-motion: reduce)" ...>` static fallbacks. Keep interactive links ≥ 46 px tall and preserve `:focus-visible` outlines.
3. **Suite release checklist**: When bumping a suite or app version, update:
   - Version strings, release tag URLs (`wattle-<ver>`), and asset filenames in `install/index.html`.
   - All 12 hashes in `install/SHA256SUMS.txt`.
   - `install/Wattle-Windows-Signing-*.zip.sha256` (and mirror in `wattlewrite/install/`) if the signing kit changed — note signing kit version (`1.0.1`) is versioned independently from the suite (`1.1.0`).
   - `install/Wattle-Suite-Email-Signature-*.zip` and `install/Wattle-Suite-Logo.zip` if branding or versions changed.
4. **No JavaScript**: Keep pages static HTML/CSS without external script dependencies.
