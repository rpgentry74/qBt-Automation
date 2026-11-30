"""Reject added torrents with blocked extensions or disc-directory structures.

Derived from the working iso_killer.py: metadata retries, name normalization,
per-hash lock, blocklist-before-delete and Policy A are retained. The same
inspection can now apply to TV, anime and movies according to config.ini.
"""
from __future__ import annotations
import fcntl
import logging
import os
import random
import re
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path

from common.arr import Arr
from common.categories import arr_for_category, matches_any

LOG = logging.getLogger('qbt_automation.torrent_file_blocker')
LOCK_MAX_AGE_SECONDS = 24 * 60 * 60


def normalized_parts(name):
    text = unicodedata.normalize('NFKC', str(name)).replace('\\', '/')
    text = ''.join(ch for ch in text if unicodedata.category(ch) != 'Cf')
    return [part.strip().rstrip('. \t').casefold() for part in text.split('/')]


def bad_paths(cfg, names):
    exts = {e.casefold() for e in cfg.csv('torrent_file_blocker', 'blocked_extensions')}
    folders = {e.casefold() for e in cfg.csv('torrent_file_blocker', 'blocked_directories')}
    ignored = {e.casefold() for e in cfg.csv('torrent_file_blocker', 'ignored_filenames')}
    results = []
    for raw_name in names:
        parts = normalized_parts(raw_name)
        if not parts:
            continue
        filename = parts[-1]
        extension = Path(filename).suffix
        # Classic RAR sets use .rar, .r00, .r01. If the user adds .rar to
        # the blocklist, reject the multipart set as well.
        is_rar_part = '.rar' in exts and re.fullmatch(r'\.r\d{2,3}', extension) is not None
        rejected_ext = (extension in exts or is_rar_part) and filename not in ignored
        rejected_folder = any(part in folders for part in parts[:-1])
        if rejected_ext or rejected_folder:
            results.append(raw_name)
    return results


def unexpected_paths(cfg, names):
    """Preserve ISO Killer's warning about unusual but not blocked files."""
    expected = {e.casefold() for e in cfg.csv('torrent_file_blocker', 'expected_extensions')}
    ignored = {e.casefold() for e in cfg.csv('torrent_file_blocker', 'ignored_filenames')}
    odd = []
    for name in names:
        parts = normalized_parts(name)
        base = parts[-1] if parts else ''
        ext = Path(base).suffix
        if base in ignored or ext in expected or re.fullmatch(r'\.r\d{2}|\.\d{3}', ext):
            continue
        odd.append(name)
    return odd


def eligible(cfg, category):
    return matches_any(category or '', cfg.csv('torrent_file_blocker', 'checked_categories'))


@contextmanager
def torrent_lock(cfg, h):
    folder = cfg.path_for('state', 'directory') / 'torrent_locks'
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / (h.lower() + '.lock')).open('a') as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            os.utime(handle.fileno(), None)
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def prune_stale_locks(cfg, max_age_seconds=LOCK_MAX_AGE_SECONDS) -> int:
    """Remove inactive torrent lock files older than max_age_seconds."""
    folder = cfg.path_for('state', 'directory') / 'torrent_locks'
    if not folder.is_dir():
        return 0
    cutoff = time.time() - max_age_seconds
    removed = 0
    for entry in folder.glob('*.lock'):
        if entry.is_symlink():
            continue
        try:
            stat = entry.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            LOG.debug('Skipping unreadable lock %s: %s', entry.name, exc)
            continue
        if stat.st_mtime >= cutoff:
            continue
        try:
            with entry.open('rb') as handle:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                try:
                    fd_stat = os.fstat(handle.fileno())
                    path_stat = entry.stat()
                    if path_stat.st_ino == fd_stat.st_ino and fd_stat.st_mtime < cutoff:
                        entry.unlink()
                        removed += 1
                except FileNotFoundError:
                    continue
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except FileNotFoundError:
            continue
        except OSError as exc:
            LOG.debug('Could not prune lock %s: %s', entry.name, exc)
    if removed > 0:
        LOG.info('Pruned %d stale torrent lock file(s)', removed)
    return removed


def metadata(cfg, qb, h, retry):
    # Same backoff as iso_killer.py for recently added torrents.
    gaps = tuple(int(s) for s in cfg.csv('torrent_file_blocker', 'metadata_retry_gaps')) if retry else ()
    for index in range(len(gaps) + 1):
        try:
            items = qb.files(h)
            if items:
                return items
        except Exception as exc:
            LOG.warning('Torrent metadata unavailable %s: %s', h, exc)
        if index < len(gaps):
            time.sleep(gaps[index])
    return []


def category_for_hash(cfg, qb, h, wait):
    """Return (torrent, status), distinguishing absent from uncategorized torrents.

    Preserve the original add-hook delay for categories assigned shortly after
    a torrent appears. Previews do not need this delay.
    """
    interval = max(1, cfg.integer('torrent_file_blocker', 'category_poll_seconds'))
    ceiling = cfg.integer('torrent_file_blocker', 'category_wait_seconds') if wait else 0
    seen = False
    for elapsed in range(0, ceiling + 1, interval):
        torrent = qb.info(h)
        if torrent is not None:
            seen = True
            if torrent.get('category'):
                return torrent, 'found'
        if elapsed < ceiling:
            time.sleep(min(interval, ceiling - elapsed))
    return None, 'no_category' if seen else 'not_found'


