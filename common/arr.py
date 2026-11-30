"""Shared Sonarr/Radarr API capabilities; decisions remain in the workers.

Handles history lookup, blocklisting, and imported file deletion. Uses only
API v3 operations already exercised by the existing automation.
"""
from __future__ import annotations
import requests


class Arr:
    def __init__(self, cfg, name: str):
        if name not in ('sonarr', 'radarr'):
            raise ValueError(f'Unknown Arr service: {name}')
        self.name = name
        self.base = cfg.get(name, 'url').rstrip('/') + '/api/v3'
        self.timeout = cfg.integer('services', 'timeout_seconds')
        self.session = requests.Session()
        self.session.headers.update({'X-Api-Key': cfg.get(name, 'apikey')})
        if not cfg.get(name, 'apikey'):
            raise ValueError(f'Missing [{name}] apikey')

    def get(self, path, **params):
        r = self.session.get(self.base + path, params=params, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def post(self, path):
        r = self.session.post(self.base + path, timeout=self.timeout)
        r.raise_for_status()

    def delete(self, path, **params):
        r = self.session.delete(self.base + path, params=params, timeout=self.timeout)
        r.raise_for_status()

    def matching_history(self, h):
        # API filter expects uppercase on current Sonarr/Radarr installations.
        result = self.get('/history', downloadId=h.upper(), page=1, pageSize=500)
        items = result.get('records', []) if isinstance(result, dict) else result
        if not isinstance(items, list):
            raise ValueError(f'{self.name}: invalid history response')
        return [x for x in items if str(x.get('downloadId') or '').casefold() == h.casefold()]

    def matching_queue(self, h):
        out = []
        for page in range(1, 21):
            result = self.get('/queue', page=page, pageSize=500, includeUnknownSeriesItems='true')
            items = result.get('records', []) if isinstance(result, dict) else result
            if not isinstance(items, list):
                raise ValueError(f'{self.name}: invalid queue response')
            out.extend(x for x in items if str(x.get('downloadId') or '').casefold() == h.casefold())
            if len(items) < 500:
                return out
        raise RuntimeError(f'{self.name}: queue exceeded 20 pages')

    def locate(self, hashes):
        """Find one torrent using %K first, then any available v1/v2 hashes.

        The matching history/queue result identifies the torrent. No name-based
        Arr fallback is needed, and unrelated history records are never used.
        """
        if isinstance(hashes, str):
            hashes = (hashes,)
        for h in dict.fromkeys(str(h).lower() for h in hashes if h):
            records = self.matching_history(h)
            queued = self.matching_queue(h)
            if records or queued:
                return records, queued
        return [], []

    def blocklist_by_hash(self, hashes):
        """For an added torrent, attempt blocklisting before qBittorrent deletion.

        Matches the original iso_killer queue-first/history-fail policy.
        """
        records, queued = self.locate(hashes)
        if queued:
            self.delete(f"/queue/{queued[0]['id']}", removeFromClient='false', blocklist='true')
            return True
        grabbed = [r for r in records if str(r.get('eventType', '')).casefold() == 'grabbed']
        if grabbed:
            self.post(f"/history/failed/{grabbed[0]['id']}")
            return True
        return False

    def correction_plan(self, hashes):
        records, queued = self.locate(hashes)
        if not records and not queued:
            return None
        grabbed = [r for r in records if str(r.get('eventType', '')).casefold() == 'grabbed']
        imported = [r for r in records if str(r.get('eventType', '')).casefold() == 'downloadfolderimported']
        failed = any(str(r.get('eventType', '')).casefold() == 'downloadfailed' for r in records)
        file_kind = 'episodefile' if self.name == 'sonarr' else 'moviefile'
        files = {}
        uncertain = []
        for rec in imported:
            metadata = rec.get('data') or {}
            file_id = metadata.get('fileId') or metadata.get('FileId')
            if not file_id:
                uncertain.append(f'Import history {rec.get("id")} has no fileId')
                continue
            file_id = str(file_id)
            try:
                current = self.get(f'/{file_kind}/{file_id}')
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code == 404:
                    continue
                raise
            if str(current.get('id') or '') == file_id:
                files[file_id] = file_kind
            else:
                uncertain.append(f'{file_kind} id mismatch: {file_id}')
        return {'grabbed': grabbed, 'imported': imported, 'failed': failed,
                'queue': queued, 'files': files, 'uncertain': uncertain}

    def apply_correction(self, plan, logger):
        """Only call after worker has positively matched the torrent hash."""
        for file_id, kind in plan['files'].items():
            self.delete(f'/{kind}/{file_id}')
            logger.info('%s deleted imported %s id=%s', self.name, kind, file_id)
        if plan['queue']:
            for item in plan['queue']:
                self.delete(f"/queue/{item['id']}", removeFromClient='true',
                            blocklist='true', skipRedownload='false')
                logger.info('%s queue removed, blocklisted and search requested id=%s',
                            self.name, item['id'])
        elif not plan['failed'] and plan['grabbed']:
            self.post(f"/history/failed/{plan['grabbed'][0]['id']}")
            logger.info('%s history marked failed id=%s; redownload follows Arr settings',
                        self.name, plan['grabbed'][0]['id'])
