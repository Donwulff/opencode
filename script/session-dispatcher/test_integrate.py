"""Real disposable Git merges and loopback event fixtures; no live or paid sessions."""
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from dispatch import Dispatcher, DispatchError, encoded, git, identity
from integrate import Integration, archive_record
from lifecycle import Lifecycle
import review
import test_lifecycle as fixtures


class IntegrationTests(unittest.TestCase):
    git = fixtures.LifecycleTests.git
    approve = fixtures.LifecycleTests.approve
    commit = fixtures.LifecycleTests.commit
    submit = fixtures.LifecycleTests.submit
    completed = fixtures.LifecycleTests.completed
    learning = fixtures.LifecycleTests.learning
    tearDown = fixtures.LifecycleTests.tearDown

    def setUp(self):
        fixtures.LifecycleTests.setUp(self)
        self.target = self.root / 'target'
        self.git('worktree', 'add', '-b', 'integration-main', str(self.target))
        self.target_base = self.target_git('rev-parse', 'HEAD')
        self.gate = Integration(self.dispatcher)

    def target_git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.target), *args], stderr=subprocess.PIPE).decode().strip()

    def test_review_report_is_a_summary_only_for_manifested_deliveries(self):
        base=self.git('rev-parse','HEAD')
        task='review-1'
        folder=self.repo/'integration'/task
        folder.mkdir(parents=True)
        for name in ('review.md','results.json'):
            (folder/name).write_text('record')
            files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir()
                   if p.name!='artifact-sha256.json'}
            (folder/'artifact-sha256.json').write_text(json.dumps({'files':files}))
            self.git('add','integration')
            self.git('commit','-m','Report')
            tip=self.git('rev-parse','HEAD')
            with self.assertRaises(DispatchError):
                archive_record(self.repo,task,base,tip,tip,True)
            if name=='review.md':
                with self.assertRaises(DispatchError):
                    archive_record(self.repo,task,base,tip,tip,False)
        self.assertEqual(len(archive_record(self.repo,task,base,tip,tip,False)[1]),3)
        (folder/'review.md').write_text('changed')
        self.git('commit','-am','Stale digest')
        tip=self.git('rev-parse','HEAD')
        with self.assertRaises(DispatchError):
            archive_record(self.repo,task,base,tip,tip,False)

    def test_pins_manifest_preserves_all_byte_and_membership_checks(self):
        base=self.git('rev-parse','HEAD')
        task='manifest-1';directory=self.repo/'integration'/task;directory.mkdir(parents=True)
        (directory/'README.md').write_text('Selected evidence.\n')
        pins={'README.md':hashlib.sha256((directory/'README.md').read_bytes()).hexdigest()}
        def committed(envelope):
            (directory/'artifact-sha256.json').write_text(json.dumps(envelope))
            self.git('add','integration')
            self.git('commit','-m','Manifest fixture')
            return self.git('rev-parse','HEAD')
        tip=committed({'task':task,'written_last':True,'pins':pins})
        self.assertEqual(len(archive_record(self.repo,task,base,tip,tip,False)[1]),2)
        for envelope in (
                {'task':'wrong-owner','written_last':True,'pins':pins},
                {'task':task,'written_last':False,'pins':pins},
                {'task':task,'written_last':True,'pins':{'README.md':'0'*64}},
                {'task':task,'written_last':True,'pins':{}},
                {'task':task,'written_last':True,'pins':{**pins,'/external/file':'0'*64}}):
            tip=committed(envelope)
            with self.assertRaises(DispatchError):archive_record(self.repo,task,base,tip,tip,False)

    def enrolled(self):
        return self.gate.enroll('doc-1', self.target, 'gpt-6.1-sol', [], 'Fixture checks passed; no runtime claims.')['id']

    def frozen(self, *, learning=False):
        if learning:
            unit = self.learning()
            (self.repo / 'AGENTS.md').write_text('Retain exact fixture receipts.\n')
            self.api.finish(unit['fork_id'])
            self.assertEqual(self.life.advance('doc-1')['stage'], 'ready')
        else:
            self.policy['wait_seconds'] = 0
            self.submit()
            self.commit()
            self.api.finish()
        key = self.enrolled()
        self.assertEqual(self.gate.advance(key)['stage'], 'await_review')
        return key

    def reviewed(self, key, verdict=None, risks=(), escalate=False):
        item = self.gate.item(key)
        planned = review.plan(self.dispatcher, 'doc-1', item['request']['model'], list(risks),
            item['request']['evidence'], integration=item['snapshot']['context'])

        def runner(command, **kwargs):
            Path(command[command.index('--output-last-message') + 1]).write_text(encoded(
                verdict or {'assessment': 'routine', 'issues': [], 'escalation': []}))
            return subprocess.CompletedProcess(command, 0)

        with patch.dict(os.environ, {}, clear=True), patch('review.shutil.which', return_value='/fixture/codex'):
            return review.run(self.dispatcher, key, planned, runner=runner, escalate=escalate)

    def evidence(self, *, replacement=False, second=False):
        task = 'record-1'
        directory = 'integration/'+task
        record = self.repo/directory
        self.policy['wait_seconds'] = 0
        members = {'README.md':b'Frozen ordinary evidence.\n'}
        if replacement:
            members['resolution.json'] = b'{}'
        if second:
            members['original-resolution.json'] = b'{}'
        self.dispatcher.submit(task,'worker','Retain this evidence record.',
                               [directory+'/'+name for name in (*members,'artifact-sha256.json')],learning=self.policy)
        record.mkdir(parents=True)
        content = members['README.md']
        for name, blob in members.items():
            (record/name).write_bytes(blob)
        (record/'artifact-sha256.json').write_text(json.dumps({'files':{name:hashlib.sha256(blob).hexdigest()
                                                                     for name,blob in members.items()}}))
        self.git('add',directory)
        self.git('commit','-m','Fixture evidence','-m','OpenCode-Task: '+task)
        source = self.git('rev-parse','HEAD')
        self.api.finish()
        self.assertEqual(self.life.advance(task)['stage'],'ready')
        branch = 'refs/heads/integration-main'
        case = {'id':'fixture','source_task':task,'source_commit':source,'target_commit':self.target_base,
                'input_hash':'fixture-input','result_commit':'fixture-review','stage':'complete',
                'effective_assessment':'routine','result':{'assessment':'routine','issues':['frozen issue'],'escalation':[]}}
        with self.assertRaisesRegex(DispatchError,'clean review'):
            self.gate.archive(task,self.target,branch,case)
        self.assertEqual(self.target_git('rev-parse','HEAD'),self.target_base)
        case['result']['issues'] = []
        return task, directory, source, branch, case, content

    def test_archive_rechecks_project_closure_on_the_actual_target(self):
        task, directory, tip, branch, case, _ = self.evidence()
        path = self.target/'integration/closed-without-adoption.tsv'
        path.parent.mkdir(exist_ok=True)
        for final, error in ((tip, 'closed without adoption'), ('0'*40, 'closure pins')):
            path.write_text(f'{task}\t{tip}\t{final}\n')
            self.target_git('add', str(path))
            self.target_git('commit','-m','Record a project closure')
            before = self.target_git('rev-parse','HEAD')
            with self.assertRaisesRegex(DispatchError, error):
                self.gate.archive(task, self.target, branch, case)
            self.assertEqual(self.target_git('rev-parse','HEAD'), before)
            self.assertFalse((self.target/directory).exists())
        path.write_text(f'other\t{tip}\t{tip}\n')
        self.target_git('commit','-am','Keep only an unrelated closure')
        self.assertEqual(self.gate.archive(task, self.target, branch, case)['stage'],'merged')

    def test_pinned_archive_protects_untracked_target_inputs(self):
        task, directory, source, branch, case, _ = self.evidence()
        local = self.target/'unrelated'
        local.write_bytes(b'local bytes')
        with self.assertRaisesRegex(DispatchError, 'clean pinned'):
            self.gate.archive(task, self.target, branch, case)
        def advance(head=self.target_base):
            return self.gate.archive(task, self.target, branch, case, expected_target=head)
        with self.assertRaisesRegex(DispatchError, 'target changed'):
            advance(source)
        self.target_git('add', 'unrelated')
        with self.assertRaisesRegex(DispatchError, 'tracked changes'):
            advance()
        self.target_git('restore', '--staged', 'unrelated')
        link = self.target/'link'
        link.symlink_to(local)
        with self.assertRaisesRegex(DispatchError, 'regular'):
            advance()
        link.unlink()
        (self.target/directory).mkdir(parents=True)
        conflict = self.target/directory/'README.md'
        conflict.write_text('local')
        with self.assertRaisesRegex(DispatchError, 'already exists'):
            advance()
        self.assertEqual(conflict.read_text(), 'local')
        conflict.unlink()
        (self.target/directory).rmdir()
        self.assertEqual(advance()['stage'], 'merged')
        self.assertEqual(local.read_bytes(), b'local bytes')
        self.assertEqual(self.target_git('status','--porcelain'), '?? unrelated')

    def test_two_disputes_require_both_dispositions_and_verified_edges(self):
        task, directory, source, branch, case, _ = self.evidence(replacement=True, second=True)
        register = self.target/'integration/closed-without-adoption.tsv'
        register.parent.mkdir(exist_ok=True)
        register.write_bytes(b'')
        self.target_git('add', str(register))
        self.target_git('commit','-m','Initialize project register')
        head = self.target_git('rev-parse','HEAD')
        db = self.dispatcher.db
        db.execute('CREATE TABLE IF NOT EXISTS queue_dependency(task_id,prerequisite_id,requirement)')
        db.execute('CREATE TABLE IF NOT EXISTS queued(task_id,state)')
        db.execute("CREATE TABLE autonomy_item(task_id,key)")
        db.executemany("INSERT INTO autonomy_item VALUES (?,?)",
                       [(task,'local-repair-middle'),('middle','local-repair-older')])
        pins, units = [], {}
        for name in ('middle','older'):
            tip = self.git('commit-tree',self.git('rev-parse','HEAD^{tree}'),'-p',self.target_base,'-m',name)
            pins.append((name,tip,tip))
            units[name] = dict(stage='ready',detail=dict(task_commit=tip,final_commit=tip))
            db.execute("INSERT INTO queue_dependency VALUES (?,?,'verified')",(task,name))
        def archive(rows):
            return self.gate.archive(task,self.target,branch,case,expected_target=head,closure=rows)
        get_unit, get_task = self.gate.life.unit, self.dispatcher.task
        with patch.object(self.gate.life,'unit',side_effect=lambda t: units[t] if t in units else get_unit(t)), \
             patch.object(self.dispatcher,'task',side_effect=lambda t: dict(state='verified') if t in units else get_task(t)):
            for bad in (pins[0],pins[::-1],pins,pins[:1]*2):
                with self.assertRaises(DispatchError):
                    archive(bad)
            db.execute("INSERT INTO queue_dependency VALUES ('middle','older','verified')")
            with self.assertRaises(DispatchError):
                archive([pins[0],('older',pins[0][1],pins[0][2])])
            self.assertEqual(self.target_git('rev-parse','HEAD'),head)
            self.assertEqual(archive(pins)['stage'],'merged')
        self.assertEqual(register.read_text(),''.join('\t'.join(row)+'\n' for row in pins))
        self.assertEqual(self.target_git('show','-s','--format=%P','HEAD').split(),[head,source])

    def test_replacement_and_exact_closure_move_together(self):
        task, directory, source, branch, case, _ = self.evidence(replacement=True)
        register = self.target/'integration/closed-without-adoption.tsv'
        register.parent.mkdir(exist_ok=True)
        register.write_bytes(b'')
        self.target_git('add', str(register))
        self.target_git('commit','-m','Initialize project register')
        head = self.target_git('rev-parse','HEAD')
        original = self.git('commit-tree',self.git('rev-parse','HEAD^{tree}'),'-p',self.target_base,'-m','old')
        pins = ('older',original,original)
        db = self.dispatcher.db
        db.execute('CREATE TABLE IF NOT EXISTS queue_dependency(task_id,prerequisite_id,requirement)')
        db.execute('CREATE TABLE IF NOT EXISTS queued(task_id,state)')
        db.execute("CREATE TABLE autonomy_item(task_id,key)")
        db.execute("INSERT INTO autonomy_item VALUES (?, 'local-repair-older')", (task,))
        with self.assertRaisesRegex(DispatchError,'exact coordinator disposition'):
            self.gate.archive(task, self.target, branch, case)
        db.execute("INSERT INTO queue_dependency VALUES (?, 'older','verified')",(task,))
        get_unit, get_task = self.gate.life.unit, self.dispatcher.task
        unit = dict(stage='ready',detail=dict(task_commit=original,final_commit=original))
        def archive():
            return self.gate.archive(task,self.target,branch,case,expected_target=head,closure=pins)
        with patch.object(self.gate.life,'unit',side_effect=lambda t: unit if t=='older' else get_unit(t)), \
             patch.object(self.dispatcher,'task',side_effect=lambda t: dict(state='verified') if t=='older' else get_task(t)):
            db.execute("INSERT INTO queued VALUES (?, 'pending')", (task,))
            with self.assertRaisesRegex(DispatchError, 'consumer'):
                archive()
            self.assertEqual(self.target_git('rev-parse','HEAD'),head)
            db.execute("UPDATE queued SET state='ready'")
            self.assertEqual(archive()['stage'],'merged')
        self.assertEqual(register.read_text(),'\t'.join(pins)+'\n')
        self.assertTrue((self.target/directory/'resolution.json').is_file())
        self.assertEqual(self.target_git('show','-s','--format=%P','HEAD').split(),[head,source])
        self.assertNotIn(original,self.target_git('rev-list','HEAD').splitlines())

    def test_scratch_failure_never_reserves_target(self):
        task, _, _, branch, case, _ = self.evidence()
        with patch('integrate.archive_tree',side_effect=DispatchError('index full')):
            with self.assertRaisesRegex(DispatchError,'index full'):
                self.gate.archive(task,self.target,branch,case)
        self.dispatcher.check_lease(identity(self.target))
        self.assertEqual(self.target_git('rev-parse','HEAD'),self.target_base)
        self.assertEqual(self.gate.archive(task,self.target,branch,case)['stage'],'merged')

    def test_legacy_index_failure_requires_exact_replay_and_no_effect(self):
        task, directory, source, branch, case, _ = self.evidence()
        # Simulate the legacy failure after intent, before any commit was produced.
        def fail(repo, *args):
            if args[0]=='commit-tree':
                raise DispatchError('Evidence archive index operation failed')
            return git(repo,*args)
        with patch('integrate.git',side_effect=fail):
            failed = self.gate.archive(task,self.target,branch,case)
        self.assertEqual(failed['stage'],'uncertain')
        iid = failed['id']
        saved = self.gate.item(iid)
        tree = self.git('rev-parse',source+'^{tree}')
        def recover(expected=tree):
            return self.gate.defer_index_failure(iid,self.target,branch,expected,'Operator checked index failure')
        with self.assertRaises(DispatchError):
            self.gate.defer(iid,'ordinary deferral')
        with self.assertRaisesRegex(DispatchError,'replay tree'):
            recover('0'*40)
        self.gate.save(iid,'uncertain',snapshot={**saved['snapshot'],'commit':source})
        with self.assertRaisesRegex(DispatchError,'uncommitted'):
            recover()
        self.gate.save(iid,'uncertain',snapshot=saved['snapshot'])
        with self.assertRaisesRegex(DispatchError,'reserves'):
            self.dispatcher.check_lease(identity(self.target))
        self.target_git('commit','--allow-empty','-m','Independent progress')
        head = self.target_git('rev-parse','HEAD')
        deferred = recover()
        self.assertEqual(deferred['stage'],'deferred')
        self.assertEqual(deferred['receipt']['issue'],failed['receipt']['issue'])
        self.assertFalse(deferred['qualification_approved'])
        self.dispatcher.check_lease(identity(self.target))
        with self.assertRaises(DispatchError):
            recover()
        self.assertEqual(self.gate.archive(task,self.target,branch,case)['stage'],'deferred')
        self.assertEqual(self.target_git('rev-parse','HEAD'),head)
        self.assertFalse((self.target/directory).exists())

    def test_automatic_archive_preserves_history_and_checks_exact_review_and_bytes(self):
        task, directory, source, branch, case, content = self.evidence()
        self.git('commit','--allow-empty','-m','Later independent work')
        later = self.git('rev-parse','HEAD')
        (self.repo/'local-progress.txt').write_text('Ongoing local work.\n')
        archived = self.gate.archive(task,self.target,branch,case)
        self.assertEqual(archived['stage'],'merged')
        self.assertFalse(archived['qualification_approved'])
        self.assertEqual(self.target_git('show','-s','--format=%P','HEAD').split(),[self.target_base,source])
        self.assertEqual(self.git('rev-parse','HEAD'),later)
        self.assertEqual((self.repo/'local-progress.txt').read_text(),'Ongoing local work.\n')
        self.assertEqual((self.target/directory/'README.md').read_bytes(),content)
        self.assertEqual(self.gate.archive(task,self.target,branch,case)['id'],archived['id'])
        self.gate.save(archived['id'],'merging')  # Model loss of the final receipt after Git committed.
        recovered = self.gate.archive(task,self.target,branch,case)
        self.assertEqual(recovered['stage'],'merged')
        self.assertEqual(recovered['receipt']['commit'],archived['receipt']['commit'])
        self.assertEqual(self.target_git('rev-parse','HEAD'),archived['receipt']['commit'])

    def test_separate_task_learning_commits_merge_once_and_release_source(self):
        key = self.frozen(learning=True)
        tip = self.git('rev-parse', 'HEAD')
        self.assertEqual(self.enrolled(), key)
        with self.assertRaisesRegex(DispatchError, 'reserves'):
            self.approve()
        self.reviewed(key)
        self.assertEqual(self.gate.advance(key)['stage'], 'await_approval')
        self.assertEqual(self.target_git('rev-parse', 'HEAD'), self.target_base)
        self.gate.approve(key, [])
        result = self.gate.advance(key)
        self.assertEqual(result['stage'], 'merged', result)
        merged = self.target_git('rev-parse', 'HEAD')
        self.assertEqual(self.target_git('show', '-s', '--format=%P', merged).split(), [self.target_base, tip])
        self.assertEqual(self.target_git('rev-list', '--count', self.target_base + '..HEAD'), '3')
        self.assertEqual((self.target / 'AGENTS.md').read_text(), 'Retain exact fixture receipts.\n')
        self.assertEqual(self.gate.advance(key)['receipt']['commit'], merged)
        self.approve()

    def test_observer_reconnect_reuses_review_and_does_not_admit_again(self):
        key = self.frozen()
        self.reviewed(key)
        self.dispatcher.close()
        self.dispatcher = Dispatcher(self.ledger, lambda _: fixtures.ForkClient(self.api))
        self.gate = Integration(self.dispatcher)
        self.assertEqual(self.gate.advance(key)['stage'], 'await_approval')
        self.assertEqual(self.dispatcher.db.execute('SELECT COUNT(*) FROM review').fetchone()[0], 1)
        self.assertEqual(len(self.api.posts), 1)

    def test_enrollment_before_completion_allows_only_its_learning_fork(self):
        self.submit()
        key = self.enrolled()
        self.commit()
        self.api.finish()
        self.assertEqual(self.gate.advance(key, gpu_available=True)['stage'], 'waiting_task')
        unit = self.life.unit('doc-1')
        self.assertEqual(unit['stage'], 'learning')
        self.api.finish(unit['fork_id'])
        self.assertEqual(self.gate.advance(key)['stage'], 'await_review')
        self.assertEqual(self.api.forks, 1)
        with self.assertRaisesRegex(DispatchError, 'reserves'):
            self.approve()

    def test_approval_requires_a_review_of_this_exact_target_context(self):
        key = self.frozen()
        with self.assertRaisesRegex(DispatchError, 'structured review'):
            self.gate.approve(key, [])
        planned = review.plan(self.dispatcher, 'doc-1', 'gpt-6.1-sol', [], 'Different evidence.')
        self.dispatcher.db.execute('CREATE TABLE review (task_id,attempt,input_hash,state,result)')
        self.dispatcher.db.execute('INSERT INTO review VALUES (?,1,?,?,?)',
            (key, planned['input_hash'], 'reviewed', encoded({'plan': planned,
             'assessment': {'assessment': 'routine', 'issues': [], 'escalation': []}})))
        with self.assertRaisesRegex(DispatchError, 'different evidence or unit'):
            self.gate.approve(key, [])
        self.assertEqual(self.target_git('rev-parse', 'HEAD'), self.target_base)

    def test_target_drift_invalidates_approval_without_merging(self):
        key = self.frozen()
        self.reviewed(key)
        self.gate.approve(key, [])
        (self.target / 'extra.md').write_text('Concurrent target work.\n')
        self.target_git('add', 'extra.md')
        self.target_git('commit', '-m', 'independent target work')
        head = self.target_git('rev-parse', 'HEAD')
        with self.assertRaisesRegex(DispatchError, 'advanced'):
            self.gate.advance(key)
        self.assertEqual(self.target_git('rev-parse', 'HEAD'), head)
        self.assertEqual(self.gate.status(key)['stage'], 'approved')

    def test_dirty_source_untracked_artifact_prevents_merge(self):
        key = self.frozen()
        self.reviewed(key)
        self.gate.approve(key, [])
        (self.repo / 'evidence.local').write_text('Keep me.\n')
        with self.assertRaisesRegex(DispatchError, 'dirty'):
            self.gate.advance(key)
        self.assertEqual(self.target_git('rev-parse', 'HEAD'), self.target_base)
        self.assertTrue((self.repo / 'evidence.local').exists())

    def test_explicit_deferral_can_revoke_approval_before_any_merge_intent(self):
        key = self.frozen()
        self.reviewed(key)
        approved = self.gate.approve(key, [])
        deferred = self.gate.defer(key, 'Operator cancelled before merge.')
        self.assertEqual(deferred['stage'], 'deferred')
        self.assertEqual(deferred['approval'], approved['approval'])
        self.assertEqual(self.target_git('rev-parse', 'HEAD'), self.target_base)
        self.approve()

    def test_conflicts_stop_in_preflight_without_touching_target(self):
        (self.target / 'README.md').write_text('Conflicting main edit.\n')
        self.target_git('add', 'README.md')
        self.target_git('commit', '-m', 'independent conflicting edit')
        target = self.target_git('rev-parse', 'HEAD')
        self.policy['wait_seconds'] = 0
        self.submit()
        self.commit()
        self.api.finish()
        key = self.enrolled()
        self.assertEqual(self.gate.advance(key)['stage'], 'blocked')
        self.assertEqual(self.target_git('rev-parse', 'HEAD'), target)
        self.assertEqual(self.target_git('status', '--porcelain'), '')
        self.assertEqual(self.gate.defer(key, 'Resolve separately.')['stage'], 'deferred')
        self.approve()

    def test_review_contains_new_main_changes_and_proposed_merge(self):
        (self.target / 'context.md').write_text('New target context.\n')
        self.target_git('add', 'context.md')
        self.target_git('commit', '-m', 'independent docs')
        key = self.frozen()
        planned = self.gate.item(key)['snapshot']['review']
        self.assertIn('New target context.', planned['prompt'])
        self.assertIn('proposed_target_diff', planned['prompt'])
        self.assertEqual(planned['effort'], 'medium')

    def test_explicit_replan_for_new_target_keeps_both_review_scopes(self):
        key = self.frozen()
        self.reviewed(key)
        (self.target / 'context.md').write_text('New target context.\n')
        self.target_git('add', 'context.md')
        self.target_git('commit', '-m', 'independent docs')
        with self.assertRaisesRegex(DispatchError, 'advanced'):
            self.gate.advance(key)
        self.gate.defer(key, 'Review new target explicitly.')
        new_key = self.enrolled()
        self.assertNotEqual(new_key, key)
        self.assertEqual(self.gate.advance(new_key)['stage'], 'await_review')
        self.reviewed(new_key)
        self.gate.approve(new_key, [])
        self.assertEqual(self.gate.advance(new_key)['stage'], 'merged')
        scopes = {row[0] for row in self.dispatcher.db.execute('SELECT task_id FROM review')}
        self.assertEqual(scopes, {key, new_key})

    def test_review_issues_cannot_be_waived_and_need_explicit_escalation(self):
        key = self.frozen()
        self.reviewed(key, {'assessment': 'routine', 'issues': ['Conflicting evidence.'], 'escalation': []})
        held = self.gate.advance(key, run_review=True)
        self.assertTrue(held['review_hold'])
        with self.assertRaisesRegex(DispatchError, 'escalation'):
            self.gate.approve(key, [])
        self.reviewed(key, risks=['conflicting_evidence'], escalate=True)
        with self.assertRaisesRegex(DispatchError, 'Acknowledge'):
            self.gate.approve(key, [])
        self.gate.approve(key, ['conflicting_evidence'])
        self.assertEqual(self.gate.advance(key)['stage'], 'merged')

    def test_interrupted_merge_after_actual_commit_never_retries(self):
        key = self.frozen()
        self.reviewed(key)
        self.gate.approve(key, [])
        import integrate
        real_identity = integrate.identity

        def lost_result(path):
            if str(path) == str(self.target) and self.gate.item(key)['stage'] == 'merging':
                raise DispatchError('Fixture lost observation after Git committed')
            return real_identity(path)

        with patch('integrate.identity', side_effect=lost_result):
            result = self.gate.advance(key)
        self.assertEqual(result['stage'], 'uncertain')
        merged = self.target_git('rev-parse', 'HEAD')
        self.assertNotEqual(merged, self.target_base)
        self.assertEqual(self.gate.advance(key)['stage'], 'uncertain')
        self.assertEqual(self.target_git('rev-parse', 'HEAD'), merged)
        with self.assertRaisesRegex(DispatchError, 'uncertain'):
            self.gate.defer(key, 'Not safe to release.')

    def test_persisted_merging_intent_is_held_even_if_no_merge_happened(self):
        key = self.frozen()
        self.reviewed(key)
        self.gate.approve(key, [])
        self.gate.save(key, 'merging')
        self.assertEqual(self.gate.advance(key)['stage'], 'uncertain')
        self.assertEqual(self.target_git('rev-parse', 'HEAD'), self.target_base)

    def test_hook_failure_preserves_uncommitted_merge_and_holds_both_worktrees(self):
        key = self.frozen()
        self.reviewed(key)
        self.gate.approve(key, [])
        hook = Path(self.git('rev-parse', '--git-common-dir')) / 'hooks' / 'pre-merge-commit'
        if not hook.is_absolute():
            hook = self.repo / hook
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o700)
        self.assertEqual(self.gate.advance(key)['stage'], 'uncertain')
        self.assertTrue((self.target / 'README.md').read_text().endswith('verified.\n'))
        self.assertEqual(self.target_git('rev-parse', 'HEAD'), self.target_base)
        self.assertTrue(self.target_git('status', '--porcelain'))
        self.assertEqual(self.gate.advance(key)['stage'], 'uncertain')

    def test_custom_merge_driver_is_not_executed_by_preflight(self):
        self.git('config', 'merge.fixture.driver', 'false')
        self.policy['wait_seconds'] = 0
        self.submit()
        self.commit()
        self.api.finish()
        key = self.enrolled()
        result = self.gate.advance(key)
        self.assertEqual(result['stage'], 'blocked')
        self.assertIn('Custom merge drivers', result['receipt']['issue'])
        self.assertEqual(self.target_git('status', '--porcelain'), '')

    def test_already_reachable_source_is_recorded_without_another_commit(self):
        self.policy['wait_seconds'] = 0
        self.submit()
        self.commit()
        self.api.finish()
        tip = self.git('rev-parse', 'HEAD')
        self.target_git('merge', '--ff-only', tip)
        key = self.enrolled()
        self.gate.advance(key)
        self.reviewed(key)
        self.gate.approve(key, [])
        result = self.gate.advance(key)
        self.assertEqual(result['stage'], 'merged')
        self.assertTrue(result['receipt']['already_integrated'])
        self.assertEqual(self.target_git('rev-parse', 'HEAD'), tip)

    def test_approved_target_is_reserved_against_other_dispatch(self):
        key = self.frozen()
        sid = self.api.session(self.target, 'ses_target')
        self.dispatcher.approve('target', sid, self.target, self.api.connection)
        self.reviewed(key)
        self.gate.approve(key, [])
        with self.assertRaisesRegex(DispatchError, 'integration reserves'):
            self.dispatcher.submit('other', 'target', 'Other task', ['README.md'])

    def test_active_target_session_cannot_be_integrated(self):
        key = self.frozen()
        sid = self.api.session(self.target, 'ses_target')
        self.api.sessions[sid]['active'] = True
        with self.assertRaisesRegex(DispatchError, 'active native session'):
            self.gate.advance(key)

    def test_viewed_source_does_not_invalidate_frozen_review(self):
        key = self.frozen()
        self.reviewed(key)
        self.api.append('ses_fixture', 'session.viewed', idle=1)
        self.gate.approve(key, [])
        self.assertEqual(self.gate.advance(key)['stage'], 'merged')

    def test_recovery_and_batch_do_not_downgrade_integration_schema(self):
        from recovery import Recovery
        Recovery(self.dispatcher)
        self.assertEqual(self.dispatcher.db.execute('PRAGMA user_version').fetchone()[0], 5)

    def test_real_cli_watch_stops_at_approval_and_status_does_not_run_inference(self):
        key = self.frozen()
        self.reviewed(key)
        command = [sys.executable, str(Path(__file__).with_name('integrate.py')), '--db', str(self.ledger)]
        result = subprocess.run([*command, 'watch', key, '--seconds', '0'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)[0]['stage'], 'await_approval')
        self.assertEqual(self.target_git('rev-parse', 'HEAD'), self.target_base)

    def test_status_does_not_enable_integration_in_an_old_ledger(self):
        self.dispatcher.db.execute('DROP TABLE integration')
        self.dispatcher.db.execute('PRAGMA user_version=2')
        command = [sys.executable, str(Path(__file__).with_name('integrate.py')), '--db', str(self.ledger)]
        result = subprocess.run([*command, 'status', 'not-enrolled'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('status does not enable', result.stderr)
        self.assertEqual(self.dispatcher.db.execute('PRAGMA user_version').fetchone()[0], 2)
        self.assertFalse(self.dispatcher.db.execute("SELECT 1 FROM sqlite_master WHERE name='integration'").fetchone())


if __name__ == '__main__':
    unittest.main()
