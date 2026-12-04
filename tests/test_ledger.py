import json
import threading
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from shiplock import audit, cycle, demo, equipment, navigation, store, water


def setUpModule():
    root = Path(__file__).resolve().parents[1]
    for module in (audit, cycle, demo, equipment, navigation, store, water):
        print(module.__file__, flush=True)
        if not Path(module.__file__).resolve().is_relative_to(root / 'shiplock'):
            raise AssertionError(module.__file__)


class Ledger(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / 'ledger.sqlite'
        self.db = store.Store(self.path)
        self.addCleanup(self.db.db.close)
        self.s = demo.Scenario(self.db)

    def test_handover_paths_and_replay(self):
        first = demo.demo(self.db)
        self.assertEqual(first, demo.demo(self.db))
        self.assertTrue(first['ok'])
        self.db.db.close()
        with store.Store(self.path) as reopened:
            result = audit.check(reopened)
            self.assertTrue(result['ok'], result['differences'])
            self.assertEqual(result['volumes']['chamber'], 101)
            self.assertEqual(reopened.db.execute('SELECT count(*) FROM locations').fetchone()[0], 0)
            for event in result['events']:
                if (event['request']['domain'], event['request']['operation']) == ('water', 'transfer') and event['response']['ok']:
                    self.assertEqual(sum(audit.check(reopened, event['seq'])['volumes'].values()), 600)
            events = result['events']
            shortages = [e for e in events if e['response']['code'] == 'INSUFFICIENT_WATER']
            self.assertEqual(len(shortages), 2)
            for index, event in enumerate(shortages):
                state = audit.replay(reopened, event['seq'])[0]
                self.assertEqual(state['pool']['saving']['volume'], 10)
                self.assertEqual(state['pool']['chamber']['volume'], [40, 55][index])
                self.assertEqual(state['cycle']['shortage']['members'][0]['state'], ['waiting', 'inside'][index])
                self.assertEqual(state['segment']['shortage-water:0']['remaining'], [40, 25][index])
            self.assertEqual(result['state']['segment']['shortage-water:0']['transferred'], 40)
            self.assertEqual(result['state']['device']['lower']['generation'], 2)
            receipt = next(e for e in events if e['request']['operation'] == 'transfer' and
                           e['request']['data']['segment'] == 'shortage-water:0')
            req = receipt['request']
            kwargs = {k: req[k] for k in ('expected', 'at', 'received')}
            self.assertEqual(reopened.command('water', 'transfer', req['data'], command_id=receipt['command'],
                                              **kwargs), receipt['response'])
            kwargs['expected'] = reopened.get('plan', 'shortage-water')['version']
            self.assertEqual(reopened.command('water', 'transfer', req['data'], command_id='physical-replay',
                                              **kwargs)['code'], 'DUPLICATE_RECEIPT')
            interruption = next(e for e in events if e['request']['operation'] == 'receipt' and
                                e['request']['data']['outcome'] == 'interrupted')
            state = audit.replay(reopened, interruption['seq'])[0]
            self.assertEqual(state['device']['lower']['position'], 'unknown')
            self.assertEqual(state['cycle']['interruption']['status'], 'paused')
            self.assertEqual(state['cycle']['interruption']['members'][0]['state'], 'inside')
            self.assertEqual(state['pool']['chamber']['volume'], 40)
            rejected = next(e for e in events if e['response']['code'] == 'UNDER_KEEL')
            self.assertEqual(rejected['response']['detail']['deficit'], '1')
            state = audit.replay(reopened, rejected['seq'])[0]
            self.assertEqual(state['device']['upper']['position'], 'open')
            self.assertEqual(state['pool']['chamber']['volume'], 100)
            self.assertEqual(state['cycle']['draft']['members'][0]['detention']['code'], 'UNDER_KEEL')
            exit_c = next(e for e in events if e['request']['operation'] == 'exit' and
                          e['request']['data']['ship'] == 'C' and e['response']['ok'])
            state = audit.replay(reopened, exit_c['seq'])[0]
            self.assertEqual([x['state'] for x in state['cycle']['draft']['members']], ['exited', 'inside'])
            self.assertEqual(state['cycle']['draft']['status'], 'authorized')
            self.assertTrue(audit.check(reopened, exit_c['seq'])['ok'])

    def test_navigation_queue_and_berths_without_water(self):
        domain, operation, d = json.loads(demo.FIXTURE.read_text())[0]
        self.s.run(domain, operation, **d)
        for index, (ship, category) in enumerate([('A', 'A'), ('B', 'A'), ('C', 'B')]):
            self.s.run('navigation', 'register', id=ship, category=category, length=200, width=100, draft=20)
            self.s.run('navigation', 'apply', id=ship, ship=ship, direction='up', sequence=index, priority=1)
        self.s.run('navigation', 'group', 'QUEUE_WAITING', id='g', direction='up', positions={'B': [10,10]}, exit_order=['B'])
        self.s.run('navigation', 'group', 'QUEUE_BYPASS', id='g', direction='up', positions={'B': [10,10]},
                   alternatives={'A': [[10,10]]}, exit_order=['B'])
        self.s.run('navigation', 'group', 'BERTH_CLEARANCE', id='g', direction='up', positions={'A': [10,10], 'B': [229,10]}, exit_order=['A','B'])
        self.s.run('navigation', 'group', 'INCOMPATIBLE', id='g', direction='up', positions={'A': [10,10], 'C': [790,390]},
                   alternatives={'B': [[10,10]]}, exit_order=['A','C'])
        self.s.run('navigation', 'group', id='g', direction='up', positions={'A': [10,10], 'B': [790,390]}, exit_order=['B','A'])
        self.s.run('navigation', 'cancel', id='g', ship='B')
        self.assertFalse(self.db.all('plan'))
        self.assertEqual(self.db.get('application', 'B')['state'], 'withdrawn')

    def test_downstream_and_passage_interlocks(self):
        self.s.configure()
        self.s.independent('raise', 'fill', 60)
        self.s.group('down', ['X', 'Y'], 'down')
        self.s.plan('down-water', [('store', 20), ('drain', 40)], 'down')
        self.s.passage('down', 'X', 'lower', 'enter', 'WRONG_SIDE')
        self.s.passage('down', 'Y', 'upper', 'enter', 'PASSAGE_ORDER')
        self.s.passage('down', 'X', 'upper', 'enter', 'PASSAGE_POSITION')
        self.s.move_device('upper', 'open')
        valid = self.s.passage('down', 'X', 'upper', 'enter')
        event = audit.replay(self.db, valid['seq'])[1][-1]['request']
        self.s.run('navigation', 'enter', 'DUPLICATE_RECEIPT', **event['data'])
        self.s.run('navigation', 'cancel', 'CANNOT_CANCEL_OCCUPANCY', id='down', ship='X')
        self.s.passage('down', 'Y', 'upper', 'enter')
        self.s.move_device('upper', 'closed')
        self.s.transfer('down-water', 0, 'store', 20)
        self.s.transfer('down-water', 1, 'drain', 40)
        self.s.move_device('lower', 'open')
        self.s.passage('down', 'X', 'lower', 'exit')
        self.s.passage('down', 'Y', 'lower', 'exit')
        self.assertEqual(self.db.get('cycle', 'down')['status'], 'completed')
        self.assertTrue(audit.check(self.db)['ok'])

    def test_independent_water_and_exact_calibration(self):
        self.s.configure()
        self.assertEqual(water.level([[0, 7], [3, 8], [5, 10]], 3), 8)
        self.assertEqual(water.level([[0, 7], [3, 8]], 1), Fraction(22, 3))
        with self.assertRaises(store.Reject):
            water.level([[0, 7], [3, 8]], 4)
        self.s.run('water', 'plan', 'INSUFFICIENT_WATER', id='too-much', segments=[dict(path='reuse', litres=41)])
        self.s.run('water', 'plan', 'INSUFFICIENT_CAPACITY', id='too-full', segments=[dict(path='supply', litres=111)])
        self.s.plan('solo', [('store', 10), ('reuse', 45)])
        self.s.run('water', 'transfer', 'PATH_POSITION', id='solo', segment='solo:0', receipt='wrong', litres=1)
        self.s.move_device('store', 'open')
        self.s.run('water', 'transfer', 'EXCEEDS_REMAINING', id='solo', segment='solo:0', receipt='wrong', litres=11)
        self.s.move_device('store', 'closed')
        self.s.transfer('solo', 0, 'store', 10)
        self.s.transfer('solo', 1, 'reuse', 45)
        self.assertEqual(self.db.get('pool', 'saving')['volume'], 5)
        self.assertFalse(self.db.all('application'))

    def test_device_receipts_and_maintenance_without_ships(self):
        self.s.configure()
        self.s.run('equipment', 'issue', 'NOT_LEVEL', id='upper', position='open', action='upper', operator='d')
        self.s.run('equipment', 'issue', id='lower', position='open', action='pending', operator='d')
        self.s.run('equipment', 'issue', 'ACTION_IN_PROGRESS', id='fill', position='open', action='overlap', operator='d')
        too_early = self.db.command('equipment', 'receipt', dict(id='lower', action='pending', receipt='early',
            generation=1, outcome='completed'), command_id='earlier', expected=2,
            at='2026-01-01T07:59:59+00:00', received=demo.CLOCK)
        self.assertEqual(too_early['code'], 'ACTION_WINDOW')
        self.assertEqual(self.db.get('device', 'lower')['pending'], 'pending')
        self.s.run('equipment', 'receipt', 'OLD_GENERATION', id='lower', action='pending', receipt='old', generation=0, outcome='completed')
        self.s.run('equipment', 'receipt', id='lower', action='pending', receipt='known', generation=1, outcome='interrupted')
        self.s.run('equipment', 'receipt', 'DUPLICATE_RECEIPT', id='lower', action='pending', receipt='known', generation=1, outcome='completed')
        self.assertEqual(self.db.get('device','lower')['position'], 'unknown')
        self.s.restore()
        self.assertEqual(self.db.get('device','lower')['wear'], 2)
        self.assertFalse(self.db.all('ship'))
        self.assertTrue(audit.check(self.db)['ok'])

    def test_two_connections_compete_for_joint_chamber(self):
        self.s.configure()
        self.s.group('one', ['X'])
        self.s.group('two', ['Y'])
        barrier, results = threading.Barrier(2), []
        def contend(name):
            with store.Store(self.path) as connection:
                barrier.wait(timeout=3)
                results.append(connection.command('water', 'plan', dict(id=name, cycle=name,
                    segments=[dict(path='fill', litres=60)]), command_id=name, expected=0,
                    at=demo.CLOCK, received=demo.CLOCK))
        workers = [threading.Thread(target=contend, args=(name,)) for name in ('one', 'two')]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(4)
        self.assertEqual(sorted(x['code'] for x in results), ['CHAMBER_BUSY','OK'])
        self.assertEqual(len(self.db.all('plan')), 1)
        self.assertEqual(len(self.db.all('segment')), 1)
        self.assertTrue(audit.check(self.db)['ok'])

    def test_cross_module_failure_rolls_back_and_retries(self):
        self.s.configure()
        self.s.group('resume', ['X'])
        data = dict(id='joined', cycle='resume', segments=[dict(path='fill', litres=60)])
        options = dict(command_id='retry', at=demo.CLOCK, received=demo.CLOCK, expected=0)
        def fail(conn):
            self.assertEqual(conn.get('cycle', 'resume')['status'], 'authorized')
            self.assertTrue(conn.all('plan'))
            raise RuntimeError('injected')
        with self.assertRaisesRegex(RuntimeError, 'injected'):
            self.db.command('water','plan',data, fault=fail, **options)
        self.db.db.close()
        with store.Store(self.path) as conn:
            self.assertFalse(conn.all('plan'))
            self.assertIsNone(cycle.active(conn))
            self.assertEqual(conn.get('cycle', 'resume')['status'], 'pending')
            self.assertFalse(conn.db.execute('SELECT 1 FROM events WHERE command=?', ('retry',)).fetchone())
            receipt = conn.command('water','plan',data, **options)
            self.assertEqual(receipt['code'], 'OK')
            self.assertEqual(receipt, conn.command('water','plan',data, **options))
            self.assertEqual(conn.command('water','plan',data | {'extra': 1}, **options)['code'], 'COMMAND_ID_CONFLICT')
            draft = dict(id='X', draft=21, observer='observer')
            self.assertEqual(conn.command('navigation','sound-draft',draft, **(options | {'command_id':'stale'}))['code'], 'STALE_VERSION')
            self.assertTrue(audit.check(conn)['ok'])


class Replenishment(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / 'fill.sqlite'
        self.db = store.Store(self.path)
        self.addCleanup(self.db.db.close)
        self.s = demo.Scenario(self.db)

    def configure(self, chamber_top=None, store_limit=None, supply_limit=None):
        spec = json.loads(demo.FIXTURE.read_text())
        for domain, operation, body in spec:
            if domain == 'water' and chamber_top:
                body['pools']['chamber']['points'] = [[0, 0], [chamber_top, 150]]
            if domain == 'equipment':
                if store_limit:
                    body['devices']['store']['limit'] = store_limit
                if supply_limit:
                    body['devices']['supply']['limit'] = supply_limit
            self.s.run(domain, operation, **body)

    def move(self, ident, goal):
        action = f'move-{self.s.counter+1}'
        self.s.run('equipment', 'issue', id=ident, position=goal, action=action, operator='值班员')
        return self.s.run('equipment', 'receipt', id=ident, action=action, receipt=action,
                          outcome='completed', generation=self.s.state('device', ident)['generation'])

    def walk(self, plan):
        """Open, actually transfer the whole segment, close; return receipts."""
        record = self.db.get('plan', plan)
        for index, ident in enumerate(record['segments']):
            step = self.db.get('segment', ident)
            self.move(step['path'], 'open')
            self.s.run('water', 'transfer', id=plan, segment=ident, litres=step['remaining'],
                       receipt=f'water-{self.s.counter+1}', authorization=None)
            self.move(step['path'], 'closed')
        return record

    def command(self, data, command_id):
        return self.db.command('water', 'fill', data, command_id=command_id, at=demo.CLOCK,
                               received=demo.CLOCK, expected=0)

    def test_staged_replenishment_keeps_chamber_within_limit(self):
        self.configure(chamber_top=50, store_limit=8)
        receipt = self.s.run('water', 'fill', id='topup', litres=20, routes=['fill', 'store'], operator='值班员')
        record = self.db.get('plan', 'topup')
        self.assertEqual(record['route'], 'STAGED')
        self.assertEqual(receipt['result']['basis']['choice'], 'STAGED')
        self.assertEqual(receipt['result']['basis']['reason'], 'PRESERVE_DIRECT_CAPACITY')
        self.assertEqual([self.db.get('segment', ident)['amount'] for ident in record['segments']],
                         [10, 10, 10, 10])
        for line in record['projection']:
            self.assertLessEqual(line['chamber']['litres'], 50)
        self.walk('topup')
        self.assertEqual(self.db.get('pool', 'chamber')['volume'], 40)
        self.assertEqual(self.db.get('pool', 'saving')['volume'], 60)
        self.assertFalse(self.db.db.execute('SELECT 1 FROM occupancy').fetchall())
        self.assertEqual(self.db.get('plan', 'topup')['status'], 'completed')
        self.assertTrue(audit.check(self.db)['ok'])

    def test_wear_shortfall_rejects_without_side_effects(self):
        self.configure(chamber_top=50, store_limit=4)
        before = {p['id']: p['volume'] for p in self.db.all('pool')}
        receipt = self.command(dict(id='topup', litres=20, routes=['fill', 'store'], operator='值班员'), 'cmd')
        self.assertEqual(receipt['code'], 'NO_VIABLE_ROUTE')
        self.assertEqual(receipt['detail']['refused'][0]['code'], 'WEAR_LIMIT')
        after = {p['id']: p['volume'] for p in self.db.all('pool')}
        self.assertEqual(before, after)
        self.assertIsNone(self.db.get('plan', 'topup', True))
        self.assertFalse(self.db.db.execute('SELECT 1 FROM occupancy').fetchall())
        self.assertTrue(audit.check(self.db)['ok'])

    def test_default_route_protects_direct_valve(self):
        self.configure(supply_limit=3)
        first = self.s.run('water', 'fill', id='first', litres=20, routes=['supply', 'fill', 'store'], operator='值班员')
        self.assertEqual(first['result']['route'], 'STAGED')
        self.assertEqual(first['result']['basis']['wear'], {'fill': 200, 'store': 200})
        self.assertEqual(first['result']['basis']['trips'], {'fill': 2, 'store': 2})
        self.walk('first')
        self.assertEqual(self.db.get('device', 'supply')['wear'], 0)
        second = self.s.run('water', 'fill', id='second', litres=1, routes=['supply'], operator='值班员')
        self.assertEqual(second['result']['route'], 'DIRECT')
        self.assertEqual(second['result']['basis']['choice'], 'DIRECT')
        self.assertEqual(second['result']['basis']['reason'], 'DIRECT_ONLY')
        self.assertTrue(audit.check(self.db)['ok'])

    def test_direct_after_staged_needs_a_fresh_spare_trip(self):
        self.configure()
        first = self.s.run('water', 'fill', id='first', litres=20, routes=['supply'], operator='值班员')
        self.assertEqual(first['result']['route'], 'DIRECT')
        self.walk('first')
        self.assertEqual(self.db.get('device', 'supply')['wear'], 2)
        self.assertEqual(self.db.get('device', 'supply')['limit'], 200)
        second = self.s.run('water', 'fill', id='second', litres=1, routes=['supply'], operator='值班员')
        self.assertEqual(second['result']['route'], 'DIRECT')

    def test_supply_three_trips_prefers_staging(self):
        self.configure(supply_limit=3)
        receipt = self.s.run('water', 'fill', id='topup', litres=1, routes=['supply'], operator='值班员')
        self.assertEqual(receipt['result']['route'], 'DIRECT')
        self.walk('topup')
        supply = self.db.get('device', 'supply')
        self.assertEqual(supply['wear'], 2)
        self.assertTrue(supply['wear'] - supply['baseline'] < supply['limit'])
        self.assertEqual(supply['limit'] - supply['wear'], 1)
        self.s.run('equipment', 'issue', id='supply', position='open', action='last', operator='值班员')
        self.s.run('equipment', 'receipt', id='supply', action='last', receipt='last', outcome='completed',
                   generation=supply['generation'])
        supply = self.db.get('device', 'supply')
        self.assertEqual(supply['wear'], supply['limit'])
        self.s.run('equipment', 'issue', 'WEAR_LIMIT', id='supply', position='closed',
                   action='worn', operator='值班员')
        self.s.run('water', 'fill', id='staged', litres=1, routes=['fill', 'store'], operator='值班员')
        self.assertEqual(self.db.get('plan', 'staged')['route'], 'STAGED')
        self.assertEqual(self.db.get('plan', 'staged')['basis']['reason'], 'PRESERVE_DIRECT_CAPACITY')
        self.assertEqual(self.db.get('device', 'supply')['wear'], 3)
        blocked = self.db.command('water', 'fill', dict(id='again', litres=1, routes=['supply'],
                                                          operator='值班员'),
                                  command_id='again', at=demo.CLOCK, received=demo.CLOCK, expected=0)
        self.assertEqual(blocked['code'], 'NO_VIABLE_ROUTE')
        self.assertEqual(blocked['detail']['refused'][0]['code'], 'ROUTE_UNAVAILABLE')
        self.assertEqual(blocked['detail']['refused'][1]['code'], 'WEAR_LIMIT')
        self.assertTrue(audit.check(self.db)['ok'])

    def test_occupancy_blocks_navigation_and_other_transfers(self):
        self.configure()
        self.s.run('water', 'fill', id='topup', litres=2, routes=['fill', 'store'], operator='值班员')
        record = self.db.get('plan', 'topup')
        fill, store = (self.db.get('segment', x) for x in record['segments'])
        self.move('fill', 'open')
        self.s.run('water', 'transfer', id='topup', segment='topup:0', litres=2, receipt='w1', authorization=None)
        self.move('fill', 'closed')
        self.assertEqual(self.db.get('pool', 'chamber')['volume'], 42)
        self.assertEqual(water.surface(self.db, 'lower'), 40)
        self.s.group('handover', ['E'])
        joint = self.db.command('water', 'plan', dict(id='handover-water', cycle='handover',
                                                      segments=[dict(path='fill', litres=60)]),
                                command_id='joint', at=demo.CLOCK, received=demo.CLOCK, expected=0)
        self.assertEqual(joint['code'], 'CHAMBER_BUSY')
        self.assertIsNone(self.db.get('plan', 'handover-water', True))
        self.s.run('equipment', 'issue', 'CHAMBER_COMMITTED', id='upper', position='open',
                   action='gate', operator='值班员')
        other = self.db.command('water', 'plan', dict(id='other', segments=[dict(path='store', litres=1)]),
                                command_id='other', at=demo.CLOCK, received=demo.CLOCK, expected=0)
        self.assertEqual(other['code'], 'OK')
        self.move('store', 'open')
        blocked = self.db.command('water', 'transfer', dict(id='other', segment='other:0', litres=1,
                                                             receipt='other-w'), command_id='other-w',
                                  at=demo.CLOCK, received=demo.CLOCK, expected=1)
        self.assertEqual(blocked['code'], 'CHAMBER_COMMITTED')
        self.move('store', 'closed')
        self.s.run('water', 'release', id='other')
        self.move('store', 'open')
        self.s.run('water', 'transfer', id='topup', segment='topup:1', litres=2, receipt='w2', authorization=None)
        self.assertEqual(self.db.get('pool', 'chamber')['volume'], 40)
        self.assertEqual(self.db.get('pool', 'saving')['volume'], 42)
        self.assertTrue(self.db.db.execute('SELECT 1 FROM occupancy').fetchall())
        joint = self.db.command('water', 'plan', dict(id='handover-water', cycle='handover',
                                                      segments=[dict(path='fill', litres=60)]),
                                command_id='joint-2', at=demo.CLOCK, received=demo.CLOCK, expected=0)
        self.assertEqual(joint['code'], 'CHAMBER_BUSY')
        self.move('store', 'closed')
        joint = self.db.command('water', 'plan', dict(id='handover-water', cycle='handover',
                                                      segments=[dict(path='fill', litres=60)]),
                                command_id='joint-3', at=demo.CLOCK, received=demo.CLOCK, expected=0)
        self.assertEqual(joint['code'], 'OK')
        self.assertEqual(self.db.get('cycle', 'handover')['status'], 'authorized')
        self.assertTrue(audit.check(self.db)['ok'])

    def test_started_fill_refuses_plain_release_and_replays_receipt(self):
        self.configure(chamber_top=50, store_limit=8)
        self.s.run('water', 'fill', id='topup', litres=20, routes=['fill', 'store'], operator='值班员')
        record = self.db.get('plan', 'topup')
        step = self.db.get('segment', record['segments'][0])
        self.move('fill', 'open')
        receipt = self.s.run('water', 'transfer', id='topup', segment='topup:0', litres=5,
                             receipt='w1', authorization=None)
        self.s.run('water', 'release', 'RESERVATION_STARTED', id='topup')
        self.assertTrue(self.db.db.execute('SELECT 1 FROM occupancy').fetchall())
        replay = self.db.command('water', 'transfer', dict(id='topup', segment='topup:0', litres=5,
                                                            receipt='w1', authorization=None),
                                 command_id='replay', at=demo.CLOCK, received=demo.CLOCK,
                                 expected=2)
        self.assertEqual(replay['code'], 'DUPLICATE_RECEIPT')
        original = audit.replay(self.db, receipt['seq'])[1][-1]
        again = self.db.command('water', 'transfer', original['request']['data'],
                                command_id=original['command'], at=demo.CLOCK, received=demo.CLOCK,
                                expected=original['request']['expected'])
        self.assertEqual(again, receipt)
        self.move('fill', 'closed')
        self.assertTrue(audit.check(self.db)['ok'])

    def test_handover_across_reopen_keeps_occupancy_until_close(self):
        self.configure()
        self.s.run('water', 'fill', id='topup', litres=2, routes=['fill', 'store'], operator='值班员')
        record = self.db.get('plan', 'topup')
        self.move('fill', 'open')
        self.s.run('water', 'transfer', id='topup', segment='topup:0', litres=2, receipt='w1', authorization=None)
        self.move('fill', 'closed')
        self.assertEqual(self.db.get('pool', 'chamber')['volume'], 42)
        self.assertEqual(water.surface(self.db, 'lower'), 40)
        self.assertLessEqual(abs(water.surface(self.db, 'chamber') - water.surface(self.db, 'lower')), 3)
        self.db.db.close()
        with store.Store(self.path) as reopened:
            self.assertEqual(reopened.db.execute('SELECT plan FROM occupancy').fetchone(), ('topup',))
            self.s = demo.Scenario(reopened)
            self.s.counter = audit.replay(reopened)[1][-1]['seq']
            self.s.run('navigation', 'register', id='deep', length=200, width=100, draft=29, category='A')
            self.s.run('navigation', 'apply', id='app-deep', ship='deep', direction='up', priority=1, sequence=0)
            self.s.run('navigation', 'group', id='handover', direction='up',
                       positions={'app-deep': [10, 10]}, exit_order=['deep'])
            joint = reopened.command('water', 'plan', dict(id='handover-water', cycle='handover',
                                                            segments=[dict(path='fill', litres=60)]),
                                     command_id='joint', at=demo.CLOCK, received=demo.CLOCK, expected=0)
            self.assertEqual(joint['code'], 'CHAMBER_BUSY')
            self.assertIsNone(reopened.get('plan', 'handover-water', True))
            step = reopened.get('segment', record['segments'][1])
            self.move('store', 'open')
            self.s.run('water', 'transfer', id='topup', segment='topup:1', litres=2, receipt='w2', authorization=None)
            self.assertEqual(reopened.get('pool', 'chamber')['volume'], 40)
            self.assertEqual(reopened.get('pool', 'saving')['volume'], 42)
            joint = reopened.command('water', 'plan', dict(id='handover-water', cycle='handover',
                                                            segments=[dict(path='fill', litres=60)]),
                                     command_id='joint-2', at=demo.CLOCK, received=demo.CLOCK, expected=0)
            self.assertEqual(joint['code'], 'CHAMBER_BUSY')
            self.move('store', 'closed')
            self.assertIsNone(reopened.db.execute('SELECT plan FROM occupancy').fetchone())
            joint = reopened.command('water', 'plan', dict(id='handover-water', cycle='handover',
                                                            segments=[dict(path='fill', litres=60)]),
                                     command_id='joint-3', at=demo.CLOCK, received=demo.CLOCK, expected=0)
            self.assertEqual(joint['code'], 'OK')
            self.assertEqual(reopened.get('cycle', 'handover')['status'], 'authorized')
            self.assertEqual(reopened.get('plan', 'topup')['status'], 'completed')
            state = audit.replay(reopened)[0]
            for ident in ('topup:0', 'topup:1'):
                lines = [line for line in state['ledger'].values() if line['segment'] == ident]
                self.assertEqual(len(lines), 2)
                amount = state['segment'][ident]['amount']
                self.assertEqual(sorted(line['delta'] for line in lines), sorted([-amount, amount]))
            self.assertTrue(audit.check(reopened)['ok'], audit.check(reopened)['differences'])
