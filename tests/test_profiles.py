import os
import sys
from unittest import mock

import backup as bm
from test_git import BASE, GitTestCase


class ProfileTests(GitTestCase):
    def setUp(self):
        super().setUp()
        self.config = {
            'version': 1, 'deploy': {'enabled': False},
            'git': {'scope': 'include', 'sync': {'strategy': 'isolated', 'retries': 2}},
            'profiles': {name: {'git': {'include': [f'.vps/{name}/']}} for name in ('gz', 'sg')},
        }
        self.save()
        for name in ('gz', 'sg'):
            folder = self.root / '.vps' / name
            folder.mkdir(parents=True)
            (folder / 'state').write_text('initial')
        self.git('add', '.vps', '.backup.yaml')
        self.git('commit', '-m', 'shared config')
        self.git('push')
        self.other = self.base / 'other'
        self.command('git', 'clone', '-q', '-b', 'master', str(self.remote), str(self.other))
        self.command('git', 'config', 'user.name', 'Peer', cwd=self.other)
        self.command('git', 'config', 'user.email', 'peer@example.test', cwd=self.other)
        self.owned = self.root / '.vps/gz'
        self.env['BACKUP_MANAGER_PROFILE'] = 'gz'

    def peer(self, path='.vps/sg/state', content='peer'):
        (self.other / path).write_text(content)
        self.command('git', 'commit', '-qam', 'peer', cwd=self.other)
        self.command('git', 'push', cwd=self.other)

    def remote_git(self, *args):
        return self.command('git', *args, cwd=self.remote)

    def test_two_writers_local_state_and_deletions(self):
        self.peer()
        (self.owned / 'state').rename(self.owned / 'new file')
        (self.root / 'notes.txt').write_text('staged outside')
        self.git('add', 'notes.txt')
        (self.root / '.vps/sg/state').write_text('unrelated')
        (self.root / '.gitignore').write_text('secret\n')
        (self.owned / 'secret').write_text('ignored')
        index = self.root / '.git/index'
        before = index.read_bytes(), self.git('rev-parse', 'HEAD')
        self.assertIn('VERIFIED:', self.tool())
        self.assertEqual(self.remote_git('show', 'master:.vps/sg/state'), 'peer')
        self.assertEqual(self.remote_git('ls-tree', '-r', '--name-only', 'master', '.vps/gz'),
                         '.vps/gz/new file')
        self.assertEqual(self.remote_git('show', 'master:notes.txt'), 'original')
        self.assertEqual((self.root / '.vps/sg/state').read_text(), 'unrelated')
        self.assertEqual((index.read_bytes(), self.git('rev-parse', 'HEAD')), before)
        previous = self.remote_git('rev-parse', 'master')
        self.tool()
        self.assertEqual(self.remote_git('rev-parse', 'master'), previous)
        (self.other / '.vps/sg/state').write_text('second')
        self.command(sys.executable, str(BASE / 'backup.py'), '--profile', 'sg', 'backup', cwd=self.other)
        self.tool()
        self.assertEqual(self.remote_git('show', 'master:.vps/sg/state'), 'second')

    def test_owned_conflict_stops_before_writing(self):
        self.peer('.vps/gz/state')
        self.assertIn('Remote changed owned', self.tool(expected=1))
        self.assertEqual((self.owned / 'state').read_text(), 'initial')

    def test_profiles_required_and_boundaries(self):
        self.env.pop('BACKUP_MANAGER_PROFILE')
        self.assertIn('profile', self.tool(expected=1))
        self.env['BACKUP_MANAGER_PROFILE'] = 'unknown'
        self.assertIn('profile', self.tool(expected=1))
        self.env['BACKUP_MANAGER_PROFILE'] = 'gz'
        (self.root / 'alias').symlink_to(self.owned)
        for value in ([], ['.'], ['../escape'], ['alias'], ['.vps'], ['.git'], ['.backup.yaml'], ['*']):
            self.config['profiles']['gz']['git']['include'] = value
            self.save()
            self.tool(expected=1)

    def test_links_and_runtime_files(self):
        self.config['profiles']['gz']['databases'] = [
            {'type': 'sqlite', 'source': 'data/live.db', 'snapshot': '.vps/gz/db'}]
        self.save()
        os.link(self.source, self.owned / 'hard')
        (self.owned / 'soft').symlink_to('../../data/live.db')
        self.tool()
        self.assertEqual(self.remote_git('ls-tree', '-r', '--name-only', 'master', '.vps/gz'),
                         '.vps/gz/db\n.vps/gz/state')

    def test_race_before_push_and_after_acceptance(self):
        (self.owned / 'state').write_text('local')
        cfg = bm.load_config(self.root, 'gz')
        original = bm.git_run
        calls = []

        def concurrent(root, *args, **kwargs):
            if args[0] != 'push':
                return original(root, *args, **kwargs)
            calls.append(args)
            if len(calls) == 1:
                self.peer()
            result = original(root, *args, **kwargs)
            if result.returncode == 0:
                self.command('git', 'pull', '--ff-only', cwd=self.other)
                self.peer(content='after')
            return result

        with mock.patch.object(bm, 'git_run', side_effect=concurrent):
            bm.git_commit_push(self.root, cfg)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.remote_git('show', 'master:.vps/sg/state'), 'after')
        self.assertEqual(self.remote_git('show', 'master:.vps/gz/state'), 'local')

    def test_recover_accepted_push_after_interruption(self):
        (self.owned / 'state').write_text('local')
        cfg = bm.load_config(self.root, 'gz')
        head = bm.git_preflight(self.root, cfg)
        with mock.patch.object(bm, 'fetch_tip', side_effect=RuntimeError('interrupted')):
            with self.assertRaises(RuntimeError):
                bm.git_commit_push(self.root, cfg, expected_head=head)
        revision = self.remote_git('rev-parse', 'master')
        self.tool()
        self.assertEqual(self.remote_git('rev-parse', 'master'), revision)
        self.assertEqual(self.git('rev-parse', bm.sync_refs(cfg)[0]), revision)

    def test_ff_only_and_strict(self):
        self.peer()
        self.config['git']['sync']['strategy'] = 'strict'
        self.save()
        self.assertIn('ahead/diverged', self.tool(expected=1))
        cfg = bm.load_config(self.root, 'gz')
        cfg['git']['sync']['strategy'] = 'ff-only'
        self.git('restore', '.backup.yaml')
        with mock.patch.dict(os.environ, self.env):
            bm.git_commit_push(self.root, cfg)
        self.assertEqual((self.root / '.vps/sg/state').read_text(), 'peer')

    def test_reject_racing_owned_writer_and_exhausted_retries(self):
        (self.owned / 'state').write_text('local')
        cfg = bm.load_config(self.root, 'gz')
        cfg['git']['sync']['retries'] = 0
        head = bm.git_preflight(self.root, cfg)
        self.peer()
        with self.assertRaisesRegex(bm.BackupError, 'retry limit'):
            bm.git_commit_push(self.root, cfg, expected_head=head)
        head = bm.git_preflight(self.root, cfg)
        self.peer('.vps/gz/state')
        with self.assertRaisesRegex(bm.BackupError, 'Remote changed owned'):
            bm.git_commit_push(self.root, cfg, expected_head=head)
        self.assertEqual(self.remote_git('show', 'master:.vps/gz/state'), 'peer')

    def test_strict_include_preserves_outside_staging(self):
        self.config['git']['sync']['strategy'] = 'strict'
        self.save()
        (self.root / 'notes.txt').write_text('keep staged')
        self.git('add', 'notes.txt')
        (self.owned / 'state').write_text('selected')
        self.tool()
        self.assertEqual(self.git('diff', '--cached', '--name-only'), 'notes.txt')
        self.assertEqual(self.remote_git('show', 'master:.vps/gz/state'), 'selected')
        self.assertEqual(self.remote_git('show', 'master:notes.txt'), 'original')

    def test_remote_owned_change_after_push_does_not_verify(self):
        (self.owned / 'state').write_text('local')
        cfg = bm.load_config(self.root, 'gz')
        head = bm.git_preflight(self.root, cfg)
        original = bm.fetch_tip

        def advance(root, config):
            self.command('git', 'pull', '--ff-only', cwd=self.other)
            self.peer('.vps/gz/state', 'conflict')
            return original(root, config)

        with mock.patch.object(bm, 'fetch_tip', side_effect=advance):
            with self.assertRaisesRegex(bm.BackupError, 'verification failed'):
                bm.git_commit_push(self.root, cfg, expected_head=head)
        self.assertIn('Remote changed owned', self.tool(expected=1))
