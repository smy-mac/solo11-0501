"""Exact levels, ordered commitments and measured bilateral transfers."""
from fractions import Fraction
from .store import integer, require, target, Reject

POOLS = {'upper', 'lower', 'chamber', 'saving'}
STAGES = ('fill', 'store')


def level(points, volume):
    require(points[0][0] <= volume <= points[-1][0], 'OUTSIDE_CALIBRATION', volume=volume)
    for (left, bottom), (right, top) in zip(points, points[1:]):
        if volume <= right:
            return bottom + Fraction((volume-left)*(top-bottom), right-left)


def surface(s, pool, volume=None):
    record = s.get('pool', pool)
    table = s.get('calibration', pool)
    return level(table['points'], record['volume'] if volume is None else volume)


def configure(s, d):
    require(not s.get('water_config', d['id'], True) and not s.all('pool'), 'ALREADY_CONFIGURED')
    require(set(d['pools']) == POOLS, 'INVALID_POOLS')
    for name, pool in d['pools'].items():
        points = pool['points']
        require(len(points) >= 2 and all(len(p) == 2 and type(p[0]) is int and p[0] >= 0
                    and type(p[1]) is int for p in points), 'INVALID_CALIBRATION')
        require(all(a < c and b < e for (a, b), (c, e) in zip(points, points[1:])), 'INVALID_CALIBRATION')
        volume = integer(pool['volume'])
        level(points, volume)
        s.put('calibration', name, points=points)
        s.put('pool', name, volume=volume, minimum=points[0][0], maximum=points[-1][0])
    for name, path in d['paths'].items():
        source, destination = path['source'], path['destination']
        require(source in POOLS and destination in POOLS and source != destination, 'INVALID_PATH')
        require(isinstance(path['valve'], str) and path['valve'], 'INVALID_PATH')
        s.put('path', name, source=source, destination=destination, valve=path['valve'],
              exclusive=path.get('exclusive', []))
    return s.put('water_config', d['id'], pools=sorted(POOLS))


def commitment(s, segments):
    balance = dict.fromkeys(POOLS, 0)
    needs = {name: [0, 0] for name in sorted(POOLS)}
    for seg in segments:
        if not seg['remaining']:
            continue
        path = s.get('path', seg['path'])
        for key, sign in [('source', -1), ('destination', 1)]:
            pool = path[key]
            balance[pool] += sign * seg['remaining']
            needs[pool][0] = max(needs[pool][0], -balance[pool])
            needs[pool][1] = max(needs[pool][1], balance[pool])
    return needs, balance


def segments(s, plan):
    return [s.get('segment', ident) for ident in plan['segments']]


def held(s, exclude):
    totals = {name: [0, 0] for name in sorted(POOLS)}
    for record in s.all('plan'):
        if record['id'] != exclude and record['reserved']:
            for pool, (out, into) in commitment(s, segments(s, record))[0].items():
                totals[pool][0] += out
                totals[pool][1] += into
    return totals


def check_budget(s, ident, steps):
    needs, balance = commitment(s, steps)
    others = held(s, ident)
    for name, (out, into) in needs.items():
        pool = s.get('pool', name)
        available = pool['volume'] - pool['minimum'] - others[name][0]
        capacity = pool['maximum'] - pool['volume'] - others[name][1]
        require(out <= available, 'INSUFFICIENT_WATER', pool=name, required=out, available=available)
        require(into <= capacity, 'INSUFFICIENT_CAPACITY', pool=name, required=into, available=capacity)
    return balance


def project(s, steps):
    volumes = {p['id']: p['volume'] for p in s.all('pool')}
    result = []
    for step in steps:
        path = s.get('path', step['path'])
        source, destination = path['source'], path['destination']
        volumes[source] -= step['remaining']
        volumes[destination] += step['remaining']
        result.append({name: {'litres': volumes[name], 'level_mm': str(surface(s, name, volumes[name]))}
                       for name in (source, destination)})
    return result


