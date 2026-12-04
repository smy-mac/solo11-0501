"""Applications, explicit geometry and individual passage evidence."""
from .store import Reject, integer, require, target, timestamp

SIDES = {'up': ('lower', 'upper'), 'down': ('upper', 'lower')}


def rules(s):
    configs = s.all('rules')
    require(configs, 'NAVIGATION_UNCONFIGURED')
    return configs[0]


def configure(s, d):
    require(not s.all('rules'), 'ALREADY_CONFIGURED')
    geometry = {key: integer(d[key]) for key in ('length', 'width', 'margin', 'gap')}
    require(min(geometry['length'], geometry['width']) > 2*geometry['margin'], 'INVALID_CHAMBER')
    for side in ('upper', 'lower'):
        spec = d['sides'][side]
        integer(spec['clearance'])
        require(type(spec['sill']) is int and type(spec['bed']) is int, 'INVALID_ELEVATION')
    return s.put('rules', d['id'], **geometry, sides=d['sides'], incompatible=d.get('incompatible', []))


def register(s, d):
    require(not s.get('ship', d['id'], True), 'ALREADY_EXISTS')
    ship = s.put('ship', d['id'], length=integer(d['length'], 1), width=integer(d['width'], 1),
                 category=d['category'], draft=integer(d['draft'], 1), measured_at=s.at)
    s.put('draft', f"{ship['id']}:1", ship=ship['id'], millimetres=ship['draft'], at=s.at,
          observer=d.get('operator'), replaces=None)
    return ship


def apply(s, d):
    s.get('ship', d['ship'])
    require(d['direction'] in SIDES, 'INVALID_DIRECTION')
    require(not s.get('application', d['id'], True), 'ALREADY_EXISTS')
    require(not any(x['ship'] == d['ship'] and x['state'] in ('queued', 'grouped') for x in s.all('application')),
            'SHIP_ALREADY_APPLIED')
    return s.put('application', d['id'], ship=d['ship'], direction=d['direction'],
                 sequence=integer(d['sequence']), priority=integer(d['priority']), state='queued', cycle=None)


def check_berth(config, ship, position, selected):
    x, y = position
    integer(x)
    integer(y)
    length, width = ship['length'], ship['width']
    margin, gap = config['margin'], config['gap']
    require(x >= margin and y >= margin and x+length <= config['length']-margin
            and y+width <= config['width']-margin, 'BERTH_BOUNDARY')
    for prior, (px, py) in selected:
        require(not any(sorted(pair) == sorted((ship['category'], prior['category']))
                        for pair in config['incompatible']), 'INCOMPATIBLE')
        require(x+length+gap <= px or px+prior['length']+gap <= x or
                y+width+gap <= py or py+prior['width']+gap <= y, 'BERTH_CLEARANCE')


def band_separated(config, ship, position, other, other_position):
    """True when the two rectangles keep the gap on the transverse axis."""
    x, y = position
    ox, oy = other_position
    return (y + ship['width'] + config['gap'] <= oy
            or oy + other['width'] + config['gap'] <= y)


def entry_blocker(config, ship, position, occupied):
    """Parked vessel that the entry sweep (from x=0 at fixed y) cannot clear."""
    x, y = position
    for other, other_position in occupied:
        if band_separated(config, ship, position, other, other_position):
            continue
        if x + ship['length'] + config['gap'] > other_position[0]:
            return other
    return None


def exit_blocker(config, ship, position, remaining):
    """Vessel still inside that blocks the exit sweep (toward x=length at fixed y)."""
    x, y = position
    for other, other_position in remaining:
        if band_separated(config, ship, position, other, other_position):
            continue
        if other_position[0] + other['length'] + config['gap'] > x:
            return other
    return None


CANDIDATE_REJECTS = {'BERTH_BOUNDARY', 'INCOMPATIBLE', 'BERTH_CLEARANCE', 'PASSAGE_BLOCKED'}


