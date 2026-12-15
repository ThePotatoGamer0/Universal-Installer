# Universal-Installer — Technical Documentation

This document is for people **adding apps to the manifest**, running the script
from a terminal, or working on the code. For end-user instructions, see the
[README](README.md).

## Overview

`setup_apps.py` is a generic executor: every install instruction lives in
`apps.json`. Adding an app means adding a manifest entry — no code changes.
It runs on Windows without admin rights and installs into the current user
profile (default `~/Documents/Apps`), creating shortcuts, PATH entries, wrapper
scripts and context menus the way a normal installer would.

The script targets a **fresh Windows install**: it has no third-party Python
dependencies and will bootstrap anything it needs (e.g. 7-Zip) automatically.

## Command-line usage

```
python setup_apps.py                        # interactive menu
python setup_apps.py --check-updates        # silent check (used by startup shortcut)
python setup_apps.py --apply-updates        # apply found updates
python setup_apps.py --enable-startup       # enable silent startup update check
python setup_apps.py --disable-startup
python setup_apps.py --install vscodium     # install one app, no prompts
python setup_apps.py --serve                # Web mode (local control server)
python setup_apps.py --serve --no-browser   # same, without opening a browser
```

`--install` installs the named app with no menu, then exits. Apps already in
`install_log.json` are skipped rather than reinstalled.

## One-click launcher

`Install-Universal-Installer.bat` is the end-user entry point. It:

1. creates `%USERPROFILE%\Documents\Apps\.installer` (nothing is written to
   `AppData`),
2. downloads the latest `setup_apps.py` and `apps.json` from GitHub into that
   folder (PowerShell with a `certutil`/`tar` fallback),
3. looks for a **system Python** (`python`, then the `py -3` launcher) and uses
   it if present, and
4. otherwise downloads the official **embeddable Python** zip into
   `%USERPROFILE%\Documents\Apps\python` and runs the script with it.

### Web mode

Web mode lets the app list on the site drive installs directly, with live
progress, and stops when the browser tab closes. It is a **session, not a
service**: nothing starts on login and no protocol is registered.

The launcher offers it, or run it directly with `--serve`. It:

1. asks the OS for a free loopback port and binds `127.0.0.1` only,
2. generates a random token and opens
   `https://install.potatogamer.uk/apps?web=1&port=<port>&token=<token>`,
3. answers a small JSON API for that page, then exits.

| Endpoint | Purpose |
|----------|---------|
| `GET /ping` | Liveness check, no token needed. |
| `GET /state` | Snapshot: which apps are installed and their live step. |
| `POST /install` | `{"id": "vscodium"}`. Starts one install in a worker thread. |
| `GET /close?token=` | Stops the server (the page fires this from its `pagehide` handler). |

`/close` is a `GET` on purpose. The page requests it with an `Image()` load as it
unloads, which is the one request browsers reliably send during `pagehide`.
`sendBeacon` was tried first but triggers a CORS preflight, and its POST never
arrives.

**Security.** Only loopback is bound, all calls except `/ping` need the session
token (`X-Session` header), and responses carry an `Access-Control-Allow-Origin`
only for `install.potatogamer.uk` (plus `localhost` for local site development).
`file://` pages get a `null` origin and are refused. One install runs at a time.

**Lifecycle.** `/close` (or the 120 second idle backstop) stops the server, but
only after any in-flight install finishes, so a slow download is not cut off.
The page hides the Install buttons entirely unless the `web=1` params are present,
so a normal visitor never sees a button that cannot work.

Progress shown on the page comes from the same `AppRowReporter` that drives the
terminal board, so both views show identical step text.

The launcher's `UI_APPS_DIR` must match the manifest's `install_dir`, and its
`UI_PY_EMBED_VER` should match the version in the manifest's `python` entry. Keep
the raw GitHub URLs at the top of the `.bat` in sync with the branch. The
launcher expects CRLF line endings.

### The `python` manifest entry

Portable Python is declared as a normal (but `hidden`) manifest app:

