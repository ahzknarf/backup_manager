import json

from test_git import GitTestCase


class DependencyTests(GitTestCase):
    def add_child(self, parent, name):
        child = parent / name
        remote = self.base / (name + '.git')
        self.command('git', 'init', '--bare', '-b', 'master', str(remote))
        self.command('git', 'init', '-b', 'master', str(child))
        self.command('git', 'config', 'user.name', 'Fixture', cwd=child)
        self.command('git', 'config', 'user.email', 'test@example.test', cwd=child)
        (child / '.backup.yaml').write_text(json.dumps({
            'version': 1, 'git': {'scope': 'all'}, 'deploy': {'enabled': False}}))
        self.command('git', 'add', '.backup.yaml', cwd=child)
        self.command('git', 'commit', '-m', 'initial', cwd=child)
        self.command('git', 'remote', 'add', 'origin', str(remote), cwd=child)
        self.command('git', 'push', '-u', 'origin', 'master', cwd=child)
        self.command('git', 'submodule', 'add', str(remote), name, cwd=parent)
        config = parent / '.backup.yaml'
        data = json.loads(config.read_text())
        data.setdefault('dependencies', []).append(name)
        config.write_text(json.dumps(data))
        self.command('git', 'add', '.backup.yaml', cwd=parent)
        self.command('git', 'commit', '-m', 'register dependency', cwd=parent)
        self.command('git', 'push', cwd=parent)
        return child

    def test_nested_and_sibling_revisions_and_repeat(self):
        blog = self.add_child(self.root, 'blog')
        plugins = self.add_child(blog, '.obsidian')
        other = self.add_child(self.root, 'other')
        for child in (plugins, other):
            (child / 'new.txt').write_text('new')
        self.assertEqual(self.tool().count('VERIFIED:'), 4)
        for child in (plugins, blog, other):
            revision = self.command('git', 'rev-parse', 'HEAD', cwd=child)
            self.assertEqual(self.command('git', 'rev-parse', 'HEAD:' + child.name,
                                          cwd=child.parent), revision)
            self.assertEqual(self.command('git', 'rev-parse', 'master',
                                          cwd=self.base / (child.name + '.git')), revision)
        self.assertNotIn('created commit', self.tool())

    def test_isolated_child_revision_is_used_without_moving_its_head(self):
        child = self.add_child(self.root, 'blog')
        for repo, include in [(self.root, ['data']), (child, ['new.txt'])]:
            path = repo / '.backup.yaml'
            config = json.loads(path.read_text())
            config['git'] = {'scope': 'include', 'include': include, 'sync': {'strategy': 'isolated'}}
            path.write_text(json.dumps(config))
        previous = self.command('git', 'rev-parse', 'HEAD', cwd=child)
        (child / 'new.txt').write_text('new')
        self.assertEqual(self.tool().count('VERIFIED:'), 2)
        current = self.command('git', 'rev-parse', 'master', cwd=self.base / 'blog.git')
        self.assertNotEqual(previous, current)
        self.assertEqual(previous, self.command('git', 'rev-parse', 'HEAD', cwd=child))
        self.assertEqual(current, self.command('git', 'rev-parse', 'master:blog', cwd=self.remote))

    def test_failed_child_push_blocks_parent_and_can_retry(self):
        child = self.add_child(self.root, 'blog')
        (child / 'new.txt').write_text('new')
        before = self.git('rev-parse', 'HEAD')
        hook = self.base / 'blog.git/hooks/pre-receive'
        self.hook(hook, 'exit 1')
        self.tool(expected=1)
        self.assertEqual(self.git('rev-parse', 'HEAD'), before)
        self.assertFalse(self.snapshot.exists())
        hook.unlink()
        self.assertEqual(self.tool().count('VERIFIED:'), 2)

    def test_missing_or_invalid_dependencies_stop_before_push(self):
        child = self.add_child(self.root, 'blog')
        (child / 'new.txt').write_text('new')
        before = self.command('git', 'rev-parse', 'HEAD', cwd=child)
        for value in ('blog', ['../escape'], ['blog', 'blog'], ['blog', 'missing']):
            self.config['dependencies'] = value
            self.save()
            self.tool(expected=1)
            self.assertFalse(self.snapshot.exists())
            self.assertEqual(self.command('git', 'rev-parse', 'HEAD', cwd=child), before)

    def test_remote_mismatch_after_push_stops_parent(self):
        child = self.add_child(self.root, 'blog')
        (child / 'new.txt').write_text('new')
        self.hook(self.base / 'blog.git/hooks/post-receive',
                  'read old new ref\ngit update-ref "$ref" "$old" "$new"')
        self.assertIn('Remote verification failed', self.tool(expected=1))
        self.assertFalse(self.snapshot.exists())
