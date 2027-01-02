"""Disposable local Git/API fixtures only; no real sessions or inference."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from dispatch import DispatchError, digest
from operations import report, review_ready
from shadow import Shadow, assessment
import test_batch
import test_lifecycle
import test_operations


class Client(test_lifecycle.ForkClient):
    def json(self, method, path, payload=None):
        if method == 'POST' and path.endswith('/interrupt'):
            sid = path.split('/')[3]
            self.api.interrupts.append(sid)
            self.api.sessions[sid]['active'] = False
            self.api.append(sid, 'session.step.failed', error=dict(type=getattr(self.api,'stop_error','aborted')))
            self.api.append(sid, 'session.execution.interrupted', reason='user')
            if getattr(self.api,'lose_interrupt',False):
                raise DispatchError('Unconfirmed interrupt')
            return {'interrupted': True}
        if method == 'POST' and path == '/api/session':
            self.api.creates.append(copy.deepcopy(payload))
            sid = self.api.session(Path(payload['location']['directory']),payload['id'])
            self.api.sessions[sid]['info'].update(payload)
            if self.api.lose_create: raise DispatchError('Lost create reply')
            return {'data':copy.deepcopy(self.api.sessions[sid]['info'])}
        return super().json(method,path,payload)


class ShadowTests(unittest.TestCase):
    git = test_batch.BatchTests.git
    approve = test_batch.BatchTests.approve
    commit = test_batch.BatchTests.commit
    tearDown = test_batch.BatchTests.tearDown
    configure = test_batch.BatchTests.configure
    enqueue = test_batch.BatchTests.enqueue
    ready_for_review = test_operations.OperationsTests.ready_for_review
    second_session = test_batch.BatchTests.second_session

    def setUp(self):
        test_batch.BatchTests.setUp(self)
        self.ready_for_review()
        self.api.interrupts=[];self.api.creates=[];self.api.lose_create=False
        self.dispatcher.client_factory=lambda _:Client(self.api)
        self.root_shadow=self.root/'shadows';self.root_shadow.mkdir(mode=0o700)
        self.config={'version':1,'database':str(self.ledger),'root':str(self.root_shadow),'repository':str(self.repo),
                     'target_ref':'target','connection':str(self.api.connection),'model':{'providerID':'fixture','id':'learner'},
                     'learning':self.policy,'max_cases':10,'max_disagreements':3}
        self.shadow=Shadow(self.dispatcher,self.config)

    def capture(self):return self.shadow.capture('doc-1')

    def finish(self, case, verdict='routine', issues=(), escalation=()):
        self.configure(capacity=2)
        self.batch.tick(self.at)
        root=Path(case['directory'])
        (root/'result.json').write_text(json.dumps({'assessment':verdict,'issues':list(issues),'escalation':list(escalation)}))
        (root/'review.md').write_text('Frozen README diff and receipt reviewed. No release claim.\n')
        completed=subprocess.run([sys.executable,'finish.py'],cwd=root,capture_output=True,text=True)
        self.assertEqual(completed.returncode,0,completed.stderr)
        self.api.finish(case['session_id'])
        self.configure(state='paused')
        self.batch.tick(self.at)
        return self.shadow.collect()[0]

    def read_loop(self, count=6):
        from recovery import Recovery
        Recovery(self.dispatcher)
        self.configure(capacity=2)
        case = self.capture()
        self.batch.tick()
        sid = case['session_id']
        self.api.finish(sid, terminal=None)
        self.api.sessions[sid]['active'] = True
        for n in range(count):
            self.read_event(sid, n)
        self.batch.tick()
        return case

    def read_event(self, sid, n, offset=100, name='read'):
        fields = dict(id='call'+str(n), assistantMessageID='msg'+str(n))
        self.api.append(sid,'session.tool.input.started',name=name,**fields)
        self.api.append(sid,'session.tool.called',input={'path':'guide','offset':offset},executed=False,**fields)
        self.api.append(sid,'session.tool.success',content='last line',executed=False,**fields)

    def test_scoped_read_recovery_once_preserves_the_review(self):
        case = self.read_loop()
        self.shadow.collect()
        self.assertNotIn('read_recovery', self.shadow.cases()[0])
        self.shadow.recover_reads = True
        first = self.shadow.collect()[0]
        self.assertEqual(first['read_recovery']['state'], 'interrupted')
        self.batch.tick()
        observer = Shadow(self.dispatcher, self.config)
        observer.recover_reads = True
        resumed = observer.collect()[0]
        self.assertEqual(resumed['read_recovery']['state'], 'prepared')
        self.batch.tick()
        self.assertEqual(self.dispatcher.task(case['shadow_task'])['session_id'], case['session_id'])
        self.assertEqual(self.api.posts[-1][1]['metadata']['continuation_attempt'], 1)
        self.assertEqual(observer.collect()[0]['input_hash'],case['input_hash'])
        self.assertEqual(self.finish(case)['stage'],'complete')
        self.assertEqual(self.api.interrupts, [case['session_id']])

    def test_no_interruption_on_progress_forms_writes_or_drift(self):
        self.shadow.recover_reads = True
        case = self.read_loop(5)
        sid = case['session_id']
        self.shadow.collect()
        self.read_event(sid,5,offset=200)
        self.shadow.collect()
        for i in range(6,11):
            self.read_event(sid,i,offset=200)
        self.api.sessions[sid]['forms'] = ['waiting']
        self.batch.tick()
        self.shadow.collect()
        self.api.sessions[sid]['forms'] = []
        path = Path(case['directory'])/'review.md'
        path.write_text('partial')
        self.shadow.collect()
        path.unlink()
        self.read_event(sid,11,name='edit')
        for i in range(12,18):
            self.read_event(sid,i)
        self.batch.tick()
        self.shadow.collect()
        self.assertFalse(self.api.interrupts)

    def test_lost_interrupt_reply_is_not_permission_to_resume(self):
        self.shadow.recover_reads = True
        self.read_loop()
        self.api.lose_interrupt = True
        self.assertEqual(self.shadow.collect()[0]['read_recovery']['state'], 'held')
        self.batch.tick()
        self.shadow.collect()
        self.assertEqual(len(self.api.interrupts), 1)
        self.assertFalse(self.dispatcher.db.execute("SELECT 1 FROM attempt").fetchone())

    def test_provider_failure_during_interrupt_never_retries(self):
        self.api.stop_error = 'provider.error'
        self.shadow.recover_reads = True
        self.read_loop()
        self.shadow.collect()
        self.batch.tick()
        self.assertEqual(self.shadow.collect()[0]['read_recovery']['state'],'held')
        self.shadow.collect()
        self.assertEqual(len(self.api.interrupts),1)
        self.assertFalse(self.dispatcher.db.execute("SELECT 1 FROM attempt").fetchone())

    def test_changed_checkpoint_after_interruption_stops_recovery(self):
        self.shadow.recover_reads = True
        case = self.read_loop()
        self.shadow.collect()
        self.batch.tick()
        (Path(case['directory'])/'review.md').write_text('unexpected')
        self.assertEqual(self.shadow.collect()[0]['read_recovery']['state'],'held')
        self.assertEqual(len(self.api.interrupts),1)
        self.assertFalse(self.dispatcher.db.execute("SELECT 1 FROM attempt").fetchone())

    def test_map_points_to_unpinned_mentions_and_exits_without_expanding_inputs(self):
        from shadow import review_clues
        files = {'patches/learning.diff': '-removed `old.py`\n+requires `helper.py`',
                 'evidence/integration/example/README.md': 'exited **1**\nretry Exit 0\n`check.py`',
                 'evidence/integration/example/check.py': 'pass',
                 'evidence/old/README.md': 'Uses `other.py`'}
        for name, text in files.items():
            path = self.root/name
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_text(text)
        summary = '\n'.join(review_clues(self.root, files, 'example'))
        self.assertIn('"helper.py": 2',summary)
        self.assertIn('"other.py": 1',summary)
        self.assertNotIn('old.py',summary)
        self.assertNotIn('check.py',summary)
        self.assertIn('[1, 2]',summary)

    def test_review_map_separates_new_files_from_changed_and_unchanged_inputs(self):
        case = self.capture()
        folder = Path(case['directory'])
        index = (folder/'review-map.txt').read_text()
        self.assertIn('M\tREADME.md', index)
        self.assertIn('Change pending to verified.', index)
        self.assertNotIn('target/HANDOVER.md', index)
        self.assertIn('review-map.txt', json.loads((folder/'input.json').read_text())['files'])

    def test_capture_is_fresh_frozen_and_restart_deduplicated(self):
        case=self.capture();body=json.loads((Path(case['directory'])/'input.json').read_text())
        self.assertEqual(digest(body),case['input_hash'])
        self.assertNotEqual(case['session_id'],'ses_fixture')
        self.assertNotIn('parentID',self.api.creates[0]);self.assertNotIn('reference',body)
        self.assertEqual(body['file_origins']['README.md'],body['receipt']['final_commit'])
        self.assertEqual(body['original_assignment'],'Change pending to verified.')
        self.assertEqual(body['submission_at_capture'], dict(
            task_state='verified', queue_state='ready', stage='ready', has_issue=0))
        self.assertEqual(self.api.forks,0)
        self.assertEqual(Shadow(self.dispatcher,self.config).capture('doc-1'),case)
        self.assertEqual(len(self.api.creates),1)
        self.assertEqual(self.git('rev-parse','HEAD'),body['receipt']['final_commit'])

    def test_capture_retains_many_small_delivery_files_within_byte_budget(self):
        self.configure(capacity=1)
        self.approve()
        task = 'small-receipts'
        self.policy['enabled'] = False
        self.batch.enqueue(task, 'worker', 'Record ordinary fixture receipts.',
                           [f'integration/{task}/'], self.policy)
        self.batch.tick(self.at)
        folder = self.repo / 'integration' / task
        folder.mkdir(parents=True)
        for number in range(262):
            (folder / f'{number}.txt').write_text(f'Ordinary fixture {number} passed.\n')
        self.git('add', str(folder))
        self.git('commit', '-m', f'Record fixture receipts\n\nOpenCode-Task: {task}')
        self.api.finish()
        self.configure(state='paused')
        self.batch.tick(self.at)

        case = self.shadow.capture(task)
        body = json.loads((Path(case['directory']) / 'input.json').read_text())
        self.assertEqual(case['stage'], 'queued')
        self.assertEqual(len(body['file_origins']), 262)
        self.assertEqual(len(list((Path(case['directory']) / 'evidence' / 'integration' / task).iterdir())), 262)

    def test_freeze_matching_dependency_receipts_without_trusting_arbitrary_origins(self):
        self.check_dependency_receipt('durable-external-pins.json')

    def test_freeze_matching_short_form_dependency_receipt(self):
        self.check_dependency_receipt('external-pins.json','helper.pm')

    def check_dependency_receipt(self, name, filename='helper.py'):
        import hashlib
        self.configure(capacity=1)
        task = 'pin-review'
        path = 'integration/auto-'+'a'*24+'/tools/'+filename
        source = self.repo/path
        source.parent.mkdir(parents=True)
        source.write_bytes(b'old')
        self.git('add','integration')
        self.git('commit','-m','Dependency')
        origin = self.git('rev-parse','HEAD')
        pin = dict(path=path,commit=origin,bytes=3,sha256=hashlib.sha256(b'old').hexdigest())
        from shadow import pinned_dependencies
        def read(value,tip=origin,refs=()):
            return list(pinned_dependencies(self.repo,dict(task_id=task,final_commit=tip),
                                            json.dumps(dict(pins=[value])),refs))
        self.assertEqual(read(pin),[(path,origin,b'old')])
        self.assertEqual(read(pin,refs=[path]),[])
        for change in (dict(bytes=4),dict(sha256='0'*64),dict(commit='1'*40)):
            self.assertEqual(read(dict(pin,**change))[0][2],None)
        for change in (dict(path='/tmp/private.py'),dict(path='integration/../private.py'),
                       dict(commit='HEAD'),dict(bytes=True),dict(bytes=8*1024*1024+1)):
            self.assertEqual(read(dict(pin,**change)),[])
        self.approve()
        self.policy['enabled'] = False
        self.batch.enqueue(task,'worker','Inspect fixed Git inputs.',[f'integration/{task}/'],self.policy)
        self.batch.tick(self.at)
        folder = self.repo/'integration'/task
        folder.mkdir()
        (folder/name).write_text(json.dumps(dict(files=[pin])))
        self.git('add','integration')
        self.git('commit','-m',f'Dependency receipt\n\nOpenCode-Task: {task}')
        self.api.finish()
        self.configure(state='paused')
        self.batch.tick(self.at)
        root = Path(self.shadow.capture(task)['directory'])
        body = json.loads((root/'input.json').read_text())
        self.assertEqual(body['verified_dependency_origins'],{path:origin})
        self.assertEqual(body['files']['evidence/'+path],pin['sha256'])
        self.assertEqual((root/'evidence'/path).read_bytes(),b'old')
        source.write_bytes(b'new')
        self.git('commit','-am','Changed dependency')
        self.assertIsNone(read(pin,self.git('rev-parse','HEAD'))[0][2])

    def test_only_direct_verified_predecessor_lists_all_frozen_names(self):
        from shadow import predecessor_trees
        task = 'auto-'+'a'*24
        prefix = 'integration/'+task+'/'
        folder = self.repo/prefix
        (folder/'tests').mkdir(parents=True)
        for name in ('README.md','tests/fixture.py'):
            (folder/name).write_text('contents')
        self.git('add','integration')
        self.git('commit','-m','Delivery')
        tip = self.git('rev-parse','HEAD')
        (folder/'scratch').write_text('not frozen')
        refs = {prefix+'README.md':tip}
        edge = dict(task=task,when='verified')
        def trees(edges):
            return dict(predecessor_trees(self.repo,edges,refs))
        self.assertEqual(trees([]),{})
        self.assertEqual(trees([dict(edge,when='integrated')]),{})
        self.assertEqual(json.loads(trees([edge])[task]),dict(commit=tip,directory=prefix,
                         files=[prefix+'README.md',prefix+'tests/fixture.py']))
        refs[prefix+'other'] = '0'*40
        self.assertEqual(trees([edge]),{})

    def test_capture_freezes_declared_input_at_its_origin_commit(self):
        from autonomy import Autonomy
        self.git('checkout','target')
        (self.repo/'dependency.json').write_text('{"version": 1}\n')
        self.git('add','dependency.json')
        self.git('commit','-m','Verified parent output')
        origin = self.git('rev-parse','HEAD')
        (self.repo/'dependency.json').write_text('{"version": 2}\n')
        self.git('commit','-am','Later target input')
        Autonomy(self.dispatcher, {})
        self.dispatcher.db.execute('INSERT INTO autonomy_item VALUES (?,?,?,?,?,?,?,?)',
            ('fixture','frozen-parent','{}','completed','doc-1','operator-policy',
             json.dumps({'reference_origins':{'dependency.json':origin}}),self.until))
        root = Path(self.capture()['directory'])
        body = json.loads((root/'input.json').read_text())
        self.assertEqual(body['file_origins']['dependency.json'],origin)
        self.assertEqual(body['reference_blobs_identical_at_task_base'], [])
        from shadow import same_reference
        base = body['receipt']['base']
        self.assertTrue(same_reference(self.repo, base, origin, 'README.md'))
        self.assertFalse(same_reference(self.repo, base, body['receipt']['final_commit'], 'README.md'))
        self.assertFalse(same_reference(self.repo, base, origin, 'missing'))
        self.assertEqual((root/'evidence/dependency.json').read_text(),'{"version": 1}\n')

    def test_oversize_preparation_is_recovered_once_without_replaying_session_creation(self):
        from autonomy import Autonomy
        Autonomy(self.dispatcher, {})
        db = self.dispatcher.db
        with patch('shadow.evidence_blob', return_value=(b'x'*(8*1024*1024+1),False)):
            with self.assertRaisesRegex(DispatchError,'Narrow oversized'):
                self.capture()
        before, = self.shadow.cases()
        self.assertEqual(self.api.creates, [])
        def retry():
            return self.shadow.recover_oversize('doc-1','fixture')
        with self.assertRaisesRegex(DispatchError,'exact oversized'):
            retry()
        db.execute('INSERT INTO autonomy_seen VALUES (?,?,?,?)',('fixture','shadow-error-doc-1',
                   'old',json.dumps({'error':'Oversized archive member'})))
        self.shadow.save(dict(before, stage='creating_session'))
        with self.assertRaisesRegex(DispatchError,'provably before'):
            retry()
        self.shadow.save(before)
        after = retry()
        self.assertEqual(after['stage'],'queued')
        self.assertEqual(after['prior_preparation'], before['id'])
        self.assertEqual(after['target_commit'], before['target_commit'])
        self.assertEqual(after, retry())
        self.assertIn(before, self.shadow.cases())
        self.assertEqual(len(self.api.creates),1)

    def test_linked_history_is_not_a_direct_archive_input(self):
        from autonomy import Autonomy
        self.git('checkout','target')
        (self.repo/'index.md').write_text('[archive](history.tar.gz)')
        (self.repo/'history.tar.gz').write_bytes(b'not an archive')
        self.git('add','index.md','history.tar.gz')
        self.git('commit','-m','Reference an unrelated build')
        origin = self.git('rev-parse','HEAD')
        Autonomy(self.dispatcher, {})
        self.dispatcher.db.execute('INSERT INTO autonomy_item VALUES (?,?,?,?,?,?,?,?)',
            ('fixture','frozen','{}','completed','doc-1','operator-policy',
             json.dumps({'reference_origins':{'index.md':origin}}),self.until))
        root = Path(self.capture()['directory'])
        self.assertTrue((root/'evidence/index.md').is_file())
        self.assertFalse((root/'evidence/history.tar.gz').exists())

    def test_lost_session_create_is_not_replayed_or_recreated(self):
        self.api.lose_create=True
        with self.assertRaises(DispatchError):self.capture()
        held=Shadow(self.dispatcher,self.config).capture('doc-1')
        self.assertEqual(held['stage'],'creating_session');self.assertEqual(len(self.api.creates),1)
        self.assertIsNone(self.dispatcher.db.execute("SELECT 1 FROM queued WHERE task_id=?",(held['shadow_task'],)).fetchone())

    def test_empty_advisory_submission_releases_only_inference_and_preserves_case(self):
        case = self.capture()
        sid = case['session_id']
        self.configure(capacity=1)

        class LostBeforeAdmission(Client):
            def json(self, method, path, payload=None):
                if method == 'POST' and path == f'/api/session/{sid}/prompt':
                    raise DispatchError('Submission never reached the server')
                return super().json(method,path,payload)

        self.dispatcher.client_factory = lambda _: LostBeforeAdmission(self.api)
        self.batch.tick(self.at)
        self.batch.tick(self.at)
        task = case['shadow_task']
        original = self.batch.life.unit(task)
        checkout = Path(case['directory'])
        unexpected = checkout/'unexpected.txt'
        unexpected.write_text('Possible effect\n')
        self.assertEqual(self.shadow.collect()[0]['stage'],'queued')
        self.assertEqual(self.batch.availability('gpu',self.at),'capacity')
        unexpected.unlink()
        held = self.shadow.collect()[0]
        self.assertEqual(held['stage'],'needs_review')
        self.assertEqual(held['input_hash'],case['input_hash'])
        self.assertEqual(self.batch.life.unit(task),original)
        self.assertIsNone(self.batch.availability('gpu',self.at))
        self.assertEqual(len(self.api.posts),1)
        self.api.sessions[sid]['inbox']['msg_late'] = {'id':'msg_late'}
        self.assertEqual(self.batch.availability('gpu',self.at),'capacity')

    def test_contradictory_review_retains_report_but_requires_escalation(self):
        case = self.finish(self.capture(), issues=['Frozen prerequisite is absent.'],
                           escalation=['conflicting_evidence'])
        self.assertEqual(case['result']['assessment'], 'routine')
        self.assertEqual(case['effective_assessment'], 'needs_escalation')

    def test_delivery_admits_before_older_shadow_and_capacity_is_shared(self):
        case=self.capture()
        self.second_session();self.batch.enqueue('delivery-2','second','Review README.',['README.md'],self.policy)
        self.configure(capacity=1);self.batch.tick(self.at)
        self.assertEqual(self.dispatcher.task('delivery-2')['state'],'admitted')
        self.assertIsNone(self.dispatcher.db.execute('SELECT 1 FROM task WHERE id=?',(case['shadow_task'],)).fetchone())
        self.assertEqual(len(self.api.posts),2)

    def test_result_is_advisory_reference_is_immutable_and_no_recursive_review(self):
        case=self.capture()
        self.shadow.reference(case['id'],case['input_hash'],'blocked','Independent reference; exact fixture gap.')
        self.assertNotIn('reference',json.loads((Path(case['directory'])/'input.json').read_text()))
        result=self.finish(case)
        self.assertTrue(result['disagreement']);self.assertEqual(result['learning'],'skipped_gpu_unavailable')
        self.assertEqual(review_ready(self.ledger,self.repo,'target')['counts'],{'awaiting_review':1})
        shadow_receipt=next(r for r in report(self.ledger)['ready_receipts'] if r['task_id']==case['shadow_task'])
        self.assertEqual(shadow_receipt['purpose'],'shadow_review')
        with self.assertRaisesRegex(DispatchError,'never shadow a shadow'):self.shadow.capture(case['shadow_task'])
        with self.assertRaisesRegex(DispatchError,'immutable'):
            self.shadow.reference(case['id'],case['input_hash'],'routine','Overwrite reference')

    def test_reference_requires_correct_frozen_hash_and_absence_is_not_a_verdict(self):
        case=self.capture()
        with self.assertRaises(DispatchError):self.shadow.reference(case['id'],'bad','routine','reason')
        result=self.finish(case)
        self.assertNotIn('disagreement',result)
        self.assertNotIn('reference',result)

    def test_finisher_refuses_tampered_frozen_files_or_unexpected_outputs(self):
        case=self.capture();root=Path(case['directory'])
        (root/'result.json').write_text(json.dumps({'assessment':'routine','issues':[],'escalation':[]}))
        (root/'review.md').write_text('Evidence.\n');(root/'extra.txt').write_text('Unexpected\n')
        self.assertNotEqual(subprocess.run([sys.executable,'finish.py'],cwd=root,capture_output=True).returncode,0)
        (root/'extra.txt').unlink();(root/'patches/task.diff').write_text('Changed input')
        self.assertNotEqual(subprocess.run([sys.executable,'finish.py'],cwd=root,capture_output=True).returncode,0)
        self.assertEqual(subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip(),case['base'])

    def test_trial_budget_and_disagreement_stop_only_future_shadow_creation(self):
        case=self.capture();self.config['max_cases']=1
        self.assertEqual(self.capture(),case)
        receipt=dict(report(self.ledger)['ready_receipts'][0],task_id='second-ready')
        with patch('shadow.report',return_value={'ready_receipts':[receipt]}):
            with self.assertRaisesRegex(DispatchError,'case budget'):self.shadow.capture('second-ready')
            self.config['max_cases']=10;case['disagreement']=True;self.shadow.save(case);self.config['max_disagreements']=1
            with self.assertRaisesRegex(DispatchError,'disagreement stop'):self.shadow.capture('second-ready')
        self.assertEqual(len(self.api.creates),1)
        self.assertEqual(self.dispatcher.task('doc-1')['state'],'verified')

    def test_result_schema_rejects_extra_fields_and_unknown_risks(self):
        for value in [{},{'assessment':'routine','issues':[],'escalation':['unknown']},
                      {'assessment':'routine','issues':[],'escalation':[],'merge':True}]:
            with self.assertRaises(DispatchError):assessment(value)

    def test_observer_cannot_overwrite_a_concurrent_reference_writer(self):
        case=self.capture()
        with self.shadow.lock():
            with self.assertRaisesRegex(DispatchError,'Another shadow writer'):
                self.shadow.reference(case['id'],case['input_hash'],'routine','decision')
        self.assertNotIn('reference',self.shadow.cases()[0])

    def test_dependency_reference_missing_from_author_tree_uses_pinned_target(self):
        self.api.session(self.repo,'ses_second')
        self.approve('writer','ses_second',self.repo)
        self.configure(state='available')
        self.batch.enqueue('doc-2','writer','Add a context link.',['README.md'],self.policy)
        self.batch.tick(self.at)
        (self.repo/'README.md').write_text('[Context](context.md)\n[Bundle](bundle/)\n[File](bundle/member.txt)\n')
        self.git('add','README.md');self.git('commit','-m','Context reference','-m','OpenCode-Task: doc-2')
        self.api.finish('ses_second');self.configure(state='paused');self.batch.tick(self.at)
        target=self.root/'frozen-target';self.git('worktree','add',str(target),'target')
        (target/'context.md').write_text('Dependency integrated after the author base.\n')
        (target/'bundle').mkdir()
        (target/'bundle/member.txt').write_text('Pinned evidence member.\n')
        subprocess.run(['git','-C',str(target),'add','context.md','bundle/member.txt'],check=True)
        subprocess.run(['git','-C',str(target),'commit','-m','Integrated dependency'],check=True,capture_output=True)
        tip=subprocess.check_output(['git','-C',str(target),'rev-parse','HEAD'],text=True).strip()
        case=self.shadow.capture('doc-2');body=json.loads((Path(case['directory'])/'input.json').read_text())
        self.assertEqual(body['file_origins']['context.md'],tip)
        self.assertEqual((Path(case['directory'])/'evidence/context.md').read_text(),(target/'context.md').read_text())
        self.assertEqual(body['file_origins']['bundle/member.txt'],tip)
        self.assertNotIn('bundle',body['file_origins'])
        self.assertEqual(body['missing_reference_paths'],[])
        self.assertEqual((Path(case['directory'])/'evidence/bundle/member.txt').read_text(),'Pinned evidence member.\n')
        self.assertFalse((self.repo/'context.md').exists())

    def test_continuous_collection_keeps_disagreements_without_stopping(self):
        from datetime import timedelta
        self.config.update(continuous=True,until=(self.at+timedelta(hours=1)).isoformat(),campaign='feedback-v2')
        first=self.capture()
        self.shadow.reference(first['id'],first['input_hash'],'blocked','Independent reference before shadow.')
        self.finish(first,'routine')
        self.config['max_disagreements']=1
        receipt=next(r for r in report(self.ledger)['ready_receipts'] if r['task_id']=='doc-1')
        receipt={**receipt,'task_id':'second-ready'}
        with patch('shadow.report',return_value={'ready_receipts':[receipt]}):
            second=self.shadow.capture('second-ready')
        self.assertNotEqual(first['id'],second['id'])
        self.assertEqual(sum(bool(c.get('disagreement')) for c in self.shadow.cases()),1)
        self.assertEqual(second['stage'],'queued')

    def test_fair_admission_prevents_shadows_starving_behind_a_delivery_backlog(self):
        case=self.capture()
        for name in ['second','third']:
            self.second_session(name,'ses_'+name)
            self.batch.enqueue('work-'+name,name,'Review the frozen fixture.',['README.md'],self.policy)
        self.configure(capacity=2);self.batch.tick(self.at)
        # Source doc-1 plus these two admissions are three consecutive delivery admissions.
        self.second_session('fourth','ses_fourth')
        self.batch.enqueue('work-fourth','fourth','Another independent fixture.',['README.md'],self.policy)
        self.configure(capacity=3);self.batch.fair_shadow=True;self.batch.tick(self.at)
        self.assertIsNotNone(self.dispatcher.db.execute('SELECT 1 FROM task WHERE id=?',(case['shadow_task'],)).fetchone())
        self.assertIsNone(self.dispatcher.db.execute("SELECT 1 FROM task WHERE id='work-fourth'").fetchone())


if __name__=='__main__':unittest.main()
