"""Opt-in proposal intake and backlog replenishment inside the existing observer.

Agent proposals are data under an operator-owned scope policy, never authority to
merge, approve dependencies, install packages or retry effects. Uses the existing
queue, API, task proofs and learning lifecycle; no inference client or server.
"""
from datetime import datetime, timezone
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import time

from batch import Batch, QueueBusy, empty_attempt, stopped_without_terminal, restarted_hold, settled_restart_tail, timestamp
from dispatch import MAX_TASK_TEXT_BYTES, DispatchError, digest, encoded, git, identity, now, require
from operations import report
from runner import read_json
from worktree_guard import (assignment_uses, campaign_uses, checkout_mounted, connections,
                            generated_caches, host_mount_paths, inspect, process_uses_checkout,
                            tracked_checkout_input)


PLANNING_REFERENCES = ('PLAN.md', 'HANDOVER.md')


def policy(path):
    path = Path(path).resolve(strict=True)
    require(not path.stat().st_mode & 0o077, 'Autonomy policy must be private')
    c = read_json(path)
    require(c.get('version') == 1 and re.fullmatch(r'[a-z0-9-]{1,48}', c['id']), 'Invalid autonomy policy')
    require(type(c['backlog']) is int and c['backlog'] > 0, 'Invalid backlog')
    c.setdefault('max_worktrees', None)
    c.setdefault('max_tasks', None)
    require(c['max_worktrees'] is None or type(c['max_worktrees']) is int and c['max_worktrees'] >= 0,
            'Invalid max_worktrees')
    limit = c['max_tasks']
    require(limit is None or type(limit) is int and 1 <= limit <= 512, 'Invalid max_tasks')
    require(c['scopes'] and isinstance(c['scopes'], dict), 'Explicit authorized scopes required')
    require((c.get('managed_worktrees') and c.get('until') is None)
            or timestamp(c['until']).tzinfo is not None, 'Explicit autonomy deadline required')
    require(type(c.get('reuse_only', False)) is bool, 'reuse_only must be boolean')
    require(type(c.get('sync_integrated_workers', False)) is bool, 'sync_integrated_workers must be boolean')
    for key in ('shadow_spare_only', 'native_operator_seeds_only', 'recover_shadow_reads'):
        require(type(c.get(key, False)) is bool, key + ' must be boolean')
    shadow_scopes = c.get('shadow_scopes', list(c['scopes']))
    require(isinstance(shadow_scopes, list) and all(s in c['scopes'] for s in shadow_scopes),
            'Shadow scopes must be authorized autonomy scopes')
    archives = c.get('archive_scopes', [])
    require(isinstance(archives,list) and set(archives)<=set(shadow_scopes)
            and (not archives or c.get('shadow_policy') and c.get('reuse_ref')), 'Archival requires reviewed scopes and a target ref')
    reviewed_policies = c.get('archive_prior_policies', [])
    require(isinstance(reviewed_policies, list)
            and all(isinstance(p, str) and re.fullmatch(r'[a-z0-9-]{1,48}', p) for p in reviewed_policies)
            and (not reviewed_policies or archives and c.get('managed_worktrees')),
            'Prior policies require managed archival and explicit policy IDs')
    require(type(c.get('reserve_bytes',0)) is int and c.get('reserve_bytes',0)>=0,'Invalid disk reserve')
    seed_scopes = c.get('operator_seed_scopes', [])
    require(isinstance(seed_scopes, list) and all(isinstance(s, str) and s in c['scopes'] for s in seed_scopes),
            'Operator-seed scopes must be authorized autonomy scopes')
    standing = c.get('standing_native_profiles', {})
    require(isinstance(standing, dict) and all(k in c.get('native_profiles', {}) and isinstance(scopes, list)
            and scopes and all(scope in c.get('native_scopes', []) and scope not in seed_scopes for scope in scopes)
            for k, scopes in standing.items()), 'Standing native recipes must bind authorized scopes')
    closed = c.get('reviewed_native_holds', {})
    require(isinstance(closed, dict) and all(isinstance(v, dict)
            and set(v)=={'head','cursor','through','event_hash','review_commit'}
            and all(isinstance(v[k],str) and re.fullmatch('[a-f0-9]{40}|[a-f0-9]{64}',v[k])
                    for k in ('head','review_commit')) and isinstance(v['event_hash'],str)
            and re.fullmatch('[a-f0-9]{64}',v['event_hash']) and type(v['cursor']) is int
            and type(v['through']) is int and v['through']>=v['cursor'] for v in closed.values()),
            'Reviewed native holds must pin the exact historical effects evidence')
    anchors = c.get('known_correction_anchors',[])
    require(isinstance(anchors,list) and all(isinstance(a,str) and a.startswith('integration/')
            and '..' not in PurePosixPath(a).parts for a in anchors),'Invalid authorized correction anchors')
    receipt_scopes = c.get('correction_receipt_scopes', [])
    require(isinstance(receipt_scopes,list) and set(receipt_scopes)<=set(c.get('native_scopes',[]))
            and (not receipt_scopes or c.get('managed_worktrees') and c.get('reuse_ref')),
            'Correction receipt scopes require authorized native scopes and an integration target')
    excluded = c.get('excluded_work', {})
    require(isinstance(excluded, dict) and all(isinstance(reason, str) and reason.strip() for reason in excluded.values()),
            'Excluded work requires an operator reason')
    inert = c.get('native_preflight_only',{})
    require(isinstance(inert,dict) and all(isinstance(v,dict) and set(v)=={'cursor','head'}
            and type(v['cursor']) is int and isinstance(v['head'],str) and re.fullmatch('[a-f0-9]{40,64}',v['head'])
            for v in inert.values()),'Native preflight dispositions must pin the stopped effect boundary')
    managed = c.get('managed_worktrees')
    if managed is not None:
        path = Path(managed).resolve(strict=True)
        require(path.is_dir() and path.is_absolute() and Path(managed) == path,
                'Pin the existing dispatcher worktree registry root')
    if c.get('retire_idle'):
        require(managed and isinstance(c.get('podman_socket'),str) and Path(c['podman_socket']).is_absolute(),
                'Retirement requires a managed root and the host container service')
    require(not c.get('sync_integrated_workers') or c.get('reuse_only') or managed,
            'Guarded synchronization requires approved worker ownership')
    if c.get('reuse_only') or managed:
        ref = c.get('reuse_ref')
        require(isinstance(ref, str) and ref.startswith('refs/heads/')
                and subprocess.run(['git', 'check-ref-format', ref], capture_output=True).returncode == 0,
                'Reuse requires an explicit local integration branch')
    root = Path(c['root']).resolve(strict=True)
    require(not root.stat().st_mode & 0o077 and not root.is_relative_to(Path(c['repository']).resolve()),
            'Keep autonomy state private and outside the project')
    require(git(c['repository'], 'rev-parse', c['base'] + '^{commit}').decode().strip() == c['base'], 'Pin task inputs')
    return c


def proposal(value, config, *, operator=False):
    fields = {'key', 'scope', 'kind', 'objective', 'references', 'dependencies'}
    if operator and isinstance(value, dict) and value.get('followups') == 'none':
        fields.add('followups')
        if 'repair_evidence' in value:
            fields.add('repair_evidence')
    require(isinstance(value, dict) and set(value) == fields,
            'Proposal schema mismatch')
    require(isinstance(value['key'], str) and re.fullmatch(r'[a-z0-9][a-z0-9-]{2,95}', value['key']), 'Invalid work key')
    require(value['scope'] in config['scopes'] and value['kind'] in ('offline', 'fixture', *config.get('native_profiles', {})), 'Unapproved scope/recipe')
    require(value['kind'] not in config.get('native_profiles', {}) or value['scope'] in config.get('native_scopes', []),
            'Native scope requires explicit profile authorization')
    require(isinstance(value['objective'], str) and 40 <= len(value['objective']) <= 12000, 'Bounded concrete objective required')
    evidence = value.get('repair_evidence', {})
    require(isinstance(evidence, dict) and len(evidence) <= 20 and all(
        isinstance(h,str) and re.fullmatch('[a-f0-9]{64}',h) for h in evidence.values()),
        'Expected bounded repair evidence digests')
    require(isinstance(value['references'], list) and 1 <= len(value['references']) <= 60 + len(evidence), 'Pinned references required')
    for path in value['references']:
        require(isinstance(path, str) and len(path) <= 300 and not PurePosixPath(path).is_absolute()
                and '..' not in PurePosixPath(path).parts, 'Unsafe reference')
    require(isinstance(value['dependencies'], list) and len(value['dependencies']) <= 8, 'Invalid dependencies')
    for dep in value['dependencies']:
        require(isinstance(dep, dict) and set(dep) == {'task', 'when'}
                and isinstance(dep['task'], str) and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', dep['task'])
                and dep['when'] in ('verified', 'integrated', 'approved'), 'Invalid prerequisite')
    if 'repair_evidence' in value or len(value['references']) > 20 or len(value['objective']) > 6000:
        # Keep the ordinary reference budget. A coordinator can also supply
        # cited evidence from up to two already verified predecessors.
        parents = [e['task'] for e in value['dependencies'] if e['when']=='verified']
        require(operator and value.get('followups')=='none' and value['kind'] in ('offline','fixture')
                and 1 <= len(parents)==len(value['dependencies']) <= 2
                and value['key']=='local-repair-'+parents[0]
                and len(set(value['references']))==len(value['references']),
                'Extra inputs require a bounded coordinator repair')
        require(len(value['objective']) <= 6000 or len(parents)==2,
                'Extra objective space requires two verified predecessors')
        require(set(evidence) <= set(value['references']) and not any(
            path.startswith('integration/'+t+'/') for path in evidence for t in parents),
            'Repair evidence must be distinct from predecessor files')
        counts = [sum(p.startswith('integration/'+t+'/') for p in value['references']) for t in parents]
        require(len(set(parents))==len(parents) and max(counts)<=20
                and len(value['references'])-sum(counts)-len(evidence)<=20, 'Narrow repair inputs')
    return value


