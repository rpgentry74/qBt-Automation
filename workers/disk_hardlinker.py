"""Weekly, event-triggered hardlink consolidation with jdupes.

A finished torrent only checks whether the weekly interval has elapsed. If due,
the dispatcher starts a detached copy of itself, so multi-hour filesystem
scans never hold up qBittorrent's completion hook. A process lock and an
atomic checkpoint prevent duplicate scans when torrents finish together.

Only explicitly configured staging/library paths are passed to jdupes. This
worker never moves files, deletes .rsync-partial folders, or changes torrent
categories. It intentionally does not follow symbolic links.
"""
from __future__ import annotations

import codecs
import errno
import fcntl
import json
import logging
import os
import pty
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path

LOG = logging.getLogger('qbt_automation.disk_hardlinker')
DEFAULT_DRIVES = ('R0', 'R1', 'R2', 'R3')
_PROGRESS_RE = re.compile(r'^(?:Scanning:|Progress \[)')
_SAFE_DRIVE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')


def _utcnow():
    return datetime.now(timezone.utc)


def _state_file(cfg):
    return cfg.path_for('state', 'directory') / 'disk_hardlinker.json'


def _load_state(cfg):
    path = _state_file(cfg)
    if not path.exists():
        return {}
    saved = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(saved, dict):
        raise ValueError(f'Invalid hardlink maintenance state file: {path}')
    return saved


def _write_state(cfg, data):
    path = _state_file(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    try:
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding='utf-8')
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def is_due(cfg, state):
    """Throttle attempts as well as successes, so failures do not cause churn."""
    stamp = state.get('last_attempt') or state.get('last_success')
    if not stamp:
        return True
    try:
        last = datetime.fromisoformat(stamp)
        if last.tzinfo is None:
            return True
        return _utcnow() >= last + timedelta(days=cfg.number('disk_hardlinker', 'interval_days'))
    except (ValueError, TypeError, OverflowError):
        return True


@contextmanager
def _lock(cfg):
    lock = cfg.path_for('state', 'directory') / 'disk_hardlinker.lock'
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open('a') as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def enabled(cfg):
    # Installing an update must not break an existing config.ini or turn on
    # hardlink modification before the owner adds the new configuration.
    return cfg.data.has_section('disk_hardlinker') and cfg.bool('disk_hardlinker', 'enabled')


def start_if_due(cfg):
    """Called on a real finished event. Launch in background if due."""
    if not enabled(cfg):
        return 'disabled'
    if not is_due(cfg, _load_state(cfg)):
        return 'not_due'
    entrypoint = Path(__file__).resolve().parents[1] / 'automation.py'
    command = [sys.executable, str(entrypoint), '--config', str(cfg.path), '_hardlink-run']
    # The child takes the exclusive lock and rechecks the due timestamp.
    # This process returns promptly to qBittorrent.
    child = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, close_fds=True)
    LOG.info('Weekly hardlink check due; launched background job pid=%d', child.pid)
    return 'started'


def _configured_drives(cfg) -> tuple[tuple[str, ...], bool]:
    if cfg.data.has_option('disk_hardlinker', 'drives'):
        raw = cfg.csv('disk_hardlinker', 'drives')
        if not raw:
            LOG.error('No drives configured in [disk_hardlinker] drives')
            return (), False
    else:
        raw = DEFAULT_DRIVES
    valid = []
    ok = True
    for entry in raw:
        if not _SAFE_DRIVE_RE.fullmatch(entry):
            LOG.error('Invalid drive name in [disk_hardlinker] drives: %r', entry)
            ok = False
            continue
        if entry not in valid:
            valid.append(entry)
    return tuple(valid), ok


def _mount_root(cfg) -> Path:
    if cfg.data.has_option('disk_hardlinker', 'mount_root') and cfg.get('disk_hardlinker', 'mount_root'):
        return Path(os.path.expanduser(cfg.get('disk_hardlinker', 'mount_root')))
    return Path('/mnt')


