# Architecture and operations

## Components

`automation.py` is the single qBittorrent event entry point. It loads one `config.ini`, establishes the shared qBittorrent connection, and routes `added` or `finished` events to named workers. After the event's work, it asks the deleted-release worker whether its configured interval is due (when enabled). A finished event also checks whether weekly hardlink maintenance is due and launches it separately so it cannot hold up qBittorrent.

```text
qBittorrent: added    --%K--> automation.py --> torrent_file_blocker
qBittorrent: finished --%K--> automation.py --> torrent_tagger_seeder
                                            \-> rar_extractor
Finished event ----------------------------> check weekly disk interval
                                               |
                          if due --> detached disk_hardlinker --> jdupes (configured drives)
Both events -------------------------------> check deleted-releases interval (if enabled)
                                               |
                          if due --> deleted_releases
                                               |
                           Tracker -> qBittorrent -> Sonarr/Radarr
```

Everything underneath `common/` is service plumbing, not application policy:

- `common/config.py`: one authoritative INI reader.
- `common/logging_setup.py`: rotating worker logs.
- `common/categories.py`: `tv_*` and `anime_tv_*` to Sonarr, `movies_*` and `anime_movies_*` to Radarr.
- `common/qbittorrent.py`: the API, authentication, torrent/file lookup, tagging, forced seeding, deletion.
- `common/arr.py`: the common Sonarr/Radarr API v3 operations, with episode-file/movie-file distinction.
- `common/tracker.py`: reference cookie-cached session, form login, and authenticated notification HTML retrieval.

## Responsibilities and sequence

### When a torrent is added

1. `torrent_file_blocker` receives `%K` (40/64 hexadecimal characters), waits for an assigned category and metadata if necessary, normalizes names, and checks the configured extensions/directories.
2. If a blocked file is found, it requests a Sonarr/Radarr blocklist using the category, then removes the torrent and payload via qBittorrent. By default, deletion continues if blocklisting fails.
3. If no blocked content is found, it leaves the torrent alone.
4. Once live work completes, stale lock files older than 24 hours are pruned safely, and the dispatcher considers deleted-release maintenance if enabled and due.

### When a torrent finishes

1. `torrent_tagger_seeder` applies missing category/tracker tags, preserving existing tags, and forces long-term seeding for configured private-tracker domains.
2. `rar_extractor` identifies first RAR volumes and extracts locally without deleting the archives or extracted files. If `.rar` is configured in `blocked_extensions`, the earlier added-event inspection rejects the release.
3. The dispatcher checks whether hardlink maintenance is due; if so, it launches the worker in a separate process so the event handler does not wait for a multi-hour scan.
4. The dispatcher considers deleted-release maintenance if enabled and due.

The qBittorrent hooks are separate OS processes. Admission inspection runs when added, and completion work runs when finished.

### Private-tracker deletion notification correction

1. `TrackerClient` loads cached cookies first and logs in via its configured form only when necessary.
2. Only notifications matching `Torrent … has been deleted. Reason: …` are processed.
3. Load qBittorrent's current torrent list once. Match the notified release name to its exact current torrent name, then obtain its info hash and category.
4. Route to Sonarr or Radarr *only* through the category. The owning application looks up history/queue using qBittorrent's `%K` ID first, then the available v1 and v2 info hashes if the first lookup finds nothing. Only the canonical `%K` ID is used for qBittorrent operations.
5. On apply, delete matched imported files using current file IDs, blocklist through the queue or failed-history action, and let Sonarr/Radarr handle its replacement search.
6. Verify whether qBittorrent removed the torrent. If still present, delete it through qBittorrent; verify again.
7. Mark the notice completed only after success or if the torrent was already absent. Unresolved cases stay pending; log the issue rather than guessing.

## Configuration and state

`config.ini` contains **all adjustable settings**, across every worker. There are no other worker INIs. `state/deleted_releases.json` holds completed notifications and the last successful check timestamp. `state/disk_hardlinker.json` holds the weekly last attempt, result, and last success. A separate cookie jar is kept in `state/`. Lock files live under `state/`. These are operational data, not settings.

Maintenance intervals are checked on qBittorrent events. An event that arrives too soon skips polling immediately. Concurrent events use a nonblocking file lock so they don't all run the same poll. No cron job or daemon is needed; a quiet qBittorrent means a delayed check, which is intentional.

## Extension points

To swap qBittorrent for another client, replace `common/qbittorrent.py` and the event-hook commands; workers use only its exposed methods. If an Arr API changes, adjust `common/arr.py`. To adapt deleted-release notifications for a different tracker, adjust `common/tracker.py` and `parse_notices()` in `workers/deleted_releases.py`. New workers should use the existing clients and get operating settings from `config.ini`, while keeping their own decisions within `workers/`.

## v1/v2 and hybrid torrent identity

The qBittorrent event hooks pass `%K` for added and finished operations. This is qBittorrent's **torrent identifier**, which may differ from the BitTorrent v1 info hash on a hybrid torrent. The shared qBittorrent client provides `arr_hashes(torrent_id, torrent=None)` to return the canonical identifier plus any available `infohash_v1` and `infohash_v2`. The method accepts absent v1 or v2 values without error; if `torrents/info` lacks the hash fields, it reads `torrents/properties` once for those optional values.

The shared Arr client queries history and queue for `%K` first; only if no match exists does it try an alternate hash. The first exact download-ID match is used. The chosen alternative is **never** used for qBittorrent deletion, file retrieval, locking, or event lookup. This behavior is shared by the file blocker and deleted-releases worker.

## Weekly jdupes hardlink consolidation

This worker is intentionally periodic but **event-triggered**, not a separate scheduler or a per-transfer scan. A completed event asks if `interval_days` (default 7) have elapsed since the previous attempt. Only when due does it launch a background process with its own cross-process lock. The long scan processes configured `drives` sequentially; the triggering torrent's location is irrelevant.

Directories are explicitly configured in `[disk_hardlinker]` per drive. Mount and path checks prevent writes to unmounted drives, and `-1` prevents cross-filesystem matches. Any paths on distinct devices are processed in separate commands. `-O` preserves configured path order, and `-s` is omitted so symlinks are not followed. Exclusions protect `.Trash-1000`, `lost+found`, `.rsync-partial`, and configured temporary/metadata extensions.

The only mutation performed is `jdupes -L` hardlink replacement of verified duplicates. Nothing is moved, no torrent state is changed, and `.rsync-partial` directories are not deleted. `jdupes` is executed under a pseudo-terminal (`pty`) so it emits full `[SRC]` / `---->` action lines rather than auto-quieting, while stripping transient progress lines from transcripts. Per-drive clean transcripts and the rotating `disk_hardlinker.log` summary record actions, nonzero exits, and permission failures. Any scan failure leaves `last_success` unchanged while `last_attempt` prevents constant retry churn until the next interval.
