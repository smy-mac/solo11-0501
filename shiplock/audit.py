"""Historical reconstruction and reconciliation of physical and reserved balances.

Besides the cross-section checks at the requested commit, the audit replays the
journal commit by commit: it verifies the reserved bilateral demand after every
fully landed command, proves that each transfer receipt's bilateral ledger lines
landed with its own commit, and reports which receipts remain usable handover
vouchers (and on which commit their basis rests)."""
import json
from collections import Counter, defaultdict


def replay(store, seq=None):
    sql = 'SELECT seq,command,request,response,changes FROM events'
    rows = store.db.execute(sql + (' WHERE seq<=?' if seq is not None else '') + ' ORDER BY seq',
                            (seq,) if seq is not None else ())
    state, events = defaultdict(dict), []
    for number, command, request, response, changes in rows:
        applied = json.loads(changes)
        events.append(dict(seq=number, command=command, request=json.loads(request),
                           response=json.loads(response), changes=applied))
        for kind, entity in applied:
            state[kind][entity['id']] = entity
    return state, events


def check(store, seq=None):
    store.db.execute('BEGIN')
    try:
        return reconcile(store, seq)
    finally:
        store.db.rollback()


def commitments(state):
    """Reserved demand per pool as [max net out, max net in] over remaining segments.

    Same netting as the business rules: earlier segments of a plan may feed later
    ones, both directions are kept per pool, and contributing plans are reported
    per pool and direction. Plans whose segment or path evidence is missing are
    listed separately instead of breaking the reconstruction.
    """
    totals = defaultdict(lambda: [0, 0])
    contributors = defaultdict(set)
    missing = set()
    for plan in state['plan'].values():
        if not plan['reserved']:
            continue
        net = defaultdict(int)
        demand = defaultdict(lambda: [0, 0])
        for ident in plan['segments']:
            step = state['segment'].get(ident)
            path = state['path'].get(step.get('path')) if step else None
            if path is None:
                missing.add(plan['id'])
                break
            for name, amount in ((path['source'], -step['remaining']), (path['destination'], step['remaining'])):
                net[name] += amount
                demand[name][0] = max(demand[name][0], -net[name])
                demand[name][1] = max(demand[name][1], net[name])
        else:
            for name, (out, into) in demand.items():
                totals[name][0] += out
                totals[name][1] += into
                if out:
                    contributors[(name, 'out')].add(plan['id'])
                if into:
                    contributors[(name, 'in')].add(plan['id'])
    return totals, contributors, missing


def corroborate(ident, entity, state, replaced, frame):
    """One transfer receipt must be landed by its own commit as a whole: both
    ledger lines, both pool movements and the segment fulfilment, all consistent
    with the requested litres and the segment's path at that time. Companion
    changes (plan wrap-up, joint cycle updates) in the same commit stay legal."""
    payload = entity.get('payload') or {}
    seg_id, litres = payload.get('segment'), payload.get('litres')
    info = dict(id=ident, plan=payload.get('id'), segment=seg_id, litres=litres, pools=[], ok=False)
    segment = state['segment'].get(seg_id) or {}
    before = replaced.get(('segment', seg_id)) or {}
    path = state['path'].get(segment.get('path')) or {}
    if path:
        info['pools'] = [p for p in (path.get('source'), path.get('destination')) if p]
    ok = bool(segment and before and path and type(litres) is int and litres >= 1)
    if ok:
        ok = (segment.get('transferred', 0) - before.get('transferred', 0) == litres and
              before.get('remaining', 0) - segment.get('remaining', 0) == litres)
    for key, sign in (('source', -1), ('destination', 1)):
        if not ok:
            break
        name = path.get(key)
        line = frame['ledger'].get(f'{ident}:{key}') or {}
        pool = state['pool'].get(name) or {}
        previous = replaced.get(('pool', name)) or {}
        ok = (line.get('pool') == name and line.get('delta') == sign * litres and
              line.get('segment') == seg_id and line.get('receipt') == ident and
              pool.get('volume') is not None and line.get('volume') == pool['volume'] and
              previous.get('volume') is not None and previous['volume'] + sign * litres == pool['volume'])
    info['ok'] = ok
    return info


