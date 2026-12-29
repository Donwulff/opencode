#!/usr/bin/env python3
"""Freeze task+learning, reuse one structured review, and integrate only approved results."""
import argparse
import fcntl
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

from dispatch import Dispatcher, DispatchError, digest, encoded, git, identity, now, require
from lifecycle import Lifecycle
import review


def pinned_identity(repo):
    """For an explicitly pinned coordinator target, preserve unrelated ordinary files."""
    target = identity(repo)
    require(not git(repo, 'status', '--porcelain', '--untracked-files=no'), 'Archive target has tracked changes')
    saved = {}
    for raw in git(repo, 'ls-files', '--others', '--exclude-standard', '-z').split(b'\0')[:-1]:
        path = Path(repo)/os.fsdecode(raw)
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode), 'Require regular untracked files')
        # Never inspect file contents or follow symlinks. The archive adds a new
        # directory, and any existing path at that destination is a conflict.
        saved[raw] = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return dict(target, preserved=saved)


def archive_closures(repo, target):
    """Project dispositions at this exact target can only withhold archival."""
    path = 'integration/closed-without-adoption.tsv'
    if not git(repo, 'ls-tree', target, '--', path):
        return {}
    pins = {}
    for line in git(repo, 'cat-file', 'blob', target+':'+path).decode().splitlines():
        task, *tips = line.split('\t')
        valid = len(tips) == 2 and all(re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', h) for h in tips)
        pins[task] = tuple(tips) if valid and task not in pins else None
    return pins


def archive_record(repo, task_id, base, task_tip, final_tip, planning):
    """Validate a new task-local evidence directory and its frozen bytes."""
    require(re.fullmatch(r'[A-Za-z0-9_-]{1,80}',task_id), 'Invalid evidence task ID')
    directory = 'integration/'+task_id
    paths = git(repo,'diff','--no-renames','--name-only','-z',base,task_tip).decode().split('\0')[:-1]
    require(paths and all(p.startswith(directory+'/') for p in paths), 'Delivery edits shared paths')
    learning = git(repo,'diff','--no-renames','--name-only','-z',task_tip,final_tip).decode().split('\0')[:-1]
    require(set(learning)<= {'AGENTS.md'}, 'Learning edits other paths')
    files = {}
    for record in git(repo,'ls-tree','-r','-z',task_tip,'--',directory).split(b'\0')[:-1]:
        entry, path = record.split(b'\t',1)
        mode, kind, oid = entry.split()
        require(mode in (b'100644',b'100755') and kind==b'blob','Non-regular evidence file')
        files[path.decode().removeprefix(directory+'/')] = oid.decode()
    require(set(paths)=={directory+'/'+p for p in files}, 'Evidence directory is incomplete or inherited')
    require('README.md' in files or (not planning and {'review.md','results.json'} <= files.keys()),
            'Missing delivery summary')
    if planning:
        require(set(files)=={'README.md','followups.json'}, 'Unexpected planning outputs')
        require(isinstance(json.loads(git(repo,'cat-file','blob',files['followups.json'])).get('tasks'),list),
                'Invalid planning record')
        return directory, files
    require('artifact-sha256.json' in files,'Evidence has no byte manifest')
    pins = json.loads(git(repo,'cat-file','blob',files['artifact-sha256.json']))
    require(isinstance(pins,dict),'Invalid evidence manifest')
    if 'pins' in pins:
        require(set(pins)=={'task','written_last','pins'} and pins['task']==task_id
                and pins['written_last'] is True, 'Invalid pins manifest envelope')
        pins = pins['pins']
    for key in ('files','record_files','artifacts','sha256'):
        if key in pins:
            pins = pins[key]
            break
    require(isinstance(pins,dict),'Invalid evidence manifest members')
    seen = set()
    for name,value in pins.items():
        member = name.removeprefix(directory+'/')
        pin = value.get('sha256') if isinstance(value,dict) else value
        require(member in files and member not in seen and isinstance(pin,str) and re.fullmatch('[0-9a-f]{64}',pin),
                'Invalid or duplicate evidence manifest member')
        blob = git(repo,'cat-file','blob',files[member])
        require(hashlib.sha256(blob).hexdigest()==pin, 'Evidence manifest hash mismatch for '+member)
        if isinstance(value,dict) and 'bytes' in value:
            require(type(value['bytes']) is int and len(blob)==value['bytes'],'Evidence manifest byte count mismatch')
        seen.add(member)
    require(seen==set(files)-{'artifact-sha256.json'}, 'Evidence manifest does not cover every retained file')
    return directory, files


def archive_tree(target, head, directory, source, *, closures=()):
    """Build the tree before reserving a merge. No ref or real index is changed."""
    with tempfile.TemporaryDirectory(prefix='dispatcher-archive-', dir=target['git_dir']) as scratch:
        def index(*args):
            try:
                result = subprocess.run(['git','-C',target['worktree'],*args],capture_output=True,
                                        env={**os.environ,'GIT_INDEX_FILE':str(Path(scratch)/'index')},timeout=120)
            except subprocess.TimeoutExpired as error:
                raise DispatchError('Evidence archive '+args[0]+' timed out') from error
            require(result.returncode==0, 'Evidence archive '+args[0]+' failed: '+
                    result.stderr.decode(errors='replace').strip()[:160])
            return result.stdout.decode().strip()
        index('read-tree',head)
        index('read-tree','--prefix='+directory+'/',source+':'+directory)
        if closures:
            # Append only coordinator-verified pins to an existing regular register.
            path = 'integration/closed-without-adoption.tsv'
            repo = target['worktree']
            require(git(repo,'ls-tree',head,'--',path).startswith(b'100644 blob '),
                    'Missing regular project closure register')
            prior = git(repo, 'cat-file', 'blob', head+':'+path)
            require(not prior or prior.endswith(b'\n'), 'Invalid project closure register ending')
            data = prior + ''.join('\t'.join(row)+'\n' for row in closures).encode()
            oid = subprocess.run(['git','-C',repo,'hash-object','-w','--stdin'],input=data,
                                 capture_output=True,check=True).stdout.decode().strip()
            index('update-index','--cacheinfo','100644',oid,path)
        return index('write-tree')


class Integration:
    def __init__(self, dispatcher, *, initialize=True):
        self.d = dispatcher
        self.life = Lifecycle(dispatcher)
        if not initialize:
            require(self.d.db.execute("SELECT 1 FROM sqlite_master WHERE name='integration'").fetchone(),
                    'No integration enrollments; status does not enable this extension')
            return
        with self.lock(), self.d.atomic():
            self.d.db.execute("""CREATE TABLE IF NOT EXISTS integration (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES task(id), request TEXT NOT NULL,
                worktree TEXT NOT NULL, branch_key TEXT NOT NULL, target TEXT NOT NULL,
                stage TEXT NOT NULL, snapshot TEXT, approval TEXT, receipt TEXT,
                created TEXT NOT NULL, updated TEXT NOT NULL)""")
            for name, field in [('unit','task_id'),('source','worktree'),('branch','branch_key')]:
                self.d.db.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS integration_{name} ON integration({field}) WHERE stage NOT IN ('merged','deferred')")
            self.d.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS integration_target ON integration(target) WHERE stage IN ('approved','merging','uncertain')")
            self.d.db.execute(f"PRAGMA user_version={max(5, self.d.db.execute('PRAGMA user_version').fetchone()[0])}")

    @contextmanager
    def lock(self):
        with self.d.path.open('rb') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise DispatchError('Another lifecycle/integration writer holds the ledger') from None
            yield

    def item(self, integration_id):
        row = self.d.db.execute('SELECT * FROM integration WHERE id=?',(integration_id,)).fetchone()
        require(row is not None,'Unknown integration ID')
        item = dict(row)
        for key in ('request','snapshot','approval','receipt'):
            item[key] = json.loads(item[key]) if item[key] else None
        return item

    def save(self, integration_id, stage, **fields):
        fields = {key:encoded(value) for key,value in fields.items()}
        fields.update(stage=stage, updated=now())
        self.d.db.execute('UPDATE integration SET '+','.join(key+'=?' for key in fields)+' WHERE id=?',(*fields.values(),integration_id))
        return self.item(integration_id)

    def enroll(self, task_id, target, model, risks, evidence):
        require(model and set(risks)<=set(review.RISKS),'Explicit review model and known risks required')
        require(len(evidence.encode())<=65536,'Narrow the reviewed evidence summary')
        task = self.d.task(task_id)
        self.life.unit(task_id)  # Only already-enrolled task/learning units; never adopt an unmanaged session.
        registration = json.loads(task['registry'])
        target = identity(target)
        require(not target['status'] and target['common']==registration['common']
                and target['worktree']!=task['worktree'] and target['branch']!=registration['branch'],
                'Need a clean independent target worktree/branch in the same repository')
        request = {'target':{key:target[key] for key in ('worktree','common','git_dir','branch')},
                   'target_head_at_enrollment':target['head'],
                   'model':model,'risks':sorted(set(risks)),'evidence':evidence}
        integration_id = 'integration_' + digest([task_id,request])[:32]
        with self.lock(), self.d.atomic():
            if self.d.db.execute('SELECT 1 FROM integration WHERE id=?',(integration_id,)).fetchone():
                return self.status(integration_id)
            self.target_available(target, task)
            self.d.db.execute("INSERT INTO integration VALUES (?,?,?,?,?,?,'waiting_task',NULL,NULL,NULL,?,?)",
                (integration_id,task_id,encoded(request),task['worktree'],task['branch_key'],target['worktree'],now(),now()))
        return self.status(integration_id)

    def fresh(self, item):
        unit = self.life.result(item['task_id'])
        source = identity(item['worktree'])
        target = identity(item['target'])
        require(not target['status'] and all(target[key]==value for key,value in item['request']['target'].items()),
                'Target identity/branch/status drift')
        self.target_available(target, self.d.task(item['task_id']))
        for local in (source, target):
            require(not any((Path(local['git_dir']) / name).exists() for name in
                    ('MERGE_HEAD','CHERRY_PICK_HEAD','REVERT_HEAD','rebase-merge','rebase-apply','sequencer')),
                    'An unfinished Git operation requires manual reconciliation')
        return unit,source,target

    def target_available(self, target, task):
        self.d.check_lease(target, task['id'])
        require(not self.d.db.execute("""SELECT 1 FROM task WHERE worktree=?
            AND state NOT IN ('verified','accounted')""", (target['worktree'],)).fetchone(),
            'An unfinished assignment owns the target worktree')
        client = self.d.client_factory(json.loads(task['registry'])['connection'])
        for sid in client.json('GET', '/api/session/active')['data']:
            info = client.json('GET', f'/api/session/{sid}')['data']
            require(str(Path(info['location']['directory']).resolve()) != target['worktree'],
                    'An active native session owns the target worktree')
        for row in self.d.db.execute('SELECT snapshot FROM registry'):
            registered = json.loads(row['snapshot'])
            if registered['worktree'] == target['worktree']:
                require(self.d.client_factory(registered['connection']).idle(registered['session_id']),
                        'Target session has active or pending work')

    def freeze(self, item):
        unit,source,target = self.fresh(item)
        request = item['request']
        require(subprocess.run(['git','-C',target['worktree'],'merge-base','--is-ancestor',
                unit['task']['verification']['base'],target['head']],capture_output=True).returncode==0,
                'Target does not contain the approved task base')
        # merge-tree leaves refs/index/worktree untouched, but may create Git objects.
        # Do not invoke arbitrary configured merge drivers during a preflight.
        custom = subprocess.run(['git','-C',target['worktree'],'config','--get-regexp',r'^merge\..*\.driver$'],capture_output=True)
        require(custom.returncode==1,'Custom merge drivers require separate integration review')
        merged = subprocess.run(['git','-C',target['worktree'],'merge-tree','--write-tree','--name-only',
                                 target['head'],source['head']],capture_output=True,text=True)
        require(merged.returncode==0,'Merge conflict or failed preflight; preserve both branches for review')
        tree = merged.stdout.splitlines()[0]
        require(len(tree) in (40,64) and all(c in '0123456789abcdef' for c in tree),'Invalid merge-tree result')
        context = {'target_head': target['head'], 'target_branch': target['branch'], 'merge_tree': tree,
                   'target_diff_since_task_base': git(target['worktree'], 'diff', '--no-ext-diff', '--no-textconv',
                       '--no-renames', unit['task']['verification']['base'], target['head']).decode(),
                   'proposed_target_diff': git(target['worktree'], 'diff', '--no-ext-diff', '--no-textconv',
                       '--no-renames', target['head'], tree).decode()}
        planned = review.plan(self.d,item['task_id'],request['model'],request['risks'],request['evidence'], integration=context)
        snapshot = {'unit_hash':planned['unit_hash'],'review':planned,'context':context,
                    'source':source,'target':target,'tree':tree}
        return self.save(item['id'],'await_review',snapshot=snapshot)

    def checked(self, item):
        unit,source,target = self.fresh(item)
        expected = item['snapshot']
        planned = review.plan(self.d,item['task_id'],item['request']['model'],item['request']['risks'],
                              item['request']['evidence'], integration=expected['context'])
        require(planned['unit_hash']==expected['unit_hash'] and source==expected['source'] and target==expected['target'],
                'Source unit or target advanced; defer and prepare a fresh integration plan')
        return unit,source,target

    def reviewed(self, item):
        if not self.d.db.execute("SELECT 1 FROM sqlite_master WHERE name='review'").fetchone():return None
        row = self.d.db.execute('SELECT * FROM review WHERE task_id=? ORDER BY attempt DESC LIMIT 1',(item['id'],)).fetchone()
        if not row:return None
        record = json.loads(row['result'])
        plan, expected = record['plan'], item['snapshot']['review']
        require(all(plan.get(key)==expected.get(key) for key in ('unit_hash','evidence_hash','integration_hash','template_hash','model'))
                and set(plan['risk_flags'])>=set(expected['risk_flags']), 'Saved review concerns different evidence or unit')
        return {**dict(row),'result':record}

    def decision(self, item):
        saved = self.reviewed(item)
        if not saved:return None
        require(saved['state'] in ('reviewed','reviewed_with_risks'),'Review is incomplete, uncertain or requires escalation')
        verdict = saved['result']['assessment']
        require(verdict['assessment']=='routine' and not verdict['issues'] and not verdict['escalation'],
                'Substantive review issues cannot be overridden by merge approval')
        return saved

    def advance(self, integration_id, *, gpu_available=False, run_review=False):
        paid = None
        with self.lock():
            item = self.item(integration_id)
            if item['stage'] in ('merged','deferred','blocked','uncertain'):return self.status(integration_id)
            if item['stage']=='merging':
                return self.public(self.save(integration_id,'uncertain',receipt={'issue':'Interrupted Git merge; reconcile actual history/effects, never retry'}))
            if item['stage']=='waiting_task':
                unit = self.life.advance_locked(item['task_id'],gpu_available)
                if unit['stage']=='needs_review':return self.public(self.save(integration_id,'blocked',receipt={'issue':'Task/learning requires review'}))
                if unit['stage']!='ready':return self.status(integration_id)
                try:item=self.freeze(item)
                except DispatchError as error:return self.public(self.save(integration_id,'blocked',receipt={'issue':str(error)}))
            self.checked(item)
            if item['stage']=='await_review':
                saved=self.reviewed(item)
                if saved is None and run_review:paid=item['snapshot']['review']
                elif saved:
                    try:
                        self.decision(item)
                        self.save(integration_id,'await_approval')
                    except DispatchError:
                        return {**self.status(integration_id),'action':'review/escalation required; no automatic retry',
                                'review_hold': True}
            elif item['stage']=='approved':
                return self.apply_locked(item)
        # SQLite review intent is persisted by the existing once-only runner.
        # Never hold the lifecycle file lock while waiting on paid inference.
        if paid is not None:
            review.run(self.d,integration_id,paid)
            return self.advance(integration_id)  # Reconcile once; never recurse into another paid run.
        return self.status(integration_id)

    def review(self, integration_id, risks, escalate=False):
        with self.lock():
            item = self.item(integration_id)
            require(item['stage'] in ('await_review','await_approval'), 'Freeze the unit before review')
            self.checked(item)
            request = item['request']
            planned = review.plan(self.d, item['task_id'], request['model'],
                sorted(set(risks) | set(item['snapshot']['review']['risk_flags'])), request['evidence'],
                integration=item['snapshot']['context'])
        return review.run(self.d, integration_id, planned, escalate=escalate)

    def approve(self, integration_id, accepted_risks):
        with self.lock():
            item=self.item(integration_id)
            require(item['stage'] in ('await_review','await_approval','approved'),'Unit is not awaiting merge approval')
            self.checked(item)
            saved=self.decision(item)
            require(saved is not None,'A confirmed structured review is required')
            flags=saved['result']['plan']['risk_flags']
            require(set(accepted_risks)==set(flags),'Acknowledge every reviewed risk explicitly; no risk is waived implicitly')
            approval={'snapshot_hash':digest(item['snapshot']),'review_input_hash':saved['input_hash'],
                      'review_attempt':saved['attempt'],'accepted_risks':sorted(accepted_risks),'approved_at':now()}
            return self.public(self.save(integration_id,'approved',approval=approval))

    def apply_locked(self, item):
        _,source,target=self.checked(item)
        saved=self.decision(item)
        require(saved and item['approval']['review_input_hash']==saved['input_hash']
                and item['approval']['review_attempt']==saved['attempt']
                and item['approval']['snapshot_hash']==digest(item['snapshot']), 'Approval/review changed')
        self.save(item['id'],'merging')  # Before Git/hooks: a lost outcome must never cause another merge.
        command=['git','-C',target['worktree'],'merge','--no-ff','--no-edit','-m',
                 'Merge verified task '+item['task_id']+' and learning\n\nOpenCode-Integration: '+item['id'],source['head']]
        try:
            completed=subprocess.run(command,capture_output=True,timeout=120)
            require(completed.returncode==0,'Git merge/hooks failed; preserve the target for inspection')
            actual=identity(target['worktree'])
            require(not actual['status'] and all(actual[key]==target[key] for key in ('worktree','common','git_dir','branch')),
                    'Target changed during integration')
            parents=git(target['worktree'],'show','-s','--format=%P',actual['head']).decode().split()
            already=actual['head']==target['head']
            require(already or parents==[target['head'],source['head']],'Unexpected integration ancestry')
            require(subprocess.run(['git','-C',target['worktree'],'merge-base','--is-ancestor',source['head'],actual['head']],capture_output=True).returncode==0,
                    'Source commits are not reachable from the integration')
            require(git(target['worktree'],'rev-parse',actual['head']+'^{tree}').decode().strip()==item['snapshot']['tree'],
                    'Actual merged tree differs from preflight')
            receipt={'commit':actual['head'],'target_before':target['head'],'source_tip':source['head'],
                     'tree':item['snapshot']['tree'],'review_input_hash':saved['input_hash'],
                     'task_id':item['task_id'],'already_integrated':already,'verified_at':now()}
            return self.public(self.save(item['id'],'merged',receipt=receipt))
        except (DispatchError,OSError,subprocess.TimeoutExpired) as error:
            return self.public(self.save(item['id'],'uncertain',receipt={'issue':str(error),'automatic_retry':False}))

    def archive_inputs(self, task_id, target_root, target_ref, expected_target=None):
        task = self.d.task(task_id)
        unit = self.life.unit(task_id)
        source = json.loads(task['registry'])
        target = identity(target_root) if expected_target is None else pinned_identity(target_root)
        require(expected_target is None or target['head'] == expected_target, 'Archive target changed after selection')
        require((expected_target is not None or not target['status']) and target['common']==source['common']
                and target['worktree']!=source['worktree'], 'Archive target is not the clean pinned branch')
        require(target['branch']==target_ref, 'Archive target branch changed')
        self.target_available(target, task)
        require(not any((Path(target['git_dir']) / name).exists() for name in
                ('MERGE_HEAD','CHERRY_PICK_HEAD','REVERT_HEAD','rebase-merge','rebase-apply','sequencer')),
                'An unfinished Git operation requires reconciliation')
        require(task['state']=='verified' and unit['stage']=='ready',
                'Archive requires verified task and accounted learning')
        proof = json.loads(task['verification'])
        tip = unit['detail']['final_commit']
        require(proof['kind']=='git_scope' and proof['base']==source['head']
                and tip==(unit['detail'].get('learning_commit') or proof['commit'])
                and all(re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', value)
                        for value in (proof['base'], proof['commit'], tip))
                and git(target_root, 'rev-parse', proof['commit']+'^{tree}').decode().strip()==proof['tree'],
                'Frozen archive receipt disagrees with Git')
        for older, newer in ((proof['base'], proof['commit']), (proof['commit'], tip)):
            require(subprocess.run(['git','-C',target_root,'merge-base','--is-ancestor',older,newer],
                    capture_output=True).returncode==0, 'Frozen archive receipt ancestry disagrees')
        iid = 'archive_'+digest([task_id,tip,target['branch']])[:32]
        return task, target, proof, tip, iid

    def archive(self, task_id, target_root, target_ref, case=None, *, planning=False, expected_target=None, closure=None):
        """Archive an approved evidence record. Never accept a release prerequisite."""
        with self.lock():
            inspect = identity if expected_target is None else pinned_identity
            task, target, proof, tip, iid = self.archive_inputs(task_id,target_root,target_ref,expected_target)
            previous = self.d.db.execute('SELECT stage FROM integration WHERE id=?',(iid,)).fetchone()
            if previous:
                item = self.item(iid)
                if item['stage']=='merging':
                    saved = item['snapshot']
                    commit = saved.get('commit')
                    if commit and subprocess.run(['git','-C',target_root,'merge-base','--is-ancestor',
                                                 commit,target['head']],capture_output=True).returncode==0:
                        require(git(target_root,'show','-s','--format=%T %P',commit).decode().split()
                                == [saved['tree'],saved['target'],saved['source']], 'Archived commit differs from intent')
                        return self.public(self.save(iid,'merged',receipt=self.archive_receipt(task_id,saved)))
                    return self.public(self.save(iid,'uncertain',receipt={'issue':'Interrupted archive; exact effect requires review',
                                                                         'automatic_retry':False}))
                return self.public(item)
            require(not self.d.db.execute("SELECT 1 FROM integration WHERE task_id=? AND stage NOT IN ('merged','deferred')",
                    (task_id,)).fetchone(), 'Existing integration owns this delivery')
            require(not self.d.db.execute("SELECT 1 FROM integration WHERE target=? AND stage IN ('approved','merging','uncertain')",
                    (target['worktree'],)).fetchone(), 'Target has a pending merge or uncertain effect')
            require(subprocess.run(['git','-C',target_root,'merge-base','--is-ancestor',proof['base'],target['head']],
                    capture_output=True).returncode==0,'Archive target lacks the frozen base')
            if subprocess.run(['git','-C',target_root,'merge-base','--is-ancestor',tip,target['head']],
                              capture_output=True).returncode==0:
                return {'stage':'already_integrated'}
            # Recheck after scheduling under the integration lock. An interrupted
            # attempt above must still reconcile its actual effects.
            closed = archive_closures(target_root, target['head'])
            if task_id in closed:
                require(closed[task_id] == (proof['commit'], tip), 'Inspect project closure pins')
                raise DispatchError('Delivery closed without adoption')
            review_pin = None
            if not planning:
                require(case and case['stage']=='complete' and case['source_task']==task_id
                        and case['source_commit']==tip and case.get('effective_assessment')=='routine'
                        and case['result']=={'assessment':'routine','issues':[],'escalation':[]}
                        and not case.get('disagreement'), 'An independent clean review of this receipt is required')
                review_pin = {key:case[key] for key in ('id','input_hash','result_commit','target_commit')}
                require(subprocess.run(['git','-C',target_root,'merge-base','--is-ancestor',case['target_commit'],target['head']],
                        capture_output=True).returncode==0,'Review target is not in current target history')
            directory, files = archive_record(target_root,task_id,proof['base'],proof['commit'],tip,planning)
            require(not os.path.lexists(Path(target_root)/directory)
                    and not git(target_root,'ls-tree',target['head'],'--',directory), 'Evidence path already exists')
            closures = () if closure is None else (closure,) if len(closure) == 3 else closure
            require((closure is None or 1 <= len(closures) <= 2) and all(isinstance(row, (tuple,list)) and len(row)==3
                    and all(isinstance(v,str) for v in row) for row in closures)
                    and len({row[0] for row in closures}) == len(closures), 'Invalid replacement chain')
            if self.d.db.execute("SELECT 1 FROM sqlite_master WHERE name='autonomy_item'").fetchone():
                # Walk newest to oldest. A direct archive or a partial disposition
                # must never settle only half of a disputed correction.
                chain = [task_id, *(row[0] for row in closures)]
                for index, member in enumerate(chain):
                    repair = self.d.db.execute("""SELECT key FROM autonomy_item WHERE task_id=?
                        AND key GLOB 'local-repair-*'""", (member,)).fetchone()
                    if repair or len(closures)==2 and index < 2:
                        require(repair and index < len(closures) and repair[0]=='local-repair-'+chain[index+1],
                                'Local repair requires an exact coordinator disposition')
            elif len(closures)==2:
                raise DispatchError('Missing repair chain')
            if len(closures)==2:
                require('original-resolution.json' in files, 'Missing original disposition')
                require(self.d.db.execute("""SELECT 1 FROM queue_dependency WHERE task_id=?
                        AND prerequisite_id=? AND requirement='verified'""",
                        (closures[0][0],closures[1][0])).fetchone(), 'Changed predecessor chain')
            for parent, original, final in closures:
                require(expected_target and not planning and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', parent)
                        and parent != task_id and parent not in closed and 'resolution.json' in files
                        and all(re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', h) for h in (original,final)),
                        'Invalid closure for replacement archive')
                prior = self.life.unit(parent)
                require(prior['stage']=='ready' and self.d.task(parent)['state']=='verified'
                        and prior['detail']['task_commit']==original and prior['detail']['final_commit']==final
                        and not prior['detail'].get('coordinator_disposition')
                        and subprocess.run(['git','-C',target_root,'merge-base','--is-ancestor',final,
                                            expected_target],capture_output=True).returncode==1,
                        'Original delivery changed or already settled')
                require(self.d.db.execute("""SELECT 1 FROM queue_dependency WHERE task_id=?
                        AND prerequisite_id=? AND requirement='verified'""",(task_id,parent)).fetchone()
                        and not self.d.db.execute("""SELECT 1 FROM queue_dependency d JOIN queued q
                        ON d.task_id=q.task_id WHERE d.prerequisite_id=? AND q.state='pending'""",
                        (parent,)).fetchone(), 'Replacement parent or consumer changed')
            tree = archive_tree(target,target['head'],directory,proof['commit'],closures=closures)
            snapshot = {'source':tip,'target':target['head'],'directory':directory,
                        'files':files,'review':review_pin,'purpose':'evidence_archive'}
            if closure is not None:
                snapshot['closed_without_adoption'] = closure
            self.d.db.execute("INSERT INTO integration VALUES (?,?,?,?,?,?,'merging',?,NULL,NULL,?,?)",
                    (iid,task_id,encoded({'kind':'evidence_archive'}),task['worktree'],task['branch_key'],
                     target['worktree'],encoded(snapshot),now(),now()))
            try:
                commit=git(target_root,'commit-tree',tree,'-p',target['head'],'-p',tip,'-m',
                           'Archive verified delivery '+task_id+'\n\nOpenCode-Integration: '+iid).decode().strip()
                snapshot.update(commit=commit,tree=tree)
                self.save(iid,'merging',snapshot=snapshot)
                require(inspect(target_root)==target and not os.path.lexists(Path(target_root)/directory),
                        'Archive target changed before integration')
                completed=subprocess.run(['git','-C',target_root,'merge','--ff-only',commit],capture_output=True,timeout=120)
                require(completed.returncode==0 and inspect(target_root)=={**target,'head':commit},
                        'Archive fast-forward did not finish at the verified merge commit')
                return self.public(self.save(iid,'merged',receipt=self.archive_receipt(task_id,snapshot)))
            except (DispatchError,OSError,subprocess.TimeoutExpired) as error:
                return self.public(self.save(iid,'uncertain',receipt={'issue':str(error),'automatic_retry':False}))

    def archive_receipt(self, task_id, snapshot):
        return {'commit':snapshot['commit'],'source_tip':snapshot['source'],'target_before':snapshot['target'],
                'tree':snapshot['tree'],'task_id':task_id,'verified_at':now(),'review':snapshot['review'],
                'qualification_approved':False}

    def defer_index_failure(self, iid, target_root, target_ref, expected_tree, reason):
        """Reconcile only a legacy scratch-index failure before commit creation."""
        from coordinator import lock
        require(reason.strip(), 'Record a reason for releasing the reservation')
        with lock(self.d.path), self.lock(), self.d.atomic():
            item = self.item(iid)
            saved = item['snapshot']
            require(item['stage']=='uncertain' and item['request']=={'kind':'evidence_archive'}
                    and item['approval'] is None and item['receipt']=={
                        'issue':'Evidence archive index operation failed','automatic_retry':False}
                    and isinstance(saved,dict) and set(saved)=={'purpose','directory','files','source','target','review'}
                    and saved['purpose']=='evidence_archive' and saved['review'],
                    'Only an uncommitted evidence archive index failure can be deferred')
            task, target, proof, tip, key = self.archive_inputs(item['task_id'],target_root,target_ref)
            before = saved['target']
            require(key==iid and tip==saved['source'] and item['target']==target['worktree']
                    and all(item[k]==task[k] for k in ('worktree','branch_key'))
                    and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}',before), 'Archive identity changed')
            for older,newer,code in ((proof['base'],before,0),(before,target['head'],0),(tip,target['head'],1)):
                require(subprocess.run(['git','-C',target_root,'merge-base','--is-ancestor',older,newer],
                        capture_output=True).returncode==code, 'Unexpected archive ancestry')
            directory, files = archive_record(target_root,task['id'],proof['base'],proof['commit'],tip,False)
            require(directory==saved['directory'] and files==saved['files'], 'Archive contents changed')
            require(not os.path.lexists(Path(target_root)/directory)
                    and not git(target_root,'ls-tree',before,'--',directory)
                    and not git(target_root,'log','--full-history','-1','--format=%H',before+'..'+target['head'],'--',directory)
                    and not git(target_root,'log','--all','--fixed-strings','--grep=OpenCode-Integration: '+iid,
                                '-1','--format=%H'), 'Possible archive effect requires review')
            tree = archive_tree(target,before,directory,proof['commit'])
            require(tree==expected_tree, 'Archive replay tree differs from expected tree')
            require(identity(target_root)==target, 'Target changed during reconciliation')
            receipt = {**item['receipt'],'reason':reason,'resolution':'deferred_before_commit',
                       'target_checked':target['head'],'replayed_tree':tree,'qualification_approved':False}
            return self.public(self.save(iid,'deferred',receipt=receipt))

    def defer(self, integration_id, reason):
        require(reason.strip(),'Record a reason for deferring this unit')
        with self.lock():
            item=self.item(integration_id)
            require(item['stage'] not in ('merging','uncertain','merged'),
                    'Do not release an uncertain or completed merge reservation')
            # Holding the same lock proves no gate merge intent was admitted yet.
            # Keep any revoked approval as evidence, rather than deleting its record.
            return self.public(self.save(integration_id,'deferred',receipt={'reason':reason}))

    def public(self, item):
        if item['request'].get('kind')=='evidence_archive':
            snapshot = item['snapshot']
            return {'id':item['id'],'task_id':item['task_id'],'stage':item['stage'],'target':item['target'],
                    'source_tip':snapshot['source'],'review':snapshot['review'],'receipt':item['receipt'],
                    'qualification_approved':False}
        planned=item['snapshot']['review'] if item['snapshot'] else None
        latest = None
        if self.d.db.execute("SELECT 1 FROM sqlite_master WHERE name='review'").fetchone():
            row = self.d.db.execute('SELECT * FROM review WHERE task_id=? ORDER BY attempt DESC LIMIT 1',
                                    (item['id'],)).fetchone()
            if row:
                latest = {key: row[key] for key in ('attempt','state','input_hash')}
                latest['effort'] = json.loads(row['result'])['plan']['effort']
        return {'id':item['id'],'task_id':item['task_id'],'stage':item['stage'],'target':item['target'],
                'source_tip':item['snapshot']['source']['head'] if item['snapshot'] else None,
                'review_effort':planned['effort'] if planned else None,'review_input_hash':planned['input_hash'] if planned else None,
                'latest_review':latest,'receipt':item['receipt'],'approval':item['approval'],
                'human_integration_approval_required':True}

    def status(self, integration_id):
        return self.public(self.item(integration_id))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    enroll = commands.add_parser('enroll')
    enroll.add_argument('task_id')
    enroll.add_argument('--target', required=True)
    enroll.add_argument('--model', default=review.DEFAULT_MODEL)
    enroll.add_argument('--evidence', required=True)
    enroll.add_argument('--risk', choices=sorted(review.RISKS), action='append', default=[])
    recover = commands.add_parser('defer-index-failure')
    recover.add_argument('integration_id')
    for field in ('target','target-ref','expected-tree','reason'):
        recover.add_argument('--'+field, required=True)
    for name in ('status','advance','review','approve','defer','watch'):
        sub = commands.add_parser(name)
        sub.add_argument('integration_id', nargs='+' if name == 'watch' else None)
        if name in ('advance','watch'):
            sub.add_argument('--gpu-available', action='store_true')
            sub.add_argument('--run-review', action='store_true')
        if name == 'approve':
            sub.add_argument('--accept-risk', action='append', choices=sorted(review.RISKS), default=[])
        if name == 'review':
            sub.add_argument('--risk', action='append', choices=sorted(review.RISKS), default=[])
            sub.add_argument('--escalate', action='store_true')
        if name == 'defer':
            sub.add_argument('--reason', required=True)
        if name == 'watch':
            sub.add_argument('--seconds', type=int, default=3600)
            sub.add_argument('--interval', type=int, default=5)
    args = parser.parse_args()
    dispatcher = None
    try:
        dispatcher = Dispatcher(args.db)
        gate = Integration(dispatcher, initialize=args.command not in ('status','defer-index-failure'))
        if args.command == 'enroll':
            result = gate.enroll(args.task_id, args.target, args.model, args.risk, Path(args.evidence).read_text())
        elif args.command == 'approve':
            result = gate.approve(args.integration_id, args.accept_risk)
        elif args.command == 'defer-index-failure':
            result = gate.defer_index_failure(args.integration_id,args.target,args.target_ref,args.expected_tree,args.reason)
        elif args.command == 'defer':
            result = gate.defer(args.integration_id, args.reason)
        elif args.command == 'status':
            result = gate.status(args.integration_id)
        elif args.command == 'review':
            print(json.dumps(gate.review(args.integration_id, args.risk, args.escalate), indent=2))
            return 0
        elif args.command == 'advance':
            result = gate.advance(args.integration_id, gpu_available=args.gpu_available, run_review=args.run_review)
        else:
            require(0 <= args.seconds <= 86400 and 1 <= args.interval <= 60, 'Invalid watch bounds')
            deadline = time.monotonic() + args.seconds
            while True:
                result = [gate.advance(i, gpu_available=args.gpu_available, run_review=args.run_review)
                          for i in args.integration_id]
                print(encoded(result), flush=True)
                if all(i.get('review_hold') or i['stage'] in ('merged','deferred','await_approval','blocked','uncertain')
                       or (i['stage'] == 'await_review' and not args.run_review) for i in result):
                    break
                if time.monotonic() >= deadline:
                    return 2
                time.sleep(min(args.interval, max(0, deadline - time.monotonic())))
            return 0 if all(i['stage'] in ('merged','deferred') for i in result) else 1
        print(json.dumps(result, indent=2))
        return 1 if result['stage'] in ('blocked','uncertain') else 0
    except KeyboardInterrupt:
        print('integration: observer stopped; intents/reservations retained', file=sys.stderr)
        return 130
    except (DispatchError,OSError,ValueError,KeyError,TypeError,sqlite3.Error,subprocess.TimeoutExpired) as error:
        print('integration: ' + str(error), file=sys.stderr)
        return 1
    finally:
        if dispatcher:
            dispatcher.close()


if __name__ == '__main__':
    raise SystemExit(main())
