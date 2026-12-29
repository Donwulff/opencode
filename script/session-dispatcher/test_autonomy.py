"""Disposable Git worktrees and fake V2 API; no production worker or inference."""
import copy
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from autonomy import Autonomy, proposal, policy
from dispatch import DispatchError, digest
from operations import report
from runner import run
import test_batch
import test_shadow


class AutonomyTests(unittest.TestCase):
    git = test_batch.BatchTests.git
    approve = test_batch.BatchTests.approve
    tearDown = test_batch.BatchTests.tearDown
    configure = test_batch.BatchTests.configure
    second_session = test_batch.BatchTests.second_session

    def setUp(self):
        test_batch.BatchTests.setUp(self)
        (self.repo/'PLAN.md').write_text('Existing bounded correction work.\n')
        (self.repo/'HANDOVER.md').write_text('Reuse frozen inputs and preserve evidence.\n')
        self.git('add','PLAN.md','HANDOVER.md');self.git('commit','-m','Fixture roadmap')
        self.approve('worker','ses_fixture',self.repo)
        self.api.creates=[];self.api.lose_create=False
        self.dispatcher.client_factory=lambda _:test_shadow.Client(self.api)
        self.aroot=self.root/'autonomy';self.aroot.mkdir(mode=0o700)
        reg=json.loads(self.dispatcher.db.execute("SELECT snapshot FROM registry WHERE name='worker'").fetchone()[0])
        self.c={'version':1,'id':'fixture','root':str(self.aroot),'database':str(self.ledger),
                'repository':str(self.repo),'base':self.git('rev-parse','HEAD'), 'scopes':{'tests':'Deliver existing correction tests'},
                'until':self.until,'pool':'gpu','model':reg['model'],'connection':str(self.api.connection),
                'workers':['worker'],'protected_worktrees':[],'service_state':str(self.root),
                'learning':{**self.policy,'wait_seconds':0},'max_worktrees':12,'max_tasks':32,'backlog':6,'seeds':[]}
        self.auto=Autonomy(self.dispatcher,self.c,activity=lambda root:True)
        self.configure(capacity=4)

    def item(self,key='fix-test-one',dependencies=None):
        return {'key':key,'scope':'tests','kind':'fixture',
                'objective':'Implement the concrete missing regression fixture with retained offline proof.',
                'references':['README.md'],'dependencies':dependencies or []}

    def managed_options(self):
        self.c.update(managed_worktrees=str(self.root), reuse_ref='refs/heads/fixture')
        self.git('config','dispatcher.planningInput','selection.md')
        self.git('config','extensions.worktreeConfig','true')
        self.git('config','dispatcher.compactOffline','true')
        self.auto = Autonomy(self.dispatcher, self.c, activity=lambda root: True)

    def test_selection_reuses_empty_plan_across_unrelated_receipts(self):
        self.managed_options()
        (self.repo/'selection.md').write_text('Active selection')
        self.git('add','selection.md')
        self.git('commit','-m','Selection')
        self.c['reuse_only'] = True
        snapshot = {'tasks':[], 'ready_receipts':[]}
        with patch.object(self.auto, 'worker', return_value=None), patch('autonomy.report', return_value=snapshot):
            self.auto.tick()
            row = self.dispatcher.db.execute("SELECT * FROM autonomy_item WHERE source='planner'").fetchone()
            self.assertEqual(json.loads(row['payload'])['references'], ['selection.md'])
            self.assertEqual(json.loads(row['detail'])['reference_origins']['selection.md'], self.git('rev-parse','HEAD'))
            self.auto.save(row['key'], 'completed', {})
            (self.repo/'HANDOVER.md').write_text('Historical receipt')
            self.git('commit','-am','Bookkeeping')
            snapshot['ready_receipts'].append(dict(task_id='unrelated', purpose='delivery',
                                                   final_commit=self.git('rev-parse','HEAD'),verified_delivery=True))
            self.auto.tick()
            self.assertEqual(self.dispatcher.db.execute('SELECT count(*) FROM autonomy_item').fetchone()[0],1)
            (self.repo/'selection.md').write_text('New decision')
            self.git('commit','-am','Updated selection')
            self.auto.tick()
            self.assertEqual(self.dispatcher.db.execute('SELECT count(*) FROM autonomy_item').fetchone()[0],2)

    def test_planner_tracks_linked_data_without_chasing_history(self):
        self.managed_options()
        (self.repo/'selection.md').write_text('[a](kit/manifest.json) [b](README.md) '
            '[c](../outside.txt) [d](kit/alias.csv) [e](https://example.invalid/next.txt)')
        folder=self.repo/'kit'
        folder.mkdir()
        (folder/'manifest.json').write_text('[]')
        (folder/'alias.csv').symlink_to('manifest.json')
        self.git('add','selection.md','kit')
        self.git('commit','-m','Link selected roster')
        snapshot={'tasks':[], 'ready_receipts':[]}
        first,refs=self.auto.planning_key(snapshot)
        self.assertEqual(refs,['selection.md','kit/manifest.json'])
        (self.repo/'README.md').write_text('Old update')
        self.git('commit','-am','History only')
        self.assertEqual(self.auto.planning_key(snapshot)[0],first)
        (folder/'manifest.json').write_text('[1]')
        self.git('commit','-am','New selection data')
        self.assertNotEqual(self.auto.planning_key(snapshot)[0],first)

    def test_selection_tracks_named_dependencies_and_native_results(self):
        self.managed_options()
        task = 'auto-' + 'a'*24
        (self.repo/'selection.md').write_text(task)
        self.git('add','selection.md')
        self.git('commit','-m','Selection')
        self.git('checkout','-b','pending')
        self.git('commit','--allow-empty','-m','New result')
        tip = self.git('rev-parse','HEAD')
        self.git('checkout','fixture')
        snapshot = {'tasks':[], 'ready_receipts':[]}
        def key():
            return self.auto.planning_key(snapshot)[0]
        before = key()
        snapshot['ready_receipts'].append(dict(task_id=task,final_commit=tip,purpose='delivery'))
        completed = key()
        self.assertNotEqual(before,completed)
        self.git('merge','--ff-only','pending')
        integrated = key()
        self.assertNotEqual(integrated,completed)
        snapshot['tasks'].append(dict(task_id='next',task_pool='gpu',queue_state='pending',
                                      purpose='delivery',dependencies=[dict(task='input',when='integrated')]))
        pending = key()
        snapshot['ready_receipts'].append(dict(task_id='input',final_commit=tip,purpose='delivery'))
        self.assertNotEqual(pending,key())
        self.auto.add(self.item(), 'operator-policy')
        self.auto.save('fix-test-one','completed',{},'native')
        self.c['native_profiles'] = {'fixture':'recipe'}
        pending = key()
        snapshot['ready_receipts'].append(dict(task_id='native',final_commit=tip,purpose='delivery'))
        self.assertNotEqual(pending,key())

    def test_compact_worker_materializes_inputs_and_supports_handoff(self):
        self.managed_options()
        old, direct, dep = ['auto-' + c*24 for c in 'abc']
        for name in (old,direct,dep):
            path = self.repo/'integration'/name
            path.mkdir(parents=True)
            (path/'README.md').write_text(name)
        self.git('add','integration')
        self.git('commit','-m','Existing records')
        item = {**self.item(), 'kind':'offline', 'references':['integration/'+direct+'/README.md']}
        self.auto.add(item, 'operator-policy')
        item['dependencies'] = [{'task':dep,'when':'verified'}]
        self.assertIsNone(self.auto.compact_patterns('HEAD', dict(item,kind='fixture'), 'auto-new'))
        new = 'auto-' + 'd'*24
        _,reg,detail = self.auto.new_worker(item['key'],new,item)
        worker = Path(reg['worktree'])
        self.assertTrue(detail['compact_offline'])
        self.assertFalse((worker/'integration'/old).exists())
        self.assertTrue((self.repo/'integration'/old).exists())
        for name in (direct,dep):
            self.assertEqual((worker/'integration'/name/'README.md').read_text(), name)
        def run(*args):
            return subprocess.check_output(['git','-C',worker,*args],text=True).strip()
        self.assertEqual(run('show','HEAD:integration/'+old+'/README.md'),old)
        self.assertEqual(run('status','--porcelain'),'')
        self.c['workers'] = []
        snapshot = {'tasks':[], 'ready_receipts':[]}
        next_task = 'auto-' + 'e'*24
        self.assertIsNone(self.auto.worker(snapshot, dict(item,kind='fixture'), next_task))
        self.assertFalse((worker/'integration'/old).exists())
        reuse = dict(item, references=['integration/'+old+'/README.md'])
        self.assertEqual(self.auto.worker(snapshot, reuse, next_task)[0], new)
        self.assertEqual((worker/'integration'/old/'README.md').read_text(), old)
        out = worker/'integration'/new
        out.mkdir()
        (out/'results.json').write_text('{}')
        run('add','integration/'+new+'/results.json')
        run('commit','-m','Deliver fixture')
        self.assertEqual(run('show','HEAD:integration/'+new+'/results.json'),'{}')

    def test_managed_reuse_discovers_historical_registry_without_a_fixed_list(self):
        managed = self.root/'runs'
        root = managed/'previous'/'autonomy'/'historic-worker'
        root.parent.mkdir(parents=True)
        self.git('worktree','add','-b','historic-worker',str(root))
        self.api.session(root,'ses_historic')
        self.approve('historic-worker','ses_historic',root)
        self.c.update(workers=[],managed_worktrees=str(managed),reuse_ref='refs/heads/fixture',
                      sync_integrated_workers=True,max_worktrees=None,max_tasks=None)
        self.assertEqual([name for name,_ in self.auto.worker_registrations()],['historic-worker'])
        self.assertEqual(self.auto.worker({'tasks':[],'ready_receipts':[]})[0],'historic-worker')
        self.api.sessions['ses_historic']['info']['fork'] = {'parent':'ses_fixture'}
        self.assertIsNone(self.auto.worker({'tasks':[],'ready_receipts':[]}))
        del self.api.sessions['ses_historic']['info']['fork']
        self.c['reserve_bytes'] = 1<<62
        self.assertFalse(self.auto.checkout_fits())
        self.c['protected_worktrees'] = [str(root)]
        self.assertIsNone(self.auto.worker({'tasks':[],'ready_receipts':[]}))

    def test_prior_model_retirement_is_separate_from_reuse(self):
        worker = self.aroot/'prior'
        self.git('worktree','add','-b','prior',str(worker))
        tip = self.git('rev-parse','prior')
        self.api.session(worker,'ses_prior')
        self.approve('prior','ses_prior',worker)
        self.c.update(managed_worktrees=str(self.aroot), reuse_ref='refs/heads/fixture', workers=[],
                      model={**self.c['model'],'id':'new-model'}, podman_socket=str(self.root/'socket'))
        self.assertEqual(list(self.auto.worker_registrations()), [])
        self.assertEqual([n for n,_ in self.auto.worker_registrations(retirement=True)], ['prior'])
        task = {'worktree':str(worker),'task_id':'old','worktree_reserved':False}
        receipt = {'task_id':'old','final_commit':tip,'verified_delivery':True,'proof_kind':'git_scope'}
        snapshot = {'tasks':[task], 'ready_receipts':[receipt]}
        self.assertIsNone(self.auto.retire_surplus(snapshot))  # No policy history.
        self.auto.add(self.item('old-job'),'operator-policy')
        self.auto.save('old-job','completed',{},'old')
        self.dispatcher.db.execute("UPDATE autonomy_item SET payload=json_set(payload,'$.kind','native') WHERE task_id='old'")
        self.assertIsNone(self.auto.retire_surplus(snapshot))
        self.dispatcher.db.execute("UPDATE autonomy_item SET payload=json_set(payload,'$.kind','fixture') WHERE task_id='old'")
        self.auto.add(self.item('pending-job'),'operator-policy')
        self.c['protected_worktrees'] = [str(worker)]
        self.assertIsNone(self.auto.retire_surplus(snapshot))
        self.c['protected_worktrees'] = []
        self.assertFalse(self.auto.prior_model_checkouts(dict(snapshot,tasks=[dict(task,has_issue=True)]),{tip}))
        self.assertFalse(self.auto.prior_model_checkouts(snapshot,set()))
        self.assertFalse(self.auto.prior_model_checkouts(dict(snapshot,tasks=[dict(task,worktree_reserved=True)]),{tip}))
        # A delivery off the target branch can still require this exact checkout.
        (self.repo/'consumer.txt').write_text(str(worker))
        self.git('add','consumer.txt')
        self.git('commit','-m','Consumer')
        consumer = self.git('rev-parse','HEAD')
        self.assertTrue(self.auto.outstanding_uses(str(worker), {(tip,consumer)}))
        self.c['reuse_ref']='refs/heads/prior'
        held = dict(snapshot,ready_receipts=[receipt,dict(receipt,task_id='other',base=tip,
                    common=str(self.repo/'.git'),final_commit=consumer)])
        with patch('autonomy.host_mount_paths',return_value=(set(),set())), patch('autonomy.report',return_value=snapshot):
            self.assertIsNone(self.auto.retire_surplus(held))
            self.api.sessions['ses_prior']['info']['model']['id']='drift'
            self.assertIsNone(self.auto.retire_surplus(snapshot))
            self.api.sessions['ses_prior']['info']['model']['id']='fixture'
            self.assertEqual(self.auto.retire_surplus(snapshot)['head'],tip)
        self.assertFalse(worker.exists())
        self.assertEqual(self.git('rev-parse','prior'),tip)

    def test_retirement_distinguishes_provenance_caches_and_artifact_inputs(self):
        import py_compile
        managed = self.root/'runs'
        worker = managed/'previous'/'autonomy'/'retire'
        worker.parent.mkdir(parents=True)
        (self.repo/'.gitignore').write_text('__pycache__/\n*.scratch\n')
        (self.repo/'module.py').write_text('VALUE = 1\n')
        self.git('add','.gitignore','module.py')
        self.git('commit','-m','Fixture reproducible source and scratch policy')
        self.git('worktree','add','-b','retire',str(worker))
        self.api.session(worker,'ses_retire')
        self.approve('retire','ses_retire',worker)
        branch_tip = self.git('rev-parse','retire')
        receipt = self.repo/'integration'/'historical-inventory.json'
        receipt.parent.mkdir()
        receipt.write_text(json.dumps({'historic_checkout':str(worker), 'archive':{
            'path':str(worker/'required.scratch'),'sha256':'abc','bytes':8}}))
        rel = str(receipt.relative_to(self.repo))
        self.git('add',rel)
        self.git('commit','-m','Retain historical checkout identity')
        self.c.update(managed_worktrees=str(managed), reuse_ref='refs/heads/fixture',
                      podman_socket=str(self.root/'podman.sock'))
        snapshot = {'tasks':[{'worktree':str(worker),'task_id':'retire-1','worktree_reserved':False}],
                    'ready_receipts':[{'task_id':'retire-1','final_commit':branch_tip,'verified_delivery':True}]}
        cache = Path(py_compile.compile(str(worker/'module.py'),doraise=True))
        generated = worker/'generated.py'
        generated.write_text('VALUE = 2\n')
        orphan = Path(py_compile.compile(str(generated),doraise=True))
        generated.unlink()
        (worker/'required.scratch').write_bytes(b'evidence')
        with patch('autonomy.host_mount_paths', return_value=(set(), set())):
            self.assertIsNone(self.auto.retire_surplus(snapshot))
            receipt.write_text(json.dumps({'historic_checkout':str(worker)}))
            self.git('add',rel)
            self.git('commit','-m','Use a durable receipt for the artifact')
            self.assertIsNone(self.auto.retire_surplus(snapshot))
            self.assertEqual((worker/'required.scratch').read_bytes(),b'evidence')
            (worker/'required.scratch').rename(self.root/'retained-artifact')
            self.assertTrue(self.auto.add(self.item('work-awaiting-checkout'),'operator-policy'))
            self.assertIsNone(self.auto.retire_surplus(snapshot))
            self.dispatcher.db.execute("UPDATE autonomy_item SET state='completed' WHERE key='work-awaiting-checkout'")
            retired = self.auto.retire_surplus(snapshot)
            self.assertEqual(retired['head'],branch_tip)
            self.assertEqual(retired['discarded_generated_caches'],
                             sorted(str(path.relative_to(worker)) for path in (cache, orphan)))
        self.assertFalse(worker.exists())
        self.assertEqual(self.git('rev-parse','retire'),branch_tip)

    def test_assignment_reference_filters_only_historical_prompt_fields(self):
        from worktree_guard import assignment_uses
        root = str(self.root/'prior')
        context = {'current_assignments':[{'worktree':root}], 'objective':'Use the retained Git receipt'}
        def spec(data):
            return {'text':'Task scope\nOperator-policy-bound task data:\n'+json.dumps(data)}
        self.assertFalse(assignment_uses(root,spec(context)))
        self.assertTrue(assignment_uses(root,spec({**context,'objective':f'Read {root}/required.log'})))
        self.assertFalse(assignment_uses(root,spec({**context,'objective':f'Read {root}-sibling/required.log'})))

    def test_dirty_target_skips_repeated_archive_locks_and_recovers(self):
        self.managed_options()
        self.auto.archives = []
        rows = [dict(task_id='plan'+str(i), purpose='planning') for i in range(3)]
        (self.repo/'local').write_text('preserve')
        with patch('integrate.Integration.archive', return_value={'stage':'merged'}) as archive:
            self.auto.archive_ready(rows, [])
            archive.assert_not_called()
            self.assertEqual([a['stage'] for a in self.auto.archives], ['held']*3)
            self.git('add','local')
            self.git('commit','-m','Account for local change')
            self.auto.archive_ready(rows, [])
            self.assertEqual(archive.call_count,3)

    def test_unrelated_untracked_target_allows_only_pinned_reviewed_delivery(self):
        self.managed_options()
        self.auto.archives = []
        rows = [dict(task_id='plan',purpose='planning'),dict(task_id='result',purpose='delivery')]
        case = dict(source_task='result',stage='complete',effective_assessment='routine')
        (self.repo/'local').write_text('preserve')
        with patch('integrate.Integration.archive', return_value={'stage':'merged'}) as archive:
            self.auto.archive_ready(rows, [])
            self.auto.archive_ready(rows, [dict(case,disagreement=True)])
            archive.assert_not_called()
            self.auto.archive_ready(rows, [case])
            archive.assert_called_once_with('result',str(self.repo),'refs/heads/fixture',case,
                                             planning=False,expected_target=self.git('rev-parse','HEAD'))
            self.git('add','local')
            self.auto.archive_ready(rows, [case])
            archive.assert_called_once()

    def test_managed_archive_includes_reviewable_fixtures_and_explicit_prior_policies(self):
        self.c.update(managed_worktrees=str(self.root), reuse_ref='refs/heads/fixture',
                      archive_scopes=['tests'], archive_prior_policies=['prior'],
                      native_profiles={'native-test':'Only the current policy authorizes execution.'})
        for policy_id, task, kind in [('fixture','current-fixture','fixture'),
                                      ('prior','prior-fixture','fixture'),
                                      ('prior','prior-native','native-test'),
                                      ('unknown','unknown-fixture','fixture')]:
            self.dispatcher.db.execute('INSERT INTO autonomy_item VALUES (?,?,?,?,?,?,?,?)',
                (policy_id, task, json.dumps({**self.item(task),'kind':kind}),
                 'completed', task, 'operator-policy', '{}', self.until))
        common = self.git('rev-parse','--path-format=absolute','--git-common-dir')
        receipts = [{'task_id':name, 'common':common, 'verified_delivery':True, 'proof_kind':'git_scope',
                     'purpose':'delivery','final_commit':name} for name in
                    ['current-fixture','prior-fixture','prior-native','unknown-fixture']]
        self.assertEqual([r['task_id'] for r in self.auto.archive_candidates({'ready_receipts':receipts})],
                         ['current-fixture','prior-fixture'])

        path = self.repo/'integration/closed-without-adoption.tsv'
        path.parent.mkdir(exist_ok=True)
        self.auto.archives = []
        receipts[0].update(task_commit='a'*40, final_commit='b'*40)
        path.write_text('current-fixture\t'+'a'*40+'\t'+'b'*40+'\n')
        self.git('add',str(path))
        self.git('commit','-m','Close only the current fixture')
        self.assertEqual(self.auto.archive_candidates({'ready_receipts':receipts}), [receipts[1]])
        self.assertFalse(self.auto.archives)
        receipts[0]['final_commit'] = 'c'*40
        self.assertEqual(self.auto.archive_candidates({'ready_receipts':receipts}), [receipts[1]])
        self.assertEqual(self.auto.archives[0]['task_id'], 'current-fixture')

    def test_managed_planning_pins_updated_roadmap_without_repeating_unchanged_work(self):
        self.c.update(managed_worktrees=str(self.root), reuse_ref='refs/heads/fixture', reuse_only=True)
        with patch.object(self.auto, 'worker', return_value=None):
            self.auto.tick()
            first = self.dispatcher.db.execute("SELECT key,detail FROM autonomy_item WHERE source='planner'").fetchone()
            self.auto.save(first['key'], 'completed', {})
            self.auto.tick()
            self.assertEqual(self.dispatcher.db.execute("SELECT count(*) FROM autonomy_item WHERE source='planner'").fetchone()[0],1)
            (self.repo/'HANDOVER.md').write_text('A previously held input is now available.\n')
            self.git('add','HANDOVER.md')
            self.git('commit','-m','Update release dependency')
            self.auto.tick()
        latest = self.dispatcher.db.execute("SELECT key,detail FROM autonomy_item WHERE source='planner' ORDER BY rowid DESC").fetchone()
        self.assertNotEqual(first['key'],latest['key'])
        self.assertEqual(json.loads(latest['detail'])['reference_origins']['HANDOVER.md'],self.git('rev-parse','HEAD'))

    def test_managed_planning_wakes_when_verified_delivery_integrates(self):
        self.c.update(managed_worktrees=str(self.root), reuse_ref='refs/heads/fixture', reuse_only=True)
        self.git('checkout','-b','delivery')
        self.git('commit','--allow-empty','-m','Frozen delivery')
        delivery = self.git('rev-parse','HEAD')
        self.git('checkout','fixture')
        snapshot = {'tasks':[], 'ready_receipts':[
            {'task_id':'completed-test', 'purpose':'delivery', 'verified_delivery':True, 'final_commit':delivery}]}

        def finish_planner(expected_count):
            self.auto.tick()
            rows = self.dispatcher.db.execute("SELECT key FROM autonomy_item WHERE source='planner' ORDER BY rowid").fetchall()
            self.assertEqual(len(rows), expected_count)
            self.auto.save(rows[-1]['key'], 'completed', {})

        with patch.object(self.auto, 'worker', return_value=None), patch('autonomy.report', return_value=snapshot):
            finish_planner(1)
            finish_planner(1)
            self.git('merge','--ff-only','delivery')
            finish_planner(2)
            self.git('commit','--allow-empty','-m','Unrelated observer bookkeeping')
            finish_planner(2)

    def test_intake_prefers_delivery_when_an_older_plan_is_waiting(self):
        self.c['backlog'] = 1
        self.auto.add({**self.item('older-plan'), 'kind':'offline'}, 'planner')
        self.auto.add(self.item('newer-delivery'), 'operator-policy')
        self.auto.tick()
        states = dict(self.dispatcher.db.execute('SELECT key,state FROM autonomy_item'))
        self.assertEqual(states, {'older-plan':'pending', 'newer-delivery':'queued'})

    def test_transient_pre_admission_failure_keeps_work_pending(self):
        self.auto.add(self.item(),'operator-policy')
        with patch.object(self.auto, 'worker', side_effect=DispatchError('Host resource probe failed')):
            result = self.auto.tick()
        self.assertEqual(result['pending_intake'],[{'key':'fix-test-one','wait':'Host resource probe failed'}])
        self.auto.tick()
        self.assertEqual(self.dispatcher.db.execute("SELECT state FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0],
                         'queued')

    def test_rejected_seed_is_visible_while_independent_seed_proceeds(self):
        self.c['seeds'] = [dict(self.item('bad-seed'),scope='unknown'),self.item('useful-seed')]
        result = self.auto.tick()
        self.assertEqual(result['seed_issues'],[{'key':'bad-seed','issue':'Unapproved scope/recipe'}])
        self.assertEqual(self.dispatcher.db.execute("SELECT state FROM autonomy_item WHERE key='useful-seed'").fetchone()[0],
                         'queued')

    def test_approved_anchor_admits_only_the_operator_offline_review_recipe(self):
        scope = 'defensive-known-corrections'
        anchor = 'integration/existing-correction/README.md'
        p = self.repo/anchor
        p.parent.mkdir(parents=True)
        p.write_text('Frozen ordinary correction inputs.\n')
        self.git('add',anchor)
        self.git('commit','-m','Pin existing correction')
        self.c['base'] = self.git('rev-parse','HEAD')
        self.c['scopes'][scope] = 'Offline review of an existing correction'
        self.c['operator_seed_scopes'] = [scope]
        self.c['known_correction_anchors'] = [anchor]
        item = {**self.item('pinned-correction'), 'kind':'offline','scope':scope,'references':[anchor]}
        self.assertTrue(self.auto.add(item,'planner'))
        payload = json.loads(self.dispatcher.db.execute('SELECT payload FROM autonomy_item WHERE key=?',(item['key'],)).fetchone()[0])
        self.assertIn(anchor,payload['objective'])
        self.assertNotIn(item['objective'],payload['objective'])
        with self.assertRaisesRegex(DispatchError,'pinned operator seed'):
            self.auto.add({**item,'key':'unanchored','references':['README.md']},'planner')

    def test_failed_native_receipt_becomes_offline_anchor_only_after_integration(self):
        scope = 'defensive-known-corrections'
        self.c.update(managed_worktrees=str(self.root), reuse_ref='refs/heads/release-target',
                      correction_receipt_scopes=['tests'],native_profiles={'retained-regression':'Retained fixed-side suite only'},
                      native_scopes=['tests'],operator_seed_scopes=[scope])
        self.c['scopes'][scope] = 'Offline correction of an observed fixed-side failure'
        self.git('branch','release-target')
        self.auto.add({**self.item(), 'kind':'retained-regression'},'operator-policy')
        self.auto.tick()
        self.batch.tick(self.at)
        task = self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        results = {'task':task,'scope':'tests','recipe':'retained-regression',
                   'profile_verdicts':{'fixed':{'verdict':'FAIL'}}}
        _,tip = self.finish(task,results=results)
        anchor = 'integration/'+task+'/results.json'
        self.assertNotIn(anchor,self.auto.correction_anchors())
        self.git('branch','-f','release-target',tip)
        self.assertIn(anchor,self.auto.correction_anchors())
        item = {**self.item('observed-correction'),'kind':'offline','scope':scope,'references':[anchor]}
        self.assertTrue(self.auto.add(item,'planner'))
        payload = json.loads(self.dispatcher.db.execute("SELECT payload FROM autonomy_item WHERE key=?",(item['key'],)).fetchone()[0])
        self.assertIn('No vulnerability discovery',payload['objective'])
        with self.assertRaisesRegex(DispatchError,'pinned operator seed'):
            self.auto.add({**item,'key':'native-not-authorized','kind':'fixture'},'planner')
        self.c['correction_receipt_scopes'] = []
        self.assertNotIn(anchor,self.auto.correction_anchors())

    def finish(self, task, followups=None, results=None):
        row=self.dispatcher.task(task);reg=json.loads(row['registry']);tree=Path(reg['worktree'])
        record=tree/'integration'/task;record.mkdir(parents=True)
        (record/'README.md').write_text('Fixture implementation complete.\n')
        if results is not None:
            (record/'results.json').write_text(json.dumps(results))
        (record/'followups.json').write_text(json.dumps({'tasks':followups or [],'reason':'Exact remaining fixture gap.'}))
        subprocess.run(['git','-C',str(tree),'add','integration'],check=True,capture_output=True)
        subprocess.run(['git','-C',str(tree),'commit','-m','Fixture result','-m','OpenCode-Task: '+task],check=True,capture_output=True)
        tip=subprocess.check_output(['git','-C',str(tree),'rev-parse','HEAD'],text=True).strip()
        self.api.finish(reg['session_id'])
        self.configure(state='paused',capacity=4)
        self.batch.tick(self.at)  # Wait=0 records unavailable learning rather than requiring fake CLI fork support.
        self.configure(capacity=4)
        self.assertEqual(self.auto.batch.life.unit(task)['stage'],'ready')
        return tree,tip

    def test_prompt_preserves_default_denials_and_exact_recipe_exceptions(self):
        self.c['native_profiles'] = {'private-cycle': 'ONLY the new owned worker may transact.'}
        self.c['native_scopes'] = ['tests']
        item = self.item()
        offline = self.auto.prompt(item, 'auto-fixture', 'operator-policy')
        self.assertIn('OFFLINE ONLY: no container/socket/network/native execution', offline)
        self.assertIn('an offline/fixture recipe grants neither', offline)
        self.assertIn('require explicit recipe authorization', offline)
        item['kind'] = 'private-cycle'
        native = self.auto.prompt(item, 'auto-fixture', 'operator-policy')
        self.assertIn('ONLY the new owned worker may transact.', native)
        self.assertIn('Do not infer an exception from a reference', native)
        self.assertIn('Production operations, branch merges', native)
        self.assertNotIn('Native correction changes need separate approval', native)

    def test_unlimited_task_budget_preserves_the_concurrency_gate(self):
        self.c['max_tasks'] = None
        path = self.aroot / 'policy.json'
        path.write_text(json.dumps(self.c))
        path.chmod(0o600)
        self.assertIsNone(policy(path)['max_tasks'])
        self.configure(capacity=1)
        for suffix in range(4):
            self.assertTrue(self.auto.add(self.item(f'ordered-{suffix}'), 'operator-policy'))
        self.auto.tick()
        self.batch.tick(self.at)
        self.assertFalse(self.auto.task_budget_reached())
        self.assertEqual(len(self.api.posts), 1)

    def test_reuse_only_waits_for_integration_then_reuses_the_same_worker(self):
        self.git('branch','main',self.c['base'])
        self.c.update(reuse_only=True,reuse_ref='refs/heads/main')
        self.auto.add(self.item(),'operator-policy');self.auto.tick();self.batch.tick(self.at)
        task=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        tree,tip=self.finish(task,[self.item('next-existing-worker')])
        self.auto.tick()
        row=self.dispatcher.db.execute("SELECT state,detail FROM autonomy_item WHERE key='next-existing-worker'").fetchone()
        self.assertEqual(row['state'],'pending')
        self.assertEqual(json.loads(row['detail'])['wait'],'approved_worktree_unavailable')
        self.assertEqual(len(self.api.creates),0)
        self.git('update-ref','refs/heads/main',tip,self.c['base'])  # Fixture integration.
        self.auto.tick();self.batch.tick(self.at)
        second=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='next-existing-worker'").fetchone()[0]
        self.assertEqual(self.dispatcher.task(second)['worktree'],str(self.repo))
        self.assertEqual(len(self.api.creates),0)
        self.assertEqual(self.git('branch','--show-current'),'fixture')
        self.assertEqual(self.git('rev-parse','HEAD'),tip)

    def integrated_worker_behind_main(self):
        self.git('branch','main',self.c['base'])
        self.c.update(reuse_only=True,reuse_ref='refs/heads/main',sync_integrated_workers=True)
        self.auto.add(self.item(),'operator-policy');self.auto.tick();self.batch.tick(self.at)
        task=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        tree,tip=self.finish(task,[self.item('after-integrated-work')])
        self.git('update-ref','refs/heads/main',tip,self.c['base'])
        self.git('checkout','main')
        (self.repo/'coordination.txt').write_text('Later reviewed coordinator update.\n')
        self.git('add','coordination.txt');self.git('commit','-m','Coordinator update')
        target=self.git('rev-parse','HEAD');self.git('checkout','fixture')
        return tip,target,len(self.api.posts)

    def test_opt_in_sync_reuses_integrated_worker_after_coordinator_advance(self):
        tip,target,posts=self.integrated_worker_behind_main()
        self.assertEqual(self.git('rev-parse','HEAD'),tip)
        self.auto.tick();self.batch.tick(self.at)
        self.assertEqual(self.git('rev-parse','HEAD'),target)
        self.assertEqual(self.git('branch','--show-current'),'fixture')
        self.assertEqual(len(self.api.posts),posts+1)
        self.assertEqual(self.api.creates,[])
        row=self.dispatcher.db.execute("SELECT detail FROM autonomy_item WHERE key='after-integrated-work'").fetchone()
        receipt=json.loads(row[0])['worker_sync']
        self.assertEqual((receipt['from'],receipt['to']),(tip,target))

    def test_opt_in_sync_preserves_dirty_and_ignored_artifacts(self):
        for kind in ('untracked','ignored_collision'):
            with self.subTest(kind=kind):
                if kind=='untracked':
                    tip,target,posts=self.integrated_worker_behind_main()
                    artifact=self.repo/'private-artifact'
                else:
                    (self.repo/'private-artifact').unlink()
                    artifact=self.repo/'coordination.txt'
                    (self.repo/'.git/info/exclude').write_text('coordination.txt\n')
                artifact.write_text('Preserve original bytes.\n')
                self.auto.tick();self.batch.tick(self.at)
                self.assertEqual(self.git('rev-parse','HEAD'),tip)
                self.assertEqual(artifact.read_text(),'Preserve original bytes.\n')
                self.assertEqual(len(self.api.posts),posts)

    def test_opt_in_sync_preserves_protected_and_active_workers(self):
        tip,target,posts=self.integrated_worker_behind_main()
        self.c['protected_worktrees']=[str(self.repo)]
        self.auto.tick()
        self.assertEqual(self.git('rev-parse','HEAD'),tip)
        self.c['protected_worktrees']=[];self.auto.activity=lambda _:False
        self.auto.tick()
        self.assertEqual(self.git('rev-parse','HEAD'),tip)
        self.assertEqual(len(self.api.posts),posts)

    def test_opt_in_sync_preserves_in_progress_merge_even_when_clean(self):
        tip,target,posts=self.integrated_worker_behind_main()
        merge=self.repo/'.git/MERGE_HEAD';merge.write_text(target+'\n')
        self.auto.tick()
        self.assertTrue(merge.exists())
        self.assertEqual(self.git('rev-parse','HEAD'),tip)
        self.assertEqual(len(self.api.posts),posts)

    def test_sync_refuses_clean_merge_metadata_even_at_current_target(self):
        tip,target,posts=self.integrated_worker_behind_main()
        self.git('merge','--ff-only','main')
        (self.repo/'.git/MERGE_HEAD').write_text(target+'\n')
        self.auto.tick()
        self.assertEqual(self.git('rev-parse','HEAD'),target)
        self.assertEqual(len(self.api.posts),posts)

    def test_sync_rechecks_ignored_artifacts_after_activity_probe(self):
        tip,target,posts=self.integrated_worker_behind_main()
        (self.repo/'.git/info/exclude').write_text('coordination.txt\n')
        calls=[]
        def idle(root):
            calls.append(root)
            if len(calls)==2:
                (self.repo/'coordination.txt').write_text('Concurrent private artifact.\n')
            return True
        self.auto.activity=idle;self.auto.tick()
        self.assertEqual(self.git('rev-parse','HEAD'),tip)
        self.assertEqual((self.repo/'coordination.txt').read_text(),'Concurrent private artifact.\n')
        self.assertEqual(len(self.api.posts),posts)

    def test_opt_in_sync_never_moves_unintegrated_history(self):
        self.git('branch','main',self.c['base'])
        self.c.update(reuse_only=True,reuse_ref='refs/heads/main',sync_integrated_workers=True)
        self.auto.add(self.item(),'operator-policy');self.auto.tick();self.batch.tick(self.at)
        task=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        tree,tip=self.finish(task,[self.item('after-integrated-work')])
        self.auto.tick()
        self.assertEqual(self.git('rev-parse','HEAD'),tip)
        self.assertEqual(len(self.api.posts),1)

    def test_sync_policy_requires_explicit_reuse_only_opt_in(self):
        path=self.aroot/'policy.json'
        for value in ('yes',True):
            path.write_text(json.dumps(dict(self.c,sync_integrated_workers=value)))
            path.chmod(0o600)
            with self.assertRaises(DispatchError):policy(path)
        self.git('branch','main',self.c['base'])
        path.write_text(json.dumps(dict(self.c,reuse_only=True,reuse_ref='refs/heads/main',sync_integrated_workers=True)))
        self.assertTrue(policy(path)['sync_integrated_workers'])

    def test_reuse_only_never_allocates_a_replacement_for_a_protected_worker(self):
        self.git('branch','main',self.c['base'])
        self.c.update(reuse_only=True,reuse_ref='refs/heads/main',protected_worktrees=[str(self.repo)])
        self.auto.add(self.item(),'operator-policy');self.auto.tick();self.auto.tick()
        self.assertEqual(len(self.api.creates),0)
        self.assertEqual(len(self.api.posts),0)
        self.assertEqual(self.dispatcher.db.execute("SELECT state FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0],'pending')
        with self.assertRaisesRegex(DispatchError,'forbids creating'):
            self.auto.new_worker('unexpected','auto-forbidden')

    def test_three_completion_cycles_refill_without_a_planning_operator(self):
        self.auto.add(self.item(),'operator-policy')
        original=[]
        for n in range(3):
            self.auto.tick();self.batch.tick(self.at)
            task=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE state='queued' ORDER BY rowid DESC LIMIT 1").fetchone()[0]
            next_item=self.item('fix-followup-'+str(n))
            original.append(self.finish(task,[next_item]))
            self.auto=Autonomy(self.dispatcher,self.c,activity=lambda root:True)  # Process restart.
        self.auto.tick();self.batch.tick(self.at)
        self.assertEqual(self.dispatcher.db.execute("SELECT count(*) FROM autonomy_seen").fetchone()[0],3)
        self.assertEqual(self.dispatcher.db.execute("SELECT count(*) FROM queued WHERE state='active'").fetchone()[0],1)
        self.assertEqual(len(self.api.posts),4)
        for tree,tip in original:
            self.assertEqual(subprocess.check_output(['git','-C',str(tree),'rev-parse','HEAD'],text=True).strip(),tip)
        self.assertEqual(self.dispatcher.db.execute("SELECT count(*) FROM autonomy_item WHERE json_extract(detail,'$.new_worktree') IS NOT NULL").fetchone()[0],3)

    def test_operator_can_forbid_followups_even_after_archive(self):
        self.git('branch','main',self.c['base'])
        self.c.update(reuse_ref='refs/heads/main', native_profiles={'private-cycle':'Ordinary transactions'},
                      native_scopes=['tests'], standing_native_profiles={'private-cycle':['tests']})
        item = dict(self.item(), followups='none')
        with self.assertRaisesRegex(DispatchError,'schema mismatch'):
            self.auto.add(item,'worker')
        with self.assertRaisesRegex(DispatchError,'schema mismatch'):
            self.auto.add(dict(item,followups=False),'operator-policy')
        self.auto.add(item,'operator-policy')
        self.auto.tick(); self.batch.tick(self.at)
        db = self.dispatcher.db
        task = db.execute("SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        self.assertIn('empty tasks array',self.dispatcher.task(task)['payload'])
        _,tip = self.finish(task,[self.item('next-fixture'),dict(self.item('next-native'),kind='private-cycle')])
        self.git('update-ref','refs/heads/main',tip)
        self.auto = Autonomy(self.dispatcher,self.c,activity=lambda root:True)
        self.auto.consume(report(self.ledger))
        detail = json.loads(db.execute('SELECT detail FROM autonomy_seen WHERE task_id=?',(task,)).fetchone()[0])
        self.assertEqual(detail['accepted'],[])
        self.assertEqual(detail['rejected'],['Parent assignment forbids follow-ups'])
        self.assertEqual(db.execute('SELECT count(*) FROM autonomy_item').fetchone()[0],1)

    def test_managed_intake_binds_after_integration_without_starving_ready_work(self):
        self.git('branch','main',self.c['base'])
        self.c.update(managed_worktrees=str(self.aroot), reuse_ref='refs/heads/main', backlog=1)
        self.auto.add(self.item('parent'),'operator-policy')
        self.auto.tick()
        self.batch.tick(self.at)
        def row(key):
            return self.dispatcher.db.execute('SELECT * FROM autonomy_item WHERE key=?',(key,)).fetchone()
        parent = row('parent')['task_id']
        self.assertEqual(row('parent')['state'],'queued',dict(row('parent')))
        _,tip = self.finish(parent,[])
        edge = {'task':parent, 'when':'integrated'}
        self.auto.add(self.item('wait-for-main',[edge]),'operator-policy')
        self.auto.add(self.item('independent'),'operator-policy')
        self.auto.tick()
        waiting = row('wait-for-main')
        self.assertEqual(waiting['state'],'pending')
        self.assertIsNone(waiting['task_id'])
        self.assertIn(parent,json.loads(waiting['detail'])['wait'])
        self.assertEqual(row('independent')['state'],'queued')
        self.assertFalse(self.batch.dependencies.intake_wait([dict(edge,when='approved')]))
        self.git('update-ref','refs/heads/main',tip)
        self.assertTrue(self.auto.ready_to_prepare(waiting))
        self.c['backlog'] = 2
        self.auto.tick()
        queued = row('wait-for-main')
        self.assertEqual(queued['state'],'queued')
        self.assertEqual(self.batch.dependencies.states(queued['task_id'])[0]['state'],'satisfied')
        self.assertEqual(json.loads(queued['payload'])['dependencies'],[edge])
        self.assertTrue(self.auto.ready_to_prepare({'state':'enqueue_wait'}))

    def test_native_followup_waits_for_its_own_parent_integration(self):
        self.git('branch','main',self.c['base'])
        self.c.update(reuse_ref='refs/heads/main', native_profiles={'private-cycle':'Only ordinary isolated transactions'},
                      native_scopes=['tests'], native_operator_seeds_only=True,
                      standing_native_profiles={'private-cycle':['tests']})
        self.auto.add(self.item(),'operator-policy')
        self.auto.tick(); self.batch.tick(self.at)
        task = self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        requested = [dict(self.item('next-native'),kind='private-cycle',dependencies=[{'task':task,'when':'verified'}]),
                     dict(self.item('missing-parent'),kind='private-cycle')]
        _,tip = self.finish(task,requested)
        self.auto.tick(); self.batch.tick(self.at)
        for key in ('next-native','missing-parent'):
            row = self.dispatcher.db.execute('SELECT payload,task_id FROM autonomy_item WHERE key=?',(key,)).fetchone()
            self.assertEqual(json.loads(row['payload'])['dependencies'],[{'task':task,'when':'integrated'}])
            self.assertIsNone(self.dispatcher.db.execute('SELECT 1 FROM task WHERE id=?',(row['task_id'],)).fetchone())
        frozen = json.loads(self.git('show',tip+':integration/'+task+'/followups.json'))
        self.assertEqual(frozen['tasks'],requested)
        self.git('update-ref','refs/heads/main',tip)
        self.batch.tick(self.at)
        for key in ('next-native','missing-parent'):
            followup = self.dispatcher.db.execute('SELECT task_id FROM autonomy_item WHERE key=?',(key,)).fetchone()[0]
            self.assertEqual(self.dispatcher.task(followup)['state'],'admitted')

    def test_duplicate_key_and_restart_do_not_duplicate_dispatch(self):
        self.auto.add(self.item(),'operator-policy');self.auto.tick();self.batch.tick(self.at)
        self.auto.tick();self.batch.tick(self.at)
        # A planner may queue independently, but never resubmits the original task.
        task='auto-'+digest([self.c['id'],'fix-test-one'])[:24]
        self.assertEqual(self.dispatcher.db.execute('SELECT count(*) FROM queued WHERE task_id=?',(task,)).fetchone()[0],1)
        changed=self.item();changed['objective']+=' Different request.'
        with self.assertRaisesRegex(DispatchError,'different proposal'):self.auto.add(changed,'agent')

    def test_one_rejected_proposal_does_not_block_an_independent_one(self):
        self.auto.add(self.item(),'operator-policy');self.auto.tick();self.batch.tick(self.at)
        task=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        bad=self.item('bad-scope');bad['scope']='new-discovery'
        self.finish(task,[bad,self.item('good-followup')]);self.auto.tick()
        row=self.dispatcher.db.execute("SELECT detail FROM autonomy_seen WHERE task_id=?",(task,)).fetchone()
        self.assertEqual(len(json.loads(row[0])['rejected']),1)
        self.assertIsNotNone(self.dispatcher.db.execute("SELECT 1 FROM autonomy_item WHERE key='good-followup'").fetchone())

    def test_only_all_host_read_requests_on_an_active_offline_delivery_are_rejected(self):
        self.auto.add(self.item(),'operator-policy')
        self.auto.tick()
        self.batch.tick(self.at)
        self.api.finish(terminal=None)
        self.api.sessions['ses_fixture']['active']=True
        self.batch.tick(self.at)
        self.c['managed_worktrees']=str(self.root)
        db=self.dispatcher.db
        task,sid,cursor=db.execute("SELECT id,session_id,cursor FROM task").fetchone()
        requests=[]
        replies=[]
        class Waiting:
            def json(_,method,path,payload=None):
                if method=='GET':
                    return {'data':requests[:]}
                replies.append((path,payload))
                requests.clear()  # a rejection also answers siblings
            def tail(_,session):
                return cursor
        self.dispatcher.client_factory=lambda _:Waiting()
        req=dict(id='per_first',sessionID=sid,source=dict(type='tool'),action='read',
                 resources=[str(Path(self.ledger).parent/'builds'/'old'/'report')])
        def check():
            return self.auto.offline_permissions()
        for other in (dict(action='write'),dict(resources=['README.md']),dict(sessionID='ses_other'),
                      dict(resources=[req['resources'][0]+'/../../unrelated']),dict(source={})):
            requests[:]=[req,dict(req,id='per_other',**other)]
            self.assertEqual(check()[0]['status'],'pending')
        requests[:]=[req,dict(req,id='per_second')]
        with patch.object(self.auto,'admission_gate',return_value='outside_window'):
            self.assertEqual(check()[0]['status'],'pending')
        with patch.object(Waiting,'tail',return_value=cursor+1):
            self.assertEqual(check()[0]['status'],'pending')
        db.execute("UPDATE task SET hazard='moved'")
        self.assertEqual(check(),[])
        db.execute("UPDATE task SET hazard=NULL")
        self.assertFalse(replies)
        with patch.object(self.auto,'admission_gate',return_value=None):
            self.assertEqual(check(),[dict(task=task,status='rejected_host_read',count=2)])
        self.assertEqual(check(),[])
        self.assertEqual(len(replies),1)
        self.assertEqual(replies[0][0],'/api/session/'+sid+'/permission/per_first/reply')
        self.assertEqual(replies[0][1]['decision'],'reject')

    def test_empty_idle_planner_releases_capacity_without_resubmission(self):
        class LostBeforeAdmission(test_shadow.Client):
            def json(self, method, path, payload=None):
                if method=='POST' and path.endswith('/prompt'):
                    raise DispatchError('No admission')
                return super().json(method,path,payload)

        self.configure(capacity=1)
        self.auto.tick()
        self.dispatcher.client_factory = lambda _: LostBeforeAdmission(self.api)
        self.batch.tick(self.at)
        self.batch.tick(self.at)
        db = self.dispatcher.db
        task, = db.execute("SELECT task_id FROM autonomy_item WHERE source='planner'").fetchone()
        unit = self.life.unit(task)
        with self.assertRaisesRegex(DispatchError, 'matching empty'):
            self.batch.defer_idle(task, 'Wrong purpose', empty_purpose='shadow_review')
        changed = self.repo/'unexpected.txt'
        changed.write_text('possible effect')
        self.auto.tick()
        self.assertEqual(self.batch.availability('gpu',self.at),'capacity')
        changed.unlink()
        self.auto.tick()
        self.auto.tick()
        self.assertEqual(self.life.unit(task),unit)
        self.assertEqual([tuple(r) for r in db.execute('SELECT task_id,state FROM queued')],[(task,'deferred')])
        self.assertEqual(db.execute("SELECT state FROM autonomy_item").fetchone()[0],'held')
        self.assertIsNone(self.batch.availability('gpu',self.at))
        self.api.sessions['ses_fixture']['inbox']['msg_late'] = {'id':'msg_late'}
        self.assertEqual(self.batch.availability('gpu',self.at),'capacity')

    def test_no_work_planner_is_not_repeated_by_clock_ticks(self):
        self.auto.tick();self.batch.tick(self.at)
        task=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE source='planner'").fetchone()[0]
        self.finish(task,[]);self.auto.tick();self.auto.tick()
        self.assertEqual(self.dispatcher.db.execute("SELECT count(*) FROM autonomy_item WHERE source='planner'").fetchone()[0],1)

    def test_planning_prompt_matches_the_two_file_grant(self):
        self.auto.tick()
        spec, = self.dispatcher.db.execute('SELECT spec FROM queued').fetchone()
        spec = json.loads(spec)
        prompt = spec['text'].split('\nOperator-policy-bound task data:\n')[0]
        self.assertEqual(spec['purpose'], 'planning')
        self.assertEqual(len(spec['paths']), 2)
        for path in spec['paths']:
            self.assertIn(path, prompt)
        self.assertNotIn('artifact-sha256.json', prompt)
        self.assertIn('artifact-sha256.json', self.auto.prompt(self.item(), 'delivery-1', 'operator-policy'))

    def test_generated_prompts_follow_assigned_inputs_and_retention(self):
        self.managed_options()
        item = dict(self.item(), kind='offline', references=['selection.md'])
        for source in ('planner', 'operator-policy'):
            text = self.auto.prompt(item, 'auto-example', source)
            instructions, data = text.split('Operator-policy-bound task data:', 1)
            self.assertEqual(json.loads(data)['references'], ['selection.md'])
            self.assertNotIn('Read AGENTS.md and HANDOVER.md', instructions)
            self.assertIn('reference_origins', instructions)
            self.assertIn('Preserve failed output and exit before retrying', instructions)
            self.assertIn('routine offline successes', instructions)
            self.assertIn('OpenCode-Task: auto-example', instructions)
            self.assertIn('only for the specific context needed', instructions)
            if source == 'planner':
                self.assertIn('pinned planning input as the active roadmap', instructions)
                self.assertIn('Make no implementation changes', instructions)
                self.assertNotIn('artifact-sha256.json', instructions)
            else:
                self.assertIn('artifact-sha256.json', instructions)
                self.assertIn('each original task with its exact tip', instructions)

    def test_prompt_distinguishes_queued_intake_from_deferred_dispatch(self):
        self.auto.add(self.item(), 'operator-policy')
        self.auto.tick()
        task = self.dispatcher.db.execute(
            "SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        self.batch.defer_pending(task, 'Superseded by an integrated delivery')
        before = tuple(self.dispatcher.db.execute(
            'SELECT * FROM queued WHERE task_id=?', (task,)).fetchone())
        prompt = self.auto.prompt(self.item(), 'planner-fixture', 'planner')
        context = json.loads(prompt.split('Operator-policy-bound task data:\n', 1)[1])
        item = next(item for item in context['known_work'] if item['task_id'] == task)
        self.assertEqual(item['state'], 'queued')
        self.assertEqual(item['queue_state'], 'deferred')
        self.assertFalse(item['worktree_reserved'])
        self.assertNotIn(task, [item['task_id'] for item in context['current_assignments']])
        self.assertEqual(tuple(self.dispatcher.db.execute(
            'SELECT * FROM queued WHERE task_id=?', (task,)).fetchone()), before)

    def test_prompt_preserves_the_live_blocked_assignment(self):
        self.auto.add(self.item(), 'operator-policy')
        self.auto.tick()
        task = self.dispatcher.db.execute(
            "SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        self.batch.save(task, 'blocked', 'Retain the actual unresolved effects hold')
        prompt = self.auto.prompt(self.item(), 'planner-fixture', 'planner')
        context = json.loads(prompt.split('Operator-policy-bound task data:\n', 1)[1])
        item = next(item for item in context['known_work'] if item['task_id'] == task)
        self.assertEqual(item['state'], 'queued')
        self.assertEqual(item['queue_state'], 'blocked')
        self.assertTrue(item['worktree_reserved'])
        self.assertIn(task, [item['task_id'] for item in context['current_assignments']])
        self.assertEqual(self.dispatcher.db.execute(
            'SELECT state,issue FROM queued WHERE task_id=?', (task,)).fetchone()[1],
            'Retain the actual unresolved effects hold')

    def test_prompt_budget_keeps_pins_and_live_ownership_with_large_history(self):
        from dispatch import MAX_TASK_TEXT_BYTES
        value = self.item()
        self.auto.add(value, 'operator-policy')
        self.auto.tick()
        task = self.dispatcher.db.execute(
            "SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        self.batch.save(task, 'blocked', 'Unresolved effects')
        self.dispatcher.db.executemany(
            'INSERT INTO autonomy_item VALUES (?, ?, ?, ?, NULL, ?, ?, ?)',
            [('fixture', f'old-{i:04d}-' + 'x'*45, '{}', 'completed',
              'operator-policy', '{}', '2020-01-01T00:00:00+00:00') for i in range(500)])
        value = {**value, 'dependencies':[{'task':task, 'when':'integrated'}]}
        prompt = self.auto.prompt(value, 'delivery-next', 'operator-policy')
        self.assertLessEqual(len(prompt.encode()), MAX_TASK_TEXT_BYTES)
        context = json.loads(prompt.split('Operator-policy-bound task data:\n', 1)[1])
        self.assertEqual(context['objective'], value['objective'])
        self.assertEqual(context['dependencies'], value['dependencies'])
        self.assertEqual(context['reference_origins'], {'README.md':self.c['base']})
        self.assertGreater(context['context_available_counts']['known_work'],
                           len(context['known_work']))
        held = next(item for item in context['known_work'] if item['task_id']==task)
        self.assertEqual(held['queue_state'], 'blocked')
        self.assertTrue(held['worktree_reserved'])

    def test_terminal_delivery_keeps_pins_ownership_and_parents_without_queue_history(self):
        item = self.item(dependencies=[{'task':'prior', 'when':'verified'}])
        self.dispatcher.db.executemany(
            'INSERT INTO autonomy_item VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            [('fixture', task, '{}', 'completed', task, 'operator-policy', '{}', self.until)
             for task in ('prior', 'unrelated', 'held')])
        self.dispatcher.db.execute("INSERT INTO autonomy_seen VALUES ('fixture','unrelated','tip','{}')")
        snap = dict(tasks=[dict(task_id='held', queue_state='blocked',worktree_reserved=True)],
                    ready_receipts=[dict(task_id=k,final_commit='tip-'+k) for k in ('prior','unrelated')])
        def context(source='operator-policy', **changes):
            with patch('autonomy.report', return_value=snap):
                text = self.auto.prompt({**item, **changes}, 'delivery-next', source)
            return json.loads(text.split('Operator-policy-bound task data:\n',1)[1])
        full = context()
        for kind in ('fixture','offline'):
            compact = context(kind=kind, followups='none')
            for key in ('dependencies','references','current_assignments','context_available_counts'):
                self.assertEqual(full[key], compact[key])
            self.assertEqual({r['task_id'] for r in compact['known_work']}, {'prior','held'})
            self.assertTrue(next(r for r in compact['known_work'] if r['task_id']=='held')['worktree_reserved'])
            self.assertEqual([r['commit'] for r in compact['completed_deliveries']], ['tip-prior'])
            self.assertEqual(compact['proposal_feedback'], [])
        for data in (full, context('planner'), context(kind='native', followups='none')):
            self.assertIn('unrelated',[r['task_id'] for r in data['known_work']])
            self.assertTrue(data['proposal_feedback'])

    def test_managed_planner_skips_only_processed_followups_at_the_verified_tip(self):
        self.managed_options()
        db = self.dispatcher.db
        receipts = []
        for name in ('accepted','empty','rejected','changed','unseen'):
            db.execute("INSERT INTO autonomy_item VALUES ('fixture',?,'{}','completed',?,'operator-policy','{}',?)",
                       (name,name,self.until))
            receipts.append(dict(task_id=name, final_commit='new' if name=='changed' else 'tip'))
            if name != 'unseen':
                detail = dict(commit='tip',accepted=['next'] if name=='accepted' else [],
                              rejected=['reason'] if name=='rejected' else [])
                db.execute("INSERT INTO autonomy_seen VALUES ('fixture',?,'tip',?)",(name,json.dumps(detail)))
        with patch('autonomy.report',return_value=dict(tasks=[],ready_receipts=receipts)):
            prompt = self.auto.prompt(self.item(), 'plan', 'planner')
        data = json.loads(prompt.split('Operator-policy-bound task data:\n',1)[1])
        self.assertEqual(data['processed_followup_count'],2)
        self.assertEqual({r['task'] for r in data['completed_deliveries']},{'rejected','changed','unseen'})
        self.assertEqual([r['task'] for r in data['proposal_feedback']],['rejected'])
        self.assertEqual(len(data['known_work']),5)

    def test_planner_uses_an_authorized_offline_scope_with_seed_only_scopes_first(self):
        self.c.update(scopes={'defensive-known-corrections':'Operator-seeded corrections',
                              'native-ordinary':'Pinned native tasks', 'tests':'Offline release fixtures'},
                      operator_seed_scopes=['defensive-known-corrections'], native_scopes=['native-ordinary'])
        self.auto.tick()
        row = self.dispatcher.db.execute("SELECT payload,state FROM autonomy_item WHERE source='planner'").fetchone()
        self.assertEqual((json.loads(row['payload'])['scope'], row['state']), ('tests','queued'))

    def test_seed_only_policy_keeps_operator_work_available(self):
        self.c['operator_seed_scopes'] = ['tests']
        self.assertEqual(self.auto.tick()['state'], 'planning_requires_operator_seed')
        self.assertIsNone(self.dispatcher.db.execute("SELECT 1 FROM autonomy_item WHERE source='planner'").fetchone())
        self.auto.add(self.item(), 'operator-policy')
        self.auto.tick()
        self.batch.tick(self.at)
        self.assertEqual(self.dispatcher.db.execute("SELECT state FROM queued").fetchone()[0], 'active')

    def test_followup_can_pin_a_new_artifact_in_its_verified_parent(self):
        self.auto.add(self.item(),'operator-policy');self.auto.tick();self.batch.tick(self.at)
        task=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        child=self.item('validate-new-artifact');child['references']=['integration/'+task+'/README.md']
        tree,tip=self.finish(task,[child]);self.auto.tick()
        row=self.dispatcher.db.execute("SELECT detail,payload FROM autonomy_item WHERE key='validate-new-artifact'").fetchone()
        self.assertEqual(json.loads(row[0])['reference_origins'],{child['references'][0]:tip})
        missing=self.item('missing-parent-file');missing['references']=['integration/not-a-real-file']
        with self.assertRaisesRegex(DispatchError,'Reference missing'):self.auto.add(missing,task)

    def test_interrupted_empty_creation_needs_newer_plan_and_idle_session(self):
        self.managed_options()
        db = self.dispatcher.db
        key = 'propose-interrupted'
        item = dict(self.item(key), kind='offline')
        self.auto.add(item, 'planner')
        task = 'auto-'+digest([self.c['id'],key])[:24]
        with patch.object(self.auto, 'activity', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.auto.new_worker(key, task, item)
        def state():
            self.auto.settle_obsolete_creations()
            return db.execute('SELECT state FROM autonomy_item WHERE key=?',(key,)).fetchone()[0]
        self.assertEqual(state(), 'creating_session')
        self.auto.add(dict(item, key='propose-later'), 'planner')
        self.auto.save('propose-later', 'completed', {}, 'later')
        client = test_shadow.Client(self.api)
        with patch.object(self.dispatcher,'client_factory',return_value=client), \
                patch.object(client,'idle',create=True,return_value=False) as idle, \
                patch.object(client,'tail',create=True,return_value=0) as tail:
            self.assertEqual(state(), 'creating_session')
            idle.return_value = True
            tail.return_value = 1
            self.assertEqual(state(), 'creating_session')
            tail.return_value = 0
            db.execute("INSERT INTO registry SELECT ?,snapshot FROM registry WHERE name='worker'", (task,))
            self.assertEqual(state(), 'creating_session')
            db.execute("DELETE FROM registry WHERE name=?", (task,))
            self.assertEqual(state(), 'superseded')
            self.assertEqual(state(), 'superseded')
        self.assertEqual(len(self.api.creates), 1)
        self.assertTrue((self.aroot/task).is_dir())
        self.assertFalse(db.execute('SELECT 1 FROM queued').fetchone())

    def test_lost_create_reply_is_held_and_never_replayed(self):
        self.c['workers']=[];self.api.lose_create=True
        self.auto.add(self.item(),'operator-policy');self.auto.tick()
        self.assertEqual(len(self.api.creates),1)
        # Stop unrelated proposal generation in this fixture; the interrupted item's intent stays held.
        self.c['until']=(self.at-timedelta(seconds=1)).isoformat()
        self.auto.tick()
        self.assertEqual(len(self.api.creates),1)
        self.assertEqual(self.dispatcher.db.execute("SELECT state FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0],'held')

    def test_unsent_creation_quarantine_does_not_repeat_or_rekey_work(self):
        self.managed_options()
        key = self.item()['key']
        self.auto.add(self.item(), 'operator-policy')
        db = self.dispatcher.db
        with patch.object(self.auto, 'worker', return_value=None):
            client = test_shadow.Client(self.api)
            original = client.json
            def lost(method, path, *args):
                if method == 'POST' and path == '/api/session':
                    raise DispatchError('API POST connection failed; outcome may be unknown')
                return original(method,path,*args)
            with patch.object(self.dispatcher,'client_factory',return_value=client), patch.object(client,'json') as api:
                api.side_effect = lost
                self.auto.tick()
                row = db.execute("SELECT * FROM autonomy_item WHERE key=?", (key,)).fetchone()
                self.assertEqual(row['state'],'held')
                detail = json.loads(row['detail'])
                api.side_effect = None
                self.assertFalse(self.auto.reassign_unsent(key))  # Session exists.
                api.side_effect = DispatchError('API GET failed: HTTP 503')
                self.assertFalse(self.auto.reassign_unsent(key))
                api.side_effect = DispatchError('API GET failed: HTTP 404')
                db.execute("INSERT INTO registry SELECT ?,snapshot FROM registry WHERE name='worker'",(row['task_id'],))
                self.assertFalse(self.auto.reassign_unsent(key))
                db.execute("DELETE FROM registry WHERE name=?",(row['task_id'],))
                self.assertTrue(self.auto.reassign_unsent(key))
                self.assertFalse(self.auto.reassign_unsent(key))
            self.auto.tick()
        updated = db.execute("SELECT * FROM autonomy_item WHERE key=?", (key,)).fetchone()
        self.assertEqual((updated['task_id'], updated['state']), (row['task_id'],'queued'))
        self.assertEqual(json.loads(updated['detail'])['quarantined_creation']['session_id'],detail['session_id'])
        self.assertEqual(len(self.api.creates),1)
        self.assertNotEqual(self.api.creates[0]['id'],detail['session_id'])
        self.assertNotEqual(self.api.creates[0]['location']['directory'],detail['new_worktree'])
        self.assertTrue(Path(detail['new_worktree']).is_dir())
        self.assertEqual(db.execute('SELECT task_id FROM queued').fetchall()[0][0], row['task_id'])

    def test_busy_queue_write_resumes_the_already_prepared_worker(self):
        from batch import QueueBusy
        self.c['workers']=[]
        self.auto.add(self.item(),'operator-policy')
        with patch.object(self.auto.batch,'enqueue',side_effect=QueueBusy('Ledger busy')):
            with self.assertRaises(QueueBusy):
                self.auto.tick()
        waiting = self.dispatcher.db.execute("SELECT state,task_id,detail FROM autonomy_item WHERE key='fix-test-one'").fetchone()
        self.assertEqual(waiting['state'],'enqueue_wait')
        self.assertEqual(self.auto.prepared_worktrees(),{json.loads(waiting['detail'])['new_worktree']})
        self.assertIsNone(self.dispatcher.db.execute('SELECT 1 FROM queued').fetchone())
        self.assertEqual(len(self.api.creates),1)
        Autonomy(self.dispatcher,self.c,activity=lambda root:True).tick()
        self.assertEqual(self.dispatcher.db.execute('SELECT task_id,state FROM queued').fetchone()[:],
                         (waiting['task_id'],'pending'))
        self.assertEqual(len(self.api.creates),1)

    def test_recorded_seed_does_not_repeat_reference_lookup(self):
        seed=self.item()
        self.assertTrue(self.auto.add(seed,'operator-policy'))
        with patch('autonomy.git',side_effect=AssertionError('Existing seed already has reference pins')):
            self.assertFalse(self.auto.add(seed,'operator-policy'))
            with self.assertRaisesRegex(DispatchError,'different proposal'):
                self.auto.add({**seed,'objective':seed['objective']+' Changed objective.'},'operator-policy')

    def test_protected_or_active_existing_tree_is_not_written(self):
        self.c['protected_worktrees']=[str(self.repo)]
        before=self.git('rev-parse','HEAD')
        self.auto.add(self.item(),'operator-policy');self.auto.tick()
        task=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        reg=json.loads(self.dispatcher.db.execute('SELECT snapshot FROM registry WHERE name=?',(task,)).fetchone()[0])
        self.assertNotEqual(reg['worktree'],str(self.repo));self.assertEqual(self.git('rev-parse','HEAD'),before)

    def test_approval_dependency_survives_refill_and_independent_work_admits(self):
        self.auto.add(self.item('prerequisite'),'operator-policy');self.auto.tick();self.batch.tick(self.at)
        parent=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='prerequisite'").fetchone()[0]
        self.finish(parent,[])
        self.auto.add(self.item('gated-work',[{'task':parent,'when':'approved'}]),parent)
        self.auto.add(self.item('independent-work'),parent)
        self.auto.tick();self.batch.tick(self.at)
        items=dict(self.dispatcher.db.execute('SELECT key,task_id FROM autonomy_item'))
        self.assertEqual(self.dispatcher.db.execute('SELECT state FROM queued WHERE task_id=?',(items['gated-work'],)).fetchone()[0],'pending')
        self.assertEqual(self.dispatcher.db.execute('SELECT state FROM queued WHERE task_id=?',(items['independent-work'],)).fetchone()[0],'active')

    def test_malformed_scope_paths_and_recipe_are_rejected(self):
        for mutate in [lambda v:v.update(kind='native'),lambda v:v.update(scope='unknown'),
                       lambda v:v.update(references=['../outside']),lambda v:v.update(key='../../escape')]:
            value=self.item();mutate(value)
            with self.assertRaises(DispatchError):proposal(value,self.c)

    def test_completed_inference_releases_only_capacity_not_the_dirty_unit(self):
        self.batch.enqueue('old-completed','worker','Complete without a commit.',['README.md'],self.policy)
        self.batch.tick(self.at);self.api.finish();self.batch.tick(self.at)
        self.assertEqual(self.batch.life.unit('old-completed')['stage'],'needs_review')
        pool=report(self.ledger,live=True,client_factory=self.dispatcher.client_factory)['pools'][0]
        self.assertEqual(pool['occupied'],0)
        with self.assertRaisesRegex(DispatchError,'reserves'):
            self.dispatcher.check_lease(__import__('dispatch').identity(self.repo))
        # New foreign input destroys the settled-tail proof; it must reserve inference again.
        self.api.append('ses_fixture','session.inbox.enqueued',inboxID='foreign',item={'type':'user'})
        pool=report(self.ledger,live=True,client_factory=self.dispatcher.client_factory)['pools'][0]
        self.assertEqual(pool['occupied'],1)

    def test_managed_archive_status_does_not_request_blanket_human_review(self):
        import contextlib, io
        from runner import request_stop
        root = self.root/'archive-run'
        path = self.aroot/'policy.json'
        self.c.update(managed_worktrees=str(self.root), reuse_ref='refs/heads/fixture', until=None,
                      archive_scopes=['tests'], shadow_policy=str(self.aroot/'shadow.json'))
        path.write_text(json.dumps(self.c))
        path.chmod(0o600)
        def tick(*,compact):
            request_stop(self.ledger, root)
            return {'phase':'paused','integration':'human_review_required'}
        log = io.StringIO()
        with patch('autonomy.Autonomy.tick',return_value={'state':'outside_window'}), \
                patch('batch.Batch.tick',side_effect=tick), contextlib.redirect_stdout(log):
            self.assertEqual(run(self.ledger,run_dir=root,continuous=True,interval=1,autonomy=str(path)),0)
        self.assertEqual(json.loads(log.getvalue())['integration'],'scoped_review_and_archive')

    def test_continuous_observer_keeps_watching_a_closed_admission_window(self):
        from runner import request_stop
        path = self.aroot/'policy.json'
        self.c.update(managed_worktrees=str(self.root), reuse_ref='refs/heads/fixture', until=None)
        path.write_text(json.dumps(self.c))
        path.chmod(0o600)
        root = self.root/'standing-run'
        def tick(*, compact):
            self.assertTrue(compact)
            request_stop(self.ledger, root)
            return {'phase':'paused'}
        with patch('autonomy.Autonomy.tick', return_value={'state':'outside_window'}), patch('batch.Batch.tick', side_effect=tick):
            self.assertEqual(run(self.ledger,run_dir=root,continuous=True,interval=1,autonomy=str(path)),0)
        state = json.loads((root/'state.json').read_text())
        self.assertEqual(state['phase'],'waiting')
        self.assertEqual(state['exit_reason'],'observer_stop_requested')
        self.assertIsNone(state['deadline'])

    def test_explicit_weekend_observer_window_is_supported(self):
        deadline=(self.at+timedelta(days=3)).isoformat()
        with patch('batch.Batch.tick',return_value={'phase':'complete'}):
            self.assertEqual(run(self.ledger,run_dir=self.root/'weekend-run',until=deadline),0)
        with self.assertRaises(DispatchError):
            run(self.ledger,run_dir=self.root/'too-long',until=(self.at+timedelta(days=8)).isoformat())

    def test_reuse_intake_wait_survives_batch_holds_but_not_resource_cutoff(self):
        self.c.update(reuse_only=True,reuse_ref='refs/heads/fixture')
        path=self.aroot/'policy.json';path.write_text(json.dumps(self.c));path.chmod(0o600)
        waiting={'state':'observing','items':{'pending':1}}
        with patch('autonomy.Autonomy.tick',return_value=waiting), patch('batch.Batch.tick',return_value={'phase':'blocked'}):
            self.assertEqual(run(self.ledger,run_dir=self.root/'reuse-wait',seconds=1,interval=1,autonomy=str(path)),2)
        state=json.loads((self.root/'reuse-wait/state.json').read_text())
        self.assertEqual(state['exit_reason'],'observer_deadline')
        with patch('autonomy.Autonomy.tick',return_value=waiting), patch('batch.Batch.tick',return_value={'phase':'outside_window'}):
            self.assertEqual(run(self.ledger,run_dir=self.root/'reuse-cutoff',seconds=1,autonomy=str(path)),2)
        state=json.loads((self.root/'reuse-cutoff/state.json').read_text())
        self.assertEqual(state['exit_reason'],'batch_outside_window')

    def test_last_planner_completion_gets_another_intake_pass(self):
        path=self.aroot/'policy.json';path.write_text(json.dumps(self.c));path.chmod(0o600)
        snapshots=[{'state':'awaiting_proposals'}, {'state':'observing','items':{'pending':0}}]
        with patch('autonomy.Autonomy.tick',side_effect=snapshots) as intake, patch('batch.Batch.tick',return_value={'phase':'blocked'}):
            self.assertEqual(run(self.ledger,run_dir=self.root/'last-planner',seconds=3,interval=1,autonomy=str(path)),1)
        self.assertEqual(intake.call_count,2)
        self.assertEqual(json.loads((self.root/'last-planner/state.json').read_text())['exit_reason'],'batch_blocked')

    def test_fresh_verified_result_is_consumed_before_stopping(self):
        self.auto.add(self.item(),'operator-policy');self.auto.tick();self.batch.tick(self.at)
        task=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='fix-test-one'").fetchone()[0]
        self.finish(task,[])
        path=self.aroot/'policy.json';path.write_text(json.dumps(self.c));path.chmod(0o600)
        snapshot={'state':'observing','items':{'queued':1}}
        with patch('autonomy.Autonomy.tick',return_value=snapshot), patch('batch.Batch.tick',return_value={'phase':'blocked'}):
            self.assertEqual(run(self.ledger,run_dir=self.root/'fresh-result',seconds=1,interval=1,autonomy=str(path)),2)
        self.auto.consume(report(self.ledger))
        with patch('autonomy.Autonomy.tick',return_value=snapshot), patch('batch.Batch.tick',return_value={'phase':'blocked'}):
            self.assertEqual(run(self.ledger,run_dir=self.root/'consumed-result',seconds=1,autonomy=str(path)),1)
        self.assertEqual(json.loads((self.root/'consumed-result/state.json').read_text())['exit_reason'],'batch_blocked')
        self.assertEqual(len(self.api.posts),1)  # No retry of the completed assignment.

    def test_operator_only_native_recipe_and_excluded_proposal(self):
        self.c.update(native_profiles={'smoke':'Pinned ordinary smoke'}, native_scopes=['tests'],
                      native_operator_seeds_only=True, excluded_work={'unapproved':'Outside fixture scope'})
        with self.assertRaisesRegex(DispatchError, 'Outside fixture scope'):
            self.auto.add(self.item('unapproved'), 'planner')
        native = {**self.item('native-smoke'), 'kind': 'smoke'}
        with self.assertRaisesRegex(DispatchError, 'operator seed'):
            self.auto.add(native, 'planner')
        self.assertTrue(self.auto.add(native, 'operator-policy'))
        self.assertTrue(self.auto.add(self.item('independent-fixture'), 'planner'))
        self.c['operator_seed_scopes'] = ['tests']
        with self.assertRaisesRegex(DispatchError, 'scope requires a pinned operator seed'):
            self.auto.add(self.item('operator-scoped'), 'planner')
        self.assertTrue(self.auto.add(self.item('operator-scoped'), 'operator-policy'))

    def test_unavailable_shadow_does_not_block_delivery(self):
        self.c.update(shadow_policy=str(self.aroot/'missing.json'), seeds=[self.item()])
        result = self.auto.tick()
        self.assertIn('shadow_issue', result)
        self.assertEqual(result['items'], {'queued': 1})
        self.batch.tick(self.at)
        self.assertEqual(len(self.api.posts), 1)

    def test_standing_native_followup_uses_only_its_profile_scope_and_integrated_dependency(self):
        self.c['scopes']['other'] = 'Independent fixtures'
        self.c.update(native_profiles={'smoke':'Private ordinary smoke'},native_scopes=['tests','other'],
                      native_operator_seeds_only=True,standing_native_profiles={'smoke':['tests']})
        self.auto.add(self.item('prepare-smoke'),'operator-policy'); self.auto.tick()
        parent, = self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='prepare-smoke'").fetchone()
        item = {**self.item('ordinary-smoke'), 'kind':'smoke'}
        with self.assertRaisesRegex(DispatchError,'integrated prerequisite'):
            self.auto.add(item,'planner')
        item['dependencies'] = [{'task':parent,'when':'integrated'}]
        with self.assertRaisesRegex(DispatchError,'standing recipe'):
            self.auto.add({**item,'scope':'other'},'planner')
        self.assertTrue(self.auto.add(item,'planner'))
        self.assertEqual(self.auto.batch.status()['tasks'][0]['task_id'],parent)

    def test_reviewed_native_hold_requires_exact_tail_review_and_checkout(self):
        reg,=self.dispatcher.db.execute("SELECT snapshot FROM registry WHERE name='worker'").fetchone()
        item={'id':'old-native','state':'uncertain','hazard':'Execution restarted; repeated effects require review',
              'terminal':'succeeded','issue':None,'enqueued':1,'delivered':1,
              'run_start':20,'delivery_run':10,'cursor':24,'registry':reg}
        self.c['reviewed_native_holds']={'old-native':{'head':self.git('rev-parse','HEAD'),
            'cursor':24,'through':30,'event_hash':'f'*64,'review_commit':self.git('rev-parse','HEAD')}}
        with patch('autonomy.settled_restart_tail',return_value='f'*64) as replay:
            self.assertTrue(self.auto.reviewed_native_hold(item))
            self.assertFalse(self.auto.reviewed_native_hold({**item,'cursor':25}))
            replay.return_value='0'*64
            self.assertFalse(self.auto.reviewed_native_hold(item))

    def test_final_review_completion_gets_another_collection_pass(self):
        path = self.aroot/'policy.json'
        path.write_text(json.dumps(self.c)); path.chmod(0o600)
        snapshots = [{'state':'observing','shadow_pending':True}, {'state':'observing'}]
        with patch('autonomy.Autonomy.tick', side_effect=snapshots) as intake, patch('batch.Batch.tick', return_value={'phase':'blocked'}):
            self.assertEqual(run(self.ledger, run_dir=self.root/'last-review', seconds=3, interval=1, autonomy=str(path)), 1)
        self.assertEqual(intake.call_count, 2)

    def test_policy_hash_is_frozen_on_observer_restart(self):
        path=self.aroot/'policy.json';path.write_text(json.dumps(self.c));path.chmod(0o600)
        run(self.ledger,run_dir=self.root/'policy-run',seconds=0,autonomy=str(path))
        altered={**self.c,'max_tasks':31};path.write_text(json.dumps(altered))
        with self.assertRaisesRegex(DispatchError,'policy changed'):
            run(self.ledger,run_dir=self.root/'policy-run')

    def test_delivery_prompt_pins_the_machine_envelopes(self):
        prompt=self.auto.prompt(self.item(),'auto-fixture','operator-policy')
        self.assertIn('"files":{"relative-name"',prompt)
        self.assertIn('exactly tasks and reason',prompt)
        self.assertIn('no top-level task field',prompt)
        self.assertIn('precedence over conflicting format suggestions',prompt)

    def test_native_recipe_needs_both_a_profile_and_an_explicit_scope(self):
        value=self.item();value['kind']='ol8-tests'
        self.c['native_profiles']={'ol8-tests':'Only the accepted payload in a new isolated worker.'}
        with self.assertRaisesRegex(DispatchError,'Native scope'):proposal(value,self.c)
        self.c['native_scopes']=['tests']
        self.assertEqual(proposal(value,self.c)['kind'],'ol8-tests')
        self.c['native_profiles']['ol8-tests']='Create only whack-TASK_ID in builds/TASK_ID.'
        prompt=self.auto.prompt(value,'auto-fixture','operator-policy')
        self.assertIn('whack-auto-fixture',prompt)
        self.assertNotIn('TASK_ID',prompt)
        self.assertIn('results.json must include',prompt)
        self.assertIn('profile_verdicts',prompt)

    def test_uncertain_native_scope_cannot_be_retried_under_another_key(self):
        self.c['native_profiles']={'ol8-tests':'Only an accepted payload in a new isolated worker.'}
        self.c['scopes']['other']='A different existing correction.'
        self.c['native_scopes']=['tests','other']
        value=self.item('native-first');value['kind']='ol8-tests'
        self.auto.add(value,'operator-policy');self.auto.tick();self.batch.tick(self.at)
        task=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='native-first'").fetchone()[0]
        binding=json.loads(self.dispatcher.task(task)['registry'])
        self.api.finish(binding['session_id'],terminal=None)
        self.api.append(binding['session_id'],'session.execution.failed')
        self.batch.tick(self.at)
        retry={**value,'key':'native-first-with-a-new-name'}
        with self.assertRaisesRegex(DispatchError,'Native effects in this dependency chain'):self.auto.add(retry,task)
        self.auto.add(self.item('offline-inspection'),'operator-policy')
        direct={**value,'key':'native-dependent','dependencies':[{'task':task,'when':'integrated'}]}
        with self.assertRaisesRegex(DispatchError,'dependency chain'):
            self.auto.add(direct,'operator-policy')
        same_scope={**value,'key':'native-independent-same-scope'}
        self.assertTrue(self.auto.add(same_scope,'operator-policy'))
        independent={**value,'key':'native-other-scope','scope':'other'}
        self.auto.add(independent,'operator-policy');self.auto.tick();self.batch.tick(self.at)
        other=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='native-other-scope'").fetchone()[0]
        self.assertEqual(self.dispatcher.task(other)['state'],'admitted')

    def test_verified_dependency_artifact_is_pinned_through_a_review_parent(self):
        self.auto.add(self.item('original-export'),'operator-policy');self.auto.tick();self.batch.tick(self.at)
        first=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='original-export'").fetchone()[0]
        review=self.item('independent-review',[{'task':first,'when':'verified'}])
        tree,tip=self.finish(first,[review]);self.auto.tick();self.batch.tick(self.at)
        second=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='independent-review'").fetchone()[0]
        child=self.item('consume-reviewed-export');child['references']=['integration/'+first+'/README.md']
        self.finish(second,[child]);self.auto.tick()
        row=self.dispatcher.db.execute("SELECT detail FROM autonomy_item WHERE key='consume-reviewed-export'").fetchone()
        self.assertEqual(json.loads(row[0])['reference_origins'],{child['references'][0]:tip})

    def test_extended_objective_requires_both_verified_repair_inputs(self):
        edges = [dict(task=t,when='verified') for t in ('newer','older')]
        value = dict(self.item('local-repair-newer',edges),followups='none',objective='X'*6800)
        self.assertEqual(proposal(value,self.c,operator=True), value)
        for override in [dict(key='other'),dict(dependencies=edges[:1]),dict(objective='X'*12001),
                         dict(dependencies=edges[:1]*2),dict(dependencies=[edges[0],dict(edges[1],when='approved')])]:
            with self.assertRaises(DispatchError):
                proposal({**value,**override},self.c,operator=True)
        with self.assertRaises(DispatchError):
            proposal({k:v for k,v in value.items() if k!='followups'},self.c)
        with self.assertRaisesRegex(DispatchError,'Missing verified repair parent'):
            self.auto.add(value,'operator-policy')

    def test_twenty_inputs_allow_verified_supplement_only(self):
        import hashlib
        refs = ['input'+str(i) for i in range(20)]
        for path in refs+['extra.log']:
            (self.repo/path).write_bytes(b'current')
        self.git('add','.')
        self.git('commit','-m','Reference fixtures')
        self.c['base']=self.git('rev-parse','HEAD')
        self.approve()
        self.auto.add(dict(self.item('original'),references=refs),'operator-policy')
        self.auto.tick()
        self.batch.tick(self.at)
        parent=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='original'").fetchone()[0]
        _,tip=self.finish(parent,[])
        key='local-repair-'+parent
        sha=hashlib.sha256(b'current').hexdigest()
        member='integration/'+parent+'/README.md'
        value=dict(self.item(key,[dict(task=parent,when='verified')]),followups='none',
                   references=refs+[member,'extra.log'],repair_evidence={'extra.log':sha})
        for evidence in ({}, {'extra.log':'0'*64},{'missing.log':sha},{member:sha},{refs[0]:sha}):
            with self.assertRaises(DispatchError):
                self.auto.add(dict(value,repair_evidence=evidence),'operator-policy')
        with self.assertRaises(DispatchError):
            proposal(value,self.c)
        self.auto.add(value,'operator-policy')
        row=self.dispatcher.db.execute("SELECT detail FROM autonomy_item WHERE key=?",(key,)).fetchone()
        self.assertEqual(json.loads(row[0])['reference_origins']['extra.log'],tip)

    def test_extra_repair_references_must_be_verified_parent_members(self):
        for i in range(20):
            (self.repo/('ref'+str(i))).write_text('input')
        self.git('add','.')
        self.git('commit','-m','Reference fixtures')
        self.c['base']=self.git('rev-parse','HEAD')
        self.approve()
        self.auto.add(self.item('export-first'),'operator-policy')
        self.auto.tick()
        self.batch.tick(self.at)
        first=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='export-first'").fetchone()[0]
        tree,tip=self.finish(first,[])
        key='local-repair-'+first
        value=self.item(key,[{'task':first,'when':'verified'}])
        path='integration/'+first+'/README.md'
        refs=['ref'+str(i) for i in range(20)]
        value.update(references=refs+[path],followups='none')
        with self.assertRaises(DispatchError):
            proposal(value,self.c)
        for override in [dict(key='other'),dict(dependencies=[]),dict(references=refs+['another']),
                         dict(references=refs+[path+'-unverified'])]:
            with self.assertRaises(DispatchError):
                self.auto.add({**value,**override},'operator-policy')
        self.auto.add(value,'operator-policy')
        row=self.dispatcher.db.execute("SELECT detail FROM autonomy_item WHERE key=?",(key,)).fetchone()
        self.assertEqual(json.loads(row[0])['reference_origins'][path],tip)

    def test_planner_can_reference_a_declared_verified_dependency_output(self):
        self.auto.add(self.item('export-first'),'operator-policy');self.auto.tick();self.batch.tick(self.at)
        first=self.dispatcher.db.execute("SELECT task_id FROM autonomy_item WHERE key='export-first'").fetchone()[0]
        tree,tip=self.finish(first,[])
        child=self.item('planner-consumes-output',[{'task':first,'when':'verified'}])
        child['references']=['integration/'+first+'/README.md']
        self.auto.add(child,'planner')
        row=self.dispatcher.db.execute("SELECT detail FROM autonomy_item WHERE key='planner-consumes-output'").fetchone()
        self.assertEqual(json.loads(row[0])['reference_origins'],{child['references'][0]:tip})


if __name__=='__main__':unittest.main()
