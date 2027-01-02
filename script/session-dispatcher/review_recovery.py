"""One opt-in continuation of a stalled, read-only independent review."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re

from dispatch import DispatchError, digest, require
from recovery import Recovery
from runner import read_json

PERMISSIONS = [{'action':'*','resource':'*','effect':'deny'},
               *({'action':action,'resource':'*','effect':'allow'} for action in ('read','glob','grep')),
               {'action':'edit','resource':'result.json','effect':'allow'},
               {'action':'edit','resource':'review.md','effect':'allow'},
               {'action':'shell','resource':'python3 finish.py','effect':'allow'}]


def read_loop(events):
    """Only completed local inspections, then identical reads across six separate steps."""
    pending, seen, steps = {}, set(), set()
    previous = None
    for event in events:
        kind, data = event['type'], event['data']
        if not kind.startswith('session.tool.'):
            continue
        key = data['assistantMessageID'], data['id']
        if kind == 'session.tool.input.started':
            if key in seen or data['name'] not in ('read', 'glob', 'grep'):
                return False
            seen.add(key)
            pending[key] = (data['name'],)
        elif kind == 'session.tool.input.ended' and key in pending:
            continue
        elif kind == 'session.tool.called' and len(pending.get(key, ())) == 1 and data['executed'] is False:
            pending[key] += (data['input'],)
        elif kind == 'session.tool.success' and len(pending.get(key, ())) == 2 and data['executed'] is False:
            name, args = pending.pop(key)
            current = (args, data['content'])
            if name != 'read' or previous != current:
                steps.clear()
            previous = current if name == 'read' else None
            if name == 'read':
                steps.add(key[0])
        else:
            return False
    return not pending and len(steps) >= 6


def confirmed(dispatcher, task, client, record):
    """Recheck the original execution against the dispatcher's exact observed event hashes."""
    sid = task['session_id']
    start = json.loads(task['registry'])['cursor']
    expected = iter(dispatcher.db.execute(
        'SELECT seq,hash FROM observed WHERE task_id=? AND seq>? ORDER BY seq', (task['id'],start)))
    events = []
    tail = None
    for event in client.events(sid, start):
        if tail is not None:
            return False
        if event['type'] == 'log.synced':
            if event['aggregateID'] != sid:
                return False
            tail = event['seq']
            continue
        row = next(expected, None)
        if not row or tuple(row) != (start+len(events)+1, digest(event)):
            return False
        events.append(event)
    if tail != task['cursor'] or tail != start+len(events) or next(expected, None):
        return False
    stopped = bool(record)
    kinds = [e['type'] for e in events]
    # The native host records a cancelled in-flight inference step just
    # before the terminal interrupt. Never excuse an earlier failure.
    if (stopped and kinds[-2:] == ['session.step.failed','session.execution.interrupted']
            and events[-2]['durable']['seq'] > record['cursor']
            and events[-2]['data']['error']['type'] == 'aborted'
            and events[-1]['data'].get('reason') == 'user'):
        kinds.pop(-2)
    if [k for k in kinds if k.startswith('session.execution.')] != (
            ['session.execution.started'] + ['session.execution.interrupted'] * stopped):
        return False
    if [(e['type'], e['data'].get('inboxID')) for e in events if e['type'].startswith('session.inbox.')] != [
            ('session.inbox.enqueued',task['message_id']), ('session.inbox.delivered',task['message_id'])]:
        return False
    if any(k in ('session.step.failed','session.permissions','session.moved','session.agent.selected',
                 'session.model.selected') or k.startswith('session.form.') for k in kinds):
        return False
    return read_loop(events)


