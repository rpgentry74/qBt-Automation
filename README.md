# qBittorrent Media Automation

A personal Linux media automation package for qBittorrent, Sonarr, Radarr, and Plex, shared as a working reference. **One `config.ini` controls all services and every worker.**

## What runs

| File | Purpose | Trigger |
| --- | --- | --- |
| `automation.py` | Receives events and dispatches the appropriate worker | qBittorrent added/finished |
| `workers/torrent_file_blocker.py` | Detects prohibited file types and disc structures, blocklists and removes offending torrents | Added event; optional manual sweep |
| `workers/torrent_tagger_seeder.py` | Applies TV/Movie/Anime/tracker tags and enables Force Resume for configured private trackers | Finished event |
| `workers/rar_extractor.py` | Unpacks finished RAR archives, retaining source RAR volumes and extracted files | Finished event |
| `workers/deleted_releases.py` | Example tracker deletion-notice remediation worker using qBittorrent hashes/categories and Sonarr/Radarr | Due on a qBittorrent event; manual check |
| `workers/disk_hardlinker.py` | Runs weekly `jdupes` consolidation for configured staging and media directories on each mounted drive | Due on a finished event; runs detached from the hook |

The `common/` directory is the reusable service layer, not another set of workers. It contains qBittorrent, Sonarr/Radarr, and tracker HTTP clients, plus configuration, category resolution, and logging. See [Architecture](docs/ARCHITECTURE.md) for exact sequencing and responsibilities.

## Install (Linux)

1. Clone this repository to your server (for example `/opt/qBt-Automation` or `/home/<user>/qBt-Automation`).
2. Install Python dependencies and a RAR/hardlink utility if needed:

   ```bash
   sudo apt install python3-requests python3-bs4 p7zip-full jdupes
   ```

   On distributions where `7z` is provided by a newer package, install `7zip` instead. Check with `command -v 7z`. If you don't want RAR support yet, set `rar_extractor.enabled = false`.

3. Create your configuration file:

   ```bash
   cd /path/to/qBt-Automation
   cp config.ini.example config.ini
   chmod 600 config.ini
   ```

   Fill in your qBittorrent, Sonarr, and Radarr URLs/credentials.

4. Preview event handling without changing any download:

   ```bash
   python3 automation.py added "<a-real-qBittorrent-hash>" --preview
   python3 automation.py finished "<a-real-qBittorrent-hash>" --preview
   python3 automation.py tracker-check --preview
   ```

5. When ready, configure qBittorrent's two **Run external program** commands:

   **On torrent added**

   ```bash
   /usr/bin/python3 /path/to/qBt-Automation/automation.py added "%K"
   ```

   **On torrent finished**

   ```bash
   /usr/bin/python3 /path/to/qBt-Automation/automation.py finished "%K"
   ```

   Both use `%K`, the qBittorrent torrent identifier. Configured category patterns determine whether Sonarr or Radarr owns a torrent. No external cron job or daemon is required.

## Commands

```bash
# Read-only inspection of one torrent; no scheduled maintenance
python3 automation.py added "HASH" --preview

# Read-only completed-torrent tagging and RAR detection
python3 automation.py finished "HASH" --preview

# Preview deleted-release corrections, not the due timer
python3 automation.py tracker-check --preview

# Apply a correction to one selected release
python3 automation.py tracker-check --apply --only "Example Show"

# Apply all currently unprocessed deletion notices
python3 automation.py tracker-check --apply

# Reinspect registered torrents using the file blocker (optional)
python3 automation.py sweep --preview
python3 automation.py sweep
```

A normal `added` event runs the file blocker and checks if deleted-release maintenance is due. A normal `finished` event tags/forces seeding, extracts permitted RARs, checks whether weekly hardlink maintenance is due, and checks deleted-release maintenance. The hardlink scan launches in its own background process so the completion hook does not wait for a multi-hour scan. An explicit `--preview` never invokes live deleted-release or hardlink maintenance.

## Choosing what gets blocked

Edit `[torrent_file_blocker] blocked_extensions` in `config.ini`. Leaving `.rar` out of `blocked_extensions` allows archives to be extracted after finishing. Add `.rar` to reject RAR torrents when added; the extractor does not need a separate reject policy. Existing extension/folder inspection applies to all configured `checked_categories`. See [Configuration](docs/CONFIGURATION.md).

## RAR extraction and hardlinks

RAR files are extracted into their *existing per-drive qBittorrent download directory*. Original RAR parts remain unchanged for long-term seeding. Sonarr/Radarr can hardlink the extracted video into the corresponding Plex TV/Movies library when the staging and library locations reside on the same underlying filesystem. There is deliberately **no post-import cleanup or archive deletion**.

