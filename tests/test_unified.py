"""Fast, offline behavior checks for the unified qBittorrent automation package.

These use fake services and never contact live services or change real media.
Run: python3 -m unittest discover -s tests -v
"""
import configparser
import fcntl
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from common.config import Settings
from common.categories import arr_for_category
from common.arr import Arr
from common.qbittorrent import Qbittorrent
from workers import torrent_file_blocker, torrent_tagger_seeder, rar_extractor, deleted_releases

ROOT = Path(__file__).resolve().parents[1]
H = 'a' * 40
NOTIFICATION = '''<table id="notificationsTable"><tbody>
<tr><td></td><td data-sort="1794859293">2026-11-16</td><td></td>
<td>Torrent Example Show S01E01 1080p WEB-X has been deleted. Reason: Get the REPACK</td></tr>
<tr><td></td><td data-sort="1794859294">2026-11-16</td><td></td>
<td>Unlocked! You completed the achievement: Test</td></tr>
</tbody></table>'''

class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.cp = configparser.ConfigParser(interpolation=None)
        self.cp.read(ROOT / 'config.ini.example')
        self.cp['state']['directory'] = str(self.base / 'state')
        self.cp['logging']['directory'] = str(self.base / 'logs')
        self.cp['deleted_releases']['enabled'] = 'true'
        self.cp['deleted_releases']['legacy_state_file'] = ''
        self.cp['deleted_releases']['verify_delay_seconds'] = '0'
        self.path = self.base / 'config.ini'
        self.update_cfg()

    def update_cfg(self):
        with self.path.open('w') as f:
            self.cp.write(f)
        os.chmod(self.path, 0o600)
        self.cfg = Settings(self.path)