def plan(s, d):
    from . import cycle, equipment
    require(not s.get('plan', d['id'], True), 'ALREADY_EXISTS')
    if d.get('cycle'):
        require(not cycle.active(s) and not holding(s), 'CHAMBER_BUSY')
    steps = [dict(path=step['path'], amount=integer(step['litres'], 1), transferred=0,
                  remaining=step['litres']) for step in d['segments']]
    require(steps, 'EMPTY_PLAN')
    for step in steps:
        equipment.path_qualified(s, s.get('path', step['path']))
    check_budget(s, d['id'], steps)
    projection = project(s, steps)
    member_ids = [f"{d['id']}:{index}" for index in range(len(steps))]
    record = s.put('plan', d['id'], flow='plan', segments=member_ids, reserved=True, status='reserved',
                   cycle=d.get('cycle'), projection=projection, occupancy=None,
                   calibrations={p['id']: p['version'] for p in s.all('calibration')})
    for ident, step in zip(member_ids, steps):
        s.put('segment', ident, plan=d['id'], **step)
    if record['cycle']:
        cycle.authorize(s, s.get('cycle', record['cycle']), record)
    return record


def release(s, d):
    from . import cycle
    record = s.get('plan', d['id'])
    require(record['reserved'], 'NO_RESERVATION')
    if record.get('flow') == 'fill' and any(x['transferred'] for x in segments(s, record)):
        require(False, 'RESERVATION_STARTED')
    result = s.update('plan', record, reserved=False, status='released', occupancy=None)
    if s.get('occupancy', record['id'], True):
        s.update('occupancy', s.get('occupancy', record['id']), active=False, released=s.at)
    s.db.execute('DELETE FROM occupancy WHERE plan=?', (record['id'],))
    if record['cycle']:
        cycle.suspend(s, s.get('cycle', record['cycle']), 'RESERVATION_RELEASED')
    return result


def transfer(s, d):
    from . import equipment, cycle
    record = s.get('plan', d['id'])
    s.remember('transfer_receipt', d['receipt'], d, at=s.at)
    require(record['reserved'], 'NO_RESERVATION')
    step = next((x for x in segments(s, record) if x['remaining']), None)
    require(step and step['id'] == d['segment'], 'SEGMENT_ORDER')
    amount = integer(d['litres'], 1)
    require(amount <= step['remaining'], 'EXCEEDS_REMAINING')
    path = s.get('path', step['path'])
    equipment.path_open(s, path)
    active = cycle.active(s)
    occupied = holding(s)
    if record['cycle']:
        c = s.get('cycle', record['cycle'])
        require(c['status'] == 'authorized' and c['phase'] == 'transfer' and c['plan'] == record['id'],
                'CYCLE_NOT_TRANSFERRING')
        require(d.get('authorization') == c['authorization'], 'OLD_AUTHORIZATION')
    elif occupied and 'chamber' in (path['source'], path['destination']):
        require(record['id'] == occupied['id'], 'CHAMBER_COMMITTED')
    elif active and 'chamber' in (path['source'], path['destination']):
        require(active['status'] == 'paused' and all(m['state'] != 'waiting' for m in active['members']),
                'CHAMBER_COMMITTED')
    balances = {}
    others = held(s, record['id'])
    for key, sign in [('source', -1), ('destination', 1)]:
        name = path[key]
        pool = s.get('pool', name)
        volume = pool['volume'] + sign * amount
        require(volume >= pool['minimum'] + others[name][0], 'INSUFFICIENT_WATER', pool=name)
        require(volume <= pool['maximum'] - others[name][1], 'INSUFFICIENT_CAPACITY', pool=name)
        s.update('pool', pool, volume=volume)
        s.put('ledger', f"{d['receipt']}:{key}", pool=name, delta=sign*amount, receipt=d['receipt'],
              segment=step['id'], volume=volume)
        balances[name] = dict(litres=volume, level_mm=str(surface(s, name)))
    s.update('segment', step, transferred=step['transferred']+amount, remaining=step['remaining']-amount)
    pending = any(x['remaining'] for x in segments(s, record))
    if record.get('flow') == 'fill':
        s.update('plan', record, reserved=pending, status='reserved' if pending else 'delivered')
    else:
        s.update('plan', record, reserved=pending, status='reserved' if pending else 'completed')
    if record['cycle'] and not pending:
        s.update('cycle', c, phase='exit')
    return dict(segment=step['id'], transferred=amount, remaining=step['remaining']-amount, balances=balances)