def recover(shadow, case, state):
    """Called under the shadow lock. Persist intent before interruption, never retry a POST."""
    d, cfg = shadow.d, shadow.c
    task_id, sid = case['shadow_task'], case['session_id']
    record = case.get('read_recovery')
    if (case['stage'] != 'queued' or case['kind'] != 'forward' or not case['advisory_only']
            or not re.fullmatch(r'[0-9a-f]{24}', case['id']) or task_id != 'shadow-'+case['id']
            or sid != 'ses_shadow'+case['id'] or Path(case['directory']) != shadow.root/case['id']
            or (record and record['state'] != 'interrupted') or state not in ('active','blocked')
            or not d.db.execute("SELECT 1 FROM sqlite_master WHERE name='attempt'").fetchone()
            or d.db.execute('SELECT 1 FROM attempt WHERE task_id=?',(task_id,)).fetchone()):
        return
    if not record:
        if state != 'active' or not d.db.execute("""SELECT 1 FROM task WHERE id=? AND state='running'
                AND cursor>=18 AND issue IS NULL AND hazard IS NULL""", (task_id,)).fetchone():
            return
        # Reject ordinary activity cheaply before requesting the full history.
        if not d.db.execute("""SELECT 1 FROM observed WHERE task_id=? AND type='session.tool.success'
                LIMIT 1 OFFSET 5""", (task_id,)).fetchone():
            return
    with shadow.batch.lock():
        queue = d.db.execute('SELECT state,spec FROM queued WHERE task_id=?',(task_id,)).fetchone()
        spec = json.loads(queue['spec'])
        if (queue['state'] != state or spec.get('purpose') != 'shadow_review'
                or shadow.batch.gate(spec['task_pool'], datetime.now(timezone.utc))):
            return
        task = d.task(task_id)
        reg = json.loads(task['registry'])
        if (reg['session_id'] != sid or task['session_id'] != sid or reg['head'] != case['base']
                or task['worktree'] != case['directory'] or reg['connection'] != cfg['connection']
                or reg['agent'] != 'build' or reg['model'] != cfg['model']
                or set(json.loads(task['allowed'])) != {'review.md','result.json'}
                or digest(spec['text']) != case['template_hash'] or not task['delivered']
                or task['run_start'] != task['delivery_run'] or task['issue']):
            return
        client = d.client_factory(reg['connection'])
        if not record:
            recent = [e for e in client.events(sid, max(reg['cursor'],task['cursor']-128))
                      if e['type'].startswith('session.tool.')]
            while recent and recent[0]['type'] != 'session.tool.input.started':
                recent.pop(0)
            if not read_loop(recent):
                return
        d.reconcile(task_id)
        task = d.task(task_id)
        if record:
            if task['terminal'] != 'interrupted' or not client.idle(sid):
                return
        elif task['state'] != 'running' or task['hazard'] or task['terminal']:
            return
        local = d.check_binding(reg,client)
        prefix = '/api/session/'+sid
        if (local['status'] or local['head'] != case['base']
                or client.json('GET',prefix)['data'].get('permissions') != PERMISSIONS
                or client.json('GET',prefix+'/inbox')['data'] or client.json('GET',prefix+'/form')['data']
                or digest(read_json(Path(case['directory'])/'input.json')) != case['input_hash']
                or not confirmed(d,task,client,record)):
            if record:
                record['state'] = 'held'
                shadow.save(case)
            return
        if not record:
            if sid not in client.json('GET','/api/session/active')['data']:
                return
            case['read_recovery'] = dict(state='interrupt_intent', cursor=task['cursor'],
                                         message=task['message_id'])
            shadow.save(case)
            if client.json('POST',prefix+'/interrupt').get('interrupted') is True:
                case['read_recovery']['state'] = 'interrupted'
                shadow.save(case)
            return

    # Recovery rechecks identity, settled tail, effects, and checkpoint under its own lock.
    recovery = Recovery(d)
    plan = recovery.plan(task_id, cfg['model'])
    check = plan['checkpoint']
    require(plan['number']==1 and plan['previous_message_id']==record['message']
            and record['cursor'] < plan['cursor'] == task['cursor'] and check['head']==case['base']
            and not check['status'] and not check['commits'] and not any(check['files'].values())
            and all(t['name'] in ('glob','grep','read') and t['outcome']=='success' for t in plan['tools']),
            'Review checkpoint changed after interruption')
    recovery.prepare(task_id,cfg['model'],plan['approval_hash'],effects_checked=True)
    record.update(state='prepared',checkpoint=plan['approval_hash'])
    shadow.save(case)
