"""Joint authorizations leave physical facts and unfinished obligations intact."""
from . import equipment, navigation, water
from .store import Reject, require


def active(s):
    row = s.db.execute('SELECT cycle FROM chamber').fetchone()
    return s.get('cycle', row[0]) if row else None


def suspend(s, c, reason, detail=None):
    if c['plan']:
        p = s.get('plan', c['plan'])
        if p['reserved']:
            s.update('plan', p, reserved=False, status='released')
    if not c['started']:
        s.db.execute('DELETE FROM chamber WHERE cycle=?', (c['id'],))
    return s.update('cycle', c, status='paused' if c['started'] else 'review', reason=reason,
                    obstruction=detail or {})


def versions(s):
    return {f'{kind}:{row["id"]}': row['version'] for kind in ('pool', 'calibration', 'device', 'rules')
            for row in s.all(kind)}


def validate(s, c, plan, *, drafts=False):
    require(plan['cycle'] == c['id'] and (not c['plan'] or c['plan'] == plan['id']), 'WRONG_PLAN')
    require(c['phase'] != 'completed' and any(m['state'] in ('waiting', 'inside') for m in c['members']),
            'NO_PASSAGE_OBLIGATIONS')
    steps = water.segments(s, plan)
    require(any('chamber' in (p['source'], p['destination'])
                for p in (s.get('path', x['path']) for x in steps)), 'NO_CHAMBER_CONVERSION')
    for dev in s.all('device'):
        equipment.qualify(dev)
    for step in steps:
        if step['remaining']:
            equipment.path_qualified(s, s.get('path', step['path']))
    end = water.check_budget(s, plan['id'], steps)
    entrance, exit_side = navigation.SIDES[c['direction']]
    chamber = s.get('pool', 'chamber')['volume'] + end['chamber']
    target = s.get('pool', exit_side)['volume'] + end[exit_side]
    difference = abs(water.surface(s, 'chamber', chamber) - water.surface(s, exit_side, target))
    require(difference <= equipment.tolerance(s), 'EXIT_PROJECTION_NOT_LEVEL', difference=str(difference))
    if c['phase'] == 'entry':
        equipment.equal(s, entrance)
        selected = []
        for m in c['members']:
            if m['state'] in ('waiting', 'inside'):
                ship = s.get('ship', m['ship'])
                navigation.check_berth(navigation.rules(s), ship, m['position'], selected)
                selected.append((ship, m['position']))
                if m['state'] == 'waiting':
                    require(drafts or ship['version'] == m['draft_version'], 'DRAFT_REVIEW')
                    navigation.depth(s, entrance, ship)
                    if not c['started']:
                        navigation.depth(s, exit_side, ship, chamber, target)


def authorize(s, c, plan):
    require(not c['plan'] and c['status'] == 'pending', 'ALREADY_BOUND')
    return grant(s, c, plan)


def grant(s, c, plan, review=False):
    equipment.stationary(s)
    other = active(s)
    require(not other or other['id'] == c['id'], 'CHAMBER_BUSY')
    validate(s, c, plan, drafts=review)
    snapshot = versions(s)
    snapshot.update({f'ship:{m["ship"]}': s.get('ship', m['ship'])['version'] for m in c['members']})
    snapshot.update({f'cycle:{c["id"]}': c['version'], f'plan:{plan["id"]}': plan['version']})
    s.basis.update(snapshot)
    auth_id = f"{c['id']}:{c['version']+1}"
    s.put('authorization', auth_id, cycle=c['id'], plan=plan['id'], at=s.at, basis=snapshot,
          obligations=[dict(segment=x['id'], remaining=x['remaining'], version=x['version'])
                       for x in water.segments(s, plan)])
    s.db.execute('INSERT OR IGNORE INTO chamber(slot,cycle) VALUES(1,?)', (c['id'],))
    if review:
        for member in c['members']:
            if member['state'] == 'waiting':
                member['draft_version'] = s.get('ship', member['ship'])['version']
        if any(x['remaining'] for x in water.segments(s, plan)):
            s.update('plan', plan, reserved=True, status='reserved')
    return s.update('cycle', c, plan=plan['id'], status='authorized', reason=None,
                    obstruction={}, authorization=auth_id)


def review(s, d):
    c = s.get('cycle', d['id'])
    require(c['plan'] and c['phase'] != 'completed', 'NO_REVIEWABLE_PLAN')
    if d.get('pause'):
        require(c['status'] == 'authorized', 'CYCLE_NOT_READY')
        return suspend(s, c, 'OPERATOR_PAUSE')
    return grant(s, c, s.get('plan', c['plan']), review=True)


def recheck(s):
    if not s.changes:
        return
    s.basis.update(versions(s))
    for c in s.all('cycle'):
        if c['status'] == 'authorized':
            try:
                validate(s, c, s.get('plan', c['plan']))
            except Reject as exc:
                c = suspend(s, c, exc.code, exc.detail)
        if c['phase'] == 'completed':
            continue
        dirty = False
        routed = c.get('route') is not None
        for member in c['members']:
            if member['state'] != 'inside':
                continue
            ship = s.get('ship', member['ship'])
            side = navigation.SIDES[c['direction']][1]
            detention = None
            try:
                navigation.depth(s, side, ship)
                if c['phase'] == 'exit':
                    if routed:
                        others = [(s.get('ship', m['ship']), m['position'])
                                  for m in c['members']
                                  if m['state'] == 'inside' and m['ship'] != member['ship']]
                        blocker = navigation.exit_blocker(navigation.rules(s), ship, member['position'], others)
                        if blocker is not None:
                            raise Reject('PASSAGE_BLOCKED', ship=ship['id'], blocked_by=blocker['id'])
                    navigation.passage(s, side, ship)
            except Reject as exc:
                basis = versions(s)
                basis[f'ship:{ship["id"]}'] = ship['version']
                detention = dict(code=exc.code, detail=exc.detail, basis=basis)
            if member['detention'] != detention:
                member['detention'] = detention
                dirty = True
        if dirty:
            s.update('cycle', c, members=c['members'])