class WorkerTests(Fixture):
    def test_category_ownership(self):
        for cat in ('tv_d1', 'anime_tv_d3'):
            self.assertEqual(arr_for_category(self.cfg, cat), 'sonarr')
        for cat in ('movies_d2', 'anime_movies_d3'):
            self.assertEqual(arr_for_category(self.cfg, cat), 'radarr')
        self.assertIsNone(arr_for_category(self.cfg, 'uncategorized'))

    def test_blocked_extensions_and_normalization(self):
        names = ['movie.mkv', 'extra\\BDMV\\index.bdmv', 'payload.ＥＸＥ', 'rarbg_do_not_mirror.exe']
        self.assertEqual(len(torrent_file_blocker.bad_paths(self.cfg, names)), 2)
        self.cp['torrent_file_blocker']['blocked_extensions'] += ', .rar'
        self.update_cfg()
        names = ['release.rar','release.r00','release.part01.rar','episode.mkv']
        self.assertEqual(len(torrent_file_blocker.bad_paths(self.cfg, names)), 3)

    def test_rar_first_volume(self):
        yes = ['movie.rar', 'release.part1.rar', 'release.part01.rar', 'release.part001.rar']
        no = ['release.r00', 'release.part2.rar', 'release.part012.rar', 'clip.mkv']
        self.assertTrue(all(rar_extractor.first_volume(Path(x)) for x in yes))
        self.assertTrue(all(not rar_extractor.first_volume(Path(x)) for x in no))

    def test_tracker_tagger(self):
        tags, force = torrent_tagger_seeder.requested_tags(
            self.cfg, 'anime_tv_d3', True, ['https://announce.tracker.example.org/announce'])
        self.assertTrue(force)
        self.assertEqual(tags, ['TV', 'Anime', '1a-Checked', 'Private Tracker'])
        tags, force = torrent_tagger_seeder.requested_tags(
            self.cfg, 'tv_d0', True, ['https://evil-example.org/track/tracker.example.org'])
        self.assertFalse(force)
        self.assertNotIn('Private Tracker', tags)

    def test_arr_imported_file_id_and_order(self):
        client = object.__new__(Arr)
        client.name = 'sonarr'
        client.get = MagicMock(side_effect=lambda path, **kwargs: (
            {'records': [
                {'id': 10, 'downloadId': H.upper(), 'eventType': 'grabbed'},
                {'id': 11, 'downloadId': H.upper(), 'eventType': 'downloadFolderImported', 'data': {'fileId': 123}}
            ]} if path == '/history' else
            {'records': []} if path == '/queue' else {'id': 123, 'path': '/renamed/file.mkv'}
        ))
        client.delete = MagicMock()
        client.post = MagicMock()
        plan = client.correction_plan(H)
        self.assertEqual(plan['files'], {'123': 'episodefile'})
        self.assertEqual(len(plan['grabbed']), 1)
        client.apply_correction(plan, MagicMock())
        client.delete.assert_called_once_with('/episodefile/123')
        client.post.assert_called_once_with('/history/failed/10')

    def test_tracker_notices_and_checkpoint(self):
        notices = deleted_releases.parse_notices(NOTIFICATION)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['name'], 'Example Show S01E01 1080p WEB-X')
        self.assertFalse(deleted_releases.due(self.cfg, {'last_successful_check': '9999-01-01T00:00:00+00:00'}))
        self.assertTrue(deleted_releases.due(self.cfg, {'last_successful_check': None}))

    def test_tracker_successful_poll_with_unresolved_item_still_respects_interval(self):
        class QB:
            def torrents(self):
                return [{'name': 'Example Show S01E01 1080p WEB-X', 'hash': H, 'category': 'unknown'}]
        with patch.object(deleted_releases, 'TrackerClient') as login:
            login.return_value.page.return_value = NOTIFICATION
            self.assertFalse(deleted_releases.execute(self.cfg, QB(), apply=True))
        state = deleted_releases.load_state(self.cfg)
        self.assertIn('last_successful_check', state)
        self.assertTrue(state['last_successful_check'])
        self.assertFalse(deleted_releases.due(self.cfg, state))
        self.assertEqual(state['done'], {})

    def test_tracker_correction_uses_category_and_hash(self):
        class QB:
            def __init__(self):
                self.deleted = []
            def arr_hashes(self, h, torrent=None):
                return (h,)
            def torrents(self):
                return [{'name': 'Example Show S01E01 1080p WEB-X', 'hash': H, 'category': 'tv_d3'}]
            def present(self, h):
                return h not in self.deleted
            def delete(self, h, delete_files=True):
                self.deleted.append(h)
        qb = QB()
        plan = {'grabbed': [{'id': 10}], 'imported': [], 'queue': [], 'failed': False,
                'files': {}, 'uncertain': []}
        with patch.object(deleted_releases, 'TrackerClient') as login, \
             patch.object(deleted_releases, 'Arr') as arr, \
             patch.object(deleted_releases.time, 'sleep'):
            login.return_value.page.return_value = NOTIFICATION
            arr.return_value.correction_plan.return_value = plan
            self.assertTrue(deleted_releases.execute(self.cfg, qb, apply=True))
            arr.assert_called_once_with(self.cfg, 'sonarr')
            arr.return_value.correction_plan.assert_called_once_with((H,))
            arr.return_value.apply_correction.assert_called_once()
        self.assertEqual(qb.deleted, [H])
        self.assertEqual(len(deleted_releases.load_state(self.cfg)['done']), 1)

    def test_dispatcher_events_route_to_correct_workers_without_tracker_in_preview(self):
        import automation
        with patch('common.qbittorrent.Qbittorrent') as qb, \
             patch('workers.torrent_file_blocker.process', return_value='clean') as block, \
             patch('workers.torrent_tagger_seeder.process', return_value='unchanged') as tagging, \
             patch('workers.rar_extractor.process', return_value='no_rar') as extractor, \
             patch('workers.deleted_releases.run') as maintenance:
            self.assertEqual(automation.main(['--config', str(self.path), 'added', H, '--preview']), 0)
            block.assert_called_once()
            tagging.assert_not_called()
            extractor.assert_not_called()
            self.assertEqual(automation.main(['--config', str(self.path), 'finished', H, '--preview']), 0)
            tagging.assert_called_once()
            extractor.assert_called_once()
            maintenance.assert_not_called()


    def test_qb_arr_hashes_missing_v2_or_v1(self):
        qb = object.__new__(Qbittorrent)
        qb.properties = MagicMock(side_effect=AssertionError('properties not needed'))
        v1 = '1' * 40
        v2 = '2' * 64
        # v1 only: the absent v2 value is not a failure.
        self.assertEqual(qb.arr_hashes(v1, {
            'hash': v1.upper(), 'infohash_v1': v1, 'infohash_v2': ''}), (v1,))
        # v2 only: %K and full v2 are both candidates.
        self.assertEqual(qb.arr_hashes(v2[:40], {
            'hash': v2[:40], 'infohash_v1': '', 'infohash_v2': v2}), (v2[:40], v2))
        qb.properties.assert_not_called()

    def test_qb_arr_hashes_hybrid_and_older_info_response(self):
        qb = object.__new__(Qbittorrent)
        v1 = 'a' * 40
        v2 = 'b' * 64
        qb.properties = MagicMock(return_value={'infohash_v1': v1.upper(), 'infohash_v2': v2.upper()})
        self.assertEqual(qb.arr_hashes(v2[:40], {'hash': v2[:40], 'name': 'release'}),
                         (v2[:40], v1, v2))
        qb.properties.assert_called_once_with(v2[:40])

    def test_qb_arr_hashes_properties_unavailable_keeps_canonical_id(self):
        import requests
        qb = object.__new__(Qbittorrent)
        qb.properties = MagicMock(side_effect=requests.HTTPError('unsupported'))
        h = 'f' * 40
        self.assertEqual(qb.arr_hashes(h, {'hash': h}), (h,))

    def test_arr_locate_tries_alternates_only_if_needed(self):
        client = object.__new__(Arr)
        canonical = 'b' * 40
        v1 = 'a' * 40
        v2 = 'b' * 64
        client.matching_history = MagicMock(side_effect=lambda h:
            [{'id': 14, 'downloadId': h}] if h == v1 else [])
        client.matching_queue = MagicMock(return_value=[])
        history, queue = client.locate((canonical, v1, v2))
        self.assertEqual(history[0]['id'], 14)
        self.assertEqual(queue, [])
        self.assertEqual(client.matching_history.call_count, 2)
        self.assertEqual(client.matching_history.call_args_list[0].args, (canonical,))
        self.assertEqual(client.matching_history.call_args_list[1].args, (v1,))
        # If the canonical ID is found, no fallback request should happen.
        client.matching_history.reset_mock()
        client.matching_history.side_effect = lambda h: [{'id': 15}] if h == canonical else []
        client.locate((canonical, v1, v2))
        client.matching_history.assert_called_once_with(canonical)

    def test_blocker_uses_alternate_hashes_only_for_arr(self):
        from workers.torrent_file_blocker import blocklist_with_retries
        canonical = 'b' * 40
        alternative = 'a' * 40
        class QB:
            def arr_hashes(self, h, torrent):
                self.last = (h, torrent)
                return (h, alternative)
        qb = QB()
        torrent = {'hash': canonical, 'name': 'release'}
        with patch('workers.torrent_file_blocker.Arr') as arr:
            arr.return_value.blocklist_by_hash.return_value = True
            self.assertTrue(blocklist_with_retries(self.cfg, qb, canonical, 'tv_d0', torrent))
            self.assertEqual(qb.last, (canonical, torrent))
            arr.return_value.blocklist_by_hash.assert_called_once_with((canonical, alternative))

    def test_extraction_never_requests_deletion(self):
        source = self.base / 'movie.part01.rar'
        source.write_bytes(b'archive fixture')
        class QB:
            def info(self, h):
                return {'name': 'movie', 'progress': 1.0, 'save_path': str(self_dir)}
            def files(self, h):
                return [{'name': 'movie.part01.rar'}, {'name': 'movie.part02.rar'}]
        self_dir = str(self.base)
        with patch('workers.rar_extractor.extractor_command', return_value=['7z', 'x', str(source)]) as cmd, \
             patch('workers.rar_extractor.subprocess.run') as subprocess_run:
            subprocess_run.return_value.returncode = 0
            self.assertEqual(rar_extractor.process(self.cfg, QB(), H), 'extracted')
            subprocess_run.assert_called_once()
            self.assertTrue(source.exists())

    def test_file_blocker_distinguishes_missing_torrent_and_missing_category(self):
        class QB:
            def __init__(self, entry):
                self.entry = entry
            def info(self, h):
                return self.entry
        self.assertEqual(
            torrent_file_blocker.process(self.cfg, QB(None), H, dry_run=True),
            'not_found')
        self.assertEqual(
            torrent_file_blocker.process(self.cfg, QB({'name': 'Example', 'category': ''}), H, dry_run=True),
            'no_category')

    def test_file_blocker_rejects_in_preview_without_deleting(self):
        class QB:
            def info(self, h):
                return {'name': 'Example', 'category': 'tv_d0'}
            def files(self, h):
                return [{'name': 'malware.scr'}]
            def delete(self, *args, **kwargs):
                raise AssertionError('Cannot delete in preview')
        self.assertEqual(torrent_file_blocker.process(self.cfg, QB(), H, dry_run=True), 'would_delete')

    def test_prune_stale_locks_removes_old_keeps_recent_and_active(self):
        locks = self.base / 'state' / 'torrent_locks'
        locks.mkdir(parents=True)
        stale = locks / ('b' * 40 + '.lock')
        recent = locks / ('c' * 40 + '.lock')
        active = locks / ('d' * 40 + '.lock')
        stale.touch()
        recent.touch()
        active.touch()
        old_ts = time.time() - (torrent_file_blocker.LOCK_MAX_AGE_SECONDS + 3600)
        os.utime(stale, (old_ts, old_ts))
        os.utime(active, (old_ts, old_ts))

        with active.open('a') as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                removed = torrent_file_blocker.prune_stale_locks(self.cfg)
            finally:
                fcntl.flock(held.fileno(), fcntl.LOCK_UN)

        self.assertEqual(removed, 1)
        self.assertFalse(stale.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(active.exists())

    def test_process_refreshes_lock_mtime_and_prunes_only_when_live(self):
        locks = self.base / 'state' / 'torrent_locks'
        locks.mkdir(parents=True)
        current_lock = locks / (H.lower() + '.lock')
        other_lock = locks / ('e' * 40 + '.lock')
        current_lock.touch()
        other_lock.touch()
        old_ts = time.time() - (torrent_file_blocker.LOCK_MAX_AGE_SECONDS + 3600)
        os.utime(current_lock, (old_ts, old_ts))
        os.utime(other_lock, (old_ts, old_ts))

        class QB:
            def info(self, h):
                return {'name': 'Example', 'category': 'tv_d0'}
            def files(self, h):
                return [{'name': 'episode.mkv'}]

        self.assertEqual(torrent_file_blocker.process(self.cfg, QB(), H, dry_run=True), 'clean')
        self.assertTrue(other_lock.exists())

        cutoff = time.time() - torrent_file_blocker.LOCK_MAX_AGE_SECONDS
        self.assertEqual(torrent_file_blocker.process(self.cfg, QB(), H, dry_run=False), 'clean')
        self.assertFalse(other_lock.exists())
        self.assertTrue(current_lock.exists())
        self.assertGreater(current_lock.stat().st_mtime, cutoff)


# Added in v1.3. These tests deliberately use fake subprocesses; no jdupes
# command runs against real filesystems.
from workers import disk_hardlinker


class HardlinkWorkerTests(Fixture):
    def test_interval_uses_last_attempt_and_records_no_churn(self):
        self.assertTrue(disk_hardlinker.is_due(self.cfg, {}))
        state = {'last_attempt': disk_hardlinker._utcnow().isoformat()}
        self.assertFalse(disk_hardlinker.is_due(self.cfg, state))
        state['last_attempt'] = '2000-01-01T00:00:00+00:00'
        self.assertTrue(disk_hardlinker.is_due(self.cfg, state))

    def test_cmd_preserves_exclusions_and_avoids_symlinks(self):
        with patch('workers.disk_hardlinker.shutil.which', return_value='/usr/bin/jdupes'):
            command = disk_hardlinker._jdupes_command(
                self.cfg, (Path('/mnt/R2/_staging'), Path('/mnt/R2/Movies')))
        self.assertEqual(command[:4], ['/usr/bin/jdupes', '-r', '-L', '-1'])
        self.assertNotIn('-s', command)
        self.assertIn('nostr:.rsync-partial', command)
        self.assertIn('noext:part,!qB,torrent,sfv', command)
        self.assertEqual(command[-2:], ['/mnt/R2/_staging', '/mnt/R2/Movies'])

    def test_due_launch_is_detached_once(self):
        fake = MagicMock(pid=4321)
        with patch('workers.disk_hardlinker.subprocess.Popen', return_value=fake) as spawn:
            self.assertEqual(disk_hardlinker.start_if_due(self.cfg), 'started')
        self.assertTrue(spawn.call_args.kwargs['start_new_session'])
        self.assertEqual(spawn.call_args.args[0][-1], '_hardlink-run')
        state = {'last_attempt': disk_hardlinker._utcnow().isoformat()}
        disk_hardlinker._write_state(self.cfg, state)
        with patch('workers.disk_hardlinker.subprocess.Popen') as spawn:
            self.assertEqual(disk_hardlinker.start_if_due(self.cfg), 'not_due')
            spawn.assert_not_called()

    def test_incomplete_scan_still_waits_seven_days(self):
        with patch('workers.disk_hardlinker._scan', return_value=False) as scan:
            self.assertFalse(disk_hardlinker.run(self.cfg))
            self.assertTrue(disk_hardlinker.run(self.cfg))
            scan.assert_called_once_with(self.cfg)
        state = disk_hardlinker._load_state(self.cfg)
        self.assertEqual(state['last_result'], 'incomplete')
        self.assertNotIn('last_success', state)
        self.assertFalse(disk_hardlinker.is_due(self.cfg, state))

    def test_success_checkpoint_and_lock(self):
        with patch('workers.disk_hardlinker._scan', return_value=True) as scan:
            self.assertTrue(disk_hardlinker.run(self.cfg))
            self.assertTrue(disk_hardlinker.run(self.cfg))
            scan.assert_called_once_with(self.cfg)
        state = disk_hardlinker._load_state(self.cfg)
        self.assertEqual(state['last_result'], 'success')
        self.assertIn('last_success', state)

    def test_dispatcher_never_launches_maintenance_in_preview(self):
        import automation
        with patch('common.qbittorrent.Qbittorrent'), \
             patch('workers.torrent_tagger_seeder.process', return_value='unchanged'), \
             patch('workers.rar_extractor.process', return_value='no_rar'), \
             patch('workers.disk_hardlinker.start_if_due') as start, \
             patch('workers.deleted_releases.run') as tracker_run:
            self.assertEqual(automation.main(['--config', str(self.path), 'finished', H, '--preview']), 0)
            start.assert_not_called()
            self.assertEqual(automation.main(['--config', str(self.path), 'finished', H]), 0)
            start.assert_called_once()
            tracker_run.assert_called_once()

    def test_bad_maintenance_does_not_interrupt_tracker_check(self):
        import automation
        with patch('common.qbittorrent.Qbittorrent'), \
             patch('workers.torrent_tagger_seeder.process', return_value='unchanged'), \
             patch('workers.rar_extractor.process', return_value='no_rar'), \
             patch('workers.disk_hardlinker.start_if_due', side_effect=OSError('test error')), \
             patch('workers.deleted_releases.run', return_value=True) as tracker_run:
            self.assertEqual(automation.main(['--config', str(self.path), 'finished', H]), 0)
            tracker_run.assert_called_once()

    def test_link_actions_counted_without_guessing_bytes(self):
        log = self.base / 'jdupes.log'
        log.write_text('source\n----> linked\n-//-> failed\n-==-> existing\n')
        self.assertEqual(disk_hardlinker._link_counts(log), (1, 1))

    def test_old_config_missing_section_is_safe(self):
        self.cp.remove_section('disk_hardlinker')
        self.update_cfg()
        self.assertFalse(disk_hardlinker.enabled(self.cfg))
        self.assertEqual(disk_hardlinker.start_if_due(self.cfg), 'disabled')


class HardlinkScanTests(Fixture):
    def test_scan_records_real_action_markers_but_never_claims_exact_bytes(self):
        from workers import disk_hardlinker
        folder = self.base / 'staging'
        folder.mkdir()
        self.cp['disk_hardlinker']['drives'] = 'R0'
        self.update_cfg()

        def fake_run(command, output):
            self.assertEqual(command, ['fake-jdupes'])
            output.write('[SRC] /mnt/R0/_staging/ep.mkv\n----> /mnt/R0/TV/ep.mkv\n')
            return 0

        with patch.object(disk_hardlinker, '_paths_for_drive', return_value=([[folder]], True)), \
             patch.object(disk_hardlinker, '_jdupes_command', return_value=['fake-jdupes']), \
             patch.object(disk_hardlinker, '_run_jdupes', side_effect=fake_run) as invocation, \
             self.assertLogs(disk_hardlinker.LOG, level='INFO') as captured:
            self.assertTrue(disk_hardlinker._scan(self.cfg))
            invocation.assert_called_once()
        transcript = (self.base / 'logs' / 'jdupes_R0.log').read_text()
        self.assertIn('Command options: -r -L -1 -O plus configured exclusions', transcript)
        self.assertIn('----> /mnt/R0/TV/ep.mkv', transcript)
        joined_logs = '\n'.join(captured.output)
        self.assertIn('[SRC] /mnt/R0/_staging/ep.mkv', joined_logs)
        self.assertIn('----> /mnt/R0/TV/ep.mkv', joined_logs)

    def test_missing_drive_is_incomplete_and_does_not_run_jdupes(self):
        from workers import disk_hardlinker
        self.cp['disk_hardlinker']['drives'] = 'R0'
        self.update_cfg()
        with patch.object(disk_hardlinker, '_paths_for_drive', return_value=([], False)), \
             patch.object(disk_hardlinker, '_run_jdupes') as invocation:
            self.assertFalse(disk_hardlinker._scan(self.cfg))
            invocation.assert_not_called()

    def test_configured_drives_from_config_fallback_and_missing_paths(self):
        self.cp['disk_hardlinker']['drives'] = 'R2, R4'
        self.update_cfg()
        self.assertEqual(disk_hardlinker._configured_drives(self.cfg), (('R2', 'R4'), True))
        self.assertEqual(disk_hardlinker._paths_for_drive(self.cfg, 'R4'), ([], False))

        self.cp['disk_hardlinker']['drives'] = ''
        self.update_cfg()
        self.assertEqual(disk_hardlinker._configured_drives(self.cfg), ((), False))

        self.cp.remove_option('disk_hardlinker', 'drives')
        self.update_cfg()
        self.assertEqual(
            disk_hardlinker._configured_drives(self.cfg),
            (('R0', 'R1', 'R2', 'R3'), True),
        )

    def test_clean_pty_line_strips_progress_and_keeps_actions(self):
        self.assertIsNone(disk_hardlinker._clean_pty_line('Scanning: 10 files, 2 dirs\r'))
        self.assertIsNone(disk_hardlinker._clean_pty_line('Progress [1/2, 0 pairs matched] 50%\r'))
        self.assertEqual(
            disk_hardlinker._clean_pty_line('Progress [2/2] 100%\r   \r[SRC] /mnt/R2/_staging/a.mkv\r'),
            '[SRC] /mnt/R2/_staging/a.mkv',
        )
        self.assertEqual(
            disk_hardlinker._clean_pty_line('----> /mnt/R2/Movies/a.mkv\r'),
            '----> /mnt/R2/Movies/a.mkv',
        )
        self.assertEqual(
            disk_hardlinker._clean_pty_line('-//-> /mnt/R2/Movies/b.mkv\r'),
            '-//-> /mnt/R2/Movies/b.mkv',
        )
        self.assertEqual(
            disk_hardlinker._clean_pty_line('No duplicates found.\r'),
            'No duplicates found.',
        )

    def test_parse_actions_groups_src_and_actions(self):
        log = self.base / 'jdupes_actions.log'
        log.write_text(
            '[SRC] /mnt/R2/_staging/already.mkv\n'
            '-==-> /mnt/R2/Movies/already.mkv\n'
            '\n'
            '[SRC] /mnt/R2/_staging/movie.mkv\n'
            '-==-> /mnt/R2/Movies/existing.mkv\n'
            '----> /mnt/R2/Movies/newlink.mkv\n'
            '-//-> /mnt/R2/Movies/failed.mkv\n'
        )
        linked, failed, actions = disk_hardlinker._parse_actions(log)
        self.assertEqual((linked, failed), (1, 1))
        self.assertEqual(
            actions,
            [
                '[SRC] /mnt/R2/_staging/movie.mkv',
                '----> /mnt/R2/Movies/newlink.mkv',
                '-//-> /mnt/R2/Movies/failed.mkv',
            ],
        )

    def test_real_jdupes_pty_captures_hardlink_output(self):
        if not shutil.which('jdupes'):
            self.skipTest('jdupes not installed')
        a = self.base / 'a'
        b = self.base / 'b'
        a.mkdir()
        b.mkdir()
        payload = b'duplicate media payload' * 512
        file_a = a / 'movie.mkv'
        file_b = b / 'movie.mkv'
        file_a.write_bytes(payload)
        file_b.write_bytes(payload)

        transcript = self.base / 'real_jdupes.log'
        cmd = disk_hardlinker._jdupes_command(self.cfg, (a, b))
        with transcript.open('w', encoding='utf-8') as output:
            rc = disk_hardlinker._run_jdupes(cmd, output)

        self.assertEqual(rc, 0)
        self.assertEqual(file_a.stat().st_ino, file_b.stat().st_ino)
        text = transcript.read_text(encoding='utf-8')
        self.assertIn('[SRC]', text)
        self.assertIn('---->', text)
        self.assertNotIn('Scanning:', text)
        self.assertNotIn('Progress [', text)
        linked, failed, actions = disk_hardlinker._parse_actions(transcript)
        self.assertEqual((linked, failed), (1, 0))
        self.assertEqual(len(actions), 2)

    def test_lock_blocks_concurrent_runs(self):
        from workers import disk_hardlinker
        with disk_hardlinker._lock(self.cfg) as acquired:
            self.assertTrue(acquired)
            with disk_hardlinker._lock(self.cfg) as second:
                self.assertFalse(second)

if __name__ == '__main__':
    unittest.main()
