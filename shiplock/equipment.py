"""Mechanical evidence and maintenance, independent of vessel requests."""
from .store import integer, require, target, timestamp, Reject

POSITIONS = {'open', 'closed', 'unknown'}
GATES = {'upper', 'lower'}


def configure(s, d):
    require(not s.all('device'), 'ALREADY_CONFIGURED')
    require(GATES <= set(d['devices']), 'MISSING_GATE')
    for ident, spec in d['devices'].items():
        position = spec['position']
        require(position in POSITIONS and spec['witness'], 'MISSING_INITIAL_WITNESS')
        s.put('device', ident, role='gate' if ident in GATES else 'valve', position=position,
              generation=1, pending=None, isolated=position == 'unknown', wear=0, baseline=0,
              limit=integer(spec['limit'], 1), work=None, initial_witness=spec['witness'])
    return s.put('equipment_config', d['id'], tolerance=integer(d['tolerance']))


def tolerance(s):
    configs = s.all('equipment_config')
    require(configs, 'EQUIPMENT_UNCONFIGURED')
    return configs[0]['tolerance']


def qualify(device):
    require(not device['isolated'], 'DEVICE_ISOLATED', device=device['id'])
    require(device['position'] != 'unknown', 'UNKNOWN_POSITION', device=device['id'])
    require(device['wear']-device['baseline'] < device['limit'], 'WEAR_LIMIT', device=device['id'])


def stationary(s, exclude=None):
    require(all(not dev['pending'] or dev['pending'] == exclude for dev in s.all('device')), 'ACTION_IN_PROGRESS')


def equal(s, side, volume=None):
    from .water import surface
    difference = abs(surface(s, 'chamber', volume) - surface(s, side))
    require(difference <= tolerance(s), 'NOT_LEVEL', side=side, difference=str(difference))


def interlock(s, dev, goal, *, pending=None, trial=False):
    stationary(s, pending)
    if not trial:
        qualify(dev)
    if goal == 'open':
        if dev['role'] == 'gate':
            from .cycle import occupied
            require(not occupied(s), 'CHAMBER_COMMITTED')
            equal(s, dev['id'])
        for other in s.all('device'):
            if other['id'] != dev['id']:
                require(other['position'] == 'closed', 'INTERLOCK', device=other['id'])
                qualify(other)


def path_qualified(s, path):
    valve = s.get('device', path['valve'])
    require(valve['role'] == 'valve' and valve['id'] not in path['exclusive'], 'INVALID_PATH')
    for ident in set(path['exclusive']) | GATES | {valve['id']}:
        qualify(s.get('device', ident))


def path_open(s, path):
    stationary(s)
    path_qualified(s, path)
    for dev in s.all('device'):
        qualify(dev)
        goal = 'open' if dev['id'] == path['valve'] else 'closed'
        require(dev['position'] == goal, 'PATH_POSITION', device=dev['id'], required=goal)


def issue(s, d):
    dev = s.get('device', d['id'])
    goal = d['position']
    require(goal in {'open', 'closed'} and goal != dev['position'], 'INVALID_ACTION')
    require(not s.get('action', d['action'], True), 'ACTION_ID_EXISTS')
    interlock(s, dev, goal)
    action = s.put('action', d['action'], device=dev['id'], generation=dev['generation'],
                   start=dev['position'], goal=goal, operator=d['operator'], at=s.at,
                   basis=dev['version'], state='pending')
    s.update('device', dev, pending=action['id'])
    return action


def interrupt(s, dev, reason):
    if dev['pending']:
        s.update('action', s.get('action', dev['pending']), state='interrupted', reason=reason, ended=s.at)
    return s.update('device', dev, pending=None, position='unknown', isolated=True)


def receipt(s, d):
    dev = s.get('device', d['id'])
    s.remember('action_receipt', d['receipt'], d, at=s.at)
    action = s.get('action', d['action'])
    require(dev['pending'] == action['id'] and action['device'] == dev['id'] and action['state'] == 'pending',
            'WRONG_ACTION')
    require(d['generation'] == action['generation'] == dev['generation'], 'OLD_GENERATION')
    require(timestamp(s.at) >= timestamp(action['at']), 'ACTION_WINDOW')
    outcome = d['outcome']
    require(outcome in {'completed', 'interrupted', 'cancelled'}, 'INVALID_OUTCOME')
    if outcome != 'completed':
        interrupt(s, dev, outcome)
        return action | {'state': 'interrupted'}
    try:
        require(dev['position'] == action['start'], 'ACTION_START_CHANGED')
        interlock(s, dev, action['goal'], pending=action['id'])
    except Reject as exc:
        interrupt(s, dev, exc.code)
        return dict(decision='MECHANICAL_CONFLICT', action=action['id'], reason=exc.code)
    s.update('device', dev, pending=None, position=action['goal'], wear=dev['wear']+1)
    action = s.update('action', action, state='completed', receipt=d['receipt'], ended=s.at)
    if action['goal'] == 'closed':
        from .water import close_occupancy
        close_occupancy(s, s.get('device', action['device']))
    return action