class Autonomy:
    def __init__(self, dispatcher, config, *, activity=None):
        self.d, self.c = dispatcher, config
        self.batch = Batch(dispatcher)
        self.activity = activity or self.cross_server_idle
        self.planning_input, self.compact_offline = self.local_options()
        self.archive_checks = {}
        self.retire_cursor = 0
        self.retained_inputs = {}
        with self.d.atomic():
            self.d.db.execute('''CREATE TABLE IF NOT EXISTS autonomy_item (
                policy TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL,
                task_id TEXT UNIQUE, source TEXT, detail TEXT NOT NULL, updated TEXT NOT NULL,
                PRIMARY KEY(policy,key))''')
            self.d.db.execute('''CREATE TABLE IF NOT EXISTS autonomy_seen (
                policy TEXT NOT NULL, task_id TEXT NOT NULL, commit_id TEXT NOT NULL, detail TEXT NOT NULL,
                PRIMARY KEY(policy,task_id))''')

    def cross_server_idle(self, root):
        files, managed = connections(self.d.path, self.c['service_state'])
        return inspect([root], files, managed=managed)['all_sessions_idle']

    def save(self, key, state, detail, task=None):
        old = self.d.db.execute('SELECT detail FROM autonomy_item WHERE policy=? AND key=?', (self.c['id'],key)).fetchone()
        detail = {**(json.loads(old[0]) if old else {}), **detail}
        self.d.db.execute('UPDATE autonomy_item SET state=?,detail=?,task_id=coalesce(?,task_id),updated=? WHERE policy=? AND key=?',
                          (state, encoded(detail), task, now(), self.c['id'], key))

    def correction_anchors(self):
        anchors = set(self.c.get('known_correction_anchors', []))
        scopes = self.c.get('correction_receipt_scopes', [])
        if not scopes:
            return sorted(anchors)
        repo = self.c['repository']
        target = git(repo, 'rev-parse', self.c['reuse_ref']+'^{commit}').decode().strip()
        ancestors = set(git(repo, 'rev-list', target).decode().splitlines())
        common = git(repo,'rev-parse','--path-format=absolute','--git-common-dir').decode().strip()
        rows = self.d.db.execute('''SELECT a.task_id,a.payload,u.detail,t.registry,t.verification
            FROM autonomy_item a JOIN unit u ON u.task_id=a.task_id JOIN task t ON t.id=a.task_id
            WHERE a.policy=? AND u.stage='ready' AND t.state='verified' ''',(self.c['id'],))
        for row in rows:
            assignment = json.loads(row['payload'])
            if (assignment['scope'] not in scopes
                    or assignment['kind'] not in self.c.get('native_profiles', {})):
                continue
            detail,reg,proof = (json.loads(row[key]) for key in ('detail','registry','verification'))
            if detail['final_commit'] not in ancestors or reg['common'] != common:
                continue
            path = 'integration/'+row['task_id']+'/results.json'
            raw = subprocess.run(['git','-C',repo,'show',proof['commit']+':'+path],capture_output=True)
            if raw.returncode:
                continue
            try:
                result = json.loads(raw.stdout)
            except (ValueError,TypeError):
                continue
            if (not isinstance(result,dict) or result.get('task')!=row['task_id']
                    or result.get('scope')!=assignment['scope']
                    or result.get('recipe')!=assignment['kind']):
                continue
            profiles = result.get('profile_verdicts')
            current = subprocess.run(['git','-C',repo,'show',target+':'+path],capture_output=True)
            if current.returncode or current.stdout != raw.stdout:
                continue
            if isinstance(profiles,dict) and any(isinstance(v,dict) and v.get('verdict')=='FAIL'
                                                 for v in profiles.values()):
                # Anchor the actual reviewed failure receipt, never a moving checkout
                # or a model's arbitrary proposal. Authority remains offline only.
                anchors.add(path)
        return sorted(anchors)

    def add(self, value, source):
        value = proposal(value, self.c, operator=source == 'operator-policy')
        excluded = self.c.get('excluded_work', {}).get(value['key'])
        require(not excluded, 'Work outside this policy: ' + (excluded or ''))
        if source!='operator-policy' and value['scope'] in self.c.get('operator_seed_scopes', []):
            anchors = set(value['references']) & set(self.correction_anchors())
            require(value['scope']=='defensive-known-corrections' and value['kind']=='offline' and anchors,
                    'This scope requires a pinned operator seed or an approved offline correction anchor')
            value = {**value,'objective':('Continue the exact existing defensive correction pinned by the approved '
                    'anchor. Inspect the frozen record and completed deliveries for the remaining source-contract, '
                    'generated-interface, or neutral regression evidence gap. Deliver the smallest correction or '
                    'offline ordinary verification needed, preserving predecessor artifacts and API behavior. '
                    'No vulnerability discovery, exploit or failure-trigger development, target reachability analysis, '
                    'runtime execution, builds, containers, network, package or production changes. '
                    'If this exact gap is already closed, record the proof and finish without repeating the work. '
                    'Approved input anchors: '+', '.join(sorted(anchors)))}
        old = self.d.db.execute('SELECT payload FROM autonomy_item WHERE policy=? AND key=?',
                                (self.c['id'],value['key'])).fetchone()
        if old:
            require(old[0] == encoded(value), 'Work key already names a different proposal')
            return False  # The recorded assignment already pins its references.
        if value['kind'] in self.c.get('native_profiles', {}):
            if self.c.get('native_operator_seeds_only') and source != 'operator-policy':
                require(value['scope'] in self.c.get('standing_native_profiles', {}).get(value['kind'], []),
                        'Native execution requires a pinned operator seed or a standing recipe')
                require(any(edge['when']=='integrated' for edge in value['dependencies']),
                        'Standing native follow-up must pin an integrated prerequisite')
            held = self.d.db.execute("""SELECT t.* FROM autonomy_item a JOIN queued q ON q.task_id=a.task_id
                JOIN task t ON t.id=q.task_id WHERE a.policy=? AND json_extract(a.payload,'$.scope')=?
                AND q.state IN ('blocked','continuing')
                AND (t.hazard IS NOT NULL OR t.issue IS NOT NULL OR q.issue IS NOT NULL)""",
                (self.c['id'],value['scope'])).fetchall()
            # A broad category is not an effects dependency. Hold descendants of
            # the affected task; unrelated isolated workers keep their own gates.
        commits = [self.c['base']]
        if source == 'planner' and self.c.get('managed_worktrees'):
            commits.insert(0, git(self.c['repository'], 'rev-parse', self.c['reuse_ref']).decode().strip())
        pending, visited = [source, *(edge['task'] for edge in value['dependencies'])], set()
        common = git(self.c['repository'],'rev-parse','--path-format=absolute','--git-common-dir').decode().strip()
        while pending:
            source_id = pending.pop(0)
            if source_id in visited: continue
            require(len(visited)<32, 'Narrow oversized dependency reference closure')
            visited.add(source_id)
            parent = self.d.db.execute("SELECT u.detail,t.registry FROM unit u JOIN task t ON t.id=u.task_id WHERE u.task_id=? AND u.stage='ready' AND t.state='verified'", (source_id,)).fetchone()
            if not parent: continue
            require(json.loads(parent['registry'])['common'] == common,
                    'Parent input belongs to another repository')
            commits.append(json.loads(parent['detail'])['final_commit'])
            queued = self.d.db.execute('SELECT spec FROM queued WHERE task_id=?',(source_id,)).fetchone()
            if queued:
                pending.extend(edge['task'] for edge in json.loads(queued[0]).get('dependencies',[]))
        if value['kind'] in self.c.get('native_profiles', {}):
            require(all(task['id'] not in visited or self.preflight_only(task)
                        or self.reviewed_native_hold(task) for task in held),
                    'Native effects in this dependency chain require review before another execution proposal')
        if self.c.get('managed_worktrees'):
            commits.append(git(self.c['repository'],'rev-parse',self.c['reuse_ref']+'^{commit}').decode().strip())
        origins = {}
        if 'repair_evidence' in value or len(value['references']) > 20 or len(value['objective']) > 6000:
            parent_tips = {}
            for dep in value['dependencies']:
                parent_id = dep['task']
                parent = self.d.db.execute("""SELECT t.verification,u.detail FROM task t JOIN unit u
                    ON t.id=u.task_id WHERE t.id=? AND t.state='verified' AND u.stage='ready'""",
                    (parent_id,)).fetchone()
                require(parent, 'Missing verified repair parent')
                parent_tips[parent_id] = json.loads(parent['detail'])['final_commit']
                proof = json.loads(parent['verification'])
                require(proof['kind']=='git_scope', 'Missing repair parent Git proof')
                for path in value['references']:
                    if path.startswith('integration/'+parent_id+'/'):
                        require(path in proof['paths'], 'Repair input outside predecessor proof')
                        origins[path] = parent_tips[parent_id]
            # Bind supplementary inputs to the original verified checkout,
            # even if an older policy base contains a different file.
            evidence = value.get('repair_evidence', {})
            if evidence:
                original = value['dependencies'][-1]['task']
                prior = self.d.db.execute('SELECT payload FROM autonomy_item WHERE policy=? AND task_id=?',
                                          (self.c['id'],original)).fetchone()
                require(prior and not set(evidence).intersection(json.loads(prior[0])['references']),
                        'Supplementary evidence cannot replace original references')
                tip = parent_tips[original]
                target = commits[-1] if self.c.get('managed_worktrees') else self.c['base']
                repo = self.c['repository']
                for path, expected in evidence.items():
                    require(re.fullmatch(r'[A-Za-z0-9_./-]+',path), 'Invalid evidence path')
                    record = git(repo,'--no-replace-objects','ls-tree',tip,'--',path)
                    require(record.startswith((b'100644 blob ',b'100755 blob ')) and
                            record==git(repo,'--no-replace-objects','ls-tree',target,'--',path),
                            'Missing or changed supplementary evidence')
                    oid = record.split()[2].decode()
                    require(int(git(repo,'--no-replace-objects','cat-file','-s',oid)) <= 8*1024*1024 and
                            hashlib.sha256(git(repo,'--no-replace-objects','cat-file','blob',oid)).hexdigest()==expected,
                            'Supplementary evidence digest or size mismatch')
                    origins[path] = tip
        for path in value['references']:
            if path in origins:
                continue
            for commit in commits:
                result = subprocess.run(['git','-C',self.c['repository'],'cat-file','-e',commit+':'+path],capture_output=True)
                if result.returncode == 0:
                    origins[path] = commit
                    break
            require(path in origins, 'Reference missing from frozen base and verified parent')
        for dep in value['dependencies']:
            require(self.d.db.execute('SELECT 1 FROM queued WHERE task_id=?', (dep['task'],)).fetchone(),
                    'Prerequisite must already exist; no guessed task IDs')
        require(not self.task_budget_reached(), 'Autonomy task budget reached')
        self.d.db.execute('INSERT INTO autonomy_item VALUES (?,?,?,\'pending\',NULL,?,?,?)',
                          (self.c['id'], value['key'], encoded(value), source, encoded({'reference_origins':origins}), now()))
        return True

    def preflight_only(self, task):
        pin = self.c.get('native_preflight_only',{}).get(task['id'])
        if (not pin or task['state']!='completed' or task['terminal']!='succeeded' or task['issue']
                or task['hazard'] or task['cursor']!=pin['cursor']):
            return False
        reg = json.loads(task['registry'])
        local = identity(reg['worktree'])
        if local['status'] or local['head']!=pin['head'] or local['head']!=reg['head']:
            return False
        client = self.d.client_factory(reg['connection'])
        self.d.check_binding(reg,client)
        if not client.idle(reg['session_id']):
            return False
        client.viewed_suffix(reg['session_id'],task['cursor'])
        return True  # Operator-reviewed no-effect intent; the original hold remains.

    def reviewed_native_hold(self, task):
        pin = self.c.get('reviewed_native_holds', {}).get(task['id'])
        if not pin or task['cursor'] != pin['cursor'] or not restarted_hold(task):
            return False
        finished = subprocess.run(['git','-C',self.c['repository'],'merge-base','--is-ancestor',pin['review_commit'],
                                   self.c.get('reuse_ref','HEAD')],capture_output=True)
        if finished.returncode:
            return False
        reg = json.loads(task['registry'])
        client = self.d.client_factory(reg['connection'])
        local = self.d.check_binding(reg,client)
        return (local['head']==pin['head'] and not local['status'] and self.activity(reg['worktree'])
                and settled_restart_tail(self.d.db,client,task,pin['through'])==pin['event_hash'])

    def task_budget_reached(self):
        limit = self.c['max_tasks']
        return limit is not None and self.d.db.execute(
            'SELECT count(*) FROM autonomy_item WHERE policy=?', (self.c['id'],)
        ).fetchone()[0] >= limit

    def consume(self, snapshot):
        for receipt in snapshot['ready_receipts']:
            task = receipt['task_id']
            if not receipt['verified_delivery'] or receipt.get('purpose') == 'shadow_review':
                continue
            row = self.d.db.execute('SELECT * FROM autonomy_item WHERE policy=? AND task_id=?',
                                    (self.c['id'], task)).fetchone()
            if not row or self.d.db.execute('SELECT 1 FROM autonomy_seen WHERE policy=? AND task_id=?', (self.c['id'], task)).fetchone():
                continue
            detail = {'commit': receipt['final_commit'], 'accepted': [], 'rejected': []}
            path = 'integration/' + task + '/followups.json'
            capture = subprocess.run(['git', '-C', self.c['repository'], 'show', receipt['final_commit'] + ':' + path],
                                     capture_output=True)
            if capture.returncode == 0:
                try:
                    require(len(capture.stdout) <= 65536, 'Oversized proposals')
                    body = json.loads(capture.stdout)
                    require(isinstance(body, dict) and set(body) == {'tasks', 'reason'}
                            and isinstance(body['tasks'], list) and len(body['tasks']) <= 8
                            and isinstance(body['reason'], str), 'Invalid follow-up envelope')
                    # The frozen parent contract controls intake even after automatic archival.
                    if json.loads(row['payload']).get('followups') == 'none':
                        require(not body['tasks'], 'Parent assignment forbids follow-ups')
                    for value in body['tasks']:
                        try:
                            value = proposal(value, self.c)
                            if value['kind'] in self.c.get('native_profiles', {}):
                                edges = [{**edge, 'when':'integrated'}
                                         if edge['task']==task and edge['when']=='verified' else edge
                                         for edge in value['dependencies']]
                                if not any(edge['task']==task for edge in edges):
                                    edges.append({'task':task,'when':'integrated'})
                                value = {**value,'dependencies':edges}
                            if self.add(value, task): detail['accepted'].append(value['key'])
                        except (DispatchError, KeyError, TypeError, ValueError) as error:
                            detail['rejected'].append(str(error)[:300])
                except (DispatchError, KeyError, TypeError, ValueError) as error:
                    detail['rejected'].append(str(error)[:300])
            else:
                detail['no_followup_file'] = True
            self.d.db.execute('INSERT INTO autonomy_seen VALUES (?,?,?,?)',
                              (self.c['id'], task, receipt['final_commit'], encoded(detail)))
            self.save(row['key'], 'completed', detail)

    def local_options(self):
        """Use only the managed repository's local configuration, never task text."""
        if not self.c.get('managed_worktrees'):
            return None, False
        repo = self.c['repository']
        def option(key):
            value = subprocess.run(['git', '-C', repo, 'config', '--local', '--no-includes', '--get', key],
                                   capture_output=True, text=True)
            require(value.returncode in (0, 1), 'Cannot read managed checkout options')
            return value.stdout.strip()
        path = option('dispatcher.planningInput')
        require(not path or (re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_./-]{0,299}', path)
                             and '..' not in PurePosixPath(path).parts), 'Invalid planning input')
        compact = option('dispatcher.compactOffline') == 'true'
        # Never let sparse-checkout migrate the shared repository configuration.
        if compact:
            require(option('extensions.worktreeConfig') == 'true' and not option('core.worktree')
                    and option('core.bare') in ('', 'false'), 'Prepare per-worktree config before compact checkout')
        return path or None, compact

    def planning_key(self, snapshot):
        refs = list(PLANNING_REFERENCES)
        progress = sorted((r['task_id'], r['final_commit']) for r in snapshot['ready_receipts']
                          if r.get('purpose', 'delivery') == 'delivery')
        if not self.c.get('managed_worktrees'):
            return 'propose-' + digest(progress)[:20], refs
        repo = self.c['repository']
        target = git(repo, 'rev-parse', self.c['reuse_ref']).decode().strip()
        ancestors = set(git(repo, 'rev-list', target).decode().splitlines())
        if self.planning_input:
            # Follow explicit release inputs, native results and the exact gates
            # of pending consumers. Unrelated archive and planning churn is inert.
            refs = [self.planning_input]
            roadmap = git(repo, 'cat-file', 'blob', target + ':' + self.planning_input)
            # A selected roster or manifest can change while the instructions
            # stay identical. Only follow direct local data links, never indexes.
            folder = PurePosixPath(self.planning_input).parent
            links = {}
            for name in re.findall(r'\]\(([A-Za-z0-9_][A-Za-z0-9_./-]*\.(?:json|sha256|tsv|csv|txt))\)', roadmap.decode()):
                path = str(folder / name)
                if len(path) <= 300 and '..' not in PurePosixPath(path).parts and path != self.planning_input:
                    links[path] = None
            linked = {}
            if links:
                # The planning contract includes at most 20 paths, roadmap first.
                names = list(links)[:19]
                records = git(repo, 'ls-tree', '-z', target, '--', *names)
                for record in records.split(b'\0')[:-1]:
                    meta, path = record.decode().split('\t', 1)
                    if meta.startswith(('100644 blob ', '100755 blob ')) and path in links:
                        linked[path] = meta.split()[2]
                refs.extend(path for path in names if path in linked)
            watched = set(re.findall(r'(?<![A-Za-z0-9_-])auto-[a-f0-9]{24}(?![A-Za-z0-9_-])',
                                     roadmap.decode()))
            native = self.c.get('native_profiles', {})
            watched.update(t for t, kind in self.d.db.execute(
                "SELECT task_id,json_extract(payload,'$.kind') FROM autonomy_item WHERE policy=?",
                (self.c['id'],)) if kind in native)
            edges = sorted((r['task_id'], d['task'], d['when']) for r in snapshot['tasks']
                           if r['queue_state'] == 'pending' and r.get('purpose') == 'delivery'
                           and r['task_pool'] == self.c['pool'] for d in r['dependencies'])
            watched.update(t for _, t, _ in edges)
            progress = [(t, tip) for t, tip in progress if t in watched]
            inputs = [self.planning_input, digest(roadmap.decode()), edges,
                      self.c.get('native_scopes', []), self.c.get('operator_seed_scopes', []),
                      self.c.get('native_operator_seeds_only', False), self.c.get('native_profiles', {})]
            if linked:
                inputs.append(linked)
        else:
            inputs = [git(repo, 'rev-parse', target + ':' + path).decode().strip() for path in refs]
        integrated = [task for task, commit in progress if commit in ancestors]
        progress = [progress, integrated, inputs, self.c['scopes'], self.correction_anchors()]
        if self.c.get('standing_native_profiles'):
            progress.append({kind:(scopes,self.c['native_profiles'][kind])
                             for kind,scopes in self.c['standing_native_profiles'].items()})
        if self.c.get('reviewed_native_holds'):
            progress.append(self.c['reviewed_native_holds'])
        return 'propose-' + digest(progress)[:20], refs

    def compact_inputs(self, item, task):
        # Only pass exact automatically generated directory names to Git.
        needed = {p.split('/')[1] for p in item['references'] if p.startswith('integration/')}
        needed.update(d['task'] for d in item['dependencies'])
        needed.add(task)
        return {'integration/' + name for name in needed if re.fullmatch('auto-[a-f0-9]{24}', name)}

    def compact_patterns(self, base, item, task):
        if not self.compact_offline or not item or item['kind'] != 'offline':
            return None
        keep = self.compact_inputs(item, task)
        for directory in ('', 'integration/'):
            paths = git(self.c['repository'], 'ls-tree', '-z', '-d', '--name-only', base, '--', directory or '.')
            for path in paths.decode().split('\0'):
                if not path or path == 'integration' or re.fullmatch('integration/auto-[a-f0-9]{24}', path):
                    continue
                if not re.fullmatch('[a-zA-Z0-9_./-]+', path):
                    return None  # Preserve unusual paths with an ordinary full checkout.
                keep.add(path)
        return '\n'.join(sorted(keep)) + '\n'

    def sync_worker(self, root, local, target, reg, client):
        """Opt-in fast-forward after integration; no resets, dirty/active adoption or new trees."""
        metadata = Path(local['git_dir'])
        def no_operation():
            return not any((metadata/name).exists() for name in
                           ('MERGE_HEAD','CHERRY_PICK_HEAD','REVERT_HEAD','rebase-merge','rebase-apply','sequencer'))
        require(no_operation(), 'Worker has an unfinished Git operation')
        if local['head'] == target:
            return
        require(self.c.get('sync_integrated_workers', False), 'Worker awaits guarded synchronization')
        require(root not in self.c['protected_worktrees'], 'Protected worker cannot synchronize')
        require(subprocess.run(['git','-C',root,'merge-base','--is-ancestor',local['head'],target],
                               capture_output=True).returncode == 0, 'Unintegrated worker history')
        ignored = git(root,'ls-files','--others','--ignored','--exclude-standard','-z').decode().split('\0')[:-1]
        incoming = git(root,'diff','--name-only','-z',local['head'],target).decode().split('\0')[:-1]
        require(not any(p == q or p.startswith(q+'/') or q.startswith(p+'/') for p in ignored for q in incoming),
                'Incoming files collide with ignored artifacts')
        # Recheck all owners and both Git identities immediately before the write.
        fresh = report(self.d.path, include_outcomes=False)
        require(not any(t['worktree'] == root and t['worktree_reserved'] for t in fresh['tasks']),
                'Worker became reserved before synchronization')
        self.d.check_lease(local)
        self.d.check_binding(reg,client)
        require(self.activity(root) and client.idle(reg['session_id']), 'Worker became active before synchronization')
        require(git(root,'ls-files','--others','--ignored','--exclude-standard','-z').decode().split('\0')[:-1] == ignored,
                'Ignored artifacts changed before synchronization')
        require(identity(root) == local and no_operation() and
                git(self.c['repository'],'rev-parse',self.c['reuse_ref']+'^{commit}').decode().strip() == target,
                'Git state drifted before synchronization')
        result = subprocess.run(['git','-C',root,'merge','--ff-only',target],capture_output=True,text=True)
        require(result.returncode == 0, 'Guarded fast-forward failed; preserve worker for review')
        after = identity(root)
        require(after['head'] == target and not after['status'] and
                all(after[k] == local[k] for k in ('worktree','common','git_dir','branch')),
                'Unexpected post-synchronization state; do not assign')
        require(all((Path(root)/p).exists() or (Path(root)/p).is_symlink() for p in ignored),
                'Ignored artifact missing after synchronization')
        self.worker_sync = {'from':local['head'],'to':target,'worktree':root,
                            'method':'guarded ff-only after integrated receipt ancestry',
                            'ignored_artifacts_preserved':len(ignored)}

    def worker(self, snapshot, item=None, task=None):
        self.worker_sync = None
        busy = {t['worktree'] for t in snapshot['tasks'] if t['worktree_reserved']}
        busy.update(self.prepared_worktrees())
        roots = {t['task_id']:t['worktree'] for t in snapshot['tasks']}
        reuse = self.c.get('reuse_only') or self.c.get('managed_worktrees')
        reusable_base = git(self.c['repository'], 'rev-parse', self.c['reuse_ref'] + '^{commit}').decode().strip() if reuse else self.c['base']
        ancestors = set(git(self.c['repository'],'rev-list',reusable_base).decode().splitlines())
        unintegrated = {roots.get(r['task_id']) for r in snapshot['ready_receipts'] if r['final_commit'] not in ancestors}
        mounts = None
        for name, reg in self.worker_registrations():
            root = reg['worktree']
            if root in busy or root in unintegrated or root in self.c['protected_worktrees']: continue
            try:
                local = identity(root)
                if local['status'] or local['common'] != reg['common'] or local['branch'] != reg['branch']:
                    continue
                sparse = Path(local['git_dir']) / 'info' / 'sparse-checkout'
                if sparse.exists():
                    if not self.compact_offline or not item or item['kind'] != 'offline' or not task:
                        continue
                    if git(root, 'config', '--worktree', '--get', 'dispatcher.compactWorker').strip() != b'true':
                        continue
                require(reg['model'] == self.c['model'], 'Model drift')
                if not self.activity(root): continue
                self.d.check_lease(local)
                client = self.d.client_factory(reg['connection'])
                self.d.check_binding(reg, client)
                require(client.idle(reg['session_id']), 'Native session busy')
                if self.c.get('managed_worktrees'):
                    native = client.json('GET',f"/api/session/{reg['session_id']}")['data']
                    denied = {r['action'] for r in native.get('permissions',[]) if r.get('effect')=='deny'}
                    require(native['agent']=='build' and not native.get('fork')
                            and not denied.intersection({'*','bash','shell','edit','external_directory'}),
                            'Restricted or forked session is not a managed delivery worker')
                    if self.checkout_input(root, reusable_base):
                        continue
                    if self.c.get('podman_socket'):
                        if mounts is None:
                            mounts = host_mount_paths(self.c['podman_socket'])
                        if checkout_mounted(Path(root), mounts):
                            continue
                    if process_uses_checkout(root):
                        continue
                if reuse:
                    self.sync_worker(root,local,reusable_base,reg,client)
                else:
                    require(local['head'] == reusable_base, 'Reuse requires the approved base')
                if sparse.exists():
                    # Never let expansion replace ignored scratch or touch a reserved worker.
                    additions = sorted(self.compact_inputs(item, task))
                    fresh = report(self.d.path, include_outcomes=False)
                    require(not any(t['worktree'] == root and t['worktree_reserved'] for t in fresh['tasks']),
                            'Worker became reserved before expansion')
                    self.d.check_lease(local)
                    after = identity(root)
                    require(after['head'] == reusable_base and not after['status'] and self.activity(root)
                            and client.idle(reg['session_id']), 'Worker changed before expansion')
                    require(not git(root, 'ls-files', '--others', '--ignored', '--exclude-standard', '--', *additions),
                            'Ignored files in expansion paths')
                    git(root, 'sparse-checkout', 'add', '--skip-checks', *additions)
                    require(not identity(root)['status'], 'Compact expansion was not clean')
                return name, reg
            except (DispatchError, OSError, ValueError, subprocess.SubprocessError):
                continue
        return None

    def worker_registrations(self, *, retirement=False):
        explicit = set(self.c['workers'])
        managed = Path(self.c['managed_worktrees']) if self.c.get('managed_worktrees') else None
        common = (git(self.c['repository'],'rev-parse','--path-format=absolute','--git-common-dir')
                  .decode().strip() if managed else None)
        seen = set()
        for row in self.d.db.execute('SELECT name,snapshot FROM registry ORDER BY rowid DESC').fetchall():
            reg = json.loads(row['snapshot'])
            root = Path(reg['worktree'])
            owned = (managed and root.is_relative_to(managed) and root != managed
                     and root != Path(self.c['repository']) and root.is_dir()
                     and root.resolve()==root and reg['common']==common
                     and reg['connection']==self.c['connection']
                     and (reg['model']==self.c['model'] or
                          (retirement and root.parent == Path(self.c['root'])
                           and reg['model']['providerID'] == self.c['model']['providerID'])))
            binding = (root,reg['session_id'])
            named = row['name'] in explicit and (not retirement or reg['model']==self.c['model'])
            if (owned or named) and binding not in seen:
                seen.add(binding)
                yield row['name'], reg

    def checkout_fits(self):
        if not self.c.get('managed_worktrees'):
            return True
        entries = git(self.c['repository'],'ls-tree','-r','-l','-z',self.c['reuse_ref']).split(b'\0')[:-1]
        usage = os.statvfs(self.c['root'])
        # Account for filesystem blocks, file metadata, index and directory entries.
        block = usage.f_frsize
        sizes = [record.split(b'\t',1)[0].split()[-1] for record in entries]
        checkout_bytes = sum(((int(size)+block-1)//block+1)*block for size in sizes if size.isdigit())
        return (shutil.disk_usage(self.c['root']).free >= checkout_bytes + self.c.get('reserve_bytes', 0)
                and (not usage.f_files or usage.f_favail >= len(entries)*2))

    def campaign_tips(self):
        return git(self.c['repository'], 'for-each-ref', '--format=%(objectname)',
                   'refs/review-campaigns').decode().splitlines()

    def prepared_worktrees(self):
        return {row[0] for row in self.d.db.execute("SELECT json_extract(detail,'$.enqueue_worktree') "
                                                  "FROM autonomy_item WHERE state='enqueue_wait'")}

    def checkout_input(self, root, target, campaigns=None):
        repo = self.c['repository']
        if campaigns is None:
            campaigns = self.campaign_tips()
        if tracked_checkout_input(repo, target, root) or campaign_uses(repo, campaigns, root):
            return True
        consumers = self.d.db.execute("SELECT spec FROM queued WHERE state IN ('pending','active','blocked','continuing') "
                                      "AND instr(spec,?)", (root,)).fetchall()
        intake = self.d.db.execute("SELECT payload FROM autonomy_item WHERE state IN ('pending','enqueue_wait') AND instr(payload,?)",
                                   (root,)).fetchall()
        return (any(assignment_uses(root, json.loads(row[0])) for row in consumers)
                or any(assignment_uses(root, {'text': row[0]}) for row in intake))

    def prior_model_checkouts(self, snapshot, ancestors):
        """Only this policy's proven, integrated offline workers may cross a model change."""
        verified = {r['task_id']: r['final_commit'] for r in snapshot['ready_receipts']
                    if r['verified_delivery'] and r['final_commit'] in ancestors
                    and r.get('proof_kind') == 'git_scope' and r.get('purpose') != 'shadow_review'}
        offline = {row[0] for row in self.d.db.execute(
            """SELECT task_id FROM autonomy_item WHERE policy=? AND task_id IS NOT NULL
               AND json_extract(payload,'$.kind') IN ('fixture','offline')""", (self.c['id'],))}
        tips = {}
        held = set()
        for task in snapshot['tasks']:
            root, key = task['worktree'], task['task_id']
            if (key not in verified or key not in offline or task['worktree_reserved']
                    or task.get('has_issue') or task.get('has_hazard')):
                held.add(root)
            else:
                tips.setdefault(root, set()).add(verified[key])
        return {root: heads for root, heads in tips.items() if root not in held}

    @staticmethod
    def outstanding_inputs(snapshot, common, ancestors):
        return {(r['base'], r['final_commit']) for r in snapshot['ready_receipts']
                if r.get('common') == common and r['verified_delivery']
                and r.get('proof_kind') == 'git_scope' and r['final_commit'] not in ancestors}

    def outstanding_uses(self, root, inputs):
        repo = self.c['repository']
        for base, tip in inputs:
            paths = git(repo, 'diff', '--name-only', '-z', base, tip).decode().split('\0')[:-1]
            if not paths:
                continue
            result = subprocess.run(['git', '--literal-pathspecs', '-C', repo, 'grep', '--threads=1',
                                     '-I', '-F', '-q', '-e', root, tip, '--', *paths])
            if result.returncode != 1:
                return True
        return False

    def retire_surplus(self, snapshot):
        """Reclaim clean integrated checkouts; Git retains the branch and evidence."""
        repo = self.c['repository']
        managed = Path(self.c['managed_worktrees'])
        busy = {t['worktree'] for t in snapshot['tasks'] if t['worktree_reserved']}
        busy.update(self.prepared_worktrees())
        target = git(repo,'rev-parse',self.c['reuse_ref']).decode().strip()
        ancestors = set(git(repo,'rev-list',target).decode().splitlines())
        accounted = {t['task_id'] for t in snapshot['tasks'] if t.get('task_state')=='accounted'
                     and t.get('stage')=='ready' and not t['worktree_reserved']}
        completed = {t['task_id'] for t in snapshot['ready_receipts'] if t['final_commit'] in ancestors
                     and (t['verified_delivery'] or t['task_id'] in accounted)}
        completed.update(t['task_id'] for t in snapshot['tasks'] if t.get('queue_state')=='deferred'
                         and t.get('task_state')=='not_submitted' and not t['worktree_reserved'])
        heads = dict(line.split(' ',1) for line in
                     git(repo,'for-each-ref','--format=%(refname) %(objectname)','refs/heads').decode().splitlines())
        seen = {}
        for t in snapshot['tasks']:
            seen.setdefault(t['worktree'],[]).append(t['task_id'])
        eligible = []
        prior = self.prior_model_checkouts(snapshot, ancestors)
        for _,reg in self.worker_registrations(retirement=True):
            root = reg['worktree']
            path = Path(root)
            if (root in busy or root in self.c['protected_worktrees'] or root == repo or path == managed
                    or not path.is_relative_to(managed) or path.resolve() != path
                    or not completed.issuperset(seen.get(root,())) or heads.get(reg['branch']) not in ancestors):
                continue
            if reg['model'] != self.c['model']:
                if (heads.get(reg['branch']) not in prior.get(root, ())
                        or self.retained_inputs.get(root) == target):
                    continue
            eligible.append(reg)
        demand = self.d.db.execute("SELECT count(*) FROM autonomy_item WHERE policy=? AND state='pending'",
                                   (self.c['id'],)).fetchone()[0]
        # Only compatible checkouts can satisfy current intake.
        if len({r['worktree'] for r in eligible if r['model']==self.c['model']}) <= demand:
            eligible = [r for r in eligible if r['model'] != self.c['model']]
        if not eligible:
            return
        journal = Path(self.c['root'])/'retirement-receipts.jsonl'
        records = [json.loads(line) for line in journal.read_text().splitlines()] if journal.exists() else []
        unresolved = {entry['worktree']:entry['stage'] for entry in records}
        def append(value):
            fd = os.open(journal,os.O_WRONLY|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,'a') as out:
                out.write(encoded(value)+'\n')
                out.flush()
                os.fsync(out.fileno())
        # Rotate past deferred candidates on subsequent checks.
        selected = list(reversed(eligible))
        reg = selected[self.retire_cursor % len(selected)]
        self.retire_cursor += 1
        root = reg['worktree']
        path = Path(root)
        if unresolved.get(root) == 'retiring':
            return
        def reference_heads():
            return [git(repo,'rev-parse',self.c['reuse_ref']).decode().strip(), *self.campaign_tips()]

        refs = reference_heads()
        if refs[0] != target:
            return
        older = reg['model'] != self.c['model']
        if older:
            # Cache holds only. A changed target must be inspected again.
            if tracked_checkout_input(repo, target, root):
                self.retained_inputs[root] = target
                return
            inputs = self.outstanding_inputs(snapshot, reg['common'], ancestors)
            if self.outstanding_uses(root, inputs):
                return
        with self.batch.lock():
            current = report(self.d.path, include_outcomes=False)
            if root in self.prepared_worktrees() or any(t['worktree']==root and t['worktree_reserved']
                                                       for t in current['tasks']):
                return
            if older and (heads[reg['branch']] not in self.prior_model_checkouts(current, ancestors).get(root, ())
                          or inputs != self.outstanding_inputs(current, reg['common'], ancestors)):
                return
            if self.checkout_input(root, target, refs[1:]):
                return
            try:
                local = identity(root)
                if (local['status'] or local['branch']!=reg['branch'] or local['head'] not in ancestors
                        or local['common']!=reg['common'] or local['head']!=heads[reg['branch']]):
                    return
                self.d.check_lease(local)
                registrations = [reg]
                if older:
                    registrations = [json.loads(row[0]) for row in self.d.db.execute(
                        "SELECT snapshot FROM registry WHERE json_extract(snapshot,'$.worktree')=?", (root,))]
                    if reg not in registrations:
                        return
                for binding in registrations:
                    client = self.d.client_factory(binding['connection'])
                    self.d.check_binding(binding,client)
                    if not client.idle(binding['session_id']):
                        return
                if not self.activity(root) or identity(root)!=local:
                    return
            except (DispatchError,OSError):
                return
            if any((Path(local['git_dir'])/name).exists() for name in
                   ('MERGE_HEAD','CHERRY_PICK_HEAD','REVERT_HEAD','rebase-merge','rebase-apply','sequencer')):
                return
            caches, held = generated_caches(root)
            if held:
                return
            if (checkout_mounted(path,host_mount_paths(self.c['podman_socket'])) or process_uses_checkout(root)
                    or identity(root)!=local or reference_heads()!=refs or generated_caches(root)!=(caches,held)):
                return
            intent={'worktree':root,'branch':local['branch'],'head':local['head'],'recorded_at':now(),
                    'discarded_generated_caches':sorted(caches)}
            append({**intent,'stage':'retiring'})
            for relative in caches:
                (path/relative).unlink()
            result=subprocess.run(['git','-C',repo,'worktree','remove','--',root],capture_output=True,timeout=45)
            require(result.returncode==0 and not path.exists()
                    and git(repo,'rev-parse',local['branch']).decode().strip()==local['head'],
                    'Retirement outcome requires review; history retained')
            append({**intent,'stage':'retired','retired_at':now()})
            return intent

    def reassign_unsent(self, key):
        """Quarantine one unresolved creation. Only the original, never queued task can move."""
        if not self.c.get('managed_worktrees') or self.c.get('reuse_only'):
            return False
        with (Path(self.c['root'])/'writer.lock').open('a+') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            db = self.d.db
            row = db.execute("""SELECT * FROM autonomy_item WHERE policy=? AND key=?
                AND state='held' AND source='operator-policy'""", (self.c['id'],key)).fetchone()
            if not row:
                return False
            detail = json.loads(row['detail'])
            suffix = digest([self.c['id'],key])[:24]
            task, sid = 'auto-'+suffix, 'ses_auto'+suffix
            root = str(Path(self.c['root'])/task)
            if (row['task_id'] != task or detail.get('session_id') != sid
                    or detail.get('new_worktree') != root or 'quarantined_creation' in detail
                    or 'enqueue_registry' in detail or 'registry' in detail
                    or detail.get('error') != 'API POST connection failed; outcome may be unknown'
                    or json.loads(row['payload'])['kind'] not in ('offline','fixture')):
                return False
            try:
                self.d.client_factory(self.c['connection']).json('GET', '/api/session/'+sid)
                return False
            except DispatchError as error:
                if str(error) != 'API GET failed: HTTP 404':
                    return False
            local = identity(root)
            if (local['worktree'] != root or local['branch'] != 'refs/heads/'+task or local['status']
                    or not self.activity(root) or self.admission_gate(datetime.now(timezone.utc))):
                return False
            with self.d.atomic():
                if (db.execute("""SELECT 1 FROM registry WHERE name=? OR json_extract(snapshot,'$.session_id')=?
                                  OR json_extract(snapshot,'$.worktree')=?""", (task,sid,root)).fetchone()
                        or db.execute('SELECT 1 FROM queued WHERE task_id=?',(task,)).fetchone()
                        or db.execute('SELECT 1 FROM task WHERE id=? OR worktree=?',(task,root)).fetchone()
                        or row != db.execute('SELECT * FROM autonomy_item WHERE policy=? AND key=?',
                                             (self.c['id'],key)).fetchone()):
                    return False
                self.d.check_lease(local)
                self.save(key, 'pending', {'quarantined_creation':dict(detail,updated=row['updated'],
                          head=local['head'],observed_404=now()),'error':None,'new_worktree':None,
                          'session_id':None,'compact_offline':False})
            return True

    def new_worker(self, key, task, item=None):
        require(not self.c.get('reuse_only'), 'Reuse-only policy forbids creating worktrees')
        used = self.d.db.execute("""SELECT count(json_extract(detail,'$.new_worktree')) +
                                count(json_extract(detail,'$.quarantined_creation')) FROM autonomy_item WHERE policy=?""",
                                 (self.c['id'],)).fetchone()[0]
        limit = self.c['max_worktrees']
        require(limit is None or used < limit, 'Unreviewed-worktree capacity reached; integration required')
        require(self.checkout_fits(), 'Insufficient filesystem space or inodes for a checkout')
        row = self.d.db.execute('SELECT detail FROM autonomy_item WHERE policy=? AND key=?',
                                (self.c['id'],key)).fetchone()
        spare = bool(row and json.loads(row[0]).get('quarantined_creation'))
        branch = task + ('-spare' if spare else '')
        root = Path(self.c['root']) / branch
        require(not root.exists(), 'Unexpected existing worker; inspect before recovery')
        sid = 'ses_auto' + digest([self.c['id'], key] + (['spare'] if spare else []))[:24]
        detail = {'new_worktree': str(root), 'session_id': sid}
        self.save(key, 'preparing', detail, task)  # Durable intent before filesystem/API effects.
        base = self.c['base']
        if self.c.get('managed_worktrees'):
            base = git(self.c['repository'],'rev-parse',self.c['reuse_ref']+'^{commit}').decode().strip()
        patterns = self.compact_patterns(base, item, task)
        args = ['--no-checkout'] if patterns else []
        subprocess.run(['git', '-C', self.c['repository'], 'worktree', 'add', *args, '-b', branch, str(root), base],
                       check=True, capture_output=True)
        if patterns:
            subprocess.run(['git', '-C', root, 'sparse-checkout', 'set', '--cone', '--stdin'],
                           input=patterns, text=True, capture_output=True, check=True)
            git(root, 'read-tree', '-mu', 'HEAD')
            require(not identity(root)['status'], 'Compact checkout did not materialize cleanly')
            git(root, 'config', '--worktree', 'dispatcher.compactWorker', 'true')
            detail['compact_offline'] = True
        self.save(key, 'creating_session', detail)
        client = self.d.client_factory(self.c['connection'])
        session = client.json('POST', '/api/session', {'id': sid, 'title': 'Qwen: ' + key, 'agent': 'build',
                             'location': {'directory': str(root)}, 'model': self.c['model']})['data']
        require(session['id'] == sid, 'Session-create result mismatch; no retry')
        require(self.activity(str(root)), 'Cross-server worker activity must be clear before approval')
        self.d.approve(task, sid, str(root), self.c['connection'])
        reg = json.loads(self.d.db.execute('SELECT snapshot FROM registry WHERE name=?', (task,)).fetchone()[0])
        return task, reg, detail

    def prompt(self, item, task, source):
        template = Path(__file__).with_name('templates').joinpath('autonomy.txt').read_text()
        directory = 'integration/'+task+'/'
        if source == 'planner':
            output = (f'Planning output contract. Write exactly {directory}README.md and '
                      f'{directory}followups.json. Stage those two files by name and verify the staged '
                      'path list before committing. The dispatcher records their Git object identities.')
        else:
            output = (f'Delivery output contract. Keep all outputs in {directory}. Write the summary in README.md. '
                      'artifact-sha256.json must be {"files":{"relative-name":"64 lowercase hex SHA-256"}} '
                      'covering every committed sibling except itself, including nested files. '
                      'Keep durable external pins in a separate receipt with path, bytes and SHA-256. '
                      'followups.json must contain exactly tasks and reason, with no top-level task field. '
                      'These machine schemas take precedence over conflicting format suggestions in task data.')
        context = {'base': self.c['base'], 'scope': item['scope'], 'scope_authorization': self.c['scopes'][item['scope']],
                   'recipe': item['kind'], 'objective': item['objective'], 'references': item['references'],
                   'allowed_scopes': self.c['scopes'], 'task': task}
        context['dependencies'] = item['dependencies']
        anchors = self.correction_anchors()
        referenced_anchors = [path for path in anchors if path in item['references']]
        context['known_correction_anchors'] = referenced_anchors
        snapshot = report(self.d.path, include_outcomes=False)
        assignments = {entry['task_id']:entry for entry in snapshot['tasks']}
        current, historical = [], []
        own = set()
        for row in self.d.db.execute(
                'SELECT key,state,task_id FROM autonomy_item WHERE policy=? ORDER BY updated DESC,key',
                (self.c['id'],)):
            known = dict(row)
            task_id = known['task_id']
            own.add(task_id)
            assignment = assignments.get(task_id, {})
            known.update({key:assignment.get(key) for key in
                          ('queue_state','task_state','stage','worktree_reserved')})
            (current if (known['queue_state'] in ('active','pending','continuing','blocked')
                         or known['state'] in ('pending','enqueue_wait') and not assignment)
             else historical).append(known)
        row = self.d.db.execute('SELECT detail FROM autonomy_item WHERE policy=? AND key=?',
                                (self.c['id'], item['key'])).fetchone()
        context['reference_origins'] = json.loads(row[0]).get('reference_origins',{}) if row else {}
        if source not in ('planner','operator-policy'):
            context['parent_delivery'] = next((r for r in snapshot['ready_receipts'] if r['task_id']==source), None)
        boundary = self.c.get('native_profiles', {}).get(item['kind'], 'OFFLINE ONLY: no container/socket/network/native execution or package/source/environment changes. fixture permits host-only tests after confirming all external/native effects are mocked.')
        live = [{k:t.get(k) for k in ('task_id','queue_state','dependencies')} for t in snapshot['tasks']
                if t['queue_state'] in ('active','pending','blocked','continuing')]
        live.sort(key=lambda t: t['queue_state']=='blocked')
        feedback = [{'task':r['task_id'], **json.loads(r['detail'])} for r in self.d.db.execute(
            'SELECT task_id,detail FROM autonomy_seen WHERE policy=? ORDER BY rowid DESC LIMIT 20',(self.c['id'],))]
        completed = [{'task':r['task_id'],'commit':r['final_commit'],'record':'integration/'+r['task_id']+'/'}
                     for r in snapshot['ready_receipts'] if r['task_id'] in own][-32:]
        standing = self.c.get('standing_native_profiles', {})
        context['available_followup_recipes'] = ['offline','fixture',*(standing if self.c.get('native_operator_seeds_only')
                                                                       else self.c.get('native_profiles',{}))]
        context['standing_native_recipe_scopes'] = standing
        context['native_recipe_scopes'] = self.c.get('native_scopes',[])
        if item.get('followups') == 'none':
            output += (' This delivery ends here. Return an empty tasks array in followups.json '
                       'and explain any remaining work in reason. This overrides general follow-up guidance.')
            context['available_followup_recipes'] = []
            context['standing_native_recipe_scopes'] = {}
            context['native_recipe_scopes'] = []
        if item['kind'] in ('offline','fixture') and self.c.get('managed_worktrees'):
            output += (' Host build directories are outside this assignment. Use only pinned Git inputs '
                       'and owned fixtures. A path in evidence is not permission to read it.')
        if self.compact_offline and item['kind'] == 'offline':
            output += (' Historical delivery directories may be sparse. Read omitted files using '
                       'git show at the exact reference_origins or dependency commit. Never change '
                       'checkout patterns. Keep routine captures in private scratch through review. '
                       'Follow project retention rules for durable evidence and preserve failures.')
        if source == 'planner' and self.planning_input:
            # consume() already decided follow-up intake. Keep exact-tip
            # rejections and unconfirmed receipts, not an inventory to re-audit.
            previous = len(completed)
            completed = [record for record in completed if not self.d.db.execute("""
                SELECT 1 FROM autonomy_seen WHERE policy=? AND task_id=? AND commit_id=?
                AND json_extract(detail,'$.commit')=commit_id
                AND json_extract(detail,'$.rejected')='[]'""",
                (self.c['id'],record['task'],record['commit'])).fetchone()]
            context['processed_followup_count'] = previous-len(completed)
            feedback = [row for row in feedback if row.get('rejected') != []]
            output += (' Use the pinned planning input as the active roadmap. Additional references pin '
                       'directly linked data. Check those inputs for unmet ordinary needs. A new task may '
                       'implement a reusable fixture for a new check under existing permissions. Do not '
                       'repeat satisfied work or treat a file change alone as a reason to run. The dispatcher '
                       'already processes follow-ups. Consult history only to resolve a specific open '
                       'question. Never inventory prior envelopes. Read the older plan '
                       'and handover only for relevant historical context.')
        prefix = (template.replace('$OUTPUT_BOUNDARY',output).replace('$EXECUTION_BOUNDARY',boundary)
                  .replace('TASK_ID',task) + '\nOperator-policy-bound task data:\n')
        sections = [('current_assignments', live), ('known_work', current),
                    ('known_correction_anchors', [path for path in anchors if path not in referenced_anchors]),
                    ('completed_deliveries', completed[::-1]), ('proposal_feedback', feedback),
                    ('known_work', historical)]
        totals = {}
        for key, entries in sections:
            if key not in context:
                context[key] = []
            totals[key] = totals.get(key, len(context[key])) + len(entries)
        context['context_available_counts'] = totals
        if source != 'planner' and item['kind'] in ('offline', 'fixture') and item.get('followups') == 'none':
            # No proposal to deduplicate. Keep live ownership and the specific inputs
            # to this delivery. Counts still describe the unfiltered snapshot.
            parents = {edge['task'] for edge in item['dependencies']} | {source}
            sections = [('current_assignments', live), ('known_work', current),
                        ('completed_deliveries', [r for r in completed[::-1] if r['task'] in parents]),
                        ('known_work', [r for r in historical if r['task_id'] in parents]),
                        ('proposal_feedback', [r for r in feedback if r['task'] in parents])]
        remaining = MAX_TASK_TEXT_BYTES - len((prefix + encoded(context)).encode())
        require(remaining >= 0, 'Required autonomy instructions exceed the dispatcher task text limit')
        for key, entries in sections:
            for entry in entries:
                extra = len(encoded(entry).encode()) + bool(context[key])
                if extra <= remaining:
                    context[key].append(entry)
                    remaining -= extra
        return prefix + encoded(context)

    def tick(self):
        fd = os.open(str(Path(self.c['root']) / 'writer.lock'), os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, 'r+') as handle:
            try: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: raise DispatchError('Another autonomy writer owns this policy') from None
            self.shadow_issue = None
            self.seed_issues = []
            self.shadow_pending = False
            self.archives = []
            permissions = self.offline_permissions()
            result = self._tick()
            if permissions:
                result['offline_permissions'] = permissions
            if self.shadow_issue:
                result['shadow_issue'] = self.shadow_issue
            if self.seed_issues:
                result['seed_issues'] = self.seed_issues
            if self.shadow_pending:
                result['shadow_pending'] = True
            if self.archives:
                result['archives'] = self.archives
            return result

    def maintain(self, result, deadline):
        if self.c.get('retire_idle'):
            try:
                # Spend the time before the next admission poll on cleanup.
                while time.monotonic() < deadline:
                    cursor = self.retire_cursor
                    snapshot = report(self.d.path, include_outcomes=False)
                    retired = self.retire_surplus(snapshot)
                    if retired:
                        result.setdefault('retirements', []).append(retired)
                    if self.retire_cursor == cursor:
                        break
            except (DispatchError,OSError,ValueError,KeyError,subprocess.SubprocessError) as error:
                result['cleanup_wait'] = type(error).__name__ + ': ' + str(error)[:200]

    def archive_candidates(self, snapshot):
        scopes = self.c.get('archive_scopes',[])
        if not scopes:
            return []
        repo = self.c['repository']
        common = git(repo,'rev-parse','--path-format=absolute','--git-common-dir').decode().strip()
        policies = {self.c['id'], *self.c.get('archive_prior_policies', [])}
        assignments = self.d.db.execute(
            'SELECT policy,task_id,payload FROM autonomy_item WHERE policy IN ('
            + ','.join('?' for _ in policies) + ') AND task_id IS NOT NULL', tuple(policies))
        eligible = set()
        for row in assignments:
            item = json.loads(row['payload'])
            if item['scope'] in scopes and (item['kind'] in ('offline', 'fixture')
                    or row['policy'] == self.c['id'] and item['kind'] in self.c.get('native_profiles', {})):
                eligible.add(row['task_id'])
        target = git(repo,'rev-parse',self.c['reuse_ref']).decode().strip()
        ancestors = set(git(repo,'rev-list',target).decode().splitlines())
        interrupted = set()
        if self.d.db.execute("SELECT 1 FROM sqlite_master WHERE name='integration'").fetchone():
            interrupted = {row[0] for row in self.d.db.execute(
                    "SELECT task_id FROM integration WHERE id GLOB 'archive_*' AND stage='merging'").fetchall()}
        from integrate import archive_closures
        closed = archive_closures(repo, target)
        candidates = []
        for r in snapshot['ready_receipts']:
            task = r['task_id']
            if (r['common'] != common or not r['verified_delivery'] or r['proof_kind'] != 'git_scope'
                    or task not in eligible or r['final_commit'] in ancestors and task not in interrupted):
                continue
            if task in closed and task not in interrupted:
                if closed[task] != (r['task_commit'], r['final_commit']):
                    self.archives.append({'task_id':task,'stage':'held','issue':'Inspect project closure pins'})
                continue
            candidates.append(r)
        return candidates

    def archive_ready(self, candidates, cases):
        from integrate import Integration
        by_source = {c['source_task']:c for c in cases if c['stage']=='complete'}
        repo = self.c['repository']
        ready = [r for r in candidates if r['purpose']=='planning' or r['task_id'] in by_source]
        if not ready or not self.activity(repo):
            return
        # Keep planning churn off a shared checkout. For reviewed deliveries
        # the pinned archive checks unrelated regular files under its own lock.
        target = identity(repo)
        dirty = bool(target['status'])
        tracked = dirty and bool(git(repo,'status','--porcelain','--untracked-files=no'))
        integration = Integration(self.d)
        for r in ready:
            task = r['task_id']
            case = by_source.get(task)
            if case and (case.get('effective_assessment')!='routine' or case.get('disagreement')):
                continue
            pin = dirty and not tracked and r['purpose']=='delivery' and case and self.c.get('managed_worktrees')
            if dirty and not pin:
                self.archives.append({'task_id':task,'stage':'held','purpose':r['purpose'],
                                      'issue':'Archive target has local changes'})
                continue
            try:
                result = integration.archive(task,repo,self.c['reuse_ref'],case,planning=r['purpose']=='planning',
                                             expected_target=target['head'] if pin else None)
                self.archives.append({'task_id':task,'stage':result['stage']})
            except (DispatchError,OSError,ValueError,KeyError,TypeError) as error:
                self.archives.append({'task_id':task,'stage':'held','issue':str(error)[:240]})

    def archive_preflight(self, candidates):
        from integrate import archive_record
        ready = []
        for r in candidates:
            key = (r['task_id'],r['base'],r['task_commit'],r['final_commit'],r['purpose'])
            if key not in self.archive_checks:
                try:
                    archive_record(self.c['repository'],*key[:-1],key[-1]=='planning')
                    self.archive_checks[key] = None
                except (DispatchError,ValueError,KeyError,AttributeError,TypeError) as error:
                    self.archive_checks[key] = str(error)[:240]
            issue = self.archive_checks[key]
            if issue:
                self.archives.append({'task_id':r['task_id'],'stage':'held','issue':issue})
            else:
                ready.append(r)
        return ready

    def tick_shadow(self, snapshot, at):
        from shadow import Shadow, policy as shadow_policy
        shadow = Shadow(self.d, shadow_policy(self.c['shadow_policy']))
        if self.c.get('recover_shadow_reads') and not self.admission_gate(at):
            require(all(shadow.c[k] == self.c[k] for k in ('connection','database','model','repository')),
                    'Review recovery binding mismatch')
            shadow.recover_reads = True
        cases = shadow.collect()
        archives = self.archive_preflight(self.archive_candidates(snapshot))
        self.archive_ready(archives,cases)
        count = self.d.db.execute("SELECT count(*) FROM queued WHERE state IN ('pending','active') AND json_extract(spec,'$.purpose')='shadow_review'").fetchone()[0]
        self.shadow_pending = count > 0
        if count < self.c.get('shadow_backlog', 2) and not self.admission_gate(at):
            cases = {c['source_task'] for c in shadow.cases()}
            cases.update(r['task_id'].removeprefix('shadow-error-') for r in self.d.db.execute(
                "SELECT task_id FROM autonomy_seen WHERE policy=? AND task_id LIKE 'shadow-error-%'", (self.c['id'],)))
            scopes = self.c.get('shadow_scopes')
            eligible = None if scopes is None else {
                r['task_id'] for r in self.d.db.execute(
                    "SELECT task_id,payload FROM autonomy_item WHERE policy=?", (self.c['id'],))
                if json.loads(r['payload'])['scope'] in scopes}
            candidates = self.c.get('shadow_seeds', []) + (
                [r['task_id'] for r in archives if r['purpose']=='delivery'] if self.c.get('archive_scopes') else
                [r['task_id'] for r in snapshot['ready_receipts'] if r.get('purpose','delivery')=='delivery'
                 and r['task_id'].startswith('auto-') and (eligible is None or r['task_id'] in eligible)])
            for task in candidates:
                if task not in cases:
                    try:
                        historical = self.c.get('shadow_references', {}).get(task)
                        case = shadow.capture(task, target=historical.get('target') if historical else self.c.get('reuse_ref',self.c['base']),
                                              kind='cold_replay' if task in self.c.get('shadow_seeds', []) else 'forward')
                        self.shadow_pending |= case['stage'] == 'queued'
                        if historical and not case.get('reference'):
                            shadow.reference(case['id'],case['input_hash'],historical['assessment'],
                                             'Retrospective reference from preserved prior review, not a fresh judgment: '+historical['evidence'])
                    except QueueBusy:
                        raise  # No capture was admitted under the contested lock.
                    except (DispatchError, OSError, ValueError) as error:
                        self.d.db.execute('INSERT OR IGNORE INTO autonomy_seen VALUES (?,?,?,?)',
                            (self.c['id'], 'shadow-error-' + task, self.c['base'], encoded({'error':str(error)[:300]})))
                    break

    def admission_gate(self, at):
        until = self.c.get('until')
        if until is not None and at >= timestamp(until):
            return 'outside_window'
        return self.batch.gate(self.c['pool'], at)

    def ready_to_prepare(self, row):
        """Keep conditional work in intake until it needs a worker."""
        if row['state'] != 'pending' or row['task_id'] is not None:
            return True  # Never rebind a prepared session.
        try:
            item = json.loads(row['payload'])
            wait = self.batch.dependencies.intake_wait(item['dependencies'])
        except (DispatchError, OSError, ValueError, KeyError, TypeError) as error:
            wait = 'prerequisite inspection: ' + str(error)[:250]
        if wait and json.loads(row['detail']).get('wait') != wait:
            self.save(row['key'], 'pending', {'wait':wait})
        return not wait

    def offline_permissions(self):
        """Refuse only unassigned host build reads in our running managed delivery.

        One rejection can resolve the whole outstanding group. Never answer
        a mixed group, grant access, or resend a cached permission request.
        """
        if not self.c.get('managed_worktrees'):
            return []
        rows = self.d.db.execute("""SELECT t.id,t.registry,t.session_id,q.spec,t.cursor FROM task t
            JOIN queued q ON q.task_id=t.id JOIN autonomy_item a ON a.task_id=t.id
            WHERE a.policy=? AND a.state='queued' AND q.state='active' AND t.state='running'
            AND json_extract(a.payload,'$.kind') IN ('fixture','offline')
            AND coalesce(json_extract(q.spec,'$.purpose'),'delivery')='delivery'
            AND t.delivered=1 AND t.terminal IS NULL AND t.hazard IS NULL AND t.issue IS NULL
            AND t.run_start=t.delivery_run""",(self.c['id'],)).fetchall()
        results = []
        builds = Path(self.d.path).parent / 'builds'
        def outside(request):
            paths = request.get('resources')
            return (request.get('sessionID') == sid and request.get('action') == 'read'
                    and request.get('source',{}).get('type') == 'tool'
                    and re.fullmatch(r'per_[A-Za-z0-9_-]+',request.get('id',''))
                    and isinstance(paths,list) and paths and all(
                        isinstance(p,str) and builds in Path(p).parents and '..' not in Path(p).parts
                        and not Path(p).is_relative_to(reg['worktree']) for p in paths))
        for task,raw,sid,spec,cursor in rows:
            reg = json.loads(raw)
            if (reg != json.loads(spec)['registration'] or reg['session_id']!=sid
                    or reg['connection']!=self.c['connection'] or reg['model']!=self.c['model']
                    or not re.fullmatch(r'ses_[A-Za-z0-9_-]+',sid)):
                continue
            try:
                client = self.d.client_factory(reg['connection'])
                route = '/api/session/'+sid+'/permission'
                requests = client.json('GET',route)['data']
                if not requests:
                    continue
                status = 'pending'
                if (isinstance(requests,list) and all(outside(r) for r in requests)
                        and client.tail(sid)==cursor and not self.admission_gate(datetime.now(timezone.utc))):
                    client.json('POST',route+'/'+requests[0]['id']+'/reply', {
                        'decision':'reject',
                        'message':'Host builds are outside this offline assignment. Use the pinned Git inputs '
                                  'and neutral fixtures only. Report any missing observation.'})
                    status = 'rejected_host_read'
                results.append(dict(task=task,status=status,count=len(requests)))
            except (DispatchError,OSError,ValueError,TypeError,KeyError,AttributeError,http.client.HTTPException):
                results.append(dict(task=task,status='inspection_failed'))
        return results

    def settle_obsolete_creations(self):
        """Under writer.lock, retire only superseded, never enrolled planning intents."""
        if not self.c.get('managed_worktrees'):
            return
        db = self.d.db
        rows = db.execute("""SELECT a.* FROM autonomy_item a WHERE a.policy=?
            AND a.source='planner' AND a.state='creating_session'
            AND EXISTS (SELECT 1 FROM autonomy_item b WHERE b.policy=a.policy
                AND b.source='planner' AND b.state='completed' AND b.rowid>a.rowid
                AND b.updated>a.updated AND b.task_id IS NOT NULL)""", (self.c['id'],)).fetchall()
        for row in rows:
            key = row['key']
            suffix = digest([self.c['id'], key])[:24]
            task, sid = 'auto-'+suffix, 'ses_auto'+suffix
            root = str(Path(self.c['root'])/task)
            try:
                detail = json.loads(row['detail'])
                if (row['task_id'] != task or detail.get('session_id') != sid
                        or detail.get('new_worktree') != root
                        or json.loads(row['payload'])['kind'] != 'offline'):
                    continue
                client = self.d.client_factory(self.c['connection'])
                info = client.json('GET', '/api/session/'+sid)['data']
                if (info['id'] != sid or info['location']['directory'] != root
                        or not self.activity(root) or not client.idle(sid) or client.tail(sid) != 0):
                    continue
                with self.batch.lock(), self.d.atomic():
                    if (db.execute("""SELECT 1 FROM registry WHERE name=? OR json_extract(snapshot,'$.session_id')=?
                                      OR json_extract(snapshot,'$.worktree')=?""", (task,sid,root)).fetchone()
                            or db.execute('SELECT 1 FROM queued WHERE task_id=?',(task,)).fetchone()
                            or db.execute('SELECT 1 FROM task WHERE id=? OR worktree=?',(task,root)).fetchone()
                            or db.execute('SELECT 1 FROM unit WHERE task_id=?',(task,)).fetchone()
                            or db.execute('SELECT 1 FROM autonomy_item WHERE instr(payload,?)',(task,)).fetchone()
                            or row != db.execute('SELECT * FROM autonomy_item WHERE policy=? AND key=?',
                                                 (self.c['id'],key)).fetchone()):
                        continue
                    self.save(key, 'superseded', {
                        'reason':'Newer plan completed. Idle session with empty log, no enrollment or task. Preserve without replay.',
                        'creation_updated':row['updated']})
            except (DispatchError, QueueBusy, OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
                continue  # Uncertain ownership keeps the original intent.

    def settle_empty_planners(self):
        # A lost planner can otherwise reserve inference and veto all later plans.
        # Keep the original key, checkout and session. Never replay the submission.
        rows = self.d.db.execute("""SELECT a.key,t.* FROM autonomy_item a
            JOIN queued q ON q.task_id=a.task_id JOIN task t ON t.id=a.task_id
            WHERE a.policy=? AND a.source='planner' AND a.state='queued'
            AND q.state='active' AND t.state='uncertain'""",(self.c['id'],)).fetchall()
        for row in rows:
            if not empty_attempt(row) or not stopped_without_terminal(self.d.db,row):
                continue
            try:
                receipt = self.batch.defer_idle(row['id'],'Empty, settled planning submission',
                                                empty_purpose='planning')
            except QueueBusy:
                raise
            except DispatchError:
                continue  # Possible activity or effects keep the reservation.
            self.save(row['key'],'held',{'inference_deferral':receipt})

    def _tick(self):
        at = datetime.now(timezone.utc)
        self.settle_obsolete_creations()
        self.settle_empty_planners()
        snapshot = report(self.d.path, include_outcomes=False)
        self.consume(snapshot)
        for value in self.c.get('seeds', []):
            try: self.add(value, 'operator-policy')
            except DispatchError as error:
                if 'already names a different' in str(error): raise
                self.seed_issues.append({'key':value['key'],'issue':str(error)[:300]})
        if self.c.get('shadow_policy'):
            try:
                self.tick_shadow(snapshot, at)
            except (DispatchError, OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
                self.shadow_issue = str(error)[:300]
        pool = self.batch.pool(self.c['pool'])
        gate = self.admission_gate(at)
        if gate:
            return {'state':'outside_window', 'admission_gate':gate}
        def pending_deliveries():
            return [t for t in snapshot['tasks'] if t['queue_state']=='pending'
                    and t['task_pool']==pool['name'] and t.get('purpose')=='delivery'
                    and all(edge['state']=='satisfied' for edge in self.batch.dependencies.states(t['task_id']))]
        pending = pending_deliveries()
        if len(pending) >= self.c['backlog']: return {'state':'backlog_ready'}
        rows = self.d.db.execute("SELECT * FROM autonomy_item WHERE policy=? AND state IN ('pending','enqueue_wait') "
                                 "ORDER BY state='enqueue_wait' DESC,source='planner',rowid", (self.c['id'],)).fetchall()
        if self.c.get('managed_worktrees'):
            rows = [row for row in rows if self.ready_to_prepare(row)]
        if not rows and pending:
            return {'state':'backlog_ready'}
        if not rows and self.task_budget_reached():
            return {'state':'task_budget_reached'}
        if not rows and self.d.db.execute("SELECT 1 FROM autonomy_item a JOIN queued q ON q.task_id=a.task_id WHERE a.policy=? AND a.source='planner' AND q.state IN ('pending','active','continuing')",(self.c['id'],)).fetchone():
            return {'state':'awaiting_proposals'}
        if not rows:
            seed_only = set(self.c.get('operator_seed_scopes', []))
            planning_scopes = [scope for scope in self.c['scopes'] if scope not in seed_only]
            if not planning_scopes:
                return {'state':'planning_requires_operator_seed'}
            native_scopes = set(self.c.get('native_scopes', []))
            planning_scope = min(planning_scopes, key=lambda scope: scope in native_scopes)
            key, planning_refs = self.planning_key(snapshot)
            if not self.d.db.execute('SELECT 1 FROM autonomy_item WHERE policy=? AND key=?', (self.c['id'],key)).fetchone():
                self.add({'key':key,'scope':planning_scope,'kind':'offline',
                          'objective':'PLANNING ONLY: inspect the pinned roadmap and completed task records. Propose independent implementation, ordinary release-engineering, and qualification follow-ups. Advance into an applicable standing native recipe when its exact input and integrated prerequisite are available and host-only work is complete. Read existing evidence first; do not reopen closed gates, repeat reports, launch discovery or create work merely to fill capacity. Return an empty tasks list and precise reason if no useful unblocked work remains.',
                          'references':planning_refs,'dependencies':[]}, 'planner')
                rows=self.d.db.execute("SELECT * FROM autonomy_item WHERE policy=? AND key=?", (self.c['id'],key)).fetchall()
        for row in rows[:max(0,self.c['backlog']-len(pending))]:
            task='auto-'+digest([self.c['id'],row['key']])[:24]
            detail={}
            try:
                item=json.loads(row['payload'])
                prompt=self.prompt(item,task,row['source'])
                if row['state']=='enqueue_wait':
                    detail=json.loads(row['detail'])
                    name=detail['enqueue_registry']
                    saved=self.d.db.execute('SELECT snapshot FROM registry WHERE name=?',(name,)).fetchone()
                    require(saved and digest(json.loads(saved[0]))==detail['enqueue_registration_hash']
                            and row['task_id']==task,'Prepared queue registration changed')
                    reg=json.loads(saved[0])
                    client=self.d.client_factory(reg['connection'])
                    local=self.d.check_binding(reg,client)
                    self.d.check_lease(local)
                    require(local['head']==reg['head'] and not local['status'] and self.activity(reg['worktree'])
                            and client.idle(reg['session_id']),'Prepared queue worker advanced')
                    client.viewed_suffix(reg['session_id'],reg['cursor'],allow_usage=True)
                else:
                    worker=self.worker(snapshot, item, task)
                    if worker:
                        name,reg=worker
                        self.save(row['key'],'approving',{'registry':name, **({'worker_sync':self.worker_sync} if self.worker_sync else {})},task)
                        self.d.approve(name,reg['session_id'],reg['worktree'],reg['connection'])
                        reg=json.loads(self.d.db.execute('SELECT snapshot FROM registry WHERE name=?',(name,)).fetchone()[0])
                    else:
                        if self.c.get('reuse_only'):
                            self.save(row['key'], 'pending', {'wait':'approved_worktree_unavailable'})
                            break  # Preserve intake; integration/sync can make an existing worker eligible.
                        if self.c.get('managed_worktrees') and (
                                self.batch.availability(pool['name'], at) or
                                len(pending) >= pool['capacity']-pool['external'] or not self.checkout_fits()):
                            self.save(row['key'], 'pending', {'wait':'checkout_resource_or_admission'})
                            break
                        name,reg,detail=self.new_worker(row['key'],task,item)
                learning={**self.c['learning'],'model':self.c['model']}
                directory = 'integration/'+task+'/'
                paths = ([directory+'README.md', directory+'followups.json']
                         if row['source']=='planner' else [directory])
                detail.update(enqueue_registry=name,enqueue_registration_hash=digest(reg),enqueue_worktree=reg['worktree'])
                self.save(row['key'],'enqueueing',detail,task)
                try:
                    self.batch.enqueue(task,name,prompt,paths,learning,item['dependencies'],
                                       purpose='planning' if row['source']=='planner' else 'delivery')
                except QueueBusy:
                    self.save(row['key'],'enqueue_wait',{'wait':'ledger_writer_busy'},task)
                    raise
                self.save(row['key'],'queued',{**detail,'wait':None},task)
                snapshot=report(self.d.path, include_outcomes=False)
                pending = pending_deliveries()
            except QueueBusy:
                raise
            except (DispatchError,OSError,ValueError,KeyError,TypeError,subprocess.CalledProcessError) as error:
                current = self.d.db.execute('SELECT state FROM autonomy_item WHERE policy=? AND key=?',
                                            (self.c['id'], row['key'])).fetchone()[0]
                if current == 'pending':
                    self.save(row['key'], 'pending', {'wait':str(error)[:300]})
                    break
                self.save(row['key'],'held',{**detail,'error':str(error)[:500]},task)
        states=dict(self.d.db.execute('SELECT state,count(*) FROM autonomy_item WHERE policy=? GROUP BY state',(self.c['id'],)))
        result = {'state':'observing','items':states,'authority':'No release or prerequisite approval'}
        if states.get('pending'):
            result['pending_intake'] = [{'key':row['key'], 'wait':json.loads(row['detail']).get('wait')}
                                        for row in self.d.db.execute(
                                            "SELECT key,detail FROM autonomy_item WHERE policy=? AND state='pending'", (self.c['id'],))]
        return result