def _paths_for_drive(cfg, drive):
    """Resolve configured directories and group by device, never by name."""
    groups = {}
    complete = True
    drive_root = _mount_root(cfg) / drive
    paths_key = f'{drive.lower()}_paths'
    if not cfg.data.has_option('disk_hardlinker', paths_key):
        LOG.error('%s: missing [disk_hardlinker] %s in config', drive, paths_key)
        return [], False
    # Avoid accidentally processing a local mountpoint stub when a disk is offline.
    if not drive_root.is_mount():
        LOG.error('%s: %s is not mounted; skipping this drive', drive, drive_root)
        return [], False

    for raw in cfg.csv('disk_hardlinker', paths_key):
        path = Path(os.path.expanduser(raw))
        if not path.is_absolute() or path.is_symlink():
            LOG.error('%s: unsafe or symlinked scan root skipped: %s', drive, path)
            complete = False
            continue
        if not path.is_dir():
            LOG.error('%s: configured directory missing: %s', drive, path)
            complete = False
            continue
        # Reject an incorrectly grouped path rather than following the path
        # into an unrelated disk. Any nested filesystem has its own st_dev.
        if not path.is_relative_to(drive_root) or not path.resolve().is_relative_to(drive_root.resolve()):
            LOG.error('%s: scan root resolves outside drive: %s', drive, path)
            complete = False
            continue
        device = path.stat().st_dev
        if path not in groups.setdefault(device, []):
            groups[device].append(path)
    if not groups:
        LOG.error('%s: no valid paths configured', drive)
        return [], False
    if len(groups) > 1:
        LOG.warning('%s: configured paths span %d filesystems; scanning each separately',
                    drive, len(groups))
    return list(groups.values()), complete


def _jdupes_command(cfg, paths):
    executable = shutil.which('jdupes')
    if not executable:
        raise FileNotFoundError('jdupes not found in PATH; install the jdupes package')
    args = [executable, '-r', '-L', '-1', '-O']
    for name in cfg.csv('disk_hardlinker', 'exclude_path_substrings'):
        args.extend(['-X', f'nostr:{name}'])
    extensions = cfg.get('disk_hardlinker', 'exclude_extensions')
    if extensions:
        args.extend(['-X', f'noext:{extensions}'])
    args.extend(str(p) for p in paths)
    if cfg.bool('disk_hardlinker', 'sudo_noninteractive'):
        sudo = shutil.which('sudo')
        if not sudo:
            raise FileNotFoundError('sudo is not installed')
        return [sudo, '-n', *args]
    return args


def _net_free_bytes(path):
    stat = os.statvfs(path)
    return stat.f_bavail * stat.f_frsize


def _tail(path, limit=1500):
    with path.open('rb') as stream:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(max(0, size - limit))
        return stream.read().decode('utf-8', errors='replace').strip()


def _clean_pty_line(raw_line: str) -> str | None:
    """Strip carriage-return progress overwrites and return clean transcript lines."""
    line = raw_line.rstrip('\r')
    if '\r' in line:
        line = line.rsplit('\r', 1)[-1]
    text = line.strip()
    if _PROGRESS_RE.match(text):
        return None
    return text


def _write_clean_line(output, text: str | None, state: dict) -> None:
    if text is None:
        return
    if not text:
        if state['wrote_any'] and not state['prev_blank']:
            output.write('\n')
            state['prev_blank'] = True
        return
    output.write(text + '\n')
    state['wrote_any'] = True
    state['prev_blank'] = False


def _run_jdupes(command, output) -> int:
    """Run jdupes under a PTY so it emits [SRC]/----> lines instead of auto-quieting."""
    master_fd, slave_fd = pty.openpty()
    proc = None
    try:
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
            )
        finally:
            os.close(slave_fd)

        decoder = codecs.getincrementaldecoder('utf-8')('replace')
        buf = ''
        state = {'wrote_any': False, 'prev_blank': False}
        while True:
            try:
                chunk = os.read(master_fd, 4096)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not chunk:
                break
            buf += decoder.decode(chunk)
            while '\n' in buf:
                raw_line, buf = buf.split('\n', 1)
                _write_clean_line(output, _clean_pty_line(raw_line), state)
            if '\n' not in buf and buf.count('\r') > 1:
                head, _, tail = buf.rpartition('\r')
                buf = tail if tail else head.rsplit('\r', 1)[-1] + '\r'

        buf += decoder.decode(b'', final=True)
        for raw_line in buf.split('\n'):
            if raw_line:
                _write_clean_line(output, _clean_pty_line(raw_line), state)
        output.flush()
        return proc.wait()
    finally:
        os.close(master_fd)


