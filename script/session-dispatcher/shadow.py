#!/usr/bin/env python3
"""Advisory calibration on the existing queue; never grants review or merge approval."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile

import review_recovery
from batch import Batch, QueueBusy, empty_attempt, stopped_without_terminal, timestamp
from datetime import datetime, timezone
from dispatch import Dispatcher, DispatchError, digest, git, require
from operations import report, review_ready
from review import RISKS
from runner import read_json, validate_directory, write_json


def policy(path):
    p = Path(path).resolve(strict=True)
    require(not p.stat().st_mode & 0o077, 'Shadow policy must be private')
    c = read_json(p)
    count = c['max_cases']
    require(c.get('version') == 1 and (count is None and c.get('continuous') or
            type(count) is int and 1 <= count <= (10000 if c.get('continuous') else 10))
            and type(c['max_disagreements']) is int and 1 <= c['max_disagreements'] <= 3, 'Bounded shadow trial required')
    require(type(c.get('continuous', False)) is bool, 'Explicit continuous flag required')
    if c.get('continuous') and c.get('until') is not None:
        require(timestamp(c['until']).tzinfo is not None, 'Invalid advisory review deadline')
    root = Path(c['root']).resolve(strict=True)
    validate_directory(c['database'], root)
    require(not root.stat().st_mode & 0o077 and not root.is_relative_to(Path(c['repository']).resolve()),
            'Keep shadow receipts private and outside the project')
    return c


def review_clues(directory, pins, task_id):
    """Point to claims worth comparing. Never infer a missing test or a verdict."""
    yield 'Navigation clues only. Check material claims against the actual inputs. A mention alone is not an objection.'
    available = {PurePosixPath(p).name for p in pins if p.startswith('evidence/')}
    prefix = 'evidence/integration/'+task_id+'/'
    for name in sorted(pins):
        if name != 'patches/learning.diff' and not (
                name.startswith('evidence/') and name.endswith('/README.md')):
            continue
        data = (directory/name).read_bytes()
        if len(data) > 256*1024:
            continue
        examples, exits = {}, []
        for number, line in enumerate(data.splitlines(),1):
            if name == 'patches/learning.diff' and not line.startswith(b'+'):
                continue
            for match in re.finditer(rb'`(?:[\w.-]+/)*([\w.-]+\.(?:py|pl|pm|sh))`',line):
                script = match[1].decode()
                if script not in available and len(examples)<6:
                    examples.setdefault(script,number)
            if name == prefix+'README.md' and re.search(rb'\bexit(?:ed)?\s+[*`]*-?\d',line,re.I):
                exits.append(number)
        if examples:
            yield 'Script names without a matching evidence basename in '+json.dumps(name)+' (first line per name) '+json.dumps(examples)
        if exits:
            yield 'Compare reported exits in README.md lines '+str(exits[:40])+' with results and receipts. Check retries separately.'


def review_map(repo, receipt, original, pins, directory):
    """Navigation only. Preserve the full contract, diffs, file origins and independent evidence."""
    header, marker, raw = original.partition('\nOperator-policy-bound task data:\n')
    context = None
    if marker:
        try:
            context = json.loads(raw)
        except ValueError:
            pass
    if isinstance(context, dict) and context.get('task') == receipt['task_id']:
        # Skip live queue snapshots and unrelated backlog, never change the original assignment.
        keep = ('task','scope','scope_authorization','objective','recipe','references','dependencies')
        header += '\n'+json.dumps({k:context[k] for k in keep if k in context}, indent=2)
    else:
        header = original
    lines = ['Frozen assignment (see input.json for full context)', header]
    duplicates = {}
    learning = set(git(repo, 'diff', '--name-only', '--no-renames', '-z', receipt['task_commit'],
                       receipt['final_commit']).decode().split('\0')[:-1])
    for phase, base, tip in [('task',receipt['base'],receipt['task_commit']),
                             ('learning',receipt['task_commit'],receipt['final_commit'])]:
        lines.append('Phase '+phase+' (status, evidence path, size, lines, equal content if present)')
        names = git(repo, 'diff', '--name-status', '--no-renames', '-z', base, tip).decode().split('\0')[:-1]
        for status, path in zip(names[::2], names[1::2]):
            row = status+'\t'+json.dumps(path, ensure_ascii=False)[1:-1]
            name = 'evidence/'+path
            if phase == 'task' and path in learning:
                row += '\tchanged again in learning, inspect both diffs'
            elif name in pins and status != 'D':
                data = (directory/name).read_bytes()
                row += f'\t{len(data)} bytes\t{len(data.splitlines())} lines'
                prior = duplicates.setdefault(pins[name], path)
                if prior != path:
                    row += '\tsame bytes as '+json.dumps(prior)
            lines.append(row)
    lines.extend(review_clues(directory, pins, receipt['task_id']))
    data = ('\n'.join(lines)+'\n').encode()
    if len(data) <= 128*1024:
        return data


def assessment(v):
    require(isinstance(v, dict) and set(v) == {'assessment', 'issues', 'escalation'}
            and v['assessment'] in ('routine', 'needs_escalation', 'blocked')
            and isinstance(v['issues'], list) and all(isinstance(x, str) for x in v['issues'])
            and isinstance(v['escalation'], list) and all(isinstance(x, str) and x in RISKS for x in v['escalation']),
            'Invalid advisory result')
    return v


def evidence_blob(repo, commit, path):
    spec = commit + ':' + path
    result = subprocess.run(['git', '-C', repo, 'cat-file', 'blob', spec], capture_output=True)
    if result.returncode == 0:
        return result.stdout, False
    kind = subprocess.run(['git', '-C', repo, 'cat-file', '-t', spec], capture_output=True)
    return None, kind.stdout == b'tree\n'


def same_reference(repo, base, origin, path):
    # Compare object IDs without reading an unbounded earlier version.
    def oid(commit):
        result = subprocess.run(['git', '--no-replace-objects', '-C', repo, 'rev-parse',
                                 '--verify', '--quiet', commit+':'+path], capture_output=True)
        return result.stdout.strip() if result.returncode == 0 else None
    original = oid(origin)
    return bool(original and original == oid(base))


def predecessor_trees(repo, edges, references):
    """Complete names for directly referenced delivery trees, never workspace scratch."""
    for edge in edges:
        task = edge.get('task', '')
        if edge.get('when') != 'verified' or not re.fullmatch(r'auto-[0-9a-f]{24}',task):
            continue
        folder = 'integration/'+task+'/'
        tips = {origin for path, origin in references.items() if path.startswith(folder)}
        if len(tips)!=1:
            continue
        tip, = tips
        if not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?',tip):
            continue
        raw = git(repo, '--no-replace-objects', 'ls-tree', '-r', '-z', '--name-only', tip, '--', folder)
        if raw:
            names = [name.decode('utf-8','surrogateescape') for name in raw.split(b'\0')[:-1]]
            yield task, json.dumps(dict(commit=tip, directory=folder, files=names), indent=2).encode()


def pinned_dependencies(repo, receipt, raw, references):
    """One hop from a delivery receipt. Never read arbitrary paths or newer target bytes."""
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError):
        return
    if not isinstance(record,dict) or record.get('task',receipt['task_id']) != receipt['task_id']:
        return
    pins = record.get('pins',record.get('files'))
    if not isinstance(pins,list) or len(pins)>128:
        return
    siblings = {PurePosixPath(p).parent for p in references}
    seen = set()
    for pin in pins:
        if not isinstance(pin,dict):
            continue
        path, origin, size, expected = (pin.get(k) for k in ('path','commit','bytes','sha256'))
        if (not isinstance(path,str) or len(path)>300 or path in references or path in seen
                or not re.fullmatch(r'integration/(?:[A-Za-z0-9_-]+/)+[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?:py|pm|json|md|txt|log|exit)',path)
                or not (PurePosixPath(path).parent in siblings or re.match(r'integration/auto-[0-9a-f]{24}/',path))
                or not isinstance(origin,str) or not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?',origin)
                or type(size) is not int or not 0 <= size <= 8*1024*1024
                or not isinstance(expected,str) or not re.fullmatch('[a-f0-9]{64}',expected)):
            continue
        seen.add(path)
        # Compare modes and identities before reading. Only expose bytes already
        # present on the verified submission, even when the receipt cites an older tip.
        args = ['git','--no-replace-objects','-C',str(repo)]
        def read(*parts):
            out = subprocess.run([*args,*parts],capture_output=True)
            return out.stdout if out.returncode==0 else None
        entry = read('ls-tree',receipt['final_commit'],'--',path)
        blob = None
        if (entry and entry.startswith((b'100644 blob ',b'100755 blob '))
                and entry==read('ls-tree',origin,'--',path)):
            oid = entry.split()[2].decode()
            if read('cat-file','-s',oid)==f'{size}\n'.encode():
                data = read('cat-file','blob',oid)
                if data is not None and len(data)==size and hashlib.sha256(data).hexdigest()==expected:
                    blob=data
        yield path,origin,blob


class ShadowBusy(QueueBusy):
    """Shadow lock unavailable; its protected operation has not started."""
    pass


class Shadow:
    def __init__(self, dispatcher, config):
        self.d, self.c, self.root = dispatcher, config, Path(config['root'])
        self.batch = Batch(dispatcher)
        self.recover_reads = False

    def cases(self):
        return [read_json(p) for p in sorted(self.root.glob('case-*.json'))]

    def save(self, case):
        write_json(self.root / ('case-' + case['id'] + '.json'), case)
        return case

    @contextmanager
    def lock(self):
        fd = os.open(self.root/'writer.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'r+') as handle:
            require(not os.fstat(handle.fileno()).st_mode & 0o077,'Shadow writer lock must be private')
            try: fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError: raise ShadowBusy('Another shadow writer owns the trial') from None
            yield

    def capture(self, task_id, *, target=None, kind='forward'):
        with self.lock(): return self._capture(task_id,target=target,kind=kind)

    def recover_oversize(self, task_id, policy_id):
        """One new preparation identity, only before any session-create intent."""
        with self.lock():
            return self._capture(task_id, recovery=policy_id)

    def _capture(self, task_id, *, target=None, kind='forward', recovery=None):
        require(kind in ('forward', 'cold_replay'), 'Unknown shadow mode')
        receipt = next((r for r in report(self.c['database'], include_outcomes=False)['ready_receipts'] if r['task_id'] == task_id), None)
        require(receipt and receipt.get('purpose') not in ('shadow_review','planning') and receipt['verified_delivery']
                and receipt['proof_kind'] == 'git_scope', 'Verified delivery required; never shadow a shadow')
        require(receipt['common'] == git(self.c['repository'],'rev-parse','--path-format=absolute','--git-common-dir').decode().strip(),
                'Shadow receipt belongs to another project')
        case_id = digest(([self.c['campaign']] if self.c.get('campaign') else []) + [task_id, receipt['final_commit']])[:24]
        existing = next((x for x in self.cases() if x['id'] == case_id), None)
        previous = None
        if recovery is not None:
            row = self.d.db.execute("SELECT detail FROM autonomy_seen WHERE policy=? AND task_id=?",
                                    (recovery, 'shadow-error-' + task_id)).fetchone()
            require(row and json.loads(row[0]).get('error') in (
                'Oversized archive member', 'Narrow oversized evidence; never truncate it'),
                'Require an exact oversized preparation failure')
            require(existing and existing['stage']=='preparing' and existing['kind']=='forward'
                    and existing['source_task']==task_id and existing['source_commit']==receipt['final_commit']
                    and existing['shadow_task']=='shadow-'+case_id and 'base' not in existing
                    and 'input_hash' not in existing and 'reference' not in existing
                    and Path(existing['directory'])==self.root/case_id
                    and (self.root/case_id).is_dir() and not (self.root/case_id).is_symlink()
                    and not any(os.path.lexists(self.root/case_id/f) for f in ('.git','input.json'))
                    and not self.d.db.execute("SELECT 1 FROM queued WHERE task_id=?", (existing['shadow_task'],)).fetchone()
                    and not self.d.db.execute("SELECT 1 FROM registry WHERE name=?", (existing['shadow_task'],)).fetchone()
                    and not self.d.db.execute("SELECT 1 FROM task WHERE id=?", (existing['shadow_task'],)).fetchone(),
                    'Prior preparation is not provably before session creation')
            previous, target = case_id, existing['target_commit']
            case_id = digest([previous, 'direct-inputs-v1'])[:24]
            existing = next((x for x in self.cases() if x['id']==case_id), None)
        if existing:
            return existing  # An existing attempt, including an uncertain POST, is never replayed.
        require(self.c['max_cases'] is None or len(self.cases()) < self.c['max_cases'], 'Shadow case budget reached')
        if self.c.get('continuous'):
            at = datetime.now(timezone.utc)
            if self.c.get('until') is not None:
                require(at < timestamp(self.c['until']), 'Shadow window closed')
            else:
                pool = self.batch.matching_pool(self.c['connection'], self.c['model']['providerID'])
                require(not self.batch.gate(pool, at), 'Shadow pool admission closed')
        require(self.c.get('continuous') or sum(bool(x.get('disagreement')) for x in self.cases()) < self.c['max_disagreements'], 'Shadow disagreement stop reached')
        repo = self.c['repository']
        target = git(repo, 'rev-parse', '--verify', (target or self.c['target_ref']) + '^{commit}').decode().strip()
        sid, task = 'ses_shadow' + case_id, 'shadow-' + case_id
        directory = self.root / case_id
        case = {'id':case_id, 'source_task':task_id, 'source_commit':receipt['final_commit'], 'target_commit':target,
                'kind':kind, 'session_id':sid, 'shadow_task':task, 'directory':str(directory),
                'stage':'preparing', 'advisory_only':True}
        if previous:
            case['prior_preparation'] = previous
        self.save(case)  # Durable intent BEFORE local preparation and the one native session-create POST.
        directory.mkdir(mode=0o700)
        total, pins, exported, origins = 0, {}, set(), {}
        def put(name, data):
            nonlocal total
            rel = PurePosixPath(name)
            require(not rel.is_absolute() and '..' not in rel.parts, 'Unsafe frozen evidence path')
            total += len(data)
            require(total <= 32*1024*1024 and len(data) <= 8*1024*1024, 'Narrow oversized evidence; never truncate it')
            p = directory / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            pins[name] = hashlib.sha256(data).hexdigest()
        paths = git(repo, 'diff', '--name-only', '-z', receipt['base'], receipt['final_commit']).decode().split('\0')[:-1]
        for phase, base, tip in [('task',receipt['base'],receipt['task_commit']), ('learning',receipt['task_commit'],receipt['final_commit'])]:
            put('patches/'+phase+'.diff', git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--no-renames', base, tip))
        references = {}
        if self.d.db.execute("SELECT 1 FROM sqlite_master WHERE name='autonomy_item'").fetchone():
            origin_row = self.d.db.execute('SELECT detail FROM autonomy_item WHERE task_id=?', (task_id,)).fetchone()
            if origin_row:
                references = json.loads(origin_row['detail']).get('reference_origins', {})
        pending = [(p,0) for p in dict.fromkeys([*paths, *references])]
        missing = []
        while pending:
            path, depth = pending.pop(0)
            if path in exported: continue
            origin = receipt['final_commit'] if path in paths else references.get(path, receipt['final_commit'])
            require(re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', origin), 'Invalid frozen input origin')
            blob, directory_link = evidence_blob(repo, origin, path)
            if blob is None and not directory_link and path not in paths and path not in references:
                # Dependency records can be integrated after the task base without
                # being copied into the author's reserved worktree. Freeze the
                # pre-decision target copy and identify its different provenance.
                origin = target
                blob, directory_link = evidence_blob(repo, origin, path)
            if directory_link:
                # Git's tree listing is not file evidence and can collide with a child blob.
                continue
            if blob is None:
                missing.append(path); continue
            exported.add(path)
            origins[path] = origin
            put('evidence/'+path,blob)
            # A linked project index can point to every archived build ever
            # recorded. Freeze all direct inputs, but follow links only from
            # the submitted delivery. Recovery keeps direct inputs only.
            if path.endswith('.md') and depth < 1 and path in paths and not previous:
                for link in re.findall(r'\]\(([^)#]+)(?:#[^)]*)?\)', blob.decode(errors='replace')):
                    if ':' in link or link.startswith('/'): continue
                    parts = list(PurePosixPath(path).parent.parts)
                    for part in PurePosixPath(link).parts:
                        if part == '..':
                            if parts: parts.pop()
                        elif part != '.': parts.append(part)
                    pending.append(('/'.join(parts),depth+1))
            if path.endswith('.tar.gz'):
                with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
                    for m in archive:
                        if m.isfile():
                            require(m.size <= 8*1024*1024, 'Oversized archive member')
                            put('raw/'+digest(path)[:12]+'/'+m.name.removeprefix('./'),archive.extractfile(m).read())
        # Both delivery conventions use the same path/commit/bytes/sha256
        # records. Read only one, preferring the canonical receipt even
        # if malformed. Keep the same bounded one-hop verification.
        receipt_path = next((p for name in ('durable-external-pins.json','external-pins.json')
                             if (p := 'integration/'+task_id+'/'+name) in paths), None)
        dependencies, unavailable = {}, []
        if not previous and receipt_path in exported:
            raw = (directory/'evidence'/receipt_path).read_bytes()
            for path, origin, blob in pinned_dependencies(repo,receipt,raw,references):
                if blob is None:
                    unavailable.append(path)
                elif path not in exported:
                    put('evidence/'+path,blob)
                    origins[path] = dependencies[path] = origin
                    exported.add(path)
        for name in ['AGENTS.md','PLAN.md','HANDOVER.md']:
            r = subprocess.run(['git','-C',repo,'show',target+':'+name],capture_output=True)
            if r.returncode == 0: put('target/'+name,r.stdout)
        put('AGENTS.md',b'Advisory shadow repository. Inspect only frozen local inputs.\nWrite result.json and review.md, then run python3 finish.py.\nNo network, containers, historical command execution or live author state.\nNo acceptance authority. Dispatcher owns separate learning.\n')
        put('finish.py',Path(__file__).with_name('shadow_finish.py').read_bytes())
        queued = self.d.db.execute('SELECT spec FROM queued WHERE task_id=?',(task_id,)).fetchone()
        assignment = json.loads(queued[0]) if queued else {}
        if not previous:
            for parent, listing in predecessor_trees(repo, assignment.get('dependencies',[]), references):
                put('predecessors/'+parent+'.json', listing)
        body = {'receipt':receipt,'target_commit':target,'kind':kind,'shadow_task':task,'risks':list(RISKS),'files':pins,
                'file_origins':origins,'original_assignment':assignment.get('text'),
                'declared_dependencies':assignment.get('dependencies',[]),
                'missing_reference_paths':sorted(set(missing)), 'scope':'Integrating this unit as a record is distinct from release approval.',
                'limits':'Bounded frozen reference closure; state missing context. Reference judgment is excluded.'}
        # Intake context precedes submission. Record the later status of this
        # exact unit separately without exposing session or connection data.
        status = self.d.db.execute("""SELECT q.state AS queue_state, t.state AS task_state, u.stage,
                (q.issue IS NOT NULL OR t.issue IS NOT NULL OR t.hazard IS NOT NULL) AS has_issue
                FROM queued q JOIN task t ON q.task_id=t.id JOIN unit u ON u.task_id=t.id
                WHERE t.id=? AND json_extract(u.detail,'$.final_commit')=?""",
                (task_id, receipt['final_commit'])).fetchone()
        if status:
            body['submission_at_capture'] = dict(status)
        body['reference_blobs_identical_at_task_base'] = sorted(
            path for path, origin in references.items()
            if origins.get(path) == origin and path not in paths
            and same_reference(repo, receipt['base'], origin, path))
        body['link_scope'] = 'direct inputs only' if previous else 'one hop from submitted files only'
        if dependencies or unavailable:
            body['verified_dependency_origins'] = dependencies
            body['unverified_dependency_paths'] = unavailable
        if previous:
            body['prior_preparation'] = previous
        index = review_map(repo,receipt,assignment.get('text',''),pins,directory)
        if index and total+len(index) <= 32*1024*1024:
            put('review-map.txt',index)
        write_json(directory/'input.json',body)
        case['input_hash'] = digest(body)
        subprocess.run(['git','init','-q','-b','shadow-'+case_id,str(directory)],check=True,capture_output=True)
        with (directory/'.git/config').open('a') as f:
            f.write('\n[user]\n name = Dispatcher Shadow\n email = shadow@localhost.invalid\n[commit]\n gpgsign = false\n[core]\n hooksPath = /dev/null\n')
        subprocess.run(['git','-C',str(directory),'add','--all'],check=True)
        subprocess.run(['git','-C',str(directory),'commit','-q','-m','Frozen shadow inputs'],check=True)
        case.update(stage='creating_session',base=git(directory,'rev-parse','HEAD').decode().strip())
        self.save(case)
        permissions = review_recovery.PERMISSIONS
        client = self.d.client_factory(self.c['connection'])
        session = client.json('POST','/api/session',{'id':sid,'title':'Shadow: '+task_id,'agent':'build',
            'location':{'directory':str(directory)},'model':self.c['model'],'permissions':permissions})['data']
        require(session['id']==sid and not session.get('fork') and not session.get('parentID'), 'Fresh independent reviewer required')
        case['stage']='approving';self.save(case)
        self.d.approve(task,sid,directory,self.c['connection'])
        prompt = Path(__file__).with_name('templates').joinpath('shadow.txt').read_text()
        case.update(stage='enqueueing',template_hash=digest(prompt));self.save(case)
        self.batch.enqueue(task,task,prompt,['result.json','review.md'],self.c['learning'],purpose='shadow_review')
        case['stage']='queued'
        return self.save(case)

    def reference(self, case_id, input_hash, verdict, evidence):
        with self.lock(): return self._reference(case_id,input_hash,verdict,evidence)

    def _reference(self, case_id, input_hash, verdict, evidence):
        case = next((x for x in self.cases() if x['id']==case_id),None)
        require(case and case['input_hash']==input_hash, 'Reference must match exact frozen inputs')
        require(verdict in ('routine','needs_escalation','blocked') and evidence.strip() and len(evidence.encode())<=65536,
                'Explicit bounded reference decision/evidence required')
        ref = {'input_hash':input_hash,'assessment':verdict,'evidence':evidence,'actor_thread':os.environ.get('CODEX_THREAD_ID'),
               'target_at_decision':git(self.c['repository'],'rev-parse',self.c['target_ref']).decode().strip()}
        require(not case.get('reference') or case['reference']==ref, 'Reference is immutable')
        case['reference']=ref
        return self.save(case)

    def collect(self):
        with self.lock(): return self._collect()

    def _collect(self):
        for case in self.cases():
            task_id = case['shadow_task']
            row = self.d.db.execute('SELECT state FROM queued WHERE task_id=?',(task_id,)).fetchone()
            if case['stage'] in ('complete','needs_review') or not row:
                continue
            state = row[0]
            if self.recover_reads and state in ('active','blocked'):
                try:
                    review_recovery.recover(self,case,state)
                except QueueBusy:
                    raise
                except (DispatchError, OSError, KeyError, TypeError, ValueError, http.client.HTTPException):
                    # An unconfirmed interrupt must never be retried.
                    if case.get('read_recovery'):
                        case['read_recovery']['state'] = 'held'
                        self.save(case)
            if state == 'active':
                task = self.d.db.execute('SELECT * FROM task WHERE id=?',(task_id,)).fetchone()
                if empty_attempt(task) and stopped_without_terminal(self.d.db,task):
                    try:
                        self.batch.defer_idle(task_id,'Empty, settled advisory review submission',empty_purpose='shadow_review')
                        state = 'deferred'
                    except QueueBusy:
                        raise
                    except DispatchError:
                        continue  # The checkout or session may still acquire effects.
            if state == 'deferred':
                case.update(stage='needs_review',error='Deferred advisory attempt has no completed result')
                self.save(case)
            if state != 'ready':
                continue
            unit = self.d.db.execute('SELECT detail FROM unit WHERE task_id=?',(case['shadow_task'],)).fetchone()
            task = self.d.task(case['shadow_task']);proof = json.loads(task['verification']);tip = proof['commit']
            try:
                value = assessment(json.loads(git(case['directory'],'show',tip+':result.json')))
                require(digest(json.loads(git(case['directory'],'show',proof['base']+':input.json')))==case['input_hash'], 'Input drift')
            except (DispatchError, ValueError, KeyError, TypeError) as error:
                case.update(stage='needs_review',error=str(error)[:500])
                self.save(case)
                continue  # An invalid advisory result never stops unrelated delivery/refill.
            case.update(stage='complete',result=value,result_commit=tip,learning=json.loads(unit[0]).get('learning'),
                        model=json.loads(task['registry'])['model'])
            inconsistent = value['assessment'] == 'routine' and bool(value['issues'] or value['escalation'])
            case['effective_assessment'] = 'needs_escalation' if inconsistent else value['assessment']
            if case.get('reference'):
                case['disagreement']=value['assessment']!=case['reference']['assessment']
                case['comparison']='classification agreement only; not correctness or acceptance'
            self.save(case)
        return self.cases()


def cycle(path):
    c = policy(path);d = Dispatcher(c['database'])
    try:
        s = Shadow(d,c);s.collect()
        if (c['max_cases'] is None or len(s.cases())<c['max_cases']) and (c.get('continuous') or sum(bool(x.get('disagreement')) for x in s.cases())<c['max_disagreements']):
            for unit in review_ready(c['database'],c['repository'],c['target_ref'])['units']:
                if unit['state']=='awaiting_review' and unit.get('purpose') != 'planning' and not any(x['source_task']==unit['task_id'] for x in s.cases()):
                    s.capture(unit['task_id']);break
        return s.cases()
    finally:d.close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--policy',required=True);p.add_argument('command',choices=['capture','reference','status','cycle'])
    p.add_argument('--task');p.add_argument('--target');p.add_argument('--cold-replay',action='store_true')
    p.add_argument('--case');p.add_argument('--input-hash');p.add_argument('--assessment',choices=['routine','needs_escalation','blocked'])
    p.add_argument('--evidence-file');a=p.parse_args()
    try:
        c=policy(a.policy)
        if a.command=='cycle':v=cycle(a.policy)
        else:
            d=Dispatcher(c['database'])
            try:
                s=Shadow(d,c)
                if a.command=='capture':v=s.capture(a.task,target=a.target,kind='cold_replay' if a.cold_replay else 'forward')
                elif a.command=='reference':v=s.reference(a.case,a.input_hash,a.assessment,Path(a.evidence_file).read_text())
                else:v=s.collect()
            finally:d.close()
        print(json.dumps(v,indent=2));return 0
    except (DispatchError,OSError,ValueError,KeyError,TypeError,subprocess.CalledProcessError,tarfile.TarError) as e:
        print('shadow: '+str(e),file=__import__('sys').stderr);return 1


if __name__=='__main__':raise SystemExit(main())
