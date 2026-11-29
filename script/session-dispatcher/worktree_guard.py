#!/usr/bin/env python3
"""Read-only session, dependency and local file checks for worktree operations."""
import argparse
from contextlib import closing
import hashlib
import http.client
from importlib.util import MAGIC_NUMBER
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile

from dispatch import Client, DispatchError, git, now, require


def mentions_checkout(value, root):
    """Match the checkout or a descendant, independently of similar sibling names."""
    return re.search(re.escape(root) + r'(?=$|[/\s\x22\x27\x60,:;)}\]<>])', value) is not None


def assignment_uses(root, spec):
    text = spec.get('text', '')
    prompt, marker, data = text.rpartition('\nOperator-policy-bound task data:\n')
    if marker:
        try:
            fields = json.loads(data)
            if isinstance(fields, dict):
                for field in ('known_work', 'current_assignments', 'proposal_feedback',
                              'parent_delivery', 'completed_deliveries'):
                    fields.pop(field, None)
                text = prompt + '\n' + json.dumps(fields)
        except ValueError:
            pass  # Unknown envelopes still carry their original input references.
    return mentions_checkout(text, root)


def campaign_uses(repo, tips, root):
    for tip in tips:
        state = json.loads(git(repo, 'show', tip + ':state.json'))
        if any(lane.get('state') in ('active','blocked','claimed') and lane.get('worktree') == root
               for lane in state['lanes'].values()):
            return True
    return False