def exit_routing(config, head, selected):
    """Topological exit order (queue order breaks ties) and collateral count."""
    pairs = {(head[i]['ship'], head[j]['ship'])
             for i in range(len(head)) for j in range(len(head)) if i != j
             if not band_separated(config, selected[i][0], selected[i][1],
                                   selected[j][0], selected[j][1])
             and selected[j][1][0] + selected[j][0]['length'] + config['gap'] <= selected[i][1][0]}
    order, remaining = [], set(range(len(head)))
    while remaining:
        pick = next((i for i in range(len(head)) if i in remaining
                     and not any((head[a]['ship'], head[i]['ship']) in pairs for a in remaining)), None)
        require(pick is not None, 'NO_FEASIBLE_LAYOUT')
        order.append(head[pick]['ship'])
        remaining.remove(pick)
    return order, sorted(pairs)


def selection_note(best, feasible):
    if len(feasible) == 1:
        return '仅有一个候选组合能完成全组进出闸，按该唯一可行布置签发。'
    rivals = '；'.join(f"候选组合 {f['ranks']} 连带滞留 {f['collateral']} 艘次"
                      for f in feasible if f is not best)
    return (f"默认取舍为先最小化单船滞留时被连带堵住的船数、再按各船现场候选偏好排序："
            f"选中组合偏好序 {best['ranks']}、连带滞留 {best['collateral']} 艘次；{rivals}。")


def group_by_candidates(s, d, config, direction, queue):
    offers = d['candidates']
    require(isinstance(offers, dict) and offers, 'EMPTY_GROUP')
    head = queue[:len(offers)]
    missing = next((app['id'] for app in head if app['id'] not in offers), None)
    require(missing is None, 'QUEUE_WAITING', application=missing)
    unknown = set(offers) - {app['id'] for app in head}
    require(not unknown, 'APPLICATION_UNAVAILABLE')
    for ident in offers:
        require(isinstance(offers[ident], list) and offers[ident]
                and all(isinstance(pos, list) and len(pos) == 2 for pos in offers[ident]), 'EMPTY_GROUP')
    evidence = {app['id']: [] for app in head}
    feasible = []

    def search(index, selected, ranks):
        if index == len(head):
            order, pairs = exit_routing(config, head, selected)
            feasible.append(dict(ranks=list(ranks), collateral=len(pairs),
                                 positions=[pos for _, pos in selected],
                                 dependencies=[dict(blocking=a, blocked=b) for a, b in pairs],
                                 exit_order=order))
            return
        app, ship = head[index], s.get('ship', head[index]['ship'])
        for rank, pos in enumerate(offers[app['id']]):
            try:
                check_berth(config, ship, pos, selected)
                blocker = entry_blocker(config, ship, pos, selected)
                if blocker is not None:
                    raise Reject('PASSAGE_BLOCKED', blocked_by=blocker['id'])
            except Reject as exc:
                require(exc.code in CANDIDATE_REJECTS, 'INVALID_CANDIDATE')
                evidence[app['id']].append(dict(rank=rank, position=pos, reason=exc.code, **exc.detail))
                continue
            search(index + 1, selected + [(ship, pos)], ranks + [rank])

    search(0, [], [])
    require(feasible, 'NO_FEASIBLE_LAYOUT', evidence=evidence)
    best = min(feasible, key=lambda f: (f['collateral'], tuple(f['ranks'])))
    members, selection = [], []
    for index, app in enumerate(head):
        ship = s.get('ship', app['ship'])
        pos = best['positions'][index]
        selection.append(dict(application=app['id'], ship=ship['id'], rank=best['ranks'][index], position=pos))
        members.append(dict(application=app['id'], ship=ship['id'], position=pos, draft_version=ship['version'],
                            state='waiting', detention=None))
    route = dict(mode='candidate', rule='minimize_collateral_then_preference',
                 candidates={app['id']: offers[app['id']] for app in head},
                 preference=best['ranks'], collateral=best['collateral'],
                 dependencies=best['dependencies'], exit_order=best['exit_order'],
                 selection=selection, considered=feasible, evidence=evidence,
                 why=selection_note(best, feasible))
    result = s.put('cycle', d['id'], direction=direction, members=members, exit_order=best['exit_order'],
                   queue=[x['id'] for x in queue], decisions=[], rules=config['version'],
                   status='pending', phase='entry', plan=None, started=False,
                   authorization=None, reason=None, route=route)
    for member in members:
        app = s.get('application', member['application'])
        s.update('application', app, state='grouped', cycle=result['id'])
        s.put('membership', f"{result['id']}:{app['id']}", application=app['id'], cycle=result['id'],
              ship=app['ship'], position=member['position'])
    return result


