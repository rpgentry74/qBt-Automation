# Configuration guide

The single `config.ini` is authoritative. All workers load it using `common/config.py`.

| INI section | Controls |
| --- | --- |
| `[services]` | Shared API request timeout |
| `[qbittorrent]` | URL and authentication |
| `[sonarr]`, `[radarr]` | API URLs and keys |
| `[tracker]` | Reference tracker username/password, notifications URL, optional login URL, and session-cookie file |
| `[categories]` | Which qBittorrent categories belong to Sonarr/Radarr |
| `[torrent_file_blocker]` | Enablement, checked categories, extensions, disc folders, exceptions, metadata delay, blocklist retries and delete-on-blocklist-failure |
| `[torrent_tagger_seeder]` | Tags, private tracker domains, and force seeding |
| `[rar_extractor]` | Extraction enablement, `7z` / `unrar`, timeout |
| `[deleted_releases]` | Enablement, due interval, verification delay, and optional legacy checkpoint import path |
| `[disk_hardlinker]` | Seven-day interval, configured drives and per-drive paths, `jdupes` exclusions, and noninteractive execution permissions |
| `[state]` | Runtime state directory |
| `[logging]` | Log directory, level, rotation size, and retained log count |

## Category patterns

Patterns are comma-separated `fnmatch`/shell-style patterns. The examples `tv_*`, `anime_tv_*`, `movies_*`, and `anime_movies_*` are intentionally disjoint. Adding or changing a drive category is a configuration change, not a code change.

The categories in `[categories]` decide which Arr application owns a torrent. The `checked_categories` setting in `[torrent_file_blocker]` independently decides which categories undergo file inspection. The latter does **not** change ownership.

## The single RAR decision

There is no separate RAR allow/reject flag. The `.rar` extension in `blocked_extensions` determines whether RAR torrents are rejected on add. If it is not blocked, the extractor processes RARs on finish. `rar_extractor.enabled` simply controls whether the extraction capability runs at all.

When `.rar` is blocked, classic `.r00`, `.r01` parts are treated as belonging to the blocked archive format. That does not apply when `.rar` is allowed.

## Credentials

- Keep `config.ini` at mode `0600`, owned by the Linux account that runs the qBittorrent event hooks.
- Do not commit `config.ini` or share passkeys/API keys in logs or issue reports.
- The tracker session-cookie jar also contains a login secret; it is saved `0600` under `state/`.

## Deleted-release tracker workflow

`[deleted_releases]` defaults to `enabled = false` in `config.ini.example`. It is an example showing how the author polls private-tracker deletion notices and removes/re-searches invalidated grabs in Sonarr/Radarr. Before enabling it, update `[tracker]` settings and adapt `common/tracker.py` and `parse_notices()` in `workers/deleted_releases.py` if your tracker uses a different login flow or HTML layout.

## Weekly disk hardlinking

The completed event checks `[disk_hardlinker]` only if present and enabled. A separately launched process does the long scan and returns no data to qBittorrent's event handler. The first check with no checkpoint is due immediately; later attempts occur no more frequently than `interval_days` (default 7). No downloads means no scheduled scan. An incomplete run logs its failures and is throttled until the next interval (rather than rerunning on every download). `last_success` is only updated after every configured mount and scan has completed.

Use `drives` (e.g. `R0, R1, R2, R3`) and matching `<drive>_paths` entries (`r0_paths`, `r1_paths`, `r2_paths`, `r3_paths`) to configure absolute, comma-separated existing directories. `jdupes` uses `-r -L -1 -O` and config-provided `-X nostr:`/`-X noext:` filters. `-s` is not used. The script rejects symlinked scan roots and unmounted drive mountpoints, and does not follow symlinked subdirectories. It never removes `.rsync-partial`.

`sudo_noninteractive` defaults to `false` and requires the Linux account running qBittorrent to have appropriate read/write and hardlink permissions. Set it to `true` only after securely configuring `sudo -n jdupes` to run without a prompt; ordinary password-requesting sudo is not compatible with an event hook. Per-drive clean output is kept in `logs/jdupes_<drive>.log`; summary outcomes and recorded hardlink actions (`[SRC]` / `---->`) are kept in the normal rotating `logs/disk_hardlinker.log`. No separate INI or new daemon is created.