Recognized first volumes include `release.rar` with `.r00` parts and `release.part01.rar` / `release.part1.rar`. The worker calls `7z x -aos` or `unrar x -o-` to preserve existing extracted files. Extraction errors are recorded in `logs/rar_extractor.log`.

## Deleted-release remediation (example private-tracker workflow)

`workers/deleted_releases.py` and `common/tracker.py` are **disabled by default** (`[deleted_releases] enabled = false` in `config.ini.example`). They are included to show how I automatically clean up and re-search releases that were nuked/deleted on my own private tracker:

1. Poll the tracker's notifications page at most once every `check_interval_hours` (24 hours by default), using a nonblocking lock so concurrent qBittorrent events do not duplicate polls.
2. Match deletion notices against active qBittorrent torrents by normalized release name to obtain the exact hash and category.
3. Route through Sonarr or Radarr by category, delete positively identified imported files, mark the grab failed / blocklist it so Sonarr/Radarr searches for a replacement, and remove the dead torrent from qBittorrent.

Because every private tracker's login flow and notification HTML differ, `common/tracker.py` (`TrackerClient`) and `parse_notices()` in `workers/deleted_releases.py` are provided as a reference implementation for form-based login + an HTML `#notificationsTable`. Adapt the login URL, selectors, or notice regex to match your own tracker before enabling it.

If you have an older checkpoint file from a prior script, set `[deleted_releases] legacy_state_file` to import completed notices into `state/deleted_releases.json` on the first run.

## Weekly hardlink maintenance

Each finished event checks the timestamp in `state/disk_hardlinker.json`. The **first** such event after enabling the worker starts a scan if no checkpoint exists. Subsequent events start at most one scan every `interval_days` (default 7). There is one process lock for all configured `drives`; drives run sequentially. A failed or incomplete run is logged without repeating at every download: the next attempt is eligible seven days after the last attempt. Successful completion is tracked separately.

Example multi-drive layout in `config.ini.example`:

| Physical mount | Included | Example excluded folders |
| --- | --- | --- |
| `/mnt/R0` | `_staging`, `TV` | Unlisted directories |
| `/mnt/R1` | `_staging`, `TV` | Unlisted directories |
| `/mnt/R2` | `_staging`, `TV`, `Movies`, `Anime` | Unlisted directories |
| `/mnt/R3` | `_staging`, `TV`, `Movies`, `Anime` | Unlisted directories |

For each configured drive, the worker verifies that `/mnt/<drive>` is mounted and the requested paths exist. It separates configured paths by actual filesystem when needed, and adds `jdupes -1 -O` to prevent links across filesystems and respect path order. It preserves `-r -L` behavior and configured `nostr` / `noext` exclusions. It does **not** pass `-s`, so symbolic links are not followed. It does **not** delete `.rsync-partial` directories or move/recheck torrents.

`logs/disk_hardlinker.log` records starts, results, hardlink action counts, every `[SRC]` / `---->` hardlink action, and approximate net free-space changes. `logs/jdupes_<drive>.log` holds the most recent clean `jdupes` output per drive. The free-space number is a **net filesystem change during the scan**, not an exact saving attributable to hardlinking, since other media activity may continue. `state/disk_hardlinker.json` and its lock are runtime data, not extra settings.

**Privileges:** qBittorrent runs the worker as the user account running qBittorrent. The default `sudo_noninteractive = false` runs `jdupes` as that user, which needs permission to read and relink the relevant files. If those permissions are insufficient, the worker logs failures and does not claim success. The optional `sudo_noninteractive = true` runs `sudo -n jdupes`, which works **only if non-interactive sudo for `jdupes` has already been securely configured**. The script never prompts for a password during a download. Do not run the entire qBittorrent dispatcher as root.

## Constraints

- Requires Python 3.10+ and the `requests` and `beautifulsoup4` packages (see `requirements.txt` or `python3-requests` / `python3-bs4`).
- RAR utility (`7z` or `unrar`) required only when extraction is enabled and an archive appears.
- `jdupes` required only when `[disk_hardlinker] enabled = true`.
- Imported Sonarr/Radarr files and download payloads are deleted only by the two intentionally destructive workers (`torrent_file_blocker` and `deleted_releases`). RAR extraction and hardlinking do not delete media.
- Built for a single-host Linux media server; a host outage simply postpones periodic checks until the next qBittorrent event.

## Hybrid torrent compatibility

Both qBittorrent hooks use `%K`. qBittorrent uses this identifier for its own API calls. For Sonarr/Radarr history lookups, the shared client tries `%K` and, only if it has no match, the torrent's available v1 and v2 hashes. An unavailable v1 or v2 hash is normal and does not prevent processing.