def defect(s, d):
    dev = s.get('device', d['id'])
    require(not s.get('defect', d['defect'], True), 'ALREADY_EXISTS')
    blocking = d.get('blocking', True)
    if blocking:
        isolate(s, d)
    return s.put('defect', d['defect'], device=dev['id'], blocking=blocking,
                 description=d['description'], open=True, at=s.at)


def isolate(s, d):
    dev = s.get('device', d['id'])
    if dev['pending']:
        return interrupt(s, dev, 'ISOLATED')
    return s.update('device', dev, isolated=True)


def repair(s, d):
    dev = s.get('device', d['id'])
    require(dev['isolated'] and not dev['pending'], 'NOT_ISOLATED')
    require(not s.get('work', d['work'], True), 'ALREADY_EXISTS')
    generation = dev['generation'] + int(bool(d.get('replacement')))
    for ident in d.get('defects', []):
        record = s.get('defect', ident)
        require(record['device'] == dev['id'] and record['open'], 'WRONG_DEFECT')
        s.update('defect', record, open=False, work=d['work'])
    s.update('device', dev, work=d['work'], generation=generation, position='unknown')
    return s.put('work', d['work'], device=dev['id'], generation=generation,
                 technician=d['technician'], repaired_at=s.at, restored=False, evidence_epoch=0)


def witness(s, d):
    dev = s.get('device', d['id'])
    require(dev['isolated'] and dev['work'] and d['work'] == dev['work'], 'WRONG_WORK')
    work = s.get('work', d['work'])
    require(d['generation'] == work['generation'] == dev['generation'], 'OLD_GENERATION')
    require(d['observer'] and d['observer'] != work['technician'], 'SELF_WITNESS')
    require(timestamp(s.at) >= timestamp(work['repaired_at']), 'WITNESS_WINDOW')
    from .cycle import active
    current = active(s)
    require(not current or current['phase'] != 'transfer' or current['status'] != 'authorized', 'LOADED_TEST')
    require(not s.get('witness', d['witness'], True) and not s.get('witness_conflict', d['witness'], True),
            'DUPLICATE_RECEIPT')
    start, end = d.get('start'), d['position']
    require(end in POSITIONS, 'INVALID_POSITION')
    stationary(s)
    require(all(x['position'] == 'closed' for x in s.all('device') if x['id'] != dev['id']), 'TEST_INTERLOCK')
    if start is not None:
        require(start in {'open', 'closed'} and end in {'open', 'closed'} and start != end, 'INVALID_TRIAL')
        consistent = start == dev['position']
    else:
        consistent = dev['position'] in ('unknown', end)
    if not consistent:
        s.remember('witness_conflict', d['witness'], d, at=s.at, device=dev['id'], work=work['id'])
        s.update('work', work, evidence_epoch=work['evidence_epoch']+1)
        s.update('device', dev, position='unknown')
        return dict(decision='CONFLICTING_WITNESS')
    if 'open' in (start, end):
        interlock(s, dev, 'open', trial=True)
    result = s.remember('witness', d['witness'], d, at=s.at, device=dev['id'], work=work['id'],
                        generation=dev['generation'], start=start, end=end, epoch=work['evidence_epoch'])
    s.update('device', dev, position=end, wear=dev['wear']+int(start is not None))
    return result


def restore(s, d):
    dev = s.get('device', d['id'])
    require(dev['isolated'] and dev['work'] and dev['work'] == d['work'], 'WRONG_WORK')
    require(not any(x['device'] == dev['id'] and x['blocking'] and x['open'] for x in s.all('defect')),
            'OPEN_DEFECT')
    work = s.get('work', d['work'])
    evidence = [x for x in s.all('witness') if x['work'] == dev['work']
                and x['generation'] == dev['generation'] and x['epoch'] == work['evidence_epoch']]
    require({('open', 'closed'), ('closed', 'open')} <= {(x['start'], x['end']) for x in evidence}, 'MISSING_TRIAL')
    require(dev['position'] != 'unknown', 'UNKNOWN_POSITION')
    s.update('work', work, restored=True, restored_at=s.at, evidence=[x['id'] for x in evidence])
    return s.update('device', dev, isolated=False, baseline=dev['wear'])


COMMANDS = {name: (target('equipment_config' if name == 'configure' else 'device'), fn)
            for name, fn in [('configure', configure), ('issue', issue), ('receipt', receipt), ('defect', defect),
                             ('isolate', isolate), ('repair', repair), ('witness', witness), ('restore', restore)]}
