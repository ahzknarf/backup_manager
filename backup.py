#!/usr/bin/env python3
"""Per-repository SQLite backup, restore and Docker Compose management."""
from __future__ import annotations
import argparse
from contextlib import ExitStack, contextmanager
import datetime as dt
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

VERSION = '0.7.1'
LOCK_FILE = '.backup-manager.lock'
SIDECARS = ('-wal', '-shm', '-journal')

class BackupError(Exception):
    pass

def log(msg):
    print(f'[{dt.datetime.now().astimezone().isoformat(timespec="seconds")}] {msg}', flush=True)

def run(argv, cwd, *, capture=True, timeout=300, check=True, env=None, input_text=None):
    try:
        p = subprocess.run(argv, cwd=str(cwd), text=True, stdout=subprocess.PIPE if capture else None,
                           stderr=subprocess.PIPE if capture else None, timeout=timeout, check=False,
                           env={**os.environ, **env} if env is not None else None, input=input_text)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BackupError(f'Command failed: {argv[0]} ({e})') from e
    if check and p.returncode:
        raise BackupError(f'Command {argv[0]} returned {p.returncode}: {(p.stderr or p.stdout or "").strip()}')
    return p

def relative_path(root, value):
    if (not isinstance(value, str) or not value or value.startswith('-')
            or any(c in value for c in '\x00\n\r\\')):
        raise BackupError(f'Invalid relative path: {value!r}')
    p = Path(value)
    if p.is_absolute() or '..' in p.parts or '.git' in p.parts or p == Path('.'):
        raise BackupError(f'Path must be inside repository: {value}')
    result = root / p
    try:
        resolved = result.resolve(strict=False)
    except RuntimeError as e:
        raise BackupError(f'Invalid symlink path: {value}') from e
    if not resolved.is_relative_to(root.resolve()):
        raise BackupError(f'Path escapes repository through symlink: {value}')
    if resolved.is_relative_to((root / '.git').resolve()):
        raise BackupError(f'Path points into Git metadata: {value}')
    return result

def present(path):
    return path.exists() or path.is_symlink()

def database_paths(root, cfg):
    for spec in cfg.get('databases', []):
        source = relative_path(root, spec['source'])
        for path in dict.fromkeys((source, source.resolve())):
            yield path
            for suffix in SIDECARS:
                yield path.with_name(path.name + suffix)

def section(data, name, keys):
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise BackupError(f'{name} must be a mapping')
    unknown = value.keys() - keys
    if unknown:
        raise BackupError(f'Unknown {name} setting(s): {", ".join(map(str, unknown))}')
    if 'enabled' in value and type(value['enabled']) is not bool:
        raise BackupError(f'{name}.enabled must be true or false')
    data[name] = value
    return value

def positive_seconds(value, label):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise BackupError(f'{label} must be a positive finite number')
    return value

def git_paths(root, cfg):
    # Build candidates first; current Git ignore rules decide which get staged.
    values = [s['snapshot'] for s in cfg.get('databases', [])] + ['.backup.yaml']
    values += cfg.get('git', {}).get('paths', [])
    paths = []
    runtime = {p.resolve() for p in database_paths(root, cfg)}
    runtime.add(root / LOCK_FILE)
    for value in values:
        path = relative_path(root, value)
        if any(c in value for c in ':*?[]'):
            raise BackupError(f'git.paths accepts literal files only: {value}')
        normalized = path.relative_to(root).as_posix()
        if path.is_dir() and normalized not in git_ignored_paths(root, [normalized]):
            raise BackupError(f'git.paths cannot include a directory: {value}')
        if path.resolve() in runtime:
            raise BackupError(f'git.paths cannot include a live database or runtime file: {value}')
        if normalized not in paths:
            paths.append(normalized)
    return paths

def profile_config(data, profile):
    if 'profiles' not in data:
        if profile is not None:
            raise BackupError('This repository has no profiles')
        return data
    profiles = data.pop('profiles')
    if not isinstance(profiles, dict) or not profiles or any(
            not isinstance(name, str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]*', name)
            for name in profiles):
        raise BackupError('Invalid profiles mapping')
    if profile not in profiles:
        raise BackupError('Select a valid --profile or BACKUP_MANAGER_PROFILE')
    if 'dependencies' in data or 'databases' in data:
        raise BackupError('Declare databases and dependencies per profile')
    owners = {}
    for host, config in profiles.items():
        if not isinstance(config, dict) or not isinstance(config.get('git'), dict):
            raise BackupError(f'Expected git.include for profile {host}')
        for names in (config['git'].get('include'), config.get('dependencies', [])):
            if not isinstance(names, list):
                raise BackupError(f'Expected list of paths for profile {host}')
            for name in names:
                if not isinstance(name, str):
                    raise BackupError(f'Invalid path for profile {host}')
                path = Path(name)
                if any(owner != host and (path.is_relative_to(other) or other.is_relative_to(path))
                       for other, owner in owners.items()):
                    raise BackupError(f'Overlapping profile ownership: {name}')
                owners[path] = host
    selected = profiles[profile]
    if not isinstance(selected, dict) or selected.keys() - {'git', 'databases', 'dependencies', 'deploy', 'restore'}:
        raise BackupError(f'Invalid profile: {profile}')
    for key, value in selected.items():
        if key in ('git', 'deploy', 'restore'):
            defaults = data.get(key, {})
            if not isinstance(defaults, dict) or not isinstance(value, dict):
                raise BackupError(f'{key} must be a mapping')
            if key == 'git' and isinstance(defaults.get('sync'), dict) and isinstance(value.get('sync'), dict):
                value = {**value, 'sync': {**defaults['sync'], **value['sync']}}
            value = {**defaults, **value}
        data[key] = value
    return data

def include_paths(cfg):
    return cfg['git']['include'] + cfg.get('dependencies', [])

def owns(cfg, path):
    return any(path == name or path.startswith(name + '/') for name in include_paths(cfg))

