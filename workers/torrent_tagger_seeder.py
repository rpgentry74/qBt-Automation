"""Tag completed qBittorrent torrents and force seeding for configured private trackers.

Based on qbt_finished.py. No existing tags are removed. Only recognized
categories get media tags; configured private trackers get the seeding policy regardless.
"""
from __future__ import annotations
import logging
from urllib.parse import urlsplit
from common.categories import arr_for_category, matches_any

LOG = logging.getLogger('qbt_automation.torrent_tagger_seeder')


def is_private_tracker(url, cfg):
    hostname = (urlsplit(url).hostname or '').lower().rstrip('.')
    return any(hostname == d or hostname.endswith('.' + d)
               for d in cfg.csv('torrent_tagger_seeder', 'private_tracker_domains'))


def requested_tags(cfg, category, private, tracker_urls):
    owner = arr_for_category(cfg, category)
    tags = []
    if owner:
        tags.append(cfg.get('torrent_tagger_seeder', 'tag_tv' if owner == 'sonarr' else 'tag_movies'))
        if matches_any(category, cfg.csv('torrent_tagger_seeder', 'anime_categories')):
            tags.append(cfg.get('torrent_tagger_seeder', 'tag_anime'))
        tags.append(cfg.get('torrent_tagger_seeder', 'tag_checked'))
    matched_private = private and any(is_private_tracker(url, cfg) for url in tracker_urls)
    if matched_private:
        tags.append(cfg.get('torrent_tagger_seeder', 'tag_private_tracker'))
    elif owner and private is False:
        tags.append(cfg.get('torrent_tagger_seeder', 'tag_public'))
    return tags, bool(matched_private)


def process(cfg, qb, h, dry_run=False):
    t = qb.info(h)
    if not t:
        LOG.info('Torrent no longer exists: %s', h)
        return 'not_present'
    if float(t.get('progress') or 0) < 1:
        LOG.info('Not yet completed: %s (%.1f%%)', t.get('name', h), float(t.get('progress') or 0)*100)
        return 'not_finished'
    props = qb.properties(h)
    private = props.get('is_private')
    if not isinstance(private, bool):
        raise RuntimeError('qBittorrent did not return is_private')
    trackers = qb.trackers(h) if private else []
    tracker_urls = [x.get('url', '') for x in trackers if isinstance(x.get('url'), str)]
    tags, force = requested_tags(cfg, str(t.get('category') or ''), private, tracker_urls)
    existing = {x.strip() for x in str(t.get('tags') or '').split(',') if x.strip()}
    missing = [x for x in tags if x and x not in existing]
    force_needed = force and cfg.bool('torrent_tagger_seeder', 'force_private_tracker') and not t.get('force_start', False)
    LOG.info('COMPLETED %s | category=%s | add tags=%s | force seeding=%s',
             t.get('name', h), t.get('category') or '(none)', missing or 'none', force_needed)
    if dry_run:
        return 'preview'
    if missing:
        qb.add_tags(h, missing)
    if force_needed:
        qb.force_start(h)
    return 'updated' if missing or force_needed else 'unchanged'