def tracked_checkout_input(repo, tip, root):
    """Check live repository commands and typed artifact paths, not narrative records."""
    paths = ('*.py','*.sh','*.pl','*.rb','*.js','*.ts','*.service','Makefile','*.mk',
             '*.json','*.yaml','*.yml','*.toml','*.ini')
    found = subprocess.run(['git','-C',str(repo),'grep','-I','-F','-l','-z','-e',root,tip,'--',*paths],
                           capture_output=True,check=False)
    require(found.returncode in (0,1), 'Could not check tracked checkout inputs')

    def uses_pin(data):
        if isinstance(data, list):
            return any(uses_pin(item) for item in data)
        if not isinstance(data, dict):
            return False
        if any(key in data for key in ('sha256','archive_sha256','artifact_sha256','bytes')):
            for key in ('path','retrieval_path','host_path','archive','artifact','input_path','source_path'):
                value = data.get(key)
                if isinstance(value, str) and (value == root or value.startswith(root + '/')):
                    commit, checksum = data.get('commit'), data.get('sha256')
                    if (value != root and isinstance(commit, str) and checksum
                            and re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', commit)):
                        try:
                            git(repo, 'merge-base', '--is-ancestor', commit, tip)
                            blob = git(repo, 'show', commit + ':' + value.removeprefix(root + '/'))
                        except DispatchError:
                            pass
                        else:
                            if hashlib.sha256(blob).hexdigest() == checksum and len(blob) == data.get('bytes'):
                                continue
                    return True
        return any(uses_pin(value) for value in data.values())

    for ref in found.stdout.decode().split('\0')[:-1]:
        name = ref.split(':',1)[1]
        path = Path(name)
        body = git(repo, 'show', ref).decode(errors='replace')
        if path.suffix == '.json' and name.startswith('integration/'):
            if uses_pin(json.loads(body)):
                return name
        elif set(path.parts) & {'evidence','retained','records','logs','raw'}:
            continue
        elif mentions_checkout(body,root):
            return name
    return None


def generated_caches(root):
    """Return removable CPython caches and the remaining ignored paths."""
    root = Path(root)
    ignored = git(root,'ls-files','--others','--ignored','--exclude-standard','-z').decode().split('\0')[:-1]
    if not ignored:
        return {}, []
    tracked = set(git(root,'ls-files','-z').decode().split('\0')[:-1])
    caches, review = {}, []

    def fingerprint(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    for relative in ignored:
        path = root/relative
        family = re.fullmatch(r'(.+)\.(cpython-[0-9]+)(?:\.opt-[0-9]+)?\.pyc',path.name)
        if family and path.parent.name == '__pycache__':
            source = (path.parent.parent/(family.group(1)+'.py')).relative_to(root)
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and path.resolve()==path and info.st_nlink==1:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd,'rb') as cache:
                    header = cache.read(16)
                    if fingerprint(os.fstat(cache.fileno())) != fingerprint(info):
                        review.append(relative)
                        continue
                tracked_source = (source.as_posix() in tracked and (root/source).is_file()
                                  and (root/source).resolve() == root/source)
                local_magic = (family.group(2) == sys.implementation.cache_tag and header[:4] == MAGIC_NUMBER)
                if (len(header) == 16 and header[2:4] == b'\r\n'
                        and int.from_bytes(header[4:8], 'little') in (0,1,3) and (tracked_source or local_magic)):
                    caches[relative] = fingerprint(info)
                    continue
        review.append(relative)
    return caches, review


def process_uses_checkout(root):
    """Detect accessible same-user processes using the checkout or its files."""
    for process in Path('/proc').iterdir():
        if not process.name.isdecimal():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            links = [process/name for name in ('cwd','root','exe')]
            try:
                links.extend((process/'fd').iterdir())
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                pass
            for link in links:
                try:
                    use = os.readlink(link).removesuffix(' (deleted)')
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    continue
                if use==root or use.startswith(root+'/'):
                    return True
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return False


def host_mount_paths(podman_socket):
    """Read both the host mount table and persistent bind sources for this engine."""
    def unescape(value):
        return re.sub(r'\\([0-7]{3})',lambda m:chr(int(m[1],8)),value)
    paths, binds = set(), set()
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        fields = line.split()
        paths.add(Path(unescape(fields[4])).resolve())
    with tempfile.TemporaryDirectory(prefix='dispatcher-podman-') as runtime:
        command = ['podman','--remote','--url','unix://'+podman_socket]
        env = {**os.environ,'XDG_RUNTIME_DIR':runtime}
        def read(*args):
            return subprocess.run(command+list(args),env=env,capture_output=True,text=True,
                                  timeout=15,check=True).stdout
        ids = read('ps','-a','--no-trunc','-q').split()
        require(all(re.fullmatch('[0-9a-f]{64}',value) for value in ids),'Invalid container inventory')
        if ids:
            rows = read('inspect','--format','{{json .Mounts}}',*ids).splitlines()
            require(len(rows)==len(ids),'Incomplete container mount inventory')
            for mounts in rows:
                for mount in json.loads(mounts) or []:
                    if mount['Type']=='bind':
                        source = Path(mount['Source'])
                        require(source.is_absolute(),'Invalid bind source')
                        binds.add(source.resolve())
    return paths, binds


def checkout_mounted(path, mount_tables):
    mounts, binds = mount_tables
    return (any(mount.is_relative_to(path) for mount in mounts | binds)
            or any(path.is_relative_to(source) for source in binds))


def connections(database, state_dir, extra=()):
    """Discover ledger hosts and installed managed-service registrations, not just pools."""
    files = {str(Path(path).absolute()) for path in extra}
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        require(db.execute('PRAGMA application_id').fetchone()[0] == 0x4F434450,
                'Not a dispatcher ledger')
        db.execute('BEGIN')
        for snapshot, in db.execute('SELECT snapshot FROM registry'):
            files.add(str(Path(json.loads(snapshot)['connection']).absolute()))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='pool'").fetchone():
            files.update(str(Path(row[0]).absolute()) for row in db.execute('SELECT connection FROM pool'))
    managed = []
    state_dir = Path(state_dir)
    require(state_dir.is_dir(), 'Managed-service state directory is unavailable')
    for path in sorted(state_dir.glob('service*.json')):
        if path.name != 'service.json' and not path.name.startswith('service-'):
            continue
        # Probe even an old registration: its endpoint may still answer.
        files.add(str(path.absolute()))
        managed.append(str(path.absolute()))
    require(files, 'No OpenCode server connections discovered')
    return sorted(files), managed


def inspect(worktrees, files, *, managed=(), client_factory=Client):
    roots = sorted({str(Path(path).resolve(strict=True)) for path in worktrees})
    require(roots and files, 'Explicit worktrees and discovered server connections required')
    require(all(Path(root).is_dir() for root in roots), 'Worktree directories required')
    rows = {root: {'worktree': root, 'session_check': 'clear', 'active': []} for root in roots}
    servers = []
    for connection in sorted(set(map(str, files))):
        server = {'connection': connection, 'state': 'unknown'}
        try:
            client = client_factory(connection)
            active = client.json('GET', '/api/session/active')['data']
            require(isinstance(active, (dict, list)), 'Malformed active-session response')
            for sid in active:
                require(isinstance(sid, str) and re.fullmatch(r'ses_[A-Za-z0-9_-]+', sid),
                        'Malformed active session ID')
                info = client.json('GET', f'/api/session/{sid}')['data']
                directory = info['location']['directory']
                require(info['id'] == sid and isinstance(directory, str) and Path(directory).is_absolute(),
                        'Malformed active session placement')
                directory = Path(directory).resolve()
                for root in roots:
                    if directory.is_relative_to(root):
                        rows[root]['active'].append({'connection': connection, 'session_id': sid})
                        rows[root]['session_check'] = 'blocked'
            server.update(state='observed', active_count=len(active))
        except (DispatchError, OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
            # Never echo server text, credentials or raw errors into reports.
            server['error_type'] = type(error).__name__
            # Only an unreachable API AND definitely absent Linux owner make a
            # managed registration stale. Auth/schema failures are still unknown.
            if (connection in managed and isinstance(error, DispatchError)
                    and str(error) == 'API GET connection failed; outcome may be unknown'):
                try:
                    config = json.loads(Path(connection).read_text())
                    pid = config.get('pid') if isinstance(config, dict) else None
                    if type(pid) is int and pid > 0 and Path('/proc/self').exists() and not Path(f'/proc/{pid}').exists():
                        server['state'] = 'stale_owner_absent'
                except (OSError, ValueError):
                    pass
        servers.append(server)
    if any(server['state'] == 'unknown' for server in servers):
        for row in rows.values():
            if row['session_check'] == 'clear':
                row['session_check'] = 'unknown'
    return {'checked_at': now(), 'servers': servers, 'worktrees': list(rows.values()),
            'all_sessions_idle': all(row['session_check'] == 'clear' for row in rows.values()),
            'limits': 'Snapshot of discovered hosts only, not a reservation or Git/ledger clearance. '
                      'Supply --connection for unregistered standalone servers; recheck immediately before writing.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    parser.add_argument('--worktree', action='append', required=True)
    parser.add_argument('--connection', action='append', default=[])
    parser.add_argument('--service-state', default=str(Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state')) / 'opencode'))
    args = parser.parse_args()
    try:
        files, managed = connections(args.db, args.service_state, args.connection)
        result = inspect(args.worktree, files, managed=managed)
    except (DispatchError, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        result = {'all_sessions_idle': False, 'session_check': 'unknown', 'error_type': type(error).__name__}
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result['all_sessions_idle'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
