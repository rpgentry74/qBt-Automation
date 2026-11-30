"""Process private-tracker deletion notices and correct managed Sonarr/Radarr media.

The tracker supplies deletion notices; qBittorrent supplies the exact torrent hash
and owning category; Sonarr/Radarr delete imported media and blocklist; the
qBittorrent torrent is removed if needed. The worker records completed notices.

Note: `parse_notices()` is a reference parser matching the author's private tracker
notification HTML table (`#notificationsTable`). Adapt the selector or regex if
your tracker formats deletion notices differently.
"""
from __future__ import annotations
import fcntl
import hashlib
import json
import logging
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from bs4 import BeautifulSoup
from common.arr import Arr
from common.categories import arr_for_category
from common.tracker import TrackerClient

LOG = logging.getLogger('qbt_automation.deleted_releases')
NOTICE_RE = re.compile(r'^Torrent (.+?) has been deleted\. Reason:\s*(.+)$', re.I | re.S)


def release_key(text):
    return ''.join(c for c in str(text).casefold() if c.isalnum())


def parse_notices(html):
    table = BeautifulSoup(html, 'html.parser').select_one('#notificationsTable')
    if table is None:
        raise RuntimeError('Tracker notification table is missing')
    notices = []
    for row in table.select('tbody tr'):
        cells = row.find_all('td', recursive=False)
        if len(cells) < 4:
            continue
        message = cells[3].get_text(' ', strip=True)
        match = NOTICE_RE.match(message)
        if not match:
            continue  # Achievements and non-deletion notices are not corrections.
        sent = str(cells[1].get('data-sort') or cells[1].get_text(' ', strip=True))
        identity = hashlib.sha256((sent + '\0' + message).encode()).hexdigest()[:20]
        notices.append({'id': identity, 'name': match.group(1).strip(),
                        'reason': match.group(2).strip(), 'sent': sent})
    return notices


def state_path(cfg):
    folder = cfg.path_for('state', 'directory')
    folder.mkdir(parents=True, exist_ok=True)
    return folder / 'deleted_releases.json'


def load_state(cfg):
    primary = state_path(cfg)
    origin = primary
    if not origin.exists():
        legacy = cfg.get('deleted_releases', 'legacy_state_file')
        if legacy:
            previous = cfg.path_for('deleted_releases', 'legacy_state_file')
            if previous.is_file():
                origin = previous
                LOG.info('Using previous deleted-releases state: %s', origin)
    if not origin.exists():
        return {'done': {}, 'last_successful_check': None}
    saved = json.loads(origin.read_text(encoding='utf-8'))
    if not isinstance(saved.get('done'), dict):
        raise ValueError('Deleted-releases state file is invalid')
    saved.setdefault('last_successful_check', None)
    return saved


def save_state(cfg, data):
    p = state_path(cfg)
    tmp = p.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding='utf-8')
    os.chmod(tmp, 0o600)
    tmp.replace(p)


@contextmanager
def maintenance_lock(cfg):
    """Only one tracker notification check at a time, even when many torrents finish together."""
    p = cfg.path_for('state', 'directory') / 'deleted_releases.lock'
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('a') as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def due(cfg, state):
    stamp = state.get('last_successful_check')
    if not stamp:
        return True
    try:
        previous = datetime.fromisoformat(stamp)
        return (datetime.now(timezone.utc) - previous).total_seconds() >= (
            cfg.number('deleted_releases', 'check_interval_hours') * 3600)
    except (TypeError, ValueError):
        return True