def _parse_actions(transcript):
    """Count jdupes action markers and collect [SRC]/---->/ -//-> lines."""
    linked = failed = 0
    actions = []
    current_src = None
    src_logged = False
    with transcript.open('r', encoding='utf-8', errors='replace') as stream:
        for raw in stream:
            stripped = raw.strip()
            if stripped.startswith('[SRC]'):
                current_src = stripped
                src_logged = False
            elif '-//->' in stripped or '---->' in stripped:
                if '-//->' in stripped:
                    failed += 1
                else:
                    linked += 1
                if current_src and not src_logged:
                    actions.append(current_src)
                    src_logged = True
                actions.append(stripped)
            elif not stripped:
                current_src = None
                src_logged = False
    return linked, failed, actions


def _link_counts(transcript):
    """Count jdupes action markers, not filesystem savings or file matches."""
    linked, failed, _ = _parse_actions(transcript)
    return linked, failed


def _scan(cfg):
    """Make one bounded, sequential pass. Return True only if all paths ran."""
    logs = cfg.path_for('logging', 'directory')
    logs.mkdir(parents=True, exist_ok=True)
    drives, drives_ok = _configured_drives(cfg)
    complete = drives_ok
    for drive in drives:
        groups, paths_ok = _paths_for_drive(cfg, drive)
        complete = complete and paths_ok
        for index, paths in enumerate(groups, start=1):
            name = drive if len(groups) == 1 else f'{drive}_{index}'
            transcript = logs / f'jdupes_{name}.log'  # latest raw output, no unbounded logs
            try:
                command = _jdupes_command(cfg, paths)
                LOG.info('%s: scanning %s (transcript: %s)',
                         name, ', '.join(map(str, paths)), transcript)
                before = _net_free_bytes(paths[0])
                with transcript.open('w', encoding='utf-8') as output:
                    output.write(f'Run: {_utcnow().isoformat()}\n')
                    output.write(f'Paths: {", ".join(map(str, paths))}\n')
                    output.write('Command options: -r -L -1 -O plus configured exclusions\n\n')
                    output.flush()
                    returncode = _run_jdupes(command, output)
                after = _net_free_bytes(paths[0])
                # Other operations can use the filesystem during this scan.
                # This is an indication, not a precise count of hardlink savings.
                delta_mib = (after - before) / (1024 * 1024)
                linked, failed_links, actions = _parse_actions(transcript)
                if returncode != 0 or failed_links:
                    complete = False
                    LOG.error('%s: jdupes exit=%d; hardlinks=%d; link failures=%d; '
                              'net free-space change=%+.1f MiB; tail: %s',
                              name, returncode, linked, failed_links,
                              delta_mib, _tail(transcript))
                else:
                    LOG.info('%s: completed; new hardlinks=%d; '
                             'net free-space change=%+.1f MiB (not exact reclaimed space)',
                             name, linked, delta_mib)
                for line in actions:
                    if '-//->' in line:
                        LOG.error('%s:   %s', name, line)
                    else:
                        LOG.info('%s:   %s', name, line)
            except (OSError, ValueError) as exc:
                complete = False
                LOG.error('%s: jdupes could not run: %s', name, exc)
    return complete


def run(cfg):
    """Internal entry point for the detached child; never called per torrent inline."""
    if not enabled(cfg):
        return True
    with _lock(cfg) as acquired:
        if not acquired:
            LOG.info('Another hardlink maintenance scan is already running')
            return True
        state = _load_state(cfg)
        if not is_due(cfg, state):
            LOG.info('Weekly hardlink maintenance is not due')
            return True
        state['last_attempt'] = _utcnow().isoformat()
        state['last_result'] = 'running'
        _write_state(cfg, state)
        try:
            # Reduced priority for a potentially long disk scan on a media server.
            try:
                os.nice(10)
            except OSError:
                pass
            success = _scan(cfg)
        except Exception:
            LOG.exception('Unexpected disk maintenance error')
            success = False
        state['last_result'] = 'success' if success else 'incomplete'
        if success:
            state['last_success'] = _utcnow().isoformat()
        _write_state(cfg, state)
        LOG.info('Weekly hardlink maintenance %s; next eligible attempt in %s days',
                 state['last_result'], cfg.number('disk_hardlinker', 'interval_days'))
        return success