def group(s, d):
    require(not s.get('cycle', d['id'], True), 'ALREADY_EXISTS')
    config = rules(s)
    direction = d['direction']
    require(direction in SIDES, 'INVALID_DIRECTION')
    if 'candidates' in d:
        require('positions' not in d and 'exit_order' not in d, 'MIXED_GROUP_MODE')
        queue = sorted((x for x in s.all('application') if x['direction'] == direction and x['state'] == 'queued'),
                       key=lambda x: (-x['priority'], x['sequence'], x['id']))
        return group_by_candidates(s, d, config, direction, queue)
    positions = d['positions']
    require(isinstance(positions, dict) and positions, 'EMPTY_GROUP')
    queue = sorted((x for x in s.all('application') if x['direction'] == direction and x['state'] == 'queued'),
                   key=lambda x: (-x['priority'], x['sequence'], x['id']))
    require(set(positions) <= {x['id'] for x in queue}, 'APPLICATION_UNAVAILABLE')
    selected, members, decisions = [], [], []
    for app in queue:
        ship = s.get('ship', app['ship'])
        ident = app['id']
        if ident not in positions:
            if len(members) == len(positions):
                break
            candidates = d.get('alternatives', {}).get(ident, [])
            require(candidates, 'QUEUE_WAITING', application=ident)
            reasons = []
            for candidate in candidates:
                try:
                    check_berth(config, ship, candidate, selected)
                except Reject as exc:
                    require(exc.code in {'BERTH_BOUNDARY', 'INCOMPATIBLE', 'BERTH_CLEARANCE'}, 'INVALID_CANDIDATE')
                    reasons.append(exc.code)
                else:
                    raise Reject('QUEUE_BYPASS', application=ident)
            decisions.append(dict(application=ident, candidates=candidates, reasons=reasons))
            continue
        pos = positions[ident]
        check_berth(config, ship, pos, selected)
        selected.append((ship, pos))
        members.append(dict(application=ident, ship=ship['id'], position=pos, draft_version=ship['version'],
                            state='waiting', detention=None))
    order = d['exit_order']
    require(len(order) == len(members) and set(order) == {m['ship'] for m in members}, 'INVALID_EXIT_ORDER')
    result = s.put('cycle', d['id'], direction=direction, members=members, exit_order=order,
                   queue=[x['id'] for x in queue], decisions=decisions, rules=config['version'],
                   status='pending', phase='entry', plan=None, started=False, authorization=None, reason=None)
    for member in members:
        app = s.get('application', member['application'])
        s.update('application', app, state='grouped', cycle=result['id'])
        s.put('membership', f"{result['id']}:{app['id']}", application=app['id'], cycle=result['id'],
              ship=app['ship'], position=member['position'])
    return result


def depth(s, side, ship, chamber_volume=None, side_volume=None):
    from .water import surface
    spec = rules(s)['sides'][side]
    chamber, approach = surface(s, 'chamber', chamber_volume), surface(s, side, side_volume)
    clearance = min(chamber-spec['sill'], approach-max(spec['sill'], spec['bed'])) - ship['draft']
    require(clearance >= spec['clearance'], 'UNDER_KEEL', ship=ship['id'], side=side,
            clearance=str(clearance), required=spec['clearance'], deficit=str(spec['clearance']-clearance))


def passage(s, side, ship):
    from . import equipment
    equipment.stationary(s)
    for dev in s.all('device'):
        equipment.qualify(dev)
        require(dev['position'] == ('open' if dev['id'] == side else 'closed'),
                'PASSAGE_POSITION', device=dev['id'])
    equipment.equal(s, side)
    depth(s, side, ship)


