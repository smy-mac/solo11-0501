"""Repeatable handover using only public business requests."""
import json
from pathlib import Path
from .audit import check

FIXTURE = Path(__file__).resolve().parent.parent / 'fixtures' / 'lock.json'
CLOCK = '2026-01-01T08:00:00+00:00'


class Scenario:
    def __init__(self, store):
        self.store = store
        self.receipts = []
        self.counter = 0

    def run(self, domain, operation, code='OK', **data):
        from . import navigation, water, equipment
        self.counter += 1
        command = f'demo:{self.counter}'
        historical = self.store.db.execute('SELECT request FROM events WHERE command=?', (command,)).fetchone()
        module = {'navigation': navigation, 'water': water, 'equipment': equipment}[domain]
        if historical:
            expected = json.loads(historical[0])['expected']
        else:
            kind, ident = module.COMMANDS[operation][0](data)
            expected = (self.store.get(kind, ident, True) or {}).get('version', 0)
        result = self.store.command(domain, operation, data, command_id=command, at=CLOCK,
                                    received=CLOCK, expected=expected)
        if result['code'] != code:
            raise RuntimeError(f'演练第 {self.counter} 步 {operation}: {result}')
        self.receipts.append(result)
        return result

    def state(self, kind, ident):
        # On replay the database already contains later facts. Read the step's snapshot.
        from .audit import replay
        return replay(self.store, self.receipts[-1]['seq'])[0][kind][ident]

    def configure(self):
        for domain, operation, body in json.loads(FIXTURE.read_text()):
            self.run(domain, operation, **body)

    def move_device(self, ident, position, outcome='completed'):
        action = f'action-{self.counter+1}'
        self.run('equipment', 'issue', id=ident, position=position, action=action, operator='值班员')
        return self.run('equipment', 'receipt', id=ident, action=action, receipt=action,
                        outcome=outcome, generation=self.state('device', ident)['generation'])

    def plan(self, ident, steps, cycle=None):
        self.run('water', 'plan', id=ident, cycle=cycle,
                 segments=[dict(path=p, litres=l) for p,l in steps])

    def transfer(self, plan, index, path, litres):
        self.move_device(path, 'open')
        owner = self.state('plan', plan)['cycle']
        authorization = self.state('cycle', owner)['authorization'] if owner else None
        result = self.run('water', 'transfer', id=plan, segment=f'{plan}:{index}', litres=litres,
                          receipt=f'water-{self.counter+1}', authorization=authorization)
        self.move_device(path, 'closed')
        return result

    def independent(self, ident, path, litres):
        self.plan(ident, [(path, litres)])
        self.transfer(ident, 0, path, litres)

    def group(self, cycle, ships, direction='up'):
        positions = {}
        for index, ident in enumerate(ships):
            self.run('navigation', 'register', id=ident, length=200, width=100, draft=20, category='A')
            self.run('navigation', 'apply', id=f'app-{ident}', ship=ident, direction=direction,
                     priority=1, sequence=index)
            positions[f'app-{ident}'] = [10+index*220, 10]
        self.run('navigation', 'group', id=cycle, direction=direction, positions=positions, exit_order=ships)

    def upbound_pause(self, cycle='halt', ships=('P', 'Q'), draft=29):
        """Two upbound ships inside, fill plan of 62 L with 30 L measured, then an operator pause."""
        positions = {}
        for index, ident in enumerate(ships):
            self.run('navigation', 'register', id=ident, length=200, width=100, draft=draft, category='A')
            self.run('navigation', 'apply', id=f'app-{ident}', ship=ident, direction='up',
                     priority=1, sequence=index)
            positions[f'app-{ident}'] = [10+index*220, 10]
        self.run('navigation', 'group', id=cycle, direction='up', positions=positions,
                 exit_order=list(ships))
        self.plan(f'{cycle}-water', [('fill', 62)], cycle)
        self.move_device('lower', 'open')
        for ident in ships:
            self.passage(cycle, ident, 'lower', 'enter')
        self.move_device('lower', 'closed')
        self.transfer(f'{cycle}-water', 0, 'fill', 30)
        # transfer() closes the fill valve itself: valves are now secured before the pause.
        return self.run('navigation', 'review', id=cycle, pause=True)

    def passage(self, cycle, ship, side, operation, code='OK'):
        return self.run('navigation', operation, code, id=cycle, ship=ship, side=side, operator='调度员',
                        authorization=self.state('cycle', cycle)['authorization'], receipt=f'pass-{self.counter+1}')

    def restore(self):
        self.run('equipment', 'defect', id='lower', defect='door-defect', description='关门中断')
        self.run('equipment', 'repair', id='lower', work='door-work', technician='检修员',
                 replacement=True, defects=['door-defect'])
        for ident, work, generation, start, end, code in [
            ('wrong', 'wrong', 2, None, 'closed', 'WRONG_WORK'),
            ('old', 'door-work', 1, None, 'closed', 'OLD_GENERATION'),
            ('locate', 'door-work', 2, None, 'closed', 'OK'),
            ('open', 'door-work', 2, 'closed', 'open', 'OK'),
            ('close', 'door-work', 2, 'open', 'closed', 'OK'),
        ]:
            self.run('equipment', 'witness', code, id='lower', work=work, witness=ident,
                     generation=generation, start=start, position=end, observer='见证员')
        self.run('equipment', 'restore', id='lower', work='door-work')


