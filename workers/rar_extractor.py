"""Extract RAR media after download completion; never delete source archives.

Archives and extracted media remain in the download staging location, so the
Arr applications can hardlink imported video files into the Plex libraries.
"""
from __future__ import annotations
import logging
import re
import shutil
import subprocess
from pathlib import Path

LOG = logging.getLogger('qbt_automation.rar_extractor')
_PART = re.compile(r'(?i)\.part0*([0-9]+)\.rar$')


def first_volume(path: Path) -> bool:
    if path.suffix.casefold() != '.rar':
        return False
    match = _PART.search(path.name)
    return match is None or int(match.group(1)) == 1


def locate_archives(qb, h, torrent):
    base = Path(str(torrent.get('save_path') or '')).resolve()
    if not base.is_dir():
        raise RuntimeError('qBittorrent save_path unavailable; cannot extract safely')
    archives = set()
    for entry in qb.files(h):
        name = str(entry.get('name') or '')
        if not name or not first_volume(Path(name)):
            continue
        candidate = (base / name).resolve()
        if not candidate.is_relative_to(base):
            raise RuntimeError('RAR path resolves outside its download directory')
        if candidate.is_file():
            archives.add(candidate)
        else:
            LOG.warning('RAR listed but not found: %s', candidate.name)
    return sorted(archives)


def extractor_command(cfg, archive):
    choice = cfg.get('rar_extractor', 'utility').lower()
    if choice not in ('auto', '7z', 'unrar'):
        raise ValueError('rar_extractor.utility must be auto, 7z or unrar')
    if choice == 'auto':
        choice = '7z' if shutil.which('7z') else 'unrar'
    executable = shutil.which(choice)
    if not executable:
        raise RuntimeError(f'RAR extractor {choice!r} not installed; install 7zip/unrar')
    if choice == '7z':
        return [executable, 'x', '-y', '-aos', f'-o{archive.parent}', str(archive)]
    return [executable, 'x', '-o-', '-p-', str(archive), str(archive.parent) + '/']


def process(cfg, qb, h, dry_run=False):
    if not cfg.bool('rar_extractor', 'enabled'):
        return 'disabled'
    t = qb.info(h)
    if not t:
        return 'not_present'
    if float(t.get('progress') or 0) < 1:
        return 'not_finished'
    archives = locate_archives(qb, h, t)
    if not archives:
        return 'no_rar'
    for archive in archives:
        LOG.info('RAR FOUND %s | torrent=%s | destination=%s',
                 archive.name, t.get('name', h), archive.parent)
        if dry_run:
            continue
        command = extractor_command(cfg, archive)
        # No shell, no deletion; skip existing extracted files. A successful
        # imported hardlink requires no cleanup after Sonarr/Radarr imports.
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, timeout=cfg.integer('rar_extractor', 'timeout_seconds'))
        if result.returncode != 0:
            LOG.error('RAR extraction failed %s (exit %s): %s', archive.name,
                      result.returncode, result.stdout[-500:])
            return 'extract_failed'
        LOG.info('EXTRACTED %s (RAR volumes retained)', archive.name)
    return 'preview' if dry_run else 'extracted'