def holding(s):
    """The replenishment work order currently holding the empty chamber."""
    return next((p for p in s.all('plan') if p.get('flow') == 'fill' and p.get('occupancy')), None)


def quota(s, ident):
    """Water each pool may still offer or accept once other signed plans are honoured."""
    pools = {p['id']: p for p in s.all('pool')}
    others = held(s, ident)
    return {name: dict(out=pools[name]['volume'] - pools[name]['minimum'] - others[name][0],
                       into=pools[name]['maximum'] - pools[name]['volume'] - others[name][1])
            for name in POOLS}


def wear_room(s, valve):
    dev = s.get('device', valve)
    return dev['limit'] - (dev['wear'] - dev['baseline'])


def schedule(s, steps):
    """Every segment is opened, actually transferred (possibly in parts), then closed."""
    result = []
    for index, step in enumerate(steps):
        path = s.get('path', step['path'])
        result.append(dict(segment=index, path=step['path'], valve=path['valve'],
                           source=path['source'], destination=path['destination'],
                           litres=step['remaining'], actions=['open', 'transfer', 'close']))
    return result


def viable(s, ident, steps):
    """Whole-route feasibility: water prefix, valve wear after every completed action."""
    if not steps:
        return ['NO_ROUTE', {}]
    try:
        check_budget(s, ident, steps)
    except Reject as exc:
        return [exc.code, exc.detail]
    trips = {}
    for step in steps:
        valve = s.get('path', step['path'])['valve']
        trips[valve] = trips.get(valve, 0) + 2
    for valve, count in trips.items():
        room = wear_room(s, valve)
        if not count < room:
            return ['WEAR_LIMIT', dict(device=valve, required=count, remaining=room)]
    return dict(trips=trips, schedule=schedule(s, steps))


def staged_steps(s, ident, litres, fill_path, store_path):
    room = quota(s, ident)['chamber']['into']
    if room <= 0:
        return None
    steps, left = [], litres
    while left:
        amount = min(left, room)
        steps.append(dict(path=fill_path, amount=amount, transferred=0, remaining=amount))
        steps.append(dict(path=store_path, amount=amount, transferred=0, remaining=amount))
        left -= amount
    return steps