def demo(store):
    s = Scenario(store)
    s.configure()
    s.group('shortage', ['A'])
    s.plan('shortage-water', [('reuse', 40), ('fill', 20)], 'shortage')
    s.run('water', 'release', id='shortage-water')
    s.independent('bleed-before', 'bleed', 30)
    s.run('navigation', 'review', 'INSUFFICIENT_WATER', id='shortage')
    s.independent('replace-before', 'supply', 30)
    s.run('navigation', 'review', id='shortage')
    s.move_device('lower', 'open')
    s.passage('shortage', 'A', 'lower', 'enter')
    s.move_device('lower', 'closed')
    s.transfer('shortage-water', 0, 'reuse', 15)
    s.run('water', 'release', id='shortage-water')
    s.independent('bleed-during', 'bleed', 15)
    s.run('navigation', 'review', 'INSUFFICIENT_WATER', id='shortage')
    s.independent('replace-during', 'supply', 15)
    s.run('navigation', 'review', id='shortage')
    s.transfer('shortage-water', 0, 'reuse', 25)
    s.transfer('shortage-water', 1, 'fill', 20)
    s.move_device('upper', 'open')
    s.passage('shortage', 'A', 'upper', 'exit')
    s.move_device('upper', 'closed')
    s.independent('reset', 'drain', 60)
    s.group('interruption', ['B'])
    s.plan('interruption-water', [('fill', 60)], 'interruption')
    s.move_device('lower', 'open')
    s.passage('interruption', 'B', 'lower', 'enter')
    s.move_device('lower', 'closed', 'interrupted')
    s.run('equipment', 'issue', 'INTERLOCK', id='fill', position='open', action='blocked', operator='值班员')
    s.restore()
    s.run('navigation', 'review', id='interruption')
    s.transfer('interruption-water', 0, 'fill', 60)
    s.move_device('upper', 'open')
    s.passage('interruption', 'B', 'upper', 'exit')
    s.move_device('upper', 'closed')
    s.independent('reset-again', 'drain', 60)
    s.group('draft', ['C', 'D'])
    s.plan('draft-water', [('fill', 60)], 'draft')
    s.move_device('lower', 'open')
    s.passage('draft', 'C', 'lower', 'enter')
    s.run('navigation', 'sound-draft', id='D', draft=25, observer='测量员')
    s.passage('draft', 'D', 'lower', 'enter', 'CYCLE_NOT_READY')
    s.run('navigation', 'review', id='draft')
    s.passage('draft', 'D', 'lower', 'enter')
    s.move_device('lower', 'closed')
    s.transfer('draft-water', 0, 'fill', 60)
    s.move_device('upper', 'open')
    s.run('navigation', 'sound-draft', id='C', draft=91, observer='测量员')
    s.passage('draft', 'C', 'upper', 'exit', 'UNDER_KEEL')
    s.move_device('upper', 'closed')
    # A reviewed release also covers an already executed joint plan when only exit remains.
    s.run('navigation', 'review', id='draft', pause=True)
    s.independent('clearance', 'fill', 1)
    s.run('navigation', 'review', id='draft')
    s.move_device('upper', 'open')
    s.passage('draft', 'C', 'upper', 'exit')
    s.passage('draft', 'D', 'upper', 'exit')
    audit = check(store)
    return dict(ok=audit['ok'], volumes=audit['volumes'], receipts=s.receipts,
                cycles=list(audit['state']['cycle'].values()))


def _reissue_options():
    return [dict(side='upper', segments=[dict(path='fill', litres=32)]),
            dict(side='lower', segments=[dict(path='drain', litres=30)])]


def reissue_demo(store, *, only=None, redraft=None):
    """Loaded-pause reissue drill on the fixture calibration; returns the full command trail."""
    s = Scenario(store)
    s.configure()
    s.upbound_pause()
    if redraft is not None:
        ship, draft = redraft
        s.run('navigation', 'sound-draft', id=ship, draft=draft, observer='复测员')
    options = _reissue_options()
    if only is not None:
        options = [options[only]]
    return s.run('navigation', 'reissue', id='halt', options=options, operator='值班员'), s
