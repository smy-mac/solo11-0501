"""Historical reconstruction and reconciliation of physical and reserved balances."""
import json
from collections import Counter, defaultdict


def replay(store, seq=None):
    sql = 'SELECT seq,command,request,response,changes FROM events'
    rows = store.db.execute(sql + (' WHERE seq<=?' if seq is not None else '') + ' ORDER BY seq',
                            (seq,) if seq is not None else ())
    state, events = defaultdict(dict), []
    for number, command, request, response, changes in rows:
        events.append(dict(seq=number, command=command, request=json.loads(request), response=json.loads(response)))
        for kind, entity in json.loads(changes):
            state[kind][entity['id']] = entity
    return state, events


def check(store, seq=None):
    store.db.execute('BEGIN')
    try:
        return reconcile(store, seq)
    finally:
        store.db.rollback()


def reconcile(store, seq):
    state, events = replay(store, seq)
    differences = []
    expected = Counter()
    bilateral = defaultdict(list)
    moved = Counter()
    for event in events:
        request = event['request']
        if request['operation'] == 'configure' and request['domain'] == 'water' and event['response']['ok']:
            expected.update({k: v['volume'] for k, v in request['data']['pools'].items()})
    for line in state['ledger'].values():
        expected[line['pool']] += line['delta']
        bilateral[line['receipt']].append(line)
        moved[line['segment']] += max(line['delta'], 0)
    for ident, lines in bilateral.items():
        receipt = state['transfer_receipt'].get(ident, {}).get('payload', {})
        segment = state['segment'].get(receipt.get('segment'), {})
        path = state['path'].get(segment.get('path'), {})
        expected_pair = {path.get('source'): -receipt.get('litres', 0),
                         path.get('destination'): receipt.get('litres', 0)}
        if (len(lines) != 2 or {x['pool']: x['delta'] for x in lines} != expected_pair or
                {x['segment'] for x in lines} != {receipt.get('segment')}):
            differences.append(['ledger', ident])
    if set(bilateral) != set(state['transfer_receipt']):
        differences.append(['transfer_evidence'])
    for ident, row in state['pool'].items():
        if expected[ident] != row['volume']:
            differences.append(['balance', ident])
    for ident, row in state['plan'].items():
        live = any(x['plan'] == ident and x.get('active') for x in state['occupancy'].values())
        if bool(row.get('occupancy')) != live:
            differences.append(['occupancy_plan', ident])
    for ident, row in state['segment'].items():
        if moved[ident] != row['transferred'] or row['amount'] != row['transferred']+row['remaining']:
            differences.append(['segment', ident])
    eligible = [c['id'] for c in state['cycle'].values() if c['status'] in ('paused', 'authorized')]
    occupants = [(m['ship'], c['id']) for c in state['cycle'].values() for m in c['members'] if m['state'] == 'inside']
    if len(eligible) > 1 or len(dict(occupants)) != len(occupants) or any(c not in eligible for _, c in occupants):
        differences.append(['occupancy', occupants])
    for ident, row in state['device'].items():
        actions = [a for a in state['action'].values() if a['device'] == ident and a['state'] == 'completed']
        trials = [w for w in state['witness'].values() if w['device'] == ident and w['start'] is not None]
        if row['wear'] != len(actions)+len(trials) or row['baseline'] > row['wear']:
            differences.append(['wear', ident])
    positions = {}
    for event in events:
        request, response = event['request'], event['response']
        if request['domain'] != 'equipment':
            continue
        body, op = request['data'], request['operation']
        code = response['code']
        if code in ('MECHANICAL_CONFLICT', 'CONFLICTING_WITNESS'):
            positions[body['id']] = 'unknown'
        if not response['ok']:
            continue
        if op == 'configure':
            positions.update({ident: spec['position'] for ident, spec in body['devices'].items()})
        elif op in ('receipt', 'witness', 'repair', 'isolate', 'defect'):
            # Only position-bearing physical evidence or interruption invalidates a position.
            if op == 'receipt':
                positions[body['id']] = (state['action'][body['action']]['goal']
                                         if body['outcome'] == 'completed' else 'unknown')
            if op == 'witness':
                positions[body['id']] = body['position']
            if op == 'repair':
                positions[body['id']] = 'unknown'
            if op in ('isolate', 'defect') and any(
                    k == 'action' for k, _, _ in response['affected']):
                positions[body['id']] = 'unknown'
    for ident, position in positions.items():
        if state['device'][ident]['position'] != position:
            differences.append(['position', ident])
    passage = {}
    for event in events:
        request = event['request']
        if not event['response']['ok'] or request['domain'] != 'navigation':
            continue
        op, body = request['operation'], request['data']
        if op == 'enter':
            if body['ship'] in passage:
                differences.append(['double_entry', body['ship']])
            passage[body['ship']] = body['id']
        if op == 'exit' and passage.pop(body['ship'], None) != body['id']:
            differences.append(['exit_without_entry', body['ship']])
    if dict(occupants) != passage:
        differences.append(['passage_evidence'])
    committed = defaultdict(lambda: [0, 0])
    for plan in state['plan'].values():
        if not plan['reserved']:
            continue
        net = defaultdict(int)
        demand = defaultdict(lambda: [0, 0])
        for ident in plan['segments']:
            step = state['segment'][ident]
            path = state['path'][step['path']]
            for name, amount in ((path['source'], -step['remaining']), (path['destination'], step['remaining'])):
                net[name] += amount
                demand[name][0] = max(demand[name][0], -net[name])
                demand[name][1] = max(demand[name][1], net[name])
        for name, (out, into) in demand.items():
            committed[name][0] += out
            committed[name][1] += into
    for name, (out, into) in committed.items():
        row = state['pool'][name]
        if out > row['volume'] - row['minimum'] or into > row['maximum'] - row['volume']:
            differences.append(['reservation', name])
    latest = store.db.execute('SELECT max(seq) FROM events').fetchone()[0] or 0
    if seq is None or seq >= latest:
        material = {(k, ident): (v, json.loads(body)) for k, ident, v, body in store.db.execute('SELECT * FROM entities')}
        restored = {(k, ident): (row['version'], row) for k, rows in state.items() for ident, row in rows.items()}
        differences.extend(['entity', *key] for key in sorted(material.keys() | restored.keys())
                           if material.get(key) != restored.get(key))
        if sorted(occupants) != store.db.execute('SELECT ship,cycle FROM locations ORDER BY ship').fetchall():
            differences.append(['locations'])
        if sorted(eligible) != [x[0] for x in store.db.execute('SELECT cycle FROM chamber')]:
            differences.append(['chamber'])
        held = [(p['plan'],) for p in state['occupancy'].values() if p.get('active')]
        if sorted(held) != store.db.execute('SELECT plan FROM occupancy').fetchall():
            differences.append(['occupancy'])
    return dict(ok=not differences, code='OK' if not differences else 'AUDIT_DIFFERENCE', differences=differences,
                seq=events[-1]['seq'] if events else 0, volumes=dict(expected), reservations=dict(committed),
                state=state, events=events)


