"""Joint authorizations leave physical facts and unfinished obligations intact."""
from . import equipment, navigation, water
from .store import Reject, integer, require

# Stable tie-breaking when the duty officer offers more than one workable option.
POLICY = [
    ('original_heading', '优先保留原航向：离闸侧与原编组出口一致的方案先选'),
    ('less_water', '同优先度下续作转水总量较小的方案先选'),
    ('submission_order', '再相同则按方案上报的先后次序选取'),
]


def active(s):
    row = s.db.execute('SELECT cycle FROM chamber').fetchone()
    return s.get('cycle', row[0]) if row else None


def exit_side(s, c):
    """Effective exit side: a reissue authorization may reroute the loaded cycle."""
    if c.get('authorization'):
        issued = s.get('authorization', c['authorization'], True)
        if issued and issued.get('side'):
            return issued['side']
    return navigation.SIDES[c['direction']][1]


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
    if steps:
        require(any('chamber' in (p['source'], p['destination'])
                    for p in (s.get('path', x['path']) for x in steps)), 'NO_CHAMBER_CONVERSION')
    for dev in s.all('device'):
        equipment.qualify(dev)
    for step in steps:
        if step['remaining']:
            equipment.path_qualified(s, s.get('path', step['path']))
    end = water.check_budget(s, plan['id'], steps)
    entrance, _original_exit = navigation.SIDES[c['direction']]
    out_side = exit_side(s, c)
    chamber = s.get('pool', 'chamber')['volume'] + end['chamber']
    target = s.get('pool', out_side)['volume'] + end[out_side]
    difference = abs(water.surface(s, 'chamber', chamber) - water.surface(s, out_side, target))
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
                        navigation.depth(s, out_side, ship, chamber, target)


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


def _evaluate_option(s, c, option):
    side = option['side']
    require(side in ('upper', 'lower'), 'INVALID_SIDE', side=side)
    steps = []
    for index, step in enumerate(option['segments']):
        require(set(step) <= {'path', 'litres'}, 'INVALID_OPTION')
        amount = integer(step['litres'], 1)
        path = s.get('path', step['path'])
        equipment.path_qualified(s, path)
        steps.append(dict(path=step['path'], amount=amount, transferred=0, remaining=amount,
                          id=f"reissue-pending:{index}"))
    if steps:
        require(any('chamber' in (s.get('path', x['path'])['source'],
                                  s.get('path', x['path'])['destination']) for x in steps),
                'NO_CHAMBER_CONVERSION')
        # Reuse the retiring plan's id as the budget exclude key so its reservation cannot crowd
        # the candidate: held() skips that plan, and the candidate itself is not stored yet.
        end = water.check_budget(s, c['plan'], steps)
        chamber = s.get('pool', 'chamber')['volume'] + end['chamber']
        target = s.get('pool', side)['volume'] + end[side]
    else:
        end = dict.fromkeys(water.POOLS, 0)
        chamber, target = s.get('pool', 'chamber')['volume'], s.get('pool', side)['volume']
    difference = abs(water.surface(s, 'chamber', chamber) - water.surface(s, side, target))
    require(difference <= equipment.tolerance(s), 'EXIT_PROJECTION_NOT_LEVEL', difference=str(difference))
    for member in c['members']:
        if member['state'] == 'inside':
            navigation.depth(s, side, s.get('ship', member['ship']), chamber, target)
    return dict(end=end, chamber=chamber, target=target, steps=steps)


def _selection_reasons(chosen, feasible_triples):
    """Explain which stable policy tiers actually decided the winner."""
    chosen_original, chosen_neg_litres, chosen_index = chosen[:3]
    reasons = []
    same_heading = [t for t in feasible_triples if t[0] == chosen_original and t[2] != chosen_index]
    if chosen_original:
        if any(not t[0] for t in feasible_triples):
            reasons.append('original_heading')
    else:
        # The original-heading tier was present in the offer but every such option failed checks.
        reasons.append('original_heading_unavailable')
    # Triples rank by negated litres, so a rival moves more water when its negated value is smaller.
    if any(t[1] < chosen_neg_litres for t in same_heading):
        reasons.append('less_water')
    if any(t[1] == chosen_neg_litres and t[2] < chosen_index for t in same_heading):
        reasons.append('submission_order')
    return reasons or ['submission_order']