def validate_sync(root, cfg, profile):
    settings = cfg['git']
    sync = section(settings, 'sync', {'strategy', 'retries'})
    strategy = sync.get('strategy', 'strict')
    if strategy not in ('strict', 'ff-only', 'isolated'):
        raise BackupError('Invalid git.sync.strategy')
    retries = sync.get('retries', 3)
    if type(retries) is not int or not 0 <= retries <= 10:
        raise BackupError('git.sync.retries must be between 0 and 10')
    scope = settings.get('scope', 'paths')
    if scope not in ('paths', 'all', 'include'):
        raise BackupError('git.scope must be paths, all or include')
    if scope != 'include':
        if 'include' in settings or strategy == 'isolated' or profile:
            raise BackupError('Profiles and isolated sync require git.scope: include')
        return
    names = settings.get('include')
    if not isinstance(names, list) or not names or 'paths' in settings or not settings.get('enabled', True):
        raise BackupError('Expected a nonempty git.include list without git.paths')
    normalized = []
    for name in names:
        path = relative_path(root, name)
        literal = path.relative_to(root).as_posix()
        if (name not in (literal, literal + '/') or path.resolve() != path
                or any(char in name for char in ':*?[]')
                or literal in (LOCK_FILE, '.backup.yaml', '.gitmodules', '.gitignore')):
            raise BackupError(f'Invalid git.include path: {name}')
        normalized.append(literal)
    settings['include'] = list(dict.fromkeys(normalized))
    for spec in cfg.get('databases', []):
        snapshot = Path(spec['snapshot']).as_posix()
        if (not owns(cfg, snapshot)
                or any((root / spec[key]).resolve() != root / spec[key] for key in ('source', 'snapshot'))
                or any(Path(snapshot).is_relative_to(dep) for dep in cfg.get('dependencies', []))):
            raise BackupError(f'Snapshot must be inside git.include without symlink aliases: {snapshot}')