```json
{
  "id": "python",
  "name": "Python (portable)",
  "hidden": true,
  "url": "https://www.python.org/ftp/python/3.12.7/python-3.12.7-embed-amd64.zip",
  "archive_type": "zip",
  "strip_root_folder": false
}
```

Because `app_dir` is `Apps\<id>`, this installs to `Apps\python` — the exact
place the launcher unpacks it. When the script runs under that interpreter it
**self-registers** a receipt (`register_portable_interpreter`), so the entry shows
as `[INSTALLED]` and can be uninstalled/updated like any other app. `hidden: true`
keeps it out of the manual install picker. While the interpreter is in use it is
**protected**: it is never replaced or removed mid-run. The uninstall menu shows it
as `[INTEGRAL - in use]` and refuses to select it, and `uninstall_app` / the install
worker both hard-block it (`is_active_interpreter`). A Python installed under a
*different* interpreter (i.e. when running on system Python) is treated normally.

## Where data lives

Everything the tool creates lives under the configured `install_dir`
(default `%USERPROFILE%\Documents\Apps`):

- `<id>/` — each installed app
- `python/` — portable Python (only when no system Python is present)
- `.installer/` — the launcher's downloaded script + manifest
- `.updater/` — the startup-update bundle
- `.tools/` — bootstrapped tools (e.g. 7-Zip)
- `.tmp/` — staging/rollback scratch space
- `install_log.json` — receipts

The only things that **must** live outside `Apps` are **Start-menu shortcuts**,
**desktop shortcuts** (only if `create_desktop_shortcuts` is set), the **Startup
shortcut**, and **per-user registry** entries. Their locations are recorded in
`install_log.json` under `external_paths`, and each app's own shortcuts/registry
keys are listed in its receipt.

## Landing page

[`site/`](site/) contains a static `index.html` + `vercel.json` that links
directly to the raw `.bat`, plus `apps.html`, an app list that fetches
`apps.json` at runtime (so it needs no manual updates) and shows only the
non-`hidden` apps with their `name`, `description` and `tags`. Deploy from
`site/` with `vercel --prod`, or import the repo in the Vercel dashboard and set
**Root Directory** to `site`.

## Selecting apps (works with hundreds of apps)

The install, update and uninstall menus use one searchable, paged selector:

| Input | Action |
|-------|--------|
| `1,3,5-9` | Toggle the listed apps / ranges (persists across searches) |
| `/steam` | Filter by name, id, category or tags; `/` alone clears the filter |
| `n` / `p` | Next / previous page (for long lists) |
| `c` | Clear current selection |
| `a` | Select all (in the current filter) |
| `e` (or Enter) | Finish with the current selection |

Selections are kept as you search, so you can filter, pick a few, search again,
pick more, then finish once.

## Manifest schema

Top-level keys: `install_dir`, `start_menu_subfolder`, `create_desktop_shortcuts`,
`apps` (a non-empty list). Each app supports:

