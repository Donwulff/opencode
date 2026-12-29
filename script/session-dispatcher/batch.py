#!/usr/bin/env python3
"""Drain explicitly approved tasks through the existing dispatcher and learning lifecycle."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

from dispatch import MAX_TASK_TEXT_BYTES, Dispatcher, DispatchError, allowed_paths, digest, encoded, now, require, session_binding
from lifecycle import LEARNING_HISTORY_UNEXPLAINED, Lifecycle, snapshot_policy
from dependencies import Dependencies, normalize
from storage import storage_gate


class QueueBusy(DispatchError):
    """The queue writer lock was unavailable; the protected operation did not start."""
    pass


IDLE_DEFERRAL = "Deferred with settled idle session: "
MISSING_TERMINAL = "No attributable terminal completion; inspect actual Git/effects"
RESTARTED_EXECUTION = "Execution restarted; repeated effects require review"


def stopped_without_terminal(db, task):
    if not (task['state'] == 'uncertain' and task['terminal'] is None
            and task['hazard'] is None and task['issue'] == MISSING_TERMINAL):
        return False
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='attempt'").fetchone():
        if db.execute("SELECT 1 FROM attempt WHERE task_id=? AND state!='superseded'", (task['id'],)).fetchone():
            return False
    return True


def empty_attempt(task):
    return (task and task['cursor']==0 and not task['enqueued'] and not task['delivered']
            and task['run_start'] is None and task['delivery_run'] is None)


def settled_idle(client, task):
    try:
        if client.idle(task['session_id']):
            client.viewed_suffix(task['session_id'], task['cursor'])
            return True
    except (DispatchError, OSError, ValueError, KeyError, TypeError):
        pass  # A reopened or unobservable session still counts.
    return False


def retained_tail(client, sid, cursor, through, limit):
    require(0 < through - cursor <= limit, 'Bound the exact follow-on exchange')
    events = list(client.events(sid, cursor))
    require(events and events[-1].get('type') == 'log.synced'
            and events[-1].get('aggregateID') == sid and events[-1].get('seq') == through,
            'Follow-on watermark differs')
    events = events[:-1]
    require([e.get('durable', {}).get('seq') for e in events] == list(range(cursor+1, through+1))
            and all(e.get('durable', {}).get('aggregateID') == sid
                    and e.get('data', {}).get('sessionID') == sid for e in events),
            'Follow-on event gap or identity mismatch')
    ids = [e.get('id') for e in events]
    require(all(isinstance(value,str) and value.startswith('evt_') for value in ids)
            and len(set(ids))==len(ids), 'Follow-on event IDs differ')
    return events


def tool_free_tail(client, task, through):
    """Pin one completed follow-on exchange without accepting the held delivery."""
    sid = task['session_id']
    events = retained_tail(client, sid, task['cursor'], through, 64)
    types = [e['type'] for e in events]
    require(types[:3] == ['session.inbox.enqueued','session.execution.started','session.inbox.delivered']
            and types[-1:] == ['session.execution.succeeded'] and types[3:-1].count('session.step.ended')==1,
            'Follow-on is not one completed exchange')
    item = events[0]['data']
    require(item.get('inboxID') and item['inboxID'] != task['message_id']
            and item['inboxID'] == events[2]['data'].get('inboxID')
            and item.get('item',{}).get('type') in ('user','synthetic'), 'Follow-on admission differs')
    allowed = {'session.step.started','session.step.first-token','session.step.streamed',
               'session.reasoning.started','session.reasoning.ended','session.text.started',
               'session.text.ended','session.step.ended'}
    require(set(types[3:-1]) <= allowed and all(e['data'].get('files') == [] for e in events
            if e['type']=='session.step.ended'), 'Follow-on may have tool or file effects')
    require(client.idle(sid) and client.tail(sid) == through, 'Follow-on session changed')
    return digest(events)


def restarted_hold(task):
    return (task['state']=='uncertain' and task['hazard']==RESTARTED_EXECUTION
            and task['terminal']=='succeeded' and task['issue'] is None
            and task['enqueued'] and task['delivered'] and task['delivery_run'] is not None
            and task['run_start'] is not None and task['delivery_run']<task['run_start']<=task['cursor'])


def settled_restart_tail(db, client, task, through):
    """Confirm a held restart has ended without changing delivery attribution or effects."""
    start, cursor, sid = task['run_start'], task['cursor'], task['session_id']
    require(through>=cursor and through>start and client.idle(sid), 'Restart tail is not settled')
    events = retained_tail(client, sid, start-1, through, 512)
    execution = [e['type'] for e in events if e['type'].startswith('session.execution.')]
    require(execution==['session.execution.started','session.execution.succeeded']
            and events[-1]['type']=='session.execution.succeeded', 'Restart lacks one exact successful terminal event')
    observed = db.execute('SELECT seq,hash FROM observed WHERE task_id=? AND seq BETWEEN ? AND ? ORDER BY seq',
                          (task['id'],start,cursor)).fetchall()
    require([tuple(row) for row in observed]==[(e['durable']['seq'],digest(e)) for e in events[:cursor-start+1]],
            'Restart event history differs from the held task')
    require(settled_idle(client,{**dict(task),'cursor':through}), 'Restart session changed')
    return digest(events)


def failed_hold(db, task):
    if not (task['state'] == 'uncertain' and task['terminal'] == 'failed'
            and task['hazard'] == 'Execution failed/interrupted; effects may already exist'
            and task['issue'] is None and task['enqueued'] and task['delivered']
            and task['delivery_run'] is not None and task['delivery_run'] == task['run_start']):
        return False
    return not (db.execute("SELECT 1 FROM sqlite_master WHERE name='attempt'").fetchone()
                and db.execute("SELECT 1 FROM attempt WHERE task_id=?", (task['id'],)).fetchone())


def settled_failure_tail(db, client, task, through):
    """Release inference only for one original execution ending in a settled provider failure."""
    require(failed_hold(db, task), 'An original failed delivery without continuation is required')
    sid, cursor = task['session_id'], task['cursor']
    start = json.loads(task['registry'])['cursor']
    require(through >= cursor and client.idle(sid), 'Failed session is not settled')
    events = retained_tail(client, sid, start, through, 2048)
    observed = db.execute('SELECT seq,hash FROM observed WHERE task_id=? ORDER BY seq', (task['id'],))
    require([tuple(row) for row in observed] == [(e['durable']['seq'], digest(e)) for e in events[:cursor - start]],
            'Failure history differs from the held task')
    control = [e for e in events if e['type'].startswith(('session.execution.', 'session.inbox.'))
               or e['type'] in ('session.moved', 'session.agent.selected', 'session.model.selected')]
    require([e['type'] for e in control] == ['session.inbox.enqueued', 'session.execution.started',
                                             'session.inbox.delivered', 'session.execution.failed']
            and control[0]['data']['inboxID'] == control[2]['data']['inboxID'] == task['message_id']
            and control[1]['durable']['seq'] == task['delivery_run'], 'Failed execution identity differs')
    pending = set()
    for event in events:
        if not event['type'].startswith('session.tool.'):
            continue
        data = event['data']
        key = (data['assistantMessageID'], data['id'])
        if event['type'] == 'session.tool.input.started':
            require(key not in pending, 'Repeated tool input')
            pending.add(key)
        elif event['type'] in ('session.tool.success', 'session.tool.failed'):
            require(key in pending, 'Unattributed tool result')
            pending.remove(key)
        else:
            require(key in pending, 'Unattributed tool activity')
    require(not pending, 'Unfinished tool activity')
    end = control[-1]['durable']['seq']
    # Sequences start at start + 1. The preceding step must explain this failure.
    step = events[end - start - 2]
    cause = step['data'].get('error', {}).get('type')
    invalid = (cause == 'provider.invalid-request'
               and control[-1]['data'].get('error', {}).get('type') == cause)
    require(end <= cursor and step['type'] == 'session.step.failed'
            and (cause == 'provider.transport' or invalid)
            and all(e['type'] == 'session.viewed' for e in events[end - start:]),
            'Expected a terminal transport or matching invalid-request failure followed only by read acknowledgements')
    require(settled_idle(client, {**dict(task), 'cursor': through}), 'Failed session changed')
    return digest(events)


def placement_hold(task):
    return (task['state'] == 'uncertain' and task['issue'] is None
            and task['hazard'] == 'Session placement/model/agent drift'
            and not task['terminal'] and task['cursor'] == json.loads(task['registry'])['cursor'])


def settled_placement_tail(client, task, through):
    """Prove an idle moved session without attributing its delivery or effects."""
    sid = task['session_id']
    registration = json.loads(task['registry'])
    # A placement hold starts at registration, so the proof spans the
    # entire assignment. Keep the shorter limits on other tail proofs.
    events = retained_tail(client, sid, task['cursor'], through, 2048)
    control = [e for e in events if e['type'].startswith('session.execution.')
               or e['type'] in ('session.moved','session.agent.selected','session.model.selected')]
    require([e['type'] for e in control] ==
            ['session.execution.started','session.moved','session.execution.succeeded']
            and events[-1] == control[-1], 'The move lacks one exact successful terminal event')
    enqueued = [e['data'] for e in events if e['type']=='session.inbox.enqueued']
    delivered = [e['data']['inboxID'] for e in events if e['type']=='session.inbox.delivered']
    require([e['item']['type'] for e in enqueued] == ['user','move']
            and enqueued[0]['inboxID'] == task['message_id']
            and enqueued[0]['item']['payload']['text'] == json.loads(task['payload'])['text']
            and enqueued[0]['inboxID'] != enqueued[1]['inboxID']
            and delivered == [e['inboxID'] for e in enqueued], 'Moved session admission differs')
    remote = session_binding(client.json('GET', f'/api/session/{sid}')['data'])
    location = control[1]['data']['location']['directory']
    require(remote['directory'] == location and location != registration['directory']
            and all(remote[k] == registration[k] for k in remote if k != 'directory'),
            'Moved session binding differs')
    require(settled_idle(client, {**dict(task),'cursor':through}), 'Moved session is no longer idle')
    return digest(events)


def timestamp(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.tzinfo is not None, "Availability needs an explicit UTC offset")
    return stamp.astimezone(timezone.utc)


def inference_held(db, row, client):
    # A non-verified task always holds its task/unit/worktree/branch/session evidence
    # in the ledger. Explicit inference deferrals on blocked units are separate
    # from deferred queue rows with superseded continuations. Recheck live
    # activity and the retained tail before discounting either reservation.
    if (row['terminal'] == 'succeeded' and row['enqueued'] and row['delivered']
            and row['issue'] is None and row['hazard'] is None):
        try:
            if client.idle(row['session_id']):
                # Provider usage can arrive after terminal success without opening a run.
                client.viewed_suffix(row['session_id'], row['cursor'], allow_usage=True)
                return False  # Settled inference only; Git/unit/branch leases are untouched.
        except DispatchError:
            pass  # Missing retention, foreign input or uncertainty retains capacity.
    queued = db.execute("SELECT state,issue FROM queued WHERE task_id=?", (row["id"],)).fetchone()
    completed_hold = (row['state']=='completed' and row['terminal']=='succeeded'
                      and row['issue'] is None and row['hazard'] is None)
    moved = placement_hold(row)
    failed = failed_hold(db, row)
    if queued and queued['state']=='blocked' and (completed_hold or restarted_hold(row) or moved or failed):
        held = db.execute("""SELECT detail FROM unit WHERE task_id=? AND stage='needs_review'
            AND fork_id IS NULL AND child_id IS NULL""",(row['id'],)).fetchone()
        receipt = json.loads(held[0]).get('inference_deferral',{}) if held else {}
        if failed:
            return not (receipt.get('failed_message') == row['message_id']
                        and receipt.get('session') == row['session_id'] and receipt.get('cursor') == row['cursor']
                        and type(receipt.get('through')) is int and receipt['through'] >= row['cursor']
                        and settled_idle(client, {**dict(row), 'cursor': receipt['through']}))
        restart = receipt.get('restart')
        if receipt.get('moved') is True:
            receipt_matches_hold = moved
        else:
            receipt_matches_hold = (completed_hold if restart is None
                                    else restarted_hold(row) and restart==row['run_start'])
        through = receipt.get('through')
        if (receipt_matches_hold and receipt.get('session')==row['session_id'] and receipt.get('cursor')==row['cursor']
                and type(through) is int and (through>row['cursor'] or restart is not None and through==row['cursor'])):
            return not settled_idle(client, {**dict(row),'cursor':through})
    if queued is None and stopped_without_terminal(db, row):
        learning_hold = db.execute("""SELECT 1 FROM unit u JOIN queued q ON q.task_id=u.task_id
            JOIN task t ON t.id=u.task_id
            WHERE u.child_id=? AND u.fork_id=? AND u.stage='needs_review'
            AND q.state='blocked' AND t.state='verified'""", (row['id'], row['session_id'])).fetchone()
        if learning_hold and settled_idle(client, row):
            return False
    if queued is None or queued["state"] != "deferred":
        return True
    if (queued['issue'] or '').startswith(IDLE_DEFERRAL) and stopped_without_terminal(db, row):
        return not settled_idle(client, row)
    if (row["terminal"] not in ("failed", "interrupted") or not row["enqueued"] or not row["delivered"]
            or row["issue"] is not None or row["hazard"] != "Execution failed/interrupted; effects may already exist"):
        return True
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='attempt'").fetchone():
        return True  # Pre-recovery ledgers have no continuation evidence to supersede.
    states = [state for state, in db.execute("SELECT state FROM attempt WHERE task_id=?", (row["id"],))]
    if not states or any(state != "superseded" for state in states):
        return True
    if not client.idle(row["session_id"]):
        return True
    try:
        return client.tail(row["session_id"]) != row["cursor"]
    except DispatchError:
        return True  # An unprovable retained tail keeps the conservative reservation.


def capacity_members(db, pool, client, *, owner=None):
    """Read the same conservative reservations for admission and operational status."""
    busy = {}
    def add(sid, kind, task_id=None, stage=None):
        busy.setdefault(sid, []).append({"kind": kind, "task_id": task_id, "stage": stage})
    for sid in client.json("GET", "/api/session/active")["data"]:
        if client.json("GET", f"/api/session/{sid}")["data"]["model"]["providerID"] == pool["provider"]:
            add(sid, "native_active")
    for row in db.execute("SELECT * FROM task WHERE state NOT IN ('verified','accounted')"):
        if row["id"] == owner:
            continue  # Only an explicitly checked stopped attempt can reuse its own slot.
        binding = json.loads(row["registry"])
        if binding["connection"] == pool["connection"] and binding["model"]["providerID"] == pool["provider"] \
                and inference_held(db, row, client):
            add(row["session_id"], "unresolved_task", row["id"])
    for row in db.execute("""SELECT u.*,t.registry FROM unit u JOIN task t ON t.id=u.task_id
                           WHERE u.stage IN ('forking','configuring','learning','accounting','needs_review')"""):
        policy, binding = json.loads(row["config"]), json.loads(row["registry"])
        if row['stage'] == 'needs_review' and row['child_id']:
            child = db.execute('SELECT * FROM task WHERE id=?', (row['child_id'],)).fetchone()
            # Admission always persists a task row before sending. A held
            # pre-admission fork keeps its lease; any live session is counted above.
            if child is None or not inference_held(db, child, client):
                continue  # Settled learning keeps its review/branch lease, not a phantom GPU slot.
        if (row["stage"] != "needs_review" or row["fork_id"]) and binding["connection"] == pool["connection"] \
                and policy["model"]["providerID"] == pool["provider"]:
            add(row["fork_id"] or row["task_id"], "learning_unit", row["task_id"], row["stage"])
    return busy


class Batch:
    def __init__(self, dispatcher):
        self.d = dispatcher
        self.life = Lifecycle(dispatcher)
        self.dependencies = Dependencies(dispatcher)
        self.fair_shadow = False
        # Opt-in only: ordinary dispatch/lifecycle use does not migrate a live ledger.
        with self.lock(), self.d.atomic():
            self.d.db.execute("""CREATE TABLE IF NOT EXISTS pool (
                name TEXT PRIMARY KEY, connection TEXT NOT NULL, provider TEXT NOT NULL,
                capacity INTEGER NOT NULL, external INTEGER NOT NULL, state TEXT NOT NULL,
                until_at TEXT, UNIQUE(connection,provider))""")
            self.d.db.execute("""CREATE TABLE IF NOT EXISTS queued (
                task_id TEXT PRIMARY KEY, spec TEXT NOT NULL, request_hash TEXT NOT NULL,
                state TEXT NOT NULL, issue TEXT, created TEXT NOT NULL, updated TEXT NOT NULL)""")
            self.d.db.execute("PRAGMA user_version=" + str(max(3, self.d.db.execute("PRAGMA user_version").fetchone()[0])))

    @contextmanager
    def lock(self):
        with self.d.path.open("rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise QueueBusy("Another lifecycle/queue writer holds the ledger") from None
            yield

    def pool(self, name):
        row = self.d.db.execute("SELECT * FROM pool WHERE name=?", (name,)).fetchone()
        require(row is not None, "Unknown resource pool")
        return dict(row)

    def configure(self, name, connection, provider, capacity, state, until=None, external=0):
        require(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name), "Invalid pool name")
        require(type(capacity) is int and 1 <= capacity <= 16 and type(external) is int and external >= 0,
                "Invalid pool capacity/external occupancy")
        require(provider and state in ("available", "paused", "quota", "offline", "limited"), "Invalid provider/state")
        require(state != "available" or until, "Available pools require a bounded availability deadline")
        if until:
            until = timestamp(until).isoformat()
        connection = str(Path(connection).resolve(strict=True))
        self.d.client_factory(connection)  # Validate the existing local connection; never start a server.
        with self.lock(), self.d.atomic():
            old = self.d.db.execute("SELECT * FROM pool WHERE name=?", (name,)).fetchone()
            require(not old or (old["connection"], old["provider"]) == (connection, provider), "Pool binding is immutable")
            self.d.db.execute("""INSERT INTO pool VALUES (?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET
                capacity=excluded.capacity,external=excluded.external,state=excluded.state,until_at=excluded.until_at""",
                (name, connection, provider, capacity, external, state, until))
        return self.pool(name)

    def matching_pool(self, connection, provider):
        row = self.d.db.execute("SELECT name FROM pool WHERE connection=? AND provider=?", (connection, provider)).fetchone()
        require(row is not None, "Configure both task and learning provider pools before enqueueing")
        return row[0]

    def enqueue(self, task_id, name, text, paths, learning, dependencies=None, *, purpose='delivery'):
        require(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", task_id), "Invalid task ID")
        require(text.strip() and len(text.encode()) <= MAX_TASK_TEXT_BYTES,
                f"Task text must contain 1..{MAX_TASK_TEXT_BYTES} bytes")
        paths = allowed_paths(paths, task_id=task_id)
        assignment = {"name": name, "text": text, "paths": paths, "learning": learning}
        require(purpose in ('delivery', 'shadow_review', 'planning'), 'Unknown assignment purpose')
        if purpose != 'delivery':
            assignment['purpose'] = purpose  # Legacy frozen assignments/hashes stay byte-identical.
        dependencies = normalize([] if dependencies is None else dependencies)
        if dependencies:
            assignment['dependencies'] = dependencies
        with self.lock(), self.d.atomic():
            old = self.d.db.execute("SELECT * FROM queued WHERE task_id=?", (task_id,)).fetchone()
            if old:
                require(old["request_hash"] == digest(assignment), "Task ID already names another queued assignment")
                return {"task_id": task_id, "state": old["state"]}
            require(not self.d.db.execute("SELECT 1 FROM task WHERE id=?", (task_id,)).fetchone(), "Existing tasks are not adopted")
            row = self.d.db.execute("SELECT snapshot FROM registry WHERE name=?", (name,)).fetchone()
            require(row is not None, "Session is not approved")
            registration = json.loads(row[0])
            policy = snapshot_policy(learning, registration["worktree"])
            task_pool = self.matching_pool(registration["connection"], registration["model"]["providerID"])
            learn_pool = self.matching_pool(registration["connection"], policy["model"]["providerID"])
            spec = {**assignment, "registration": registration, "policy": policy,
                    "task_pool": task_pool, "learn_pool": learn_pool,
                    "template_hash": digest(Path(__file__).with_name("templates").joinpath("task.txt").read_text())}
            # Future dependent bases are not guessed or silently reapproved.
            for queued in self.d.db.execute("SELECT spec FROM queued WHERE state IN ('pending','active','blocked','continuing')"):
                other = json.loads(queued[0])["registration"]
                require(all(registration[key] != other[key] for key in ("session_id", "worktree"))
                        and (registration["common"], registration["branch"]) != (other["common"], other["branch"]),
                        "Another queued assignment reserves this session/worktree/branch")
            self.d.db.execute("INSERT INTO queued VALUES (?,?,?,'pending',NULL,?,?)",
                              (task_id, encoded(spec), digest(assignment), now(), now()))
            if dependencies:
                self.dependencies.add_locked(task_id, dependencies)
        return {"task_id": task_id, "state": "pending"}

    def approve_dependency(self, task_id, prerequisite, reason):
        with self.lock(), self.d.atomic():
            return self.dependencies.approve_locked(task_id, prerequisite, reason)

    def defer_pending(self, task_id, reason):
        require(reason.strip() and len(reason.encode()) <= 4096, "Supply a bounded deferral reason")
        with self.lock(), self.d.atomic():
            row = self.d.db.execute("SELECT state FROM queued WHERE task_id=?", (task_id,)).fetchone()
            require(row and row['state'] == 'pending' and not self.d.db.execute("SELECT 1 FROM task WHERE id=?", (task_id,)).fetchone(),
                    "Only an unsubmitted pending task can be deferred here")
            self.save(task_id, 'deferred', reason)
        return self.status()

    def defer_idle(self, task_id, reason, *, through=None, effects_through=None, moved_through=None,
                   failed_through=None, empty_purpose=None):
        require(reason.strip() and len(reason.encode()) <= 4096, "Supply a bounded deferral reason")
        proofs = sum(value is not None for value in (through, effects_through, moved_through, failed_through))
        require(proofs <= 1, 'Select one held tail proof')
        with self.lock():
            queued = self.d.db.execute("SELECT state,issue,spec FROM queued WHERE task_id=?", (task_id,)).fetchone()
            require(queued and (queued['state'] in ('active','blocked') or
                    queued['state']=='deferred' and queued['issue']==IDLE_DEFERRAL+reason),
                    "Only an interrupted enrolled task can be deferred here")
            unit = self.life.unit(task_id)
            require(unit['stage'] in ('task','needs_review') and not unit['fork_id'] and not unit['child_id'],
                    "An unfinished learning unit cannot be deferred here")
            if proofs:
                task = self.d.task(task_id)
                require(queued['state']=='blocked' and unit['stage']=='needs_review', 'A separate review hold is required')
                reg = json.loads(task['registry'])
                client = self.d.client_factory(reg['connection'])
                if moved_through is not None:
                    require(placement_hold(task), 'An unreconciled placement hold is required')
                    if self.d.db.execute("SELECT 1 FROM sqlite_master WHERE name='attempt'").fetchone():
                        require(not self.d.db.execute("SELECT 1 FROM attempt WHERE task_id=? AND state!='superseded'",
                                                      (task_id,)).fetchone(), 'A continuation still owns this task')
                    through = moved_through
                    proof = settled_placement_tail(client,task,through)
                else:
                    self.d.check_binding(reg,client)
                    if failed_through is not None:
                        through = failed_through
                        proof = settled_failure_tail(self.d.db, client, task, through)
                    elif effects_through is not None:
                        require(restarted_hold(task), 'An attributed completion followed by a held restart is required')
                        through = effects_through
                        proof = settled_restart_tail(self.d.db,client,task,through)
                    else:
                        require(task['state']=='completed' and task['terminal']=='succeeded' and task['enqueued']
                                and task['delivered'] and not task['hazard'] and not task['issue'],
                                'A completed delivery is required')
                        proof = tool_free_tail(client,task,through)
                receipt = {'session':task['session_id'],'cursor':task['cursor'],'through':through,
                           'event_hash':proof,'reason':reason,'recorded_at':now()}
                if effects_through is not None:
                    receipt['restart'] = task['run_start']
                if moved_through is not None:
                    receipt['moved'] = True
                if failed_through is not None:
                    receipt['failed_message'] = task['message_id']
                with self.d.atomic():
                    self.life.save(task_id,'needs_review',inference_deferral=receipt)
                return {'task_id':task_id,'queue_state':'blocked','inference_deferral':receipt}
            self.d.reconcile(task_id)
            task = self.d.task(task_id)
            require(stopped_without_terminal(self.d.db, task), "No settled missing-terminal receipt")
            if empty_purpose is not None:
                require(empty_purpose in ('shadow_review','planning') and empty_attempt(task)
                        and json.loads(queued['spec']).get('purpose')==empty_purpose,
                        'Automatic deferral requires a matching empty review or planning journal')
            reg = json.loads(task['registry'])
            client = self.d.client_factory(reg['connection'])
            local = self.d.check_binding(reg, client)
            if empty_purpose is not None:
                require(local['head']==reg['head'] and not local['status'], 'Checkout has possible effects')
            require(client.idle(task['session_id']), "Session still owns active or pending work")
            client.viewed_suffix(task['session_id'], task['cursor'])
            with self.d.atomic():
                self.save(task_id, 'deferred', IDLE_DEFERRAL + reason)
        return {'task_id': task_id, 'queue_state': 'deferred', 'cursor': task['cursor'],
                'preserved': 'task, session, unit, worktree and observed effects'}

    def gate(self, name, at):
        pool = self.pool(name)
        if pool["state"] != "available":
            return pool["state"]
        if not pool["until_at"] or timestamp(pool["until_at"]) <= at:
            return "outside_window"
        return storage_gate(self.d.path, name)

    def availability(self, name, at, *, _owner=None):
        reason = self.gate(name, at)
        if reason:
            return reason
        pool = self.pool(name)
        client = self.d.client_factory(pool["connection"])
        busy = capacity_members(self.d.db, pool, client, owner=_owner)
        return "capacity" if len(busy) + pool["external"] >= pool["capacity"] else None

    def save(self, task_id, state, issue=None):
        self.d.db.execute("UPDATE queued SET state=?,issue=?,updated=? WHERE task_id=?", (state, issue, now(), task_id))

    def status(self, *, compact=False):
        tasks = [dict(row) for row in self.d.db.execute("SELECT task_id,state,issue FROM queued ORDER BY created,task_id")]
        for row in tasks:
            # Managed logs retain counts for historical rows but discard their details.
            if compact and row['state'] not in ('active', 'pending', 'continuing'):
                continue
            try:
                dependencies = self.dependencies.states(row['task_id'])
                if dependencies:
                    row['dependencies'] = dependencies
            except (DispatchError, OSError, ValueError, KeyError, TypeError) as error:
                row['dependency_error'] = str(error)
        return {"tasks": tasks,
                "pools": [{key: row[key] for key in ("name", "provider", "capacity", "external", "state", "until_at")}
                          for row in self.d.db.execute("SELECT * FROM pool ORDER BY name")],
                "integration": "human_review_required"}

    def pause_limits(self, task_id, spec):
        unit = self.life.unit(task_id)
        for owner, name in ((task_id, spec["task_pool"]), (unit["child_id"], spec["learn_pool"])):
            # A learning child that never reached admission has no events to limit from;
            # it must not mask the owning unit's real issue with "Unknown task ID".
            if owner is None or not self.d.db.execute("SELECT 1 FROM task WHERE id=?", (owner,)).fetchone():
                continue
            anchor = json.loads(self.d.task(owner)["registry"])["cursor"]
            categories = {row[0] for row in self.d.db.execute("""SELECT f.category FROM feedback f JOIN observed o
                ON f.task_id=o.task_id AND f.event_id=o.event_id WHERE f.task_id=? AND o.seq>?""", (owner, anchor))}
            state = "quota" if "provider_quota" in categories else "limited" if "provider_rate_limit" in categories else None
            if state:
                self.d.db.execute("UPDATE pool SET state=? WHERE name=?", (state, name))

    def tick(self, at=None, *, compact=False):
        at = at or datetime.now(timezone.utc)
        require(at.tzinfo is not None, "Queue clock needs an explicit UTC offset")
        with self.lock():
            if self.d.db.execute("SELECT 1 FROM queued WHERE state='continuing'").fetchone():
                from recovery import Recovery
                recovery = Recovery(self.d, batch=self)
                for row in self.d.db.execute("SELECT task_id FROM queued WHERE state='continuing' ORDER BY created,task_id").fetchall():
                    try:
                        recovery.advance_locked(row[0], at=at)
                    except (DispatchError, OSError, ValueError, KeyError, TypeError) as error:
                        self.save(row[0], 'blocked', str(error))
            # A native background result can finish a task after an earlier idle
            # snapshot. Recheck only mechanical observation holds, never resend work.
            for row in self.d.db.execute("""SELECT q.task_id FROM queued q JOIN unit u ON u.task_id=q.task_id
                    WHERE q.state='blocked' AND u.stage='needs_review'
                    AND q.issue IN (?,?,?,?,?)""", (
                        "Verify requires a clean worktree at the supplied commit",
                        "Task execution needs review; no learning started",
                        "Original session advanced after verification",
                        "Learning effects/observation uncertain; no resubmission",
                        LEARNING_HISTORY_UNEXPLAINED)).fetchall():
                try:
                    if self.life.retry_observation_locked(row[0]):
                        self.save(row[0], "active", None)
                except (DispatchError, OSError, ValueError, KeyError, TypeError):
                    pass  # Preserve the hold; missing/drifted evidence is never approval.
            # Recover observation only. A claimed assignment with no durable task intent stays held.
            for row in self.d.db.execute("SELECT * FROM queued WHERE state='active' ORDER BY created,task_id").fetchall():
                task_id, spec = row["task_id"], json.loads(row["spec"])
                if not self.d.db.execute("SELECT 1 FROM task WHERE id=?", (task_id,)).fetchone():
                    self.save(task_id, "blocked", "Admission intent interrupted; inspect before recovery")
                    continue
                try:
                    current = self.life.unit(task_id)
                    stage = current["stage"]
                    # A crash can leave a configured fork before its prompt admission.
                    # Observing after cutoff must not start that still-unsubmitted work.
                    if (stage == "learning" and not self.d.db.execute("SELECT 1 FROM task WHERE id=?", (current["child_id"],)).fetchone()
                            and self.gate(spec["learn_pool"], at)):
                        continue
                    gpu = stage == "await_gpu" and self.availability(spec["learn_pool"], at) is None
                    unit = self.life.advance_locked(task_id, gpu)
                    # A just-verified task releases inference capacity. Give its reserved
                    # learning stage first admission before draining more task work.
                    if unit["stage"] == "await_gpu" and self.availability(spec["learn_pool"], at) is None:
                        unit = self.life.advance_locked(task_id, True)
                    self.pause_limits(task_id, spec)
                    if unit["stage"] in ("ready", "needs_review"):
                        self.save(task_id, "ready" if unit["stage"] == "ready" else "blocked", unit["detail"].get("issue"))
                except (DispatchError, OSError, ValueError, KeyError, TypeError) as error:
                    self.save(task_id, "blocked", str(error))
            reasons = {}
            waiting_dependencies = False
            pending_rows = self.d.db.execute(
                """SELECT * FROM queued WHERE state='pending'
                   ORDER BY CASE json_extract(spec,'$.purpose')
                                WHEN 'planning' THEN 1 WHEN 'shadow_review' THEN 2 ELSE 0 END,
                            created,task_id""").fetchall()
            if self.fair_shadow:
                recent = self.d.db.execute("SELECT coalesce(json_extract(q.spec,'$.purpose'),'delivery') FROM queued q JOIN task t ON t.id=q.task_id ORDER BY t.created DESC,t.id DESC LIMIT 3").fetchall()
                shadow_active = self.d.db.execute("SELECT 1 FROM queued WHERE state='active' AND json_extract(spec,'$.purpose')='shadow_review'").fetchone()
                if len(recent) == 3 and all(r[0] != 'shadow_review' for r in recent) and not shadow_active:
                    pending_rows.sort(key=lambda r: json.loads(r['spec']).get('purpose') != 'shadow_review')
            for row in pending_rows:
                task_id, spec = row["task_id"], json.loads(row["spec"])
                try:
                    dependencies = self.dependencies.states(task_id)
                    if any(item['state'] != 'satisfied' for item in dependencies):
                        reasons[task_id] = self.gate(spec['task_pool'], at) or 'dependencies'
                        if reasons[task_id] == 'dependencies' and not any(item['state'] == 'blocked' for item in dependencies):
                            waiting_dependencies = True
                        continue
                    reason = self.availability(spec["task_pool"], at)
                    if reason:
                        reasons[task_id] = reason
                        continue
                    registry = self.d.db.execute("SELECT snapshot FROM registry WHERE name=?", (spec["name"],)).fetchone()
                    require(registry and json.loads(registry[0]) == spec["registration"], "Queued approval changed; review required")
                    require(snapshot_policy(spec["learning"], spec["registration"]["worktree"]) == spec["policy"], "Learning prompt/policy changed")
                    require(digest(Path(__file__).with_name("templates").joinpath("task.txt").read_text()) == spec["template_hash"], "Task template changed")
                    with self.d.atomic():
                        self.dependencies.admit_locked(task_id)
                        self.save(task_id, "active")  # Intent + prerequisite proof before POST; never replay.
                    self.d.submit(task_id, spec["name"], spec["text"], spec["paths"], learning=spec["learning"])
                except (DispatchError, OSError, ValueError, KeyError, TypeError) as error:
                    self.save(task_id, "blocked", str(error))
                    # Only this assignment is held. Existing ownership, inference
                    # reservations and provider limits still fence all other admissions.
            result = self.status(compact=compact)
            pending = [row for row in result["tasks"] if row["state"] in ("pending", "continuing")]
            active = [row for row in result["tasks"] if row["state"] == "active"]
            open_work = False
            for row in self.d.db.execute("SELECT task_id,spec,state FROM queued WHERE state IN ('active','continuing')"):
                spec = json.loads(row["spec"])
                if row["state"] == "continuing":
                    intent = self.d.db.execute("SELECT plan FROM attempt WHERE task_id=? ORDER BY number DESC LIMIT 1", (row["task_id"],)).fetchone()
                    pool = json.loads(intent[0])["pool"]
                    reasons[row["task_id"]] = "continuation_waiting"
                else:
                    pool = spec["task_pool"] if self.life.unit(row["task_id"])["stage"] == "task" else spec["learn_pool"]
                reason = self.gate(pool, at)
                task = self.d.task(row['task_id'])
                if reason is None and (row['state'] == 'continuing' or not task['issue'] and not task['hazard']):
                    open_work = True
                else:
                    reasons[row["task_id"]] = reason or 'observation_uncertain'
            # Provider gates control admission, not the lifetime of observation.
            # Keep accounting active work (including bounded learning wait/skip)
            # without opening a pool, retrying a prompt or cancelling execution.
            held = any(row['state'] == 'blocked' for row in result['tasks'])
            dependency_blocked = any(row.get('dependencies') and any(item['state'] == 'blocked' for item in row['dependencies'])
                                     for row in pending)
            phase = ('running' if open_work else 'draining' if active else 'waiting' if waiting_dependencies
                     else 'waiting' if any(reason.startswith('storage_') for reason in reasons.values() if reason)
                     else 'blocked' if held or dependency_blocked else 'waiting' if 'capacity' in reasons.values()
                     else 'paused' if pending else 'complete')
            return {**result, "phase": phase, "waiting": reasons}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    pool = commands.add_parser("pool")
    pool.add_argument("name")
    pool.add_argument("--connection", required=True)
    pool.add_argument("--provider", required=True)
    pool.add_argument("--capacity", type=int, required=True)
    pool.add_argument("--external", type=int, default=0)
    pool.add_argument("--state", choices=("available", "paused", "quota", "offline", "limited"), default="paused")
    pool.add_argument("--available-until")
    queue = commands.add_parser("enqueue")
    queue.add_argument("task_id")
    queue.add_argument("--session", required=True)
    queue.add_argument("--task-file", required=True)
    queue.add_argument("--allow", action="append", required=True)
    queue.add_argument("--learning-policy", required=True)
    queue.add_argument("--dependencies", help="JSON list of immutable task-ID prerequisites")
    approve = commands.add_parser('approve-dependency')
    approve.add_argument('task_id')
    approve.add_argument('prerequisite')
    approve.add_argument('--reason', required=True)
    defer = commands.add_parser('defer')
    defer.add_argument('task_id')
    defer.add_argument('--reason', required=True)
    idle = commands.add_parser('defer-idle')
    idle.add_argument('task_id')
    idle.add_argument('--reason', required=True)
    held_tail = idle.add_mutually_exclusive_group()
    held_tail.add_argument('--through', type=int, help='Exact tool-free follow-on cursor for a completed review hold')
    held_tail.add_argument('--effects-through', type=int, help='Exact closed restart cursor, preserving the effects hold')
    held_tail.add_argument('--moved-through', type=int, help='Exact idle moved-session cursor, preserving the placement hold')
    held_tail.add_argument('--failed-through', type=int, help='Exact idle cursor after a reviewed transport failure')
    status = commands.add_parser("status")
    status.add_argument("--review-ready", action="store_true", help="Read-only unmerged frozen receipt handoff")
    status.add_argument("--repository", help="Target repository for --review-ready")
    status.add_argument("--ref", help="Target ref for --review-ready (default HEAD)")
    status.add_argument("--operations", action="store_true", help="Read-only operational view without reconciliation")
    status.add_argument("--live", action="store_true", help="GET-only native occupancy/form snapshots")
    status.add_argument("--run-dir")
    status.add_argument("--text", action="store_true")
    commands.add_parser("tick")
    run = commands.add_parser("run")
    run.add_argument("--seconds", type=int, default=3600)
    run.add_argument("--interval", type=int, default=5)
    args = parser.parse_args()
    dispatcher = None
    try:
        if args.command == "status":
            if args.review_ready:
                require(args.repository and not (args.operations or args.live or args.run_dir),
                        'Use --review-ready --repository PATH [--ref REF] [--text] alone')
                from operations import review_ready, review_text
                result = review_ready(args.db, args.repository, args.ref or 'HEAD')
                print(review_text(result) if args.text else json.dumps(result, indent=2))
                return 0
            require(not (args.repository or args.ref), 'Use --review-ready with --repository/--ref')
        if args.command == "status" and args.operations:
            from operations import report
            from runner import text_report
            result = report(args.db, live=args.live, run_dir=args.run_dir)
            print(text_report(result) if args.text else json.dumps(result, indent=2))
            return 0
        if args.command == "status":
            require(not (args.live or args.run_dir or args.text), "Use --operations for operational status flags")
        dispatcher = Dispatcher(args.db)
        batch = Batch(dispatcher)
        if args.command == "pool":
            result = batch.configure(args.name, args.connection, args.provider, args.capacity, args.state, args.available_until, args.external)
            result = {key: value for key, value in result.items() if key != "connection"}
        elif args.command == "enqueue":
            result = batch.enqueue(args.task_id, args.session, Path(args.task_file).read_text(), args.allow,
                                   json.loads(Path(args.learning_policy).read_text()),
                                   json.loads(Path(args.dependencies).read_text()) if args.dependencies else None)
        elif args.command == 'approve-dependency':
            result = batch.approve_dependency(args.task_id, args.prerequisite, args.reason)
        elif args.command == 'defer':
            result = batch.defer_pending(args.task_id, args.reason)
        elif args.command == 'defer-idle':
            result = batch.defer_idle(args.task_id, args.reason, through=args.through, effects_through=args.effects_through,
                                      moved_through=args.moved_through, failed_through=args.failed_through)
        elif args.command == "status":
            result = batch.status()
        elif args.command == "tick":
            result = batch.tick()
        else:
            require(0 <= args.seconds <= 86400 and 1 <= args.interval <= 60, "Invalid run bounds")
            from runner import observer_lock
            with observer_lock(args.db):
                deadline = time.monotonic() + args.seconds
                while True:
                    result = batch.tick()
                    print(encoded(result), flush=True)
                    if result["phase"] not in ("running", "draining", "waiting") or time.monotonic() >= deadline:
                        return 0 if result["phase"] == "complete" else 1 if result["phase"] == "blocked" else 2
                    time.sleep(min(args.interval, max(0, deadline - time.monotonic())))
        print(json.dumps(result, indent=2))
        return 1 if result.get("phase") == "blocked" else 0
    except KeyboardInterrupt:
        print("batch: observer stopped; assignments and reservations retained", file=sys.stderr)
        return 130
    except (DispatchError, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        print(f"batch: {error}", file=sys.stderr)
        return 1
    finally:
        if dispatcher:
            dispatcher.close()


if __name__ == "__main__":
    raise SystemExit(main())