def scan_commits(events):
    """Replay commit by commit: commitment history after every fully landed
    command, ledger provenance, and handover voucher status.

    A pool whose reserved demand exceeded its physical balance at some commit
    stays disputed even after the promises are later withdrawn. The default
    recovery is to re-establish a usable opening basis at the first commit where
    no transfer touched the pool during the dispute, every contributing promise
    was revoked, and pool volumes plus outstanding commitments reconcile with
    the evidence; a transfer that landed while its pool was over-committed can
    never be washed back into a verified voucher by later releases or balances.
    """
    differences = []
    disputes = []
    vouchers = []
    state = defaultdict(dict)
    expected = Counter()
    configured = False
    origin = {}
    ledger_lines = {}
    receipt_infos = []
    open_episodes = {}
    suspect = {}   # pool -> dict(contributors, permanent) while its dispute is unresolved
    cleared = {}   # pool -> seq where a usable opening basis was re-established
    gaps = set()
    for event in events:
        seq = event['seq']
        frame = defaultdict(dict)
        replaced = {}
        for kind, entity in event['changes']:
            ident = entity['id']
            replaced[(kind, ident)] = state[kind].get(ident)
            state[kind][ident] = entity
            frame[kind][ident] = entity
            origin.setdefault((kind, ident), seq)
        request = event['request']
        if request['domain'] == 'water' and request['operation'] == 'configure' and event['response']['ok']:
            expected.update({k: v['volume'] for k, v in request['data']['pools'].items()})
            configured = True
        for ident, line in frame['ledger'].items():
            expected[line['pool']] += line['delta']
            ledger_lines[ident] = (seq, line.get('receipt'))
        landed = []
        for ident, entity in frame['transfer_receipt'].items():
            info = corroborate(ident, entity, state, replaced, frame)
            info['seq'] = seq
            if not info['ok']:
                differences.append(['ledger_frame', ident, seq])
            landed.append(info)
        committed, contributors, missing = commitments(state)
        for ident in sorted(missing - gaps):
            gaps.add(ident)
            differences.append(['commitment_evidence', ident, seq])
        breach = {}
        for name, (out, into) in committed.items():
            pool = state['pool'].get(name)
            if pool is None:
                continue
            if out > pool['volume'] - pool['minimum']:
                breach[(name, 'out')] = (out, pool['volume'] - pool['minimum'])
            if into > pool['maximum'] - pool['volume']:
                breach[(name, 'in')] = (into, pool['maximum'] - pool['volume'])
        for key in list(open_episodes):
            if key not in breach:
                open_episodes.pop(key)['resolved'] = seq
        for key, (required, available) in breach.items():
            episode = open_episodes.get(key)
            if episode is None:
                episode = dict(pool=key[0], direction=key[1], seq=seq, resolved=None,
                               required=required, available=available,
                               plans=sorted(contributors[key]))
                open_episodes[key] = episode
                disputes.append(episode)
                differences.append(['commitment', key[0], key[1], seq, required, available,
                                    list(episode['plans'])])
            else:
                episode['plans'] = sorted(set(episode['plans']) | contributors[key])
                episode['required'] = max(episode['required'], required)
        for episode in open_episodes.values():
            entry = suspect.setdefault(episode['pool'], dict(contributors=set(), permanent=False))
            entry['contributors'].update(episode['plans'])
        reserved = {p['id'] for p in state['plan'].values() if p.get('reserved')}
        volumes_ok = configured and all(state['pool'].get(name, {}).get('volume') == volume
                                        for name, volume in expected.items())
        for info in landed:
            tainted = False
            basis = None
            for pool in info['pools']:
                if pool in suspect:
                    tainted = True
                    suspect[pool]['permanent'] = True
                elif pool in cleared:
                    basis = max(basis or 0, cleared[pool])
            info['tainted'] = tainted
            info['basis'] = basis if basis is not None else seq
        receipt_infos.extend(landed)
        for pool in list(suspect):
            entry = suspect[pool]
            open_now = any(episode['pool'] == pool for episode in open_episodes.values())
            if entry['permanent'] or open_now or entry['contributors'] & reserved or not volumes_ok:
                continue
            cleared[pool] = seq
            del suspect[pool]
    for ident, (line_seq, receipt) in ledger_lines.items():
        receipt_seq = origin.get(('transfer_receipt', receipt))
        if receipt_seq != line_seq:
            differences.append(['ledger_origin', ident, line_seq, receipt_seq])
    for info in receipt_infos:
        if not info['ok']:
            status, reason, basis = 'pending', 'frame', None
        elif info['tainted']:
            status, reason, basis = 'pending', 'dispute', None
        else:
            status, reason, basis = 'verified', None, info['basis']
        vouchers.append(dict(receipt=info['id'], seq=info['seq'], plan=info['plan'],
                             segment=info['segment'], litres=info['litres'],
                             pools=sorted(info['pools']), status=status, basis=basis, reason=reason))
    rebased = {pool: cleared.get(pool) for pool in set(cleared) | set(suspect)}
    return dict(differences=differences, disputes=disputes, vouchers=vouchers, rebased=rebased)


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
    committed, _, _ = commitments(state)
    for name, (out, into) in committed.items():
        row = state['pool'][name]
        if out > row['volume'] - row['minimum'] or into > row['maximum'] - row['volume']:
            differences.append(['reservation', name])
    scan = scan_commits(events)
    differences.extend(scan['differences'])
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
    return dict(ok=not differences, code='OK' if not differences else 'AUDIT_DIFFERENCE',
                differences=differences, seq=events[-1]['seq'] if events else 0,
                volumes=dict(expected), reservations=dict(committed),
                vouchers=scan['vouchers'], disputes=scan['disputes'], rebased=scan['rebased'],
                state=state, events=events)


KINDS = {
    'navigation': ('rules', 'ship', 'draft', 'application', 'cycle', 'membership', 'passage_receipt', 'authorization'),
    'water': ('water_config', 'pool', 'calibration', 'path', 'plan', 'segment', 'transfer_receipt', 'ledger'),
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
