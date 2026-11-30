#!/usr/bin/env python3
"""qBittorrent automation entry point.

qBittorrent calls:
  python3 automation.py added "%K"
  python3 automation.py finished "%K"

Manual operations:
  python3 automation.py tracker-check --preview
  python3 automation.py tracker-check --apply --only "Example Show"
  python3 automation.py sweep --preview

Each event runs its named worker, then checks if the tracker deleted-release
worker is due. The finished event also checks whether weekly jdupes maintenance
is due and launches it separately if needed. Neither worker needs a scheduler.
"""
from __future__ import annotations
import argparse
import re
import sys

from common.config import Settings
from common.logging_setup import configure

VALID_HASH = re.compile(r'(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})\Z')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', help='Optional alternative to the root config.ini')
    sub = parser.add_subparsers(dest='command', required=True)
    for event in ('added', 'finished'):
        p = sub.add_parser(event, help=f'Handle qBittorrent {event} event')
        p.add_argument('torrent_hash', help='qBittorrent %K torrent identifier')
        p.add_argument('--preview', action='store_true', help='Do not modify downloads')
    p = sub.add_parser('tracker-check', help='Run private-tracker deletion notification check immediately')
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true', help='Apply corrections')
    mode.add_argument('--preview', action='store_true', help='Preview only (default)')
    p.add_argument('--only', help='Limit to a release-name substring')
    sub.add_parser('_hardlink-run', help=argparse.SUPPRESS)
    p = sub.add_parser('sweep', help='Run a file-blocker sweep of current torrents')
    p.add_argument('--preview', action='store_true', help='Do not delete')
    args = parser.parse_args(argv)

    try:
        cfg = Settings(args.config)
        dispatch_log = configure(cfg, 'automation')
        from common.qbittorrent import Qbittorrent
        from workers import (torrent_file_blocker, torrent_tagger_seeder, rar_extractor,
                             deleted_releases, disk_hardlinker)
        for component in ('torrent_file_blocker', 'torrent_tagger_seeder',
                          'rar_extractor', 'deleted_releases', 'disk_hardlinker'):
            configure(cfg, component)
        if args.command == '_hardlink-run':
            return 0 if disk_hardlinker.run(cfg) else 1
        if args.command == 'tracker-check':
            return 0 if deleted_releases.run(cfg, apply=args.apply, only=args.only) else 1
        if args.command == 'sweep':
            qb = Qbittorrent(cfg)
            results = torrent_file_blocker.sweep(cfg, qb, dry_run=args.preview)
            return 1 if any(k in results for k in ('delete_failed', 'blocklist_failed', 'invalid')) else 0
        h = args.torrent_hash
        if not VALID_HASH.fullmatch(h):
            raise ValueError('Invalid qBittorrent hash: expected 40 or 64 hexadecimal characters')
        qb = Qbittorrent(cfg)
        if args.command == 'added':
            if cfg.bool('torrent_file_blocker', 'enabled'):
                result = torrent_file_blocker.process(cfg, qb, h, dry_run=args.preview)
                dispatch_log.info('Added event | %s | %s', h, result)
        else:
            if cfg.bool('torrent_tagger_seeder', 'enabled'):
                result = torrent_tagger_seeder.process(cfg, qb, h, dry_run=args.preview)
                dispatch_log.info('Finished tagging | %s | %s', h, result)
            if cfg.bool('rar_extractor', 'enabled'):
                result = rar_extractor.process(cfg, qb, h, dry_run=args.preview)
                dispatch_log.info('Finished extraction | %s | %s', h, result)
            if not args.preview:
                try:
                    result = disk_hardlinker.start_if_due(cfg)
                    if result == 'started':
                        dispatch_log.info('Weekly hardlink maintenance launched')
                except Exception as exc:
                    # Optional disk maintenance must never prevent existing
                    # completion or tracker maintenance workflows from running.
                    dispatch_log.error('Hardlink maintenance check failed: %s', exc)
        # A preview should never trigger live maintenance corrections.
        if not args.preview and cfg.bool('deleted_releases', 'enabled'):
            if not deleted_releases.run(cfg, apply=True, scheduled=True, qb=qb):
                dispatch_log.warning('Tracker maintenance had unresolved items')
        return 0
    except Exception as exc:
        if 'dispatch_log' in locals():
            dispatch_log.exception('Automation failed: %s', exc)
        else:
            print(f'Automation configuration/startup error: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