def move(s, d, entering):
    c = s.get('cycle', d['id'])
    require(isinstance(d['operator'], str) and d['operator'], 'INVALID_OPERATOR')
    s.remember('passage_receipt', d['receipt'], d, at=s.at, movement='enter' if entering else 'exit')
    side = SIDES[c['direction']][0 if entering else 1]
    require(d['side'] == side, 'WRONG_SIDE')
    require(c['status'] == 'authorized' and c['phase'] == ('entry' if entering else 'exit'), 'CYCLE_NOT_READY')
    require(d['authorization'] == c['authorization'], 'OLD_AUTHORIZATION')
    pending = {m['ship']: m for m in c['members'] if m['state'] == ('waiting' if entering else 'inside')}
    routed = c.get('route') is not None
    if entering or not routed:
        order = list(pending) if entering else c['exit_order']
        first = next((ident for ident in order if ident in pending), None)
        require(first is not None and first == d['ship'], 'PASSAGE_ORDER')
    member = pending.get(d['ship'])
    require(member is not None, 'PASSAGE_ORDER')
    first = member['ship']
    ship = s.get('ship', first)
    s.basis[f'ship:{first}'] = ship['version']
    if not entering:
        # The planned order is only the initial feasible arrangement: adjudicate real positions.
        others = [(s.get('ship', m['ship']), m['position'])
                  for m in c['members'] if m['state'] == 'inside' and m['ship'] != first]
        if routed:
            blocker = exit_blocker(rules(s), ship, member['position'], others)
            if blocker is not None:
                raise Reject('PASSAGE_BLOCKED', ship=first, blocked_by=blocker['id'])
    passage(s, side, ship)
    location = s.db.execute('SELECT cycle FROM locations WHERE ship=?', (first,)).fetchone()
    require(location is None if entering else location == (c['id'],), 'SHIP_LOCATION')
    if entering:
        s.db.execute('INSERT INTO locations(ship,cycle) VALUES(?,?)', (first, c['id']))
    else:
        s.db.execute('DELETE FROM locations WHERE ship=?', (first,))
        app = s.get('application', member['application'])
        s.update('application', app, state='completed')
    member.update(state='inside' if entering else 'exited', receipt=d['receipt'], detention=None)
    phase = c['phase']
    if entering and not any(m['state'] == 'waiting' for m in c['members']):
        phase = 'transfer'
    if not entering and not any(m['state'] == 'inside' for m in c['members']):
        phase = 'completed'
        s.db.execute('DELETE FROM chamber WHERE cycle=?', (c['id'],))
    return s.update('cycle', c, started=True, phase=phase,
                    status='completed' if phase == 'completed' else 'authorized')


def cancel(s, d):
    from . import cycle
    c = s.get('cycle', d['id'])
    member = next((m for m in c['members'] if m['ship'] == d['ship']), None)
    require(member and member['state'] == 'waiting', 'CANNOT_CANCEL_OCCUPANCY')
    member['state'] = 'withdrawn'
    app = s.get('application', member['application'])
    s.update('application', app, state='withdrawn')
    c = s.update('cycle', c, phase='transfer' if c['started'] and not any(m['state'] == 'waiting'
                 for m in c['members']) else c['phase'])
    return cycle.suspend(s, c, 'MEMBER_WITHDRAWN')


def sound(s, d):
    from . import cycle
    ship = s.get('ship', d['id'])
    measured = d.get('measured_at', s.at)
    require(timestamp(measured) >= timestamp(ship['measured_at']), 'OLD_MEASUREMENT')
    new = s.update('ship', ship, draft=integer(d['draft'], 1), measured_at=measured)
    s.put('draft', f"{ship['id']}:{new['version']}", ship=ship['id'], millimetres=new['draft'], at=measured,
          observer=d['observer'], replaces=ship['version'])
    for c in s.all('cycle'):
        if any(m['ship'] == ship['id'] and m['state'] == 'waiting' for m in c['members']):
            cycle.suspend(s, c, 'DRAFT_REVIEW')
    return new


def review(s, d):
    from . import cycle
    return cycle.review(s, d)


COMMANDS = {name: (target(kind), fn) for name, kind, fn in [
    ('configure', 'rules', configure), ('register', 'ship', register), ('apply', 'application', apply),
    ('group', 'cycle', group), ('cancel', 'cycle', cancel), ('sound-draft', 'ship', sound),
    ('enter', 'cycle', lambda s, d: move(s, d, True)), ('exit', 'cycle', lambda s, d: move(s, d, False)),
    ('review', 'cycle', review)]}
