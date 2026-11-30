# Change history

## v1.4: Public sanitization, PTY hardlink logging, and lock pruning

- Generalize tracker references (`common/tracker.py`, `workers/deleted_releases.py`, and `[torrent_tagger_seeder]` private-tracker settings) and remove personal identifiers from example configs, docs, and tests.
- Make `[disk_hardlinker] drives` configurable via `config.ini`.
- Run `jdupes` under a PTY in `workers/disk_hardlinker.py`, strip transient progress output, record `[SRC]` / `---->` actions in `logs/disk_hardlinker.log`, and align the transcript header with `-r -L -1 -O`.
- Add safe age-based pruning for stale lock files under `state/torrent_locks/`.

## v1.3: Weekly jdupes hardlink maintenance

- Add `workers/disk_hardlinker.py`, triggered by the existing qBittorrent finished hook.
- One seven-day due check and checkpoint across all configured drives; no scan per transfer, no cron, no new manual command.
- Run the long scan in a separate process, with a cross-process lock; do not delay qBittorrent completion handling.
- Keep `jdupes -r -L` behavior and add `-1` to guard filesystem boundaries. Drop `-s`, so symbolic links are not followed.
- Record successful hardlink actions, failed link actions, exit status, and net free-space changes; preserve output in last-run per-drive log files.
- Track `last_attempt` and `last_success` separately. Failed scans are recorded but do not cause expensive retries at every torrent completion.
- Avoid deleting `.rsync-partial` directories, changing torrent categories, moving downloads, or modifying Plex/Sonarr/Radarr.
- Support normal non-privileged execution or explicitly configured passwordless `sudo -n`; never prompt for credentials from a qBittorrent hook.

## v1.2: qBittorrent v1/v2/hybrid hash matching

- Keep `%K` as the qBittorrent event and API identifier for file inspection, tags, deletion, and seeding.
- Add `Qbittorrent.arr_hashes()` to expose the canonical ID and available v1 and v2 info hashes for Sonarr/Radarr history lookups.
- When the torrent list does not include the v1/v2 fields, retrieve them from `torrents/properties` once. Missing hashes are normal; keep the original ID.
- Sonarr/Radarr lookup tries the canonical ID first and alternative identifiers only when it finds no exact matching history or queue entry.
- Apply this through both the torrent file blocker and the deleted-releases worker.

## v1.1: file-blocker lookup report

- Distinguish a torrent absent from qBittorrent (`not_found`) from an existing torrent with an unassigned category (`no_category`).

## v1: unified package

- Shared configuration, clients, event dispatcher, and independent workers.