KINDS = {
    'navigation': ('rules', 'ship', 'draft', 'application', 'cycle', 'membership', 'passage_receipt', 'authorization'),
    'water': ('water_config', 'pool', 'calibration', 'path', 'plan', 'segment', 'transfer_receipt', 'ledger', 'occupancy'),
    'equipment': ('equipment_config', 'device', 'action', 'action_receipt', 'defect', 'work', 'witness', 'witness_conflict'),
}


def show(store, domain, seq=None, kind=None, ident=None):
    state, events = replay(store, seq)
    allowed = KINDS[domain]
    if kind and kind not in allowed:
        return dict(ok=False, code='UNKNOWN_KIND')
    records = {key: list(state[key].values()) for key in allowed if kind is None or key == kind}
    if ident is not None:
        records = {key: [row for row in values if row['id'] == ident] for key, values in records.items()}
    response = dict(ok=True, code='OK', seq=events[-1]['seq'] if events else 0, records=records)
    if domain == 'navigation' and 'cycle' in records:
        response['handover'] = {}
        for current in records['cycle']:
            plan = state['plan'].get(current['plan'], {})
            response['handover'][current['id']] = dict(
                inside=[m['ship'] for m in current['members'] if m['state'] == 'inside'],
                segments=[state['segment'][key] for key in plan.get('segments', [])],
                unknown_devices=[dev['id'] for dev in state['device'].values() if dev['position'] == 'unknown'],
                reason=current['reason'],
                authorizations=[a for a in state['authorization'].values() if a['cycle'] == current['id']])
    return response