def fill(s, d):
    """Saving-pool replenishment from the upper pool, direct or staged through an empty chamber."""
    from . import cycle, equipment
    require(not s.get('plan', d['id'], True), 'ALREADY_EXISTS')
    require(isinstance(d.get('routes'), list) and d['routes'], 'INVALID_ROUTES')
    require(isinstance(d.get('operator'), str) and d['operator'], 'INVALID_OPERATOR')
    litres = integer(d['litres'], 1)
    allowed = set(d['routes'])
    shapes = {}
    for name in allowed:
        path = s.get('path', name, True)
        require(path is not None, 'UNKNOWN_ROUTE', route=name)
        kind = (path['source'], path['destination'])
        require(kind in {('upper', 'saving'), ('upper', 'chamber'), ('chamber', 'saving')},
                'INVALID_ROUTE', route=name)
        shapes.setdefault(kind, []).append(name)
    candidates, refused = [], []
    if shapes.get(('upper', 'chamber')) and shapes.get(('chamber', 'saving')):
        if cycle.active(s) or holding(s):
            refused.append(dict(route='STAGED', code='CHAMBER_COMMITTED'))
        else:
            steps = staged_steps(s, d['id'], litres, sorted(shapes[('upper', 'chamber')])[0],
                                 sorted(shapes[('chamber', 'saving')])[0])
            attempt = viable(s, d['id'], steps or [])
            if isinstance(attempt, dict):
                candidates.append(('STAGED', steps, attempt))
            else:
                refused.append(dict(route='STAGED', code=attempt[0], detail=attempt[1]))
    else:
        refused.append(dict(route='STAGED', code='ROUTE_UNAVAILABLE'))
    if shapes.get(('upper', 'saving')):
        steps = [dict(path=sorted(shapes[('upper', 'saving')])[0], amount=litres,
                      transferred=0, remaining=litres)]
        attempt = viable(s, d['id'], steps)
        if isinstance(attempt, dict):
            candidates.append(('DIRECT', steps, attempt))
        else:
            refused.append(dict(route='DIRECT', code=attempt[0], detail=attempt[1]))
    else:
        refused.append(dict(route='DIRECT', code='ROUTE_UNAVAILABLE'))
    require(candidates, 'NO_VIABLE_ROUTE', refused=refused)
    # Staging is the default: it spends wear on the chamber valves instead of the direct
    # connection, keeping that valve qualified for a later top-up. Direct is used only when
    # staging cannot be signed at all.
    staged = next((item for item in candidates if item[0] == 'STAGED'), None)
    if staged:
        choice, steps, check, reason = *staged, 'PRESERVE_DIRECT_CAPACITY'
    else:
        choice, steps, check = candidates[0]
        reason = 'STAGED_UNAVAILABLE' if choice == 'STAGED' else 'DIRECT_ONLY'
    for step in steps:
        equipment.path_qualified(s, s.get('path', step['path']))
    member_ids = [f"{d['id']}:{index}" for index in range(len(steps))]
    basis = dict(choice=choice, reason=reason,
                 alternatives=[dict(route=x, viable=True) for x, _, _ in candidates] + refused,
                 quota=quota(s, d['id']), wear={v: wear_room(s, v) for v in check['trips']},
                 trips=check['trips'])
    record = s.put('plan', d['id'], flow='fill', segments=member_ids, reserved=True, status='reserved',
                   cycle=None, projection=project(s, steps), route=choice, basis=basis,
                   litres=litres, operator=d['operator'], routes=sorted(allowed),
                   occupancy='chamber' if choice == 'STAGED' else None,
                   schedule=check['schedule'])
    for ident, step in zip(member_ids, steps):
        s.put('segment', ident, plan=d['id'], **step)
    if record['occupancy']:
        s.put('occupancy', d['id'], plan=d['id'], active=True, started=s.at)
        s.db.execute('INSERT OR IGNORE INTO occupancy(slot,plan) VALUES(1,?)', (d['id'],))
    return record


def close_occupancy(s, device):
    """The chamber returns to navigation only after the last used valve has closed convincingly."""
    from . import equipment
    record = holding(s)
    if not record or any(x['remaining'] for x in segments(s, record)):
        return None
    used = {s.get('path', x['path'])['valve'] for x in segments(s, record)}
    if device['id'] not in used:
        return None
    for valve in used:
        dev = s.get('device', valve)
        if dev['position'] != 'closed':
            return None
        try:
            equipment.qualify(dev)
        except Reject:
            return None
    s.update('occupancy', s.get('occupancy', record['id']), active=False, closed=s.at, device=device['id'])
    s.db.execute('DELETE FROM occupancy WHERE plan=?', (record['id'],))
    return s.update('plan', record, occupancy=None, status='completed')


COMMANDS = {name: (target(kind), fn) for name, kind, fn in [
    ('configure', 'water_config', configure), ('plan', 'plan', plan), ('release', 'plan', release),
    ('transfer', 'plan', transfer), ('fill', 'plan', fill)]}