| Field | Notes |
|-------|-------|
| `id`, `name` | Required. `id` is `[a-zA-Z0-9._-]+` and unique. |
| `github_repo` + `asset_regex` | Resolve a release asset. Optional `asset_exclude_regex`, `include_prereleases`. |
| `listing_url` + `asset_regex` | Resolve the newest matching file from a plain HTTP directory listing. Optional `asset_exclude_regex`, and `listing_versioned_dirs: true` to first descend into the highest version sub-folder (e.g. KDE's `stable/krita/<ver>/` or Blender's `release/Blender<ver>/`). The highest version among matches wins. |
| `url` | Direct download. Optional `download_filename`. May contain a `{version}` placeholder (see `version_url`). |
| `version_url` | URL of a small file that names the current version/revision. Its trimmed first line replaces `{version}` in `url` or `listing_url`. Use when the download path embeds a revision but the host disables directory listing (e.g. Chromium's `LAST_CHANGE`). |
| `version_json_path` | Optional. Treats the `version_url` response as JSON and reads a dotted path instead of the first line. A segment starting with `@` selects the first array element where that key is truthy: `channels.Stable.version` (Chromium via Chrome for Testing), `@lts.version` (Node.js LTS list). |
| `archive_type` | `zip` (default), `7z`, or `file`. |
| `target_filename` | Required for `archive_type: file`. |
| `strip_root_folder` | Unwrap a single top-level folder. |
| `extract_include` | **7z only.** Case-insensitive allow-list of paths/globs to extract. |
| `nested_archive` | **7z only.** Name of an inner archive inside the downloaded file (e.g. `vivaldi.7z`). When set, that member is extracted first and `extract_include`/`strip_root_folder` apply to its contents. Use for wrapper installers that bundle the real payload as a nested archive. |
| `preserve_dirs` | Folders kept across a clean reinstall (e.g. `data`). |
| `preserve_files` | Individual files kept across a clean reinstall (e.g. `accounts.json`, `config.xml`). |
| `in_place` | Overlay files instead of replacing the folder. |
| `install_once` | Seed the app once; skip later runs if it is installed and unchanged (for self-updating apps like Steam). |
| `sha256` | Optional checksum: a 64-hex string, or an object mapping a filename substring to a digest. |
| `bin_dirs`, `wrappers` | Add to user PATH; generate `.cmd`/`.bat` wrappers. `{app_dir}` is substituted. |
| `shortcuts`, `context_menus` | Start-menu/desktop shortcuts and Explorer context-menu entries (per-user, HKCU). Shortcut `args` may contain `{app_dir}`. |
| `post_install_run` | `{target, args, wait}` run once after install. |
| `auto_update` | Set `false` to exclude from update checks. |
| `hidden` | Keep the app out of the manual install picker (still recognized as installed, and listed for uninstall). |
| `description`, `tags` | Cosmetic only; ignored by the installer. Used by the website's app list (`site/apps.html`). |
| `tested` | `"Confirmed"` (tested and working), `"Untested"` (present but not verified), or `"Broken"` (currently does not work). Cosmetic; shown as a badge on the website's app list. Missing values are shown as Untested. |
| `warning` | Optional caveat shown with a warning triangle on the website's app list (e.g. features that need admin rights). Cosmetic; ignored by the installer. |
| `info` | Optional extra detail (how the app works, requirements) shown behind an info icon on the website's app list. Keep `description` focused on what the app is and put technical context here. Cosmetic; ignored by the installer. |

### Notes on self-updating apps

Apps that update themselves (e.g. Steam) should set `install_once: true`. The
script extracts just the bootstrap once and then steps back, so it never
overwrites files the app manages itself. A manifest config change will re-seed it.

### Notes on 7z archives

`extract_include` patterns are matched case-insensitively against the archive's
real entries, and a pattern that matches nothing is a hard error (so a typo can
never install an empty folder or wipe an existing install).

## How installs are performed (internals)

Each app installs in these steps, surfaced on the live multi-app board:

1. Resolve the download URL (GitHub release asset or direct `url`).
2. Ensure a 7-Zip extractor, in this order: a 7-Zip installed through this tool
   (the `7zip` app's receipt), then one on the system, then a bootstrapped
   `7za.exe`.
3. Download into `~/Documents/Apps/.tmp`, verify `Content-Length` and any `sha256`.
4. Extract into staging and **atomically deploy** into `~/Documents/Apps/<id>`:
   a rollback backup is kept until the new tree is fully in place, and
   `preserve_dirs` / `preserve_files` are carried over. An empty staging tree is always rejected.
5. Set up the icon, wrappers, user PATH, shortcuts and context menus.
6. Optionally run `post_install_run` (skipped for background updates).
7. Record a per-app receipt in `install_log.json` (used for clean uninstall and
   update detection).

Parallel installs are capped at `MAX_PARALLEL_INSTALLS` (default 4), with each
thread driving its own row; contended resources (7-Zip, user PATH, the install
log) show `[ WAIT ]` while another thread holds them.