def reissue(s, d):
    """Re-sign a loaded, paused cycle against a set of workable continuation options."""
    c = s.get('cycle', d['id'])
    require(not any(m['state'] == 'exited' for m in c['members']), 'SHIP_ALREADY_EXITED')
    require(c['status'] == 'paused' and c['started'] and c['plan'], 'CYCLE_NOT_PAUSED')
    require(all(m['state'] != 'waiting' for m in c['members']), 'WAITING_MEMBER_PRESENT')
    options = d['options']
    require(isinstance(options, list) and options, 'EMPTY_OPTIONS')
    original_side = navigation.SIDES[c['direction']][1]
    reports, feasible = [], []
    for index, option in enumerate(options):
        require(isinstance(option, dict) and set(option) == {'side', 'segments'}
                and isinstance(option['segments'], list), 'INVALID_OPTION')
        try:
            evaluation = _evaluate_option(s, c, option)
        except Reject as exc:
            reports.append(dict(index=index, side=option['side'],
                                litres=sum(integer(x['litres'], 1) for x in option['segments']),
                                feasible=False, reason=exc.code, detail=exc.detail))
            continue
        litres = sum(x['remaining'] for x in evaluation['steps'])
        reports.append(dict(index=index, side=option['side'], litres=litres, feasible=True,
                            reason='OK', chamber_litres=evaluation['chamber'],
                            target_litres=evaluation['target'],
                            chamber_level_mm=str(water.surface(s, 'chamber', evaluation['chamber'])),
                            target_level_mm=str(water.surface(s, option['side'], evaluation['target']))))
        feasible.append((option['side'] == original_side, -litres, -index, option, evaluation))
    if not feasible:
        raise Reject('NO_FEASIBLE_OPTION', options=reports)
    winner = max(feasible)
    chosen_original, neg_litres, neg_index, chosen, evaluation = winner
    index, chosen_side = -neg_index, chosen['side']
    litres = -neg_litres
    reasons = _selection_reasons(winner, feasible)
    # Atomically retire the old reservation before creating the continuation plan.
    old_plan = s.get('plan', c['plan'])
    old_auth = c['authorization']
    s.update('plan', old_plan, reserved=False, status='superseded')
    plan_id = f"{c['id']}:reissue{c['version']+1}"
    segment_ids = [f'{plan_id}:{i}' for i in range(len(evaluation['steps']))]
    projection = water.project(s, evaluation['steps']) if evaluation['steps'] else []
    s.put('plan', plan_id, segments=segment_ids, reserved=bool(evaluation['steps']),
          status='reserved' if evaluation['steps'] else 'completed', cycle=c['id'], projection=projection,
          calibrations={p['id']: p['version'] for p in s.all('calibration')}, supersedes=old_plan['id'])
    for ident, step in zip(segment_ids, evaluation['steps']):
        s.put('segment', ident, plan=plan_id, path=step['path'], amount=step['amount'],
              transferred=0, remaining=step['remaining'])
    snapshot = versions(s)
    snapshot.update({f'ship:{m["ship"]}': s.get('ship', m['ship'])['version']
                     for m in c['members'] if m['state'] == 'inside'})
    snapshot.update({f'cycle:{c["id"]}': c['version'], f'plan:{plan_id}': 1})
    s.basis.update(snapshot)
    auth_id = f"{c['id']}:{c['version']+1}"
    s.put('authorization', auth_id, cycle=c['id'], plan=plan_id, side=chosen_side, at=s.at, basis=snapshot,
          supersedes=old_auth, reissue=True, policy=[x[0] for x in POLICY],
          operator=d.get('operator'),
          obligations=[dict(segment=ident, remaining=step['remaining'], version=1)
                       for ident, step in zip(segment_ids, evaluation['steps'])])
    s.update('cycle', c, plan=plan_id, status='authorized', reason=None, obstruction={},
             authorization=auth_id, phase='transfer' if evaluation['steps'] else 'exit')
    return dict(authorization=auth_id, plan=plan_id, side=chosen_side, option_index=index,
                original_side=original_side, policy=[x[0] for x in POLICY],
                selection=dict(reasons=reasons,
                               why=(f"按稳定优先原则 {[x[0] for x in POLICY]} 选中 {index} 号方案："
                                    f"{chosen_side} 侧离闸，续作转水 {litres} 升；依据 {reasons}")),
                options=reports)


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
        for member in c['members']:
            if member['state'] != 'inside':
                continue
            ship = s.get('ship', member['ship'])
            side = exit_side(s, c)
            detention = None
            try:
                navigation.depth(s, side, ship)
                if c['phase'] == 'exit':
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
