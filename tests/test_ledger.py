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