def blocklist_with_retries(cfg, qb, h, category, torrent):
    owner = arr_for_category(cfg, category)
    if owner is None:
        LOG.warning('No Sonarr/Radarr owner for category %s', category)
        return False
    if not cfg.bool('torrent_file_blocker', 'blocklist_enabled'):
        return False
    attempts = max(1, cfg.integer('torrent_file_blocker', 'blocklist_attempts'))
    budget = cfg.number('torrent_file_blocker', 'blocklist_retry_budget_seconds')
    # A compact equivalent of the original retry budget; retries have purpose
    # only when the newly added torrent is not yet visible in Arr history.
    gaps = [2 ** i for i in range(attempts - 1)]
    scale = budget / sum(gaps) if gaps else 0
    jitter = cfg.bool('torrent_file_blocker', 'blocklist_add_jitter')
    client = Arr(cfg, owner)
    hashes = qb.arr_hashes(h, torrent)
    start = time.monotonic()
    target = 0.0
    for index in range(attempts):
        if index:
            target += gaps[index-1] * scale
            when = target + (random.uniform(-0.2, 0.2) if jitter else 0)
            time.sleep(max(0, when - (time.monotonic() - start)))
        try:
            if client.blocklist_by_hash(hashes):
                LOG.info('%s blocklisted %s', owner, h)
                return True
        except Exception as exc:
            LOG.warning('%s blocklist attempt %d/%d failed: %s', owner, index+1, attempts, exc)
    LOG.warning('%s blocklist not confirmed for %s', owner, h)
    return False


def _process_locked(cfg, qb, h, dry_run, from_sweep, known):
    if known is not None:
        torrent, status = known, 'found'
    else:
        torrent, status = category_for_hash(cfg, qb, h, wait=not from_sweep and not dry_run)
    if status == 'not_found':
        LOG.info('Torrent not present in qBittorrent: %s', h)
        return 'not_found'
    if torrent is None or not torrent.get('category'):
        LOG.warning('Torrent exists but category is unavailable for %s', h)
        return 'no_category'
    category = str(torrent['category'])
    if not eligible(cfg, category):
        LOG.debug('Skipping category %s', category)
        return 'wrong_category'
    listing = metadata(cfg, qb, h, retry=not from_sweep)
    if not listing:
        LOG.warning('File metadata unavailable for %s; next event/sweep may recheck', h)
        return 'no_metadata'
    names = [entry.get('name', '') for entry in listing if isinstance(entry, dict)]
    if len(names) != len(listing):
        LOG.warning('Malformed file list for %s', h)
        return 'no_metadata'
    rejected = bad_paths(cfg, names)
    if not rejected:
        odd = unexpected_paths(cfg, names)
        if odd:
            LOG.warning('Unrecognized nonblocked file types in %s: %s',
                        torrent.get('name', h), '; '.join(odd[:10]))
        if not from_sweep:
            LOG.info('ACCEPTED %s | %s | files=%d', torrent.get('name', h), category, len(names))
        return 'clean'
    LOG.warning('BLOCKED %s | %s | offending files: %s',
                torrent.get('name', h), category, '; '.join(rejected[:10]))
    if dry_run:
        return 'would_delete'
    blocked = (blocklist_with_retries(cfg, qb, h, category, torrent)
               if cfg.bool('torrent_file_blocker', 'blocklist_before_delete') else False)
    if not blocked and not cfg.bool('torrent_file_blocker', 'delete_if_blocklist_fails'):
        LOG.warning('Kept torrent because blocklisting failed: %s', h)
        return 'blocklist_failed'
    qb.delete(h, delete_files=True)
    LOG.warning('REMOVED %s | blocklisted=%s | category=%s', h, blocked, category)
    return 'deleted'


def process(cfg, qb, h, dry_run=False, from_sweep=False, known=None):
    if not re.fullmatch(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})', h):
        LOG.error('Invalid torrent identifier: %r', h[:80])
        return 'invalid'
    with torrent_lock(cfg, h) as acquired:
        if not acquired:
            LOG.debug('Another invocation is inspecting %s', h)
            return 'locked'
        result = _process_locked(cfg, qb, h, dry_run, from_sweep, known)
    if not from_sweep and not dry_run:
        prune_stale_locks(cfg)
    return result


def sweep(cfg, qb, dry_run=False):
    counts = {}
    for item in qb.torrents():
        if eligible(cfg, item.get('category', '')):
            h = str(item.get('hash') or '')
            result = process(cfg, qb, h, dry_run=dry_run, from_sweep=True, known=item)
            counts[result] = counts.get(result, 0) + 1
    if not dry_run:
        prune_stale_locks(cfg)
    LOG.info('File-blocker sweep: %s', counts)
    return counts
