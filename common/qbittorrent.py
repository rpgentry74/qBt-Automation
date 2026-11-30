"""Shared qBittorrent Web API v2 client for every worker."""
from __future__ import annotations
import re
import requests

_HASH = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")


class Qbittorrent:
    def __init__(self, cfg):
        self.base = cfg.get('qbittorrent', 'url').rstrip('/')
        self.timeout = cfg.integer('services', 'timeout_seconds')
        self.session = requests.Session()
        user = cfg.get('qbittorrent', 'username')
        password = cfg.get('qbittorrent', 'password')
        if bool(user) != bool(password):
            raise ValueError('Supply both qBittorrent credentials, or neither for a trusted local bypass')
        if user:
            response = self.session.post(self.base + '/api/v2/auth/login',
                                         data={'username': user, 'password': password},
                                         headers={'Referer': self.base + '/'}, timeout=self.timeout)
            response.raise_for_status()
            if response.text.strip().lower() != 'ok.':
                raise RuntimeError('qBittorrent login rejected')

    def call(self, endpoint, data=None, params=None):
        url = self.base + '/api/v2/' + endpoint
        if data is None:
            result = self.session.get(url, params=params,
                                      headers={'Referer': self.base + '/'}, timeout=self.timeout)
        else:
            result = self.session.post(url, data=data, params=params,
                                       headers={'Referer': self.base + '/'}, timeout=self.timeout)
        result.raise_for_status()
        return result

    def torrents(self):
        result = self.call('torrents/info').json()
        if not isinstance(result, list):
            raise ValueError('Invalid qBittorrent torrent list')
        return result

    def info(self, torrent_hash: str):
        result = self.call('torrents/info', params={'hashes': torrent_hash}).json()
        if not isinstance(result, list):
            raise ValueError('Invalid qBittorrent torrent lookup')
        return next((item for item in result if str(item.get('hash', '')).casefold() == torrent_hash.casefold()), None)

    def present(self, torrent_hash: str) -> bool:
        return self.info(torrent_hash) is not None

    def files(self, torrent_hash: str):
        result = self.call('torrents/files', params={'hash': torrent_hash}).json()
        if not isinstance(result, list):
            raise ValueError('Invalid qBittorrent file list')
        return result

    def properties(self, torrent_hash: str):
        return self.call('torrents/properties', params={'hash': torrent_hash}).json()

    def trackers(self, torrent_hash: str):
        result = self.call('torrents/trackers', params={'hash': torrent_hash}).json()
        if not isinstance(result, list):
            raise ValueError('Invalid qBittorrent tracker list')
        return result

    def add_tags(self, torrent_hash, tags):
        if tags:
            self.call('torrents/addTags', data={'hashes': torrent_hash, 'tags': ','.join(tags)})

    def force_start(self, torrent_hash):
        self.call('torrents/setForceStart', data={'hashes': torrent_hash, 'value': 'true'})

    def delete(self, torrent_hash: str, delete_files: bool = True):
        self.call('torrents/delete', data={'hashes': torrent_hash,
                                          'deleteFiles': str(delete_files).lower()})

    def arr_hashes(self, torrent_id: str, torrent=None) -> tuple[str, ...]:
        """Hash identifiers for locating *this* download in Sonarr/Radarr.

        qBittorrent's `hash` (%K) is the canonical torrent ID for qBittorrent
        API calls. For hybrid torrents it may be the truncated v2 hash while
        Arr recorded the v1 hash. Lookups try %K first, then v1 and full v2.
        Missing v1/v2 hashes are normal and are simply omitted.

        Older qBittorrent versions do not expose both fields in torrents/info;
        use torrents/properties only when those fields are absent. This method
        never changes which identifier is used for qBittorrent operations.
        """
        if torrent is None:
            torrent = self.info(torrent_id)
        if torrent is None:
            return (torrent_id.lower(),)

        values = dict(torrent)
        if 'infohash_v1' not in values or 'infohash_v2' not in values:
            # The properties response exposes both hashes on qBittorrent 4.6.x.
            # Do not turn failure to obtain optional alternate hashes into a
            # failure of the already-working canonical-ID path.
            try:
                details = self.properties(torrent_id)
                if isinstance(details, dict):
                    for field in ('infohash_v1', 'infohash_v2'):
                        if field in details:
                            values[field] = details[field]
            except requests.RequestException:
                pass

        candidates = [torrent_id, values.get('hash'),
                      values.get('infohash_v1'), values.get('infohash_v2')]
        unique = []
        for value in candidates:
            value = str(value or '').strip().lower()
            if _HASH.fullmatch(value) and value not in unique:
                unique.append(value)
        return tuple(unique)