def execute(cfg, qb, *, apply, only=None, scheduled=False):
    """Run one poll and corrections. Preview never alters qBit/Arr or state."""
    state = load_state(cfg)
    if scheduled and not due(cfg, state):
        return True
    notices = parse_notices(TrackerClient(cfg, LOG).page())
    pending = [n for n in notices if n['id'] not in state['done']]
    if only:
        pending = [n for n in pending if release_key(only) in release_key(n['name'])]
    LOG.info('Tracker: %d deletion notices, %d pending, mode=%s',
             len(notices), len(pending), 'APPLY' if apply else 'PREVIEW')
    errors = 0
    if pending:
        if qb is None:
            from common.qbittorrent import Qbittorrent
            qb = Qbittorrent(cfg)
        by_name = {}
        for item in qb.torrents():
            by_name.setdefault(release_key(item.get('name', '')), []).append(item)
        clients = {}
        for n in reversed(pending):
            name = n['name']
            candidates = by_name.get(release_key(name), [])
            result = None
            if not candidates:
                LOG.info('ALREADY ABSENT | %s', name)
                result = 'not_present'
            elif len(candidates) > 1:
                LOG.warning('AMBIGUOUS qBittorrent release: %s (matches=%d)', name, len(candidates))
                result = 'ambiguous'
            else:
                torrent = candidates[0]
                h = str(torrent.get('hash') or '')
                owner = arr_for_category(cfg, str(torrent.get('category') or ''))
                LOG.info('MATCH | %s | category=%s | hash=%s | reason=%s',
                         name, torrent.get('category'), h, n['reason'])
                if not owner:
                    LOG.warning('No unique Sonarr/Radarr category for %s', name)
                    result = 'unknown_category'
                else:
                    try:
                        if owner not in clients:
                            clients[owner] = Arr(cfg, owner)
                        app = clients[owner]
                        plan = app.correction_plan(qb.arr_hashes(h, torrent))
                        if plan is None:
                            LOG.warning('%s cannot locate hash %s', owner, h)
                            result = 'unassigned'
                        elif plan['uncertain']:
                            LOG.warning('Uncertain imported-file association: %s', '; '.join(plan['uncertain']))
                            result = 'needs_review'
                        elif not plan['grabbed'] and not plan['queue'] and not plan['failed']:
                            LOG.warning('%s has no actionable queue/grab record for %s', owner, name)
                            result = 'needs_review'
                        else:
                            LOG.info('%s history: grabbed=%d imported=%d current_files=%d queue=%d failed=%s',
                                     owner, len(plan['grabbed']), len(plan['imported']),
                                     len(plan['files']), len(plan['queue']), plan['failed'])
                            if not apply:
                                result = 'preview'
                            else:
                                app.apply_correction(plan, LOG)
                                time.sleep(cfg.number('deleted_releases', 'verify_delay_seconds'))
                                if qb.present(h):
                                    LOG.info('%s left the torrent seeding; removing from qBittorrent', owner)
                                    qb.delete(h, delete_files=True)
                                    time.sleep(1)
                                result = 'removed' if not qb.present(h) else 'still_present'
                                LOG.info('CORRECTION %s | %s | %s', result.upper(), owner, name)
                    except Exception as exc:
                        LOG.error('FAILED %s: %s', name, exc)
                        result = 'error'
            if result in ('ambiguous', 'unknown_category', 'needs_review',
                          'unassigned', 'still_present', 'error'):
                errors += 1
            if apply and result in ('removed', 'not_present'):
                state['done'][n['id']] = {'name': name, 'status': result,
                                          'when': datetime.now(timezone.utc).isoformat()}
                save_state(cfg, state)
    # A successful poll is independent of whether an individual correction worked.
    # Retain unresolved notices as pending, but respect the configured interval.
    if apply and only is None:
        state['last_successful_check'] = datetime.now(timezone.utc).isoformat()
        save_state(cfg, state)
        LOG.info('Tracker notification check complete; last check recorded')
    if errors:
        LOG.warning('Tracker check had %d unresolved item(s); retry at next scheduled check', errors)
    elif not apply:
        LOG.info('Preview complete: no state changed')
    return errors == 0


def run(cfg, *, apply=False, only=None, scheduled=False, qb=None):
    if scheduled and not cfg.bool('deleted_releases', 'enabled'):
        return True
    with maintenance_lock(cfg) as acquired:
        if not acquired:
            LOG.debug('Another tracker notification check is running')
            return True
        return execute(cfg, qb, apply=apply, only=only, scheduled=scheduled)