def load_config(root, profile=None):
    cfg_file = root / '.backup.yaml'
    if not cfg_file.is_file():
        raise BackupError(f'Missing {cfg_file}')
    try:
        import yaml
    except ImportError as e:
        raise BackupError('PyYAML missing. Install with: python3 -m pip install "PyYAML>=6,<7"') from e
    try:
        class UniqueLoader(yaml.SafeLoader):
            pass

        def unique_mapping(loader, node):
            loader.flatten_mapping(node)
            result = {}
            for key_node, value_node in node.value:
                key = loader.construct_object(key_node)
                if key in result:
                    raise ValueError(f'Duplicate YAML key: {key}')
                result[key] = loader.construct_object(value_node)
            return result

        UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)
        data = yaml.load(cfg_file.read_text(encoding='utf-8'), Loader=UniqueLoader)
    except Exception as e:
        raise BackupError(f'Invalid YAML: {e}') from e
    if not isinstance(data, dict) or type(data.get('version')) is not int or data.get('version') != 1:
        raise BackupError('Expected .backup.yaml with version: 1')
    data = profile_config(data, profile)
    databases = data.get('databases', [])
    if not isinstance(databases, list):
        raise BackupError('databases must be a list')
    unknown = data.keys() - {'version', 'databases', 'restore', 'git', 'deploy', 'dependencies'}
    if unknown:
        raise BackupError(f'Unknown configuration setting(s): {", ".join(map(str, unknown))}')
    restore = section(data, 'restore', {'policy'})
    settings = section(data, 'git', {'enabled', 'branch', 'remote', 'message', 'paths', 'scope', 'include', 'sync'})
    dependencies = data.get('dependencies', [])
    if not isinstance(dependencies, list):
        raise BackupError('dependencies must be a list of Git submodule paths')
    seen = set()
    for name in dependencies:
        child = relative_path(root, name)
        if child.resolve() != child or child.relative_to(root).as_posix() != name or name in seen:
            raise BackupError(f'Invalid or duplicate dependency: {name}')
        seen.add(name)
    deploy = section(data, 'deploy', {'enabled', 'compose_file'})
    compose_file = relative_path(root, deploy.get('compose_file', 'docker-compose.yaml'))
    targets = [(root / name).resolve() for name in ('.backup.yaml', LOCK_FILE)]
    targets.append(compose_file.resolve())
    for d in databases:
        if not isinstance(d, dict) or d.get('type') != 'sqlite':
            raise BackupError('MVP supports type: sqlite only')
        if d.keys() - {'type', 'source', 'snapshot', 'method', 'restore_mode',
                       'restore_uid', 'restore_gid', 'timeout_seconds', 'required_tables', 'dedup'}:
            raise BackupError('Unknown SQLite setting')
        dedup_mode(d)
        tables = d.get('required_tables', [])
        if not isinstance(tables, list) or any(not isinstance(name, str) or not name.strip() for name in tables):
            raise BackupError('required_tables must be a list of nonempty table names')
        if d.get('method', 'vacuum') not in ('vacuum', 'backup_api'):
            raise BackupError('Supported methods: vacuum, backup_api')
        src = relative_path(root, d.get('source'))
        dst = relative_path(root, d.get('snapshot'))
        for path in (src, dst):
            canonical = path.resolve()
            family = [canonical] + [canonical.with_name(canonical.name + suffix) for suffix in SIDECARS]
            for member in family:
                for previous in targets:
                    if (member.is_relative_to(previous) or previous.is_relative_to(member)
                            or (member.exists() and previous.exists() and member.samefile(previous))):
                        raise BackupError(f'Duplicate or overlapping SQLite paths: {path}')
            targets.extend(family)
            if path.is_dir():
                raise BackupError(f'SQLite path must be a file: {path}')
        positive_seconds(d.get('timeout_seconds', 300), 'SQLite timeout_seconds')
        mode = d.get('restore_mode')
        if mode is not None and (not isinstance(mode, str) or not re.fullmatch('[0-7]{3,4}', mode)):
            raise BackupError('restore_mode must be octal string such as "0600"')
        for key in ('restore_uid', 'restore_gid'):
            if key in d and (type(d[key]) is not int or d[key] < 0):
                raise BackupError(f'{key} must be nonnegative integer')
    if restore.get('policy', 'if_missing') != 'if_missing':
        raise BackupError('MVP supports only restore.policy: if_missing (never overwrite)')
    if settings.get('enabled', True):
        branch = settings.get('branch', 'master')
        if not isinstance(branch, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]*', branch) or '..' in branch:
            raise BackupError('Invalid Git branch')
        remote = settings.get('remote', 'origin')
        if not isinstance(remote, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', remote):
            raise BackupError('Invalid Git remote name')
        message = settings.get('message', 'backup: snapshot')
        if not isinstance(message, str) or not message.strip() or '\x00' in message:
            raise BackupError('git.message must be a nonempty string')
        paths = settings.get('paths', [])
        if not isinstance(paths, list):
            raise BackupError('git.paths must be a list')
        if settings.get('scope', 'paths') == 'paths':
            git_paths(root, data)
    validate_sync(root, data, profile)
    if profile:
        data['_profile'] = profile
    return data

@contextmanager
def repository_lock(root, *, timeout=0):
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(root / LOCK_FILE, flags, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BackupError(f'Another task is running for {root}; repository is locked')
                time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        yield
    finally:
        # Keep the lock inode in place: unlinking it permits two independent locks.
        os.close(fd)

class Deadline:
    def __init__(self, seconds):
        self.end = time.monotonic() + seconds

    def check(self):
        if time.monotonic() >= self.end:
            raise BackupError('SQLite operation timed out')

    def progress(self):
        return int(time.monotonic() >= self.end)

    def connect(self, path, *, standalone=False):
        self.check()
        uri = f'file:{quote(str(path))}?mode=ro' + ('&immutable=1' if standalone else '')
        connection = sqlite3.connect(uri, uri=True,
                                     timeout=min(1, math.ceil(max(0, self.end - time.monotonic()) * 1000) / 1000))
        connection.set_progress_handler(self.progress, 1000)
        return connection

def sqlite_header(db):
    with open(db, 'rb') as handle:
        if handle.read(16) != b'SQLite format 3\x00':
            raise BackupError(f'Not a nonempty SQLite database: {db}')

def sqlite_integrity(db, *, deadline=None, standalone=False, spec=None, strict=False):
    sqlite_header(db)
    if standalone and any(present(db.with_name(db.name + suffix)) for suffix in SIDECARS):
        raise BackupError(f'Snapshot has WAL/SHM/journal sidecars; expected a standalone database: {db}')
    spec = spec or {}
    deadline = deadline or Deadline(spec.get('timeout_seconds', 300))
    conn = deadline.connect(db, standalone=standalone)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = set(spec.get('required_tables', [])) - tables
        if missing:
            raise BackupError(f'Missing required tables in {db}: {", ".join(sorted(missing))}')
        if not tables:
            if strict:
                raise BackupError(f'No tables in {db}')
            log(f'WARNING: No tables in {db}')
        result = conn.execute('PRAGMA quick_check').fetchall()
        deadline.check()
        if result != [('ok',)]:
            raise BackupError(f'SQLite check failed for {db}: {result}')
    finally:
        conn.close()

def temporary_in_parent(path, *, analyze=False):
    if not analyze:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=None if analyze else path.parent)
    os.close(fd)
    # VACUUM INTO accepts an empty existing file. Keep mkstemp's 0600 mode
    # and reserved name while SQLite writes potentially sensitive contents.
    return Path(name)

def durable_replace(source, target):
    os.replace(source, target)
    fd = os.open(str(target.parent), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def dedup_mode(spec):
    mode = section(spec, 'dedup', {'mode'}).get('mode', 'sqlite_header')
    if mode is False:
        mode = 'off'
    if mode not in ('off', 'binary', 'sqlite_header'):
        raise BackupError('dedup.mode must be off, binary or sqlite_header')
    return mode

def header_reason(first, second):
    if len(first) == len(second) == 100 and first[:16] == second[:16]:
        for start, end, reason in ((16, 18, 'page_size'), (40, 44, 'schema'),
                                   (60, 64, 'user_version'), (28, 32, 'page_count'),
                                   (32, 40, 'freelist')):
            if first[start:end] != second[start:end]:
                return reason + '_changed'
    return 'header_changed'

def table_rows(connection, table, deadline):
    quoted = '"' + table.replace('"', '""') + '"'
    columns = connection.execute(f'PRAGMA table_info({quoted})').fetchall()
    names = {column[1].lower() for column in columns}
    primary = sorted((column for column in columns if column[5]), key=lambda item: item[5])
    if primary and all(column[3] for column in primary):
        keys = ['"' + column[1].replace('"', '""') + '"' for column in primary]
    else:
        keys = [name for name in ('rowid', '_rowid_', 'oid') if name not in names][:1]
        if not keys:
            raise sqlite3.OperationalError('No usable row key')
    order = ', '.join(key + ' COLLATE BINARY' for key in keys)
    cursor = connection.execute(f'SELECT {", ".join(keys)}, * FROM {quoted} ORDER BY {order}')
    for row in cursor:
        deadline.check()
        key = tuple((0 if value is None else 1 if isinstance(value, (int, float))
                     else 2 if isinstance(value, str) else 3, value) for value in row[:len(keys)])
        yield key, tuple((type(value), value) for value in row[len(keys):])

def table_counts(old, new, table, deadline):
    before, after = (table_rows(conn, table, deadline) for conn in (old, new))
    left, right = next(before, None), next(after, None)
    added = deleted = updated = 0
    while left or right:
        if not right or (left and left[0] < right[0]):
            deleted += 1
            left = next(before, None)
        elif not left or right[0] < left[0]:
            added += 1
            right = next(after, None)
        else:
            updated += left[1] != right[1]
            left, right = next(before, None), next(after, None)
    return added, deleted, updated

def snapshot_details(previous, candidate, deadline):
    with ExitStack() as stack:
        def connect(path):
            conn = deadline.connect(path, standalone=True)
            stack.callback(conn.close)
            conn.execute('PRAGMA trusted_schema=OFF')
            return conn

        def pragma(conn, name):
            return conn.execute('PRAGMA ' + name).fetchone()[0]

        old, new = connect(previous), connect(candidate)
        size, count, free = [pragma(new, name) for name in ('page_size', 'page_count', 'freelist_count')]
        changed = 'incomparable'
        if pragma(old, 'page_size') == size:
            changed = 0
            with previous.open('rb') as left, candidate.open('rb') as right:
                for _ in range(max(pragma(old, 'page_count'), count)):
                    deadline.check()
                    changed += left.read(size) != right.read(size)
        log(f'PAGES: page_size={size} page_count={pragma(old, "page_count")}->{count} '
            f'changed_pages={changed} freelist_pages={pragma(old, "freelist_count")}->{free} '
            f'free_space={free / count:.2%}')
        query = 'SELECT type, name, sql FROM sqlite_master ORDER BY type, name'
        schemas = [conn.execute(query).fetchall() for conn in (old, new)]
        log(f'SCHEMA: changed={schemas[0] != schemas[1]}')
        first, second = [{name: sql for kind, name, sql in schema if kind == 'table'} for schema in schemas]
        for table in sorted(first.keys() | second.keys()):
            deadline.check()
            label = json.dumps(table, ensure_ascii=False)
            if table not in first or table not in second:
                log(f'TABLE {label}: {"added" if table in second else "removed"}')
            elif first[table] != second[table]:
                log(f'TABLE {label}: schema_changed')
            elif re.match(r'CREATE\s+VIRTUAL\b', first[table] or '', re.I):
                log(f'TABLE {label}: skipped_virtual')
            else:
                try:
                    added, deleted, updated = table_counts(old, new, table, deadline)
                except (sqlite3.Error, UnicodeError):
                    deadline.check()
                    log(f'TABLE {label}: unavailable')
                    continue
                if added or deleted or updated:
                    log(f'TABLE {label}: added={added} deleted={deleted} updated={updated}')
        deadline.check()

def snapshot_difference(previous, candidate, deadline):
    reason = 'identical'
    with previous.open('rb') as old, candidate.open('rb') as new:
        first, second = old.read(100), new.read(100)
        if previous.stat().st_size != candidate.stat().st_size:
            reason = header_reason(first, second)
            return 'size_changed' if reason == 'header_changed' else reason
        if first != second:
            if (len(first) != 100 or len(second) != 100
                    or first[24:28] != first[92:96] or second[24:28] != second[92:96]
                    or first[:24] != second[:24] or first[28:92] != second[28:92]
                    or first[96:] != second[96:]):
                return header_reason(first, second)
            reason = 'sqlite_header_only'
        while True:
            deadline.check()
            block = old.read(1024 * 1024)
            if block != new.read(1024 * 1024):
                return 'content_changed'
            if not block:
                return reason

def snapshot_decision(target, temp, spec, deadline, analyze):
    mode = dedup_mode(spec)
    if not target.is_file():
        return False, 'missing'
    if target.is_symlink() or target.stat().st_nlink != 1:
        return False, 'linked_snapshot'
    if mode == 'off' and not analyze:
        return False, 'dedup_disabled'
    reason = snapshot_difference(target, temp, deadline)
    reuse = mode != 'off' and (reason == 'identical' or
                               (mode == 'sqlite_header' and reason == 'sqlite_header_only'))
    if reason == 'sqlite_header_only':
        sqlite_integrity(target, deadline=deadline, standalone=True, spec=spec)
    return reuse, reason

def backup_db(root, spec, *, analyze=False, details=False):
    source = relative_path(root, spec['source'])
    target = relative_path(root, spec['snapshot'])
    if not source.is_file():
        raise BackupError(f'Database missing: {source}')
    if any(present(target.with_name(target.name + suffix)) for suffix in SIDECARS):
        raise BackupError(f'Snapshot has active sidecars; refusing replacement: {target}')
    sqlite_header(source)
    deadline = Deadline(spec.get('timeout_seconds', 300))
    temp = temporary_in_parent(target, analyze=analyze)
    method = spec.get('method', 'vacuum')
    try:
        # Source connection is read-only and receives a consistent SQLite snapshot.
        conn = deadline.connect(source)
        try:
            if method == 'vacuum':
                conn.execute('VACUUM INTO ?', (str(temp),))
            else:
                dst = sqlite3.connect(str(temp))
                try:
                    conn.backup(dst, pages=100, sleep=0.05,
                                progress=lambda *_: deadline.check())
                finally:
                    dst.close()
        finally:
            conn.close()
        sqlite_integrity(temp, deadline=deadline, standalone=True, spec=spec)
        reuse, reason = snapshot_decision(target, temp, spec, deadline, analyze)
        deadline.check()
        if any(present(target.with_name(target.name + suffix)) for suffix in SIDECARS):
            raise BackupError(f'Snapshot sidecar appeared during backup: {target}')
        detail = f'{spec["source"]} -> {spec["snapshot"]} reason={reason} bytes={temp.stat().st_size}'
        if reason == 'freelist_changed':
            with target.open('rb') as old, temp.open('rb') as new:
                counts = [int.from_bytes(handle.read(40)[36:40], 'big') for handle in (old, new)]
            detail += f' freelist_pages={counts[0]}->{counts[1]}'
        if analyze or reuse:
            action = 'reuse' if reuse else 'replace'
            log(f'DIFF: action={action} {detail}' if analyze else f'BACKUP SKIP: {detail}')
            if analyze and details and reason not in ('missing', 'linked_snapshot'):
                snapshot_details(target, temp, deadline)
            return reuse
        if target.is_file():
            os.chmod(temp, target.stat().st_mode & 0o777)
        else:
            os.chmod(temp, 0o600)
        with open(temp, 'rb') as f:
            os.fsync(f.fileno())
        deadline.check()
        if any(present(target.with_name(target.name + suffix)) for suffix in SIDECARS):
            raise BackupError(f'Snapshot sidecar appeared during backup: {target}')
        durable_replace(temp, target)
        log(f'BACKUP OK: {detail}')
        return False
    except sqlite3.Error:
        deadline.check()
        raise
    finally:
        if temp.exists():
            temp.unlink()

def backup_all(root, cfg, *, analyze=False, details=False):
    failures = []
    reused = 0
    databases = cfg.get('databases', [])
    for spec in databases:
        try:
            if backup_db(root, spec, analyze=analyze, details=details):
                reused += 1
        except Exception as e:
            log(f'{"DIFF" if analyze else "BACKUP"} FAILED: {spec.get("source")}: {e}')
            failures.append(str(e))
    if databases:
        label = 'DIFF PLAN' if analyze else 'BACKUP SUMMARY'
        log(f'{label}: checked={len(databases)} reused={reused} '
            f'updated={len(databases) - reused - len(failures)} failed={len(failures)}')
    if failures:
        if analyze:
            raise BackupError(f'{len(failures)} database comparison(s) failed')
        raise BackupError(f'{len(failures)} database backup(s) failed; skipping Git commit')

def compose_command(root, cfg):
    deploy = cfg.get('deploy', {}) or {}
    if not deploy.get('enabled', True):
        raise BackupError('deploy.enabled=false; deployment commands are disabled')
    path = relative_path(root, deploy.get('compose_file', 'docker-compose.yaml'))
    if not path.is_file():
        raise BackupError(f'Compose file missing: {path}')
    return ['docker', 'compose', '-f', str(path)]

def compose_running(root, cfg):
    deploy = cfg.get('deploy', {}) or {}
    if not deploy.get('enabled', True):
        return False
    command = compose_command(root, cfg)
    try:
        p = run(command + ['ps', '--all', '--format', 'json'], root, timeout=30, check=False)
    except BackupError as e:
        raise BackupError(f'Cannot determine Docker service state; refusing restore: {e}') from e
    if p.returncode:
        raise BackupError(f'Cannot determine Docker service state; refusing restore: {(p.stderr or "").strip()}')
    try:
        text = p.stdout.strip()
        if not text:
            return False
        if text.startswith('['):
            containers = json.loads(text)
        else:
            containers = [json.loads(line) for line in text.splitlines()]
        if not isinstance(containers, list) or any(not isinstance(c, dict) or not c.get('State') for c in containers):
            raise ValueError('Missing container State')
        return any(c['State'] not in ('exited', 'dead') for c in containers)
    except (ValueError, TypeError) as e:
        raise BackupError(f'Cannot parse Docker service state; refusing restore: {e}') from e

def restore_all(root, cfg, *, dry_run=False):
    specs = cfg.get('databases', [])
    missing = []
    for spec in specs:
        target = relative_path(root, spec['source'])
        snapshot = relative_path(root, spec['snapshot'])
        if target.exists():
            if not target.is_file():
                raise BackupError(f'Target exists but is not a file: {target}')
            log(f'SKIP: database exists: {spec["source"]}')
            continue
        if target.is_symlink() or any(present(target.with_name(target.name + suffix)) for suffix in SIDECARS):
            raise BackupError(f'Orphan WAL/SHM file or symlink at target: {target}')
        if not snapshot.is_file():
            raise BackupError(f'Snapshot missing: {snapshot}; will not start with empty DB')
        sqlite_integrity(snapshot, standalone=True, spec=spec)
        missing.append((spec, target, snapshot))
    if not missing:
        log('RESTORE: nothing missing')
        return
    if compose_running(root, cfg):
        raise BackupError('Docker Compose service is running; refusing to restore missing database')
    for spec, target, snapshot in missing:
        if dry_run:
            log(f'DRY RUN: restore {snapshot} -> {target}')
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmpname = tempfile.mkstemp(prefix=f'.{target.name}.', suffix='.restore.tmp', dir=target.parent)
        tmp = Path(tmpname)
        try:
            with os.fdopen(fd, 'wb') as out, open(snapshot, 'rb') as src:
                shutil.copyfileobj(src, out, 1024 * 1024)
                out.flush()
                os.fsync(out.fileno())
            sqlite_integrity(tmp, standalone=True, spec=spec)
            os.chmod(tmp, int(spec.get('restore_mode', '0600'), 8))
            if 'restore_uid' in spec or 'restore_gid' in spec:
                os.chown(tmp, spec.get('restore_uid', -1), spec.get('restore_gid', -1))
            if any(present(target.with_name(target.name + suffix)) for suffix in SIDECARS):
                raise BackupError(f'Database sidecar appeared during restore: {target}')
            # Never replace a target created in the meantime. Hard-link is atomic no-clobber.
            os.link(tmp, target)
            dirfd = os.open(str(target.parent), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
            log(f'RESTORE OK: {spec["snapshot"]} -> {spec["source"]}')
        except FileExistsError as e:
            raise BackupError(f'Restore destination appeared during restore: {target}') from e
        finally:
            tmp.unlink(missing_ok=True)

def git_run(root, *args, literal=True, **kwargs):
    env = {'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0', **kwargs.pop('env', {})}
    if not literal:
        # check-ignore accepts literal stdin paths, but rejects literal pathspec magic.
        env['GIT_LITERAL_PATHSPECS'] = '0'
    return run(['git', *(['--literal-pathspecs'] if literal else []), *args], root, env=env, **kwargs)

def git_ignored_paths(root, paths):
    if not paths:
        return set()
    # Prefix literal stdin paths so names such as ':settings' cannot be parsed
    # as pathspec magic by check-ignore.
    queries = {'./' + path: path for path in paths}
    result = git_run(root, 'check-ignore', '--no-index', '--verbose', '-z', '--stdin',
                     literal=False, input_text=''.join(path + '\x00' for path in queries), check=False)
    if result.returncode not in (0, 1):
        raise BackupError(f'Cannot evaluate Git ignore rules: {result.stderr.strip()}')
    if not result.stdout:
        return set()
    fields = result.stdout.split('\x00')
    if fields[-1] or (len(fields) - 1) % 4:
        raise BackupError('Invalid output from git check-ignore')
    # Verbose output includes negation matches; those paths are explicitly allowed.
    return {queries[fields[i + 3]] for i in range(0, len(fields) - 1, 4)
            if not fields[i + 2].startswith('!')}

def git_all_paths(root, cfg):
    # Include staged names even if the working tree has reverted to HEAD:
    # all mode stages the current working-tree contents, like git add -A.
    paths = [relative_path(root, s['snapshot']).relative_to(root).as_posix()
             for s in cfg.get('databases', [])] + ['.backup.yaml']
    for command in (('diff', 'HEAD', '--name-only', '--no-renames', '-z'),
                    ('diff', '--cached', '--name-only', '--no-renames', '-z'),
                    ('ls-files', '--others', '--exclude-standard', '-z')):
        output = git_run(root, *command).stdout
        paths.extend(output.split('\x00')[:-1] if output else [])
    return list(dict.fromkeys(paths))

def git_stage_paths(root, cfg, paths):
    ignored = git_ignored_paths(root, paths)
    runtime = list(database_paths(root, cfg)) + [root / LOCK_FILE]
    canonical = {path.resolve() for path in runtime}
    identities = set()
    for path in runtime:
        try:
            stat = path.stat()
            identities.add((stat.st_dev, stat.st_ino))
        except FileNotFoundError:
            pass
    temporary = []
    for spec in cfg.get('databases', []):
        for key, suffix in (('source', '.restore.tmp'), ('snapshot', '.tmp')):
            path = relative_path(root, spec[key])
            temporary.append((path.parent.resolve(), '.' + path.name + '.', suffix))

    def is_runtime(value):
        path = root / value
        try:
            if path.resolve() in canonical:
                return True
            stat = path.stat()
            if (stat.st_dev, stat.st_ino) in identities:
                return True
        except (OSError, RuntimeError):
            # Git can record dangling/looping symlinks without following them.
            pass
        return any(path.parent.resolve() == parent and path.name.startswith(prefix)
                   and path.name.endswith(suffix) for parent, prefix, suffix in temporary)

    selected = []
    for path in paths:
        if path in ignored:
            log(f'GIT: SKIP ignored path: {path}')
        elif is_runtime(path):
            log(f'GIT: SKIP runtime path: {path}')
        else:
            selected.append(path)
    return selected

def git_output(root, *args, **kwargs):
    return git_run(root, *args, **kwargs).stdout.strip()

def git_internal_path(root, name):
    return (root / git_output(root, 'rev-parse', '--git-path', name)).resolve()

def ensure_git_excludes(root, cfg):
    # Local generated exclusions keep the service's backup settings in one file.
    path = git_internal_path(root, 'info/exclude')
    old = path.read_text(encoding='utf-8') if path.exists() else ''
    start, end = '# BEGIN backup-manager (generated)', '# END backup-manager'
    if old.count(start) != old.count(end) or old.count(start) > 1:
        raise BackupError(f'Malformed backup-manager exclusion block: {path}')
    if start in old:
        before, rest = old.split(start, 1)
        _, after = rest.split(end, 1)
        old = before.rstrip('\n') + after

    def escape(value):
        return ''.join('\\' + c if c in '\\*?[]!# ' else c for c in value)

    patterns = ['/' + escape(p.relative_to(root).as_posix()) for p in database_paths(root, cfg)]
    patterns.append('/' + LOCK_FILE)
    for spec in cfg.get('databases', []):
        for key, suffix in (('snapshot', '*.tmp'), ('source', '*.restore.tmp')):
            p = relative_path(root, spec[key])
            parent = p.parent.relative_to(root).as_posix()
            prefix = '' if parent == '.' else escape(parent) + '/'
            patterns.append('/' + prefix + '.' + escape(p.name) + '.' + suffix)
    text = old.rstrip('\n') + '\n' + start + '\n' + '\n'.join(dict.fromkeys(patterns)) + '\n' + end + '\n'
    if path.exists() and text == path.read_text(encoding='utf-8'):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.exclude.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        durable_replace(Path(name), path)
    finally:
        Path(name).unlink(missing_ok=True)

def sync_strategy(cfg):
    return cfg['git'].get('sync', {}).get('strategy', 'strict')

def changed_names(root, *args, env=None):
    return git_run(root, 'diff', '--name-only', '--no-renames', '-z', *args,
                   env=env or {}).stdout.split('\0')[:-1]

def owned_changes(root, cfg, before, after):
    return [name for name in changed_names(root, before, after)
            if owns(cfg, name) or any(path.startswith(name + '/') for path in include_paths(cfg))]

def stage_links(root, env, links, paths):
    for name, revision in links.items():
        if name not in paths:
            raise BackupError(f'Excluded dependency: {name}')
        git_run(root, 'update-index', '--cacheinfo', f'160000,{revision},{name}', env=env)

def stage_include(root, cfg, env, base, links):
    entries = git_run(root, 'ls-files', '-z', '--cached', '--others', '--exclude-standard',
                      '--', *include_paths(cfg), env=env).stdout.split('\0')[:-1]
    candidates = []
    for name in dict.fromkeys(entries):
        path = root / name
        if not owns(cfg, name) or path.parent.resolve() != path.parent:
            raise BackupError(f'Invalid include candidate: {name}')
        if path.is_symlink():
            target = path.resolve()
            if not target.is_relative_to(root) or not owns(cfg, target.relative_to(root).as_posix()):
                continue
        elif path.is_dir() and name not in links:
            raise BackupError(f'Unexpected directory or submodule: {name}')
        elif path.is_file() and path.stat().st_nlink > 1:
            log(f'GIT: SKIP hard link: {name}')
            continue
        candidates.append(name)
    paths = git_stage_paths(root, cfg, candidates)
    if paths:
        git_run(root, 'add', '-A', '--pathspec-from-file=-', '--pathspec-file-nul',
                input_text=''.join(path + '\0' for path in paths), env=env)
    stage_links(root, env, links, paths)
    if set(changed_names(root, '--cached', base, env=env)) - set(paths):
        raise BackupError('Staging escaped the selected paths')
    for spec in cfg.get('databases', []):
        name = Path(spec['snapshot']).as_posix()
        if name not in paths:
            raise BackupError(f'Snapshot excluded from backup: {name}')
    return paths

def sync_refs(cfg):
    settings = cfg['git']
    name = cfg.get('_profile', 'default')
    prefix = f"refs/backup-manager/{name}/{settings.get('remote', 'origin')}/{settings.get('branch', 'master')}"
    return prefix + '/verified', prefix + '/pending'

def ancestor(root, older, newer):
    result = git_run(root, 'merge-base', '--is-ancestor', older, newer, check=False)
    if result.returncode not in (0, 1):
        raise BackupError('Cannot establish Git ancestry')
    return result.returncode == 0

def fetch_tip(root, cfg):
    settings = cfg['git']
    if sync_strategy(cfg) == 'isolated':
        target = sync_refs(cfg)[0].rsplit('/', 1)[0] + '/fetched'
        git_run(root, 'fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head',
                settings.get('remote', 'origin'), f"+refs/heads/{settings.get('branch', 'master')}:{target}",
                timeout=120)
        return git_output(root, 'rev-parse', target)
    git_run(root, 'fetch', '--no-tags', '--no-recurse-submodules', settings.get('remote', 'origin'),
            'refs/heads/' + settings.get('branch', 'master'), timeout=120)
    return git_output(root, 'rev-parse', 'FETCH_HEAD')

def isolated_base(root, cfg, tip):
    verified, pending = sync_refs(cfg)
    previous = git_output(root, 'rev-parse', '--verify', '--quiet', verified, check=False)
    proposed = git_output(root, 'rev-parse', '--verify', '--quiet', pending, check=False)
    head = git_output(root, 'rev-parse', 'HEAD')
    if not ancestor(root, head, tip) or (previous and not ancestor(root, previous, tip)):
        raise BackupError('Local history is unpublished or remote history was rewritten')
    base = proposed if proposed and ancestor(root, proposed, tip) else previous or head
    conflict = owned_changes(root, cfg, base, tip)
    if conflict:
        raise BackupError(f'Remote changed owned paths; reconcile manually: {conflict[:5]}')
    runtime = [path.relative_to(root).as_posix() for path in database_paths(root, cfg)]
    if runtime and git_output(root, 'ls-tree', '-z', tip, '--', *runtime):
        raise BackupError('Remote tracks runtime databases; migrate the index first')
    if proposed and base == proposed:
        git_run(root, 'update-ref', verified, tip)
        git_run(root, 'update-ref', '-d', pending)
    return tip

def isolated_push(root, cfg, links):
    settings = cfg['git']
    remote = settings.get('remote', 'origin')
    ref = 'refs/heads/' + settings.get('branch', 'master')
    verified, pending = sync_refs(cfg)
    retries = settings['sync'].get('retries', 3)
    tip = cfg['_tip']
    for attempt in range(retries + 1):
        with tempfile.TemporaryDirectory(dir=git_internal_path(root, '.')) as directory:
            env = {'GIT_INDEX_FILE': str(Path(directory) / 'index')}
            git_run(root, 'read-tree', tip, env=env)
            stage_include(root, cfg, env, tip, links)
            tree = git_output(root, 'write-tree', env=env)
        revision = tip
        if tree != git_output(root, 'rev-parse', tip + '^{tree}'):
            revision = git_output(root, 'commit-tree', tree, '-p', tip, '-m',
                                  settings.get('message', 'backup: snapshot'))
            git_run(root, 'update-ref', pending, revision)
            pushed = git_run(root, 'push', '--no-recurse-submodules', remote, f'{revision}:{ref}',
                             timeout=180, check=False)
            if pushed.returncode:
                current = fetch_tip(root, cfg)
                if current == tip:
                    raise BackupError(f'Push failed: {pushed.stderr.strip()}')
                if not ancestor(root, revision, current):
                    if not ancestor(root, tip, current):
                        raise BackupError('Remote history changed during push')
                    tip = isolated_base(root, cfg, current)
                    if attempt < retries:
                        log(f'GIT: concurrent push, retry {attempt + 1}/{retries}')
                    continue
        current = fetch_tip(root, cfg)
        if not ancestor(root, revision, current) or owned_changes(root, cfg, revision, current):
            raise BackupError('Remote verification failed for isolated backup')
        git_run(root, 'update-ref', verified, current)
        git_run(root, 'update-ref', '-d', pending)
        log(f'VERIFIED: {root} {revision} (remote {current})')
        return revision
    raise BackupError('Concurrent push retry limit reached')

def git_preflight(root, cfg):
    settings = cfg.get('git', {})
    if not settings.get('enabled', True):
        return None
    if Path(git_output(root, 'rev-parse', '--show-toplevel')).resolve() != root:
        raise BackupError('Repository root mismatch; run from Git repository root')
    branch = settings.get('branch', 'master')
    git_run(root, 'check-ref-format', '--branch', branch)
    actual = git_output(root, 'symbolic-ref', '--quiet', '--short', 'HEAD', check=False)
    if actual != branch:
        raise BackupError(f'Expected branch {branch}, found {actual or "detached HEAD"}')
    if present(git_internal_path(root, 'index.lock')):
        raise BackupError('Git index is locked by another operation')
    for name in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply'):
        if git_internal_path(root, name).exists():
            raise BackupError('Git operation in progress; finish it before backing up')
    if git_run(root, 'ls-files', '--unmerged', '-z').stdout:
        raise BackupError('Unmerged Git entries; resolve conflicts before backing up')
    if (settings.get('scope', 'paths') == 'paths'
            and git_run(root, 'diff', '--cached', '--quiet', check=False).returncode != 0):
        raise BackupError('Existing staged changes; refusing automatic Git commit')
    git_output(root, 'var', 'GIT_AUTHOR_IDENT')
    git_output(root, 'var', 'GIT_COMMITTER_IDENT')
    runtime = [p.relative_to(root).as_posix() for p in database_paths(root, cfg)] + [LOCK_FILE]
    tracked = git_output(root, 'ls-files', '-z', '--', *runtime)
    if tracked:
        raise BackupError('Runtime files are already tracked by Git; remove them from the index manually: '
                          + tracked.replace('\x00', ', '))
    if settings.get('scope', 'paths') == 'paths':
        git_paths(root, cfg)
    if settings.get('scope') == 'include':
        snapshots = [Path(spec['snapshot']).as_posix() for spec in cfg.get('databases', [])]
        if git_ignored_paths(root, snapshots):
            raise BackupError('Snapshot excluded from backup by Git ignore rules')
    if sync_strategy(cfg) != 'isolated':
        ensure_git_excludes(root, cfg)
    remote_sha = fetch_tip(root, cfg)
    local_sha = git_output(root, 'rev-parse', 'HEAD')
    if sync_strategy(cfg) == 'isolated':
        cfg['_tip'] = isolated_base(root, cfg, remote_sha)
        return local_sha
    base = git_output(root, 'merge-base', local_sha, remote_sha)
    if sync_strategy(cfg) == 'ff-only' and base == local_sha and remote_sha != local_sha:
        protected = set(runtime + ['.backup.yaml', '.gitmodules', '.gitignore'] + cfg.get('dependencies', []))
        protected.update(Path(spec['snapshot']).as_posix() for spec in cfg.get('databases', []))
        incoming = changed_names(root, local_sha, remote_sha)
        if (protected.intersection(incoming) or git_run(root, 'status', '--porcelain', '-z',
                                                       '--untracked-files=no').stdout):
            raise BackupError('Fast-forward requires clean tracked files and unchanged config/runtime paths')
        git_run(root, '-c', 'submodule.recurse=false', 'merge', '--ff-only', '--no-overwrite-ignore', remote_sha)
        return remote_sha
    if base != remote_sha:
        raise BackupError('Remote is ahead/diverged. Manual fast-forward or merge required; will not pull automatically')
    return local_sha

@contextmanager
def backup_index(root, *, allow_staged=False):
    # Reserve Git's normal index lock. Git writes to an alternate index, leaving
    # the user's index byte-for-byte intact on staging or commit failure.
    index = git_internal_path(root, 'index')
    lock = index.with_name(index.name + '.lock')
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as e:
        raise BackupError('Git index is locked by another operation') from e
    os.close(fd)
    try:
        if git_run(root, 'ls-files', '--unmerged', '-z').stdout:
            raise BackupError('Unmerged Git entries; resolve conflicts before backing up')
        if not allow_staged and git_run(root, 'diff', '--cached', '--quiet', check=False).returncode != 0:
            raise BackupError('Existing staged changes; refusing automatic Git commit')
        env = {'GIT_INDEX_FILE': str(lock)}
        if index.exists() and not allow_staged:
            shutil.copyfile(index, lock)
        else:
            git_run(root, 'read-tree', 'HEAD', env=env)
        yield env
    finally:
        lock.unlink(missing_ok=True)

def install_backup_index(root, env, paths, *, preserve_unselected=False):
    index = git_internal_path(root, 'index')
    temporary = Path(env['GIT_INDEX_FILE'])
    if preserve_unselected:
        # Merge only the committed paths into the original index. Ignored staged
        # changes stay staged and never leak into the backup commit.
        if index.exists():
            shutil.copyfile(index, temporary)
        else:
            git_run(root, 'read-tree', 'HEAD', env=env)
        git_run(root, 'reset', '-q', 'HEAD', '--pathspec-from-file=-', '--pathspec-file-nul',
                input_text=''.join(path + '\x00' for path in paths), env=env)
    durable_replace(temporary, index)

def git_commit_push(root, cfg, *, expected_head=None, links=None):
    settings = cfg.get('git', {})
    if not settings.get('enabled', True):
        log('GIT: disabled')
        return
    if expected_head is None:
        expected_head = git_preflight(root, cfg)
    if (git_output(root, 'rev-parse', 'HEAD') != expected_head
            or git_output(root, 'symbolic-ref', '--short', 'HEAD') != settings.get('branch', 'master')):
        raise BackupError('Git HEAD changed during backup; refusing automatic commit')
    scope = settings.get('scope', 'paths')
    log(f'GIT: scope={scope}')
    if sync_strategy(cfg) == 'isolated':
        return isolated_push(root, cfg, links or {})
    all_changes = scope != 'paths'
    with backup_index(root, allow_staged=all_changes) as env:
        if scope == 'include':
            paths = stage_include(root, cfg, env, expected_head, links or {})
        else:
            candidates = git_all_paths(root, cfg) if all_changes else git_paths(root, cfg)
            candidates.extend(name for name in links or {} if name not in candidates)
            paths = git_stage_paths(root, cfg, candidates)
        # An empty path list must never turn into a repository-wide git add -A.
        if paths and scope != 'include':
            git_run(root, 'add', '-A', '--pathspec-from-file=-', '--pathspec-file-nul',
                    input_text=''.join(path + '\x00' for path in paths), env=env)
        if scope != 'include':
            stage_links(root, env, links or {}, paths)
        status = git_run(root, 'diff', '--cached', '--quiet', check=False, env=env)
        if status.returncode == 1:
            git_run(root, 'commit', '-m', settings.get('message', 'backup: snapshot'), env=env)
            install_backup_index(root, env, paths, preserve_unselected=all_changes)
            log('GIT: created commit')
        elif status.returncode != 0:
            raise BackupError('Failed to check Git staging status')
        else:
            log('GIT: no new tracked changes')
            if all_changes and paths:
                install_backup_index(root, env, paths, preserve_unselected=True)
    # Retry earlier committed backups even when the snapshot is unchanged.
    branch = settings.get('branch', 'master')
    revision = git_output(root, 'rev-parse', 'HEAD')
    for name, expected in (links or {}).items():
        if git_output(root, 'rev-parse', f'{revision}:{name}') != expected:
            raise BackupError(f'Committed submodule does not match verified backup: {name}')
    git_run(root, 'push', settings.get('remote', 'origin'), f'{revision}:refs/heads/{branch}', timeout=180)
    log(f'GIT: pushed {revision}')
    return revision

def repository_tree(root, cfg, stack, timeout):
    if not cfg['git'].get('enabled', True):
        raise BackupError(f'Dependency backups require Git: {root}')
    children = cfg.get('dependencies', [])
    if git_ignored_paths(root, children):
        raise BackupError(f'Ignored dependency in {root}')
    for name in children:
        child = root / name
        entry = git_output(root, 'ls-tree', '-z', 'HEAD', '--', name)
        if not entry.startswith('160000 commit ') or not (child / '.git').exists():
            raise BackupError(f'Expected initialized Git submodule: {child}')
        if Path(git_output(child, 'rev-parse', '--show-toplevel')).resolve() != child:
            raise BackupError(f'Dependency root mismatch: {child}')
        stack.enter_context(repository_lock(child, timeout=timeout))
        yield from repository_tree(child, load_config(child), stack, timeout)
    yield root, cfg

def backup_tree(repositories):
    heads = {path: git_preflight(path, config) for path, config in repositories}
    verified = {}
    for path, config in repositories:
        log(f'BACKUP dependency tree: {path}')
        links = {name: verified[path / name] for name in config.get('dependencies', [])}
        backup_all(path, config)
        revision = git_commit_push(path, config, expected_head=heads[path], links=links)
        if sync_strategy(config) == 'isolated':
            verified[path] = revision
            continue
        remote = config['git'].get('remote', 'origin')
        ref = 'refs/heads/' + config['git'].get('branch', 'master')
        result = git_output(path, 'ls-remote', '--exit-code', remote, ref, timeout=120)
        if result != f'{revision}\t{ref}':
            raise BackupError(f'Remote verification failed for {path}')
        verified[path] = revision
        log(f'VERIFIED: {path} {revision}')

def check_all(root, cfg, *, strict=False):
    if strict and not cfg.get('databases'):
        raise BackupError('Strict check requires at least one database')
    if strict and cfg.get('git', {}).get('enabled', True):
        snapshots = [Path(spec['snapshot']).as_posix() for spec in cfg['databases']]
        skipped = set(snapshots) - set(git_stage_paths(root, cfg, snapshots))
        if skipped:
            raise BackupError(f'Git would skip snapshots: {", ".join(sorted(skipped))}')
    for spec in cfg.get('databases', []):
        source = relative_path(root, spec['source'])
        snapshot = relative_path(root, spec['snapshot'])
        if snapshot.is_file():
            sqlite_integrity(snapshot, standalone=True, spec=spec, strict=strict)
            log(f'CHECK: snapshot OK {spec["snapshot"]}')
        elif strict or present(snapshot):
            raise BackupError(f'Snapshot missing or not a file: {snapshot}')
        else:
            log(f'CHECK: no snapshot yet {spec["snapshot"]}')
        if source.is_file():
            sqlite_integrity(source, spec=spec, strict=strict)
        elif present(source):
            raise BackupError(f'Source is not a file: {source}')
        elif any(present(source.with_name(source.name + suffix)) for suffix in SIDECARS):
            raise BackupError(f'Orphan database sidecar: {source}')
        log(f'CHECK: source {"exists" if source.exists() else "absent"}: {spec["source"]}')
    if strict and cfg.get('deploy', {}).get('enabled', True):
        compose_command(root, cfg)
    log('CHECK OK')

def main():
    parser = argparse.ArgumentParser(description='Per-repository SQLite backup and restore tool')
    parser.add_argument('--repo', default='.', help='Git/service repository root')
    parser.add_argument('--profile', default=os.environ.get('BACKUP_MANAGER_PROFILE'))
    parser.add_argument('--lock-timeout', type=float, default=0, help='Seconds to wait for another task (default: fail immediately)')
    parser.add_argument('--version', action='version', version=VERSION)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('backup', help='SQLite snapshot + optional Git commit and push')
    p = sub.add_parser('diff', help='Compare fresh SQLite snapshots without replacing files or pushing')
    p.add_argument('--details', action='store_true', help='Compare pages, schema and table row counts')
    p = sub.add_parser('restore', help='Restore only missing databases, no overwrites')
    p.add_argument('--dry-run', action='store_true')
    sub.add_parser('up', help='Restore missing DBs, then docker compose up -d')
    sub.add_parser('down', help='docker compose down (volumes kept)')
    p = sub.add_parser('check', help='Validate paths and snapshots')
    p.add_argument('--strict', action='store_true', help='Require verified snapshots for every database')
    args = parser.parse_args()
    root = Path(args.repo).expanduser().resolve()
    if not root.is_dir():
        raise BackupError(f'Repository does not exist: {root}')
    if not math.isfinite(args.lock_timeout) or args.lock_timeout < 0:
        raise BackupError('--lock-timeout must be a nonnegative finite number')
    with repository_lock(root, timeout=args.lock_timeout):
        cfg = load_config(root, args.profile)
        log(f'{args.command.upper()} repo={root}')
        if cfg.get('dependencies') and args.command in ('backup', 'check', 'diff'):
            with ExitStack() as stack:
                repositories = list(repository_tree(root, cfg, stack, args.lock_timeout))
                if args.command == 'backup':
                    backup_tree(repositories)
                elif args.command == 'diff':
                    for path, config in repositories:
                        log(f'DIFF repo={path}')
                        backup_all(path, config, analyze=True, details=args.details)
                else:
                    for path, config in repositories:
                        log(f'CHECK repo={path}')
                        check_all(path, config, strict=args.strict)
        elif args.command == 'diff':
            backup_all(root, cfg, analyze=True, details=args.details)
        elif args.command == 'backup':
            head = git_preflight(root, cfg)
            backup_all(root, cfg)
            git_commit_push(root, cfg, expected_head=head)
        elif args.command in ('restore', 'up'):
            command = compose_command(root, cfg) if args.command == 'up' else None
            restore_all(root, cfg, dry_run=getattr(args, 'dry_run', False))
            if command:
                run(command + ['up', '-d'], root, capture=False, timeout=300)
        elif args.command == 'down':
            run(compose_command(root, cfg) + ['down'], root, capture=False)
        elif args.command == 'check':
            check_all(root, cfg, strict=args.strict)

if __name__ == '__main__':
    try:
        main()
    except (BackupError, OSError, sqlite3.Error) as e:
        log(f'ERROR: {e}')
        sys.exit(1)
