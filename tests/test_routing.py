"""Candidate-berth navigation groups: planning trade-off and live adjudication.

Runs entirely through public commands against a real SQLite ledger.  Geometry and
levels come from fixtures/lock.json; every ship here is 150x200 mm, category A,
initial draft 29 mm, queue order A then B (then C).
"""
import json
import tempfile
import unittest
from pathlib import Path

from shiplock import audit, demo, navigation, store

SHIPS = ('A', 'B', 'C')
TWO = {'app-A': [[650, 10]], 'app-B': [[250, 10], [250, 260]]}
THREE = {**TWO, 'app-C': [[450, 10]]}


class RoutingCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / 'routing.sqlite'
        self.db = store.Store(self.path)
        self.s = demo.Scenario(self.db)
        self.s.configure()

    def register(self, count=2):
        for index, ident in enumerate(SHIPS[:count]):
            self.s.run('navigation', 'register', id=ident, length=150, width=200, draft=29, category='A')
            self.s.run('navigation', 'apply', id=f'app-{ident}', ship=ident, direction='up',
                       sequence=index, priority=1)

    def group(self, ident, offers, code='OK', direction='up'):
        return self.s.run('navigation', 'group', code, id=ident, direction=direction, candidates=offers)

    # ---- planning -------------------------------------------------------

    def test_default_trade_off_prefers_fewer_collateral_detentions(self):
        self.register()
        result = self.group('g', TWO)['result']
        self.assertEqual([m['position'] for m in result['members']], [[650, 10], [250, 260]])
        self.assertEqual(result['exit_order'], ['A', 'B'])
        route = result['route']
        self.assertEqual(route['mode'], 'candidate')
        self.assertEqual(route['rule'], 'minimize_collateral_then_preference')
        self.assertEqual(route['preference'], [0, 1])
        self.assertEqual(route['collateral'], 0)
        self.assertEqual(route['dependencies'], [])
        # Both layouts are feasible; the receipt explains why the on-scene second choice won.
        self.assertEqual(len(route['considered']), 2)
        self.assertIn('连带滞留 0', route['why'])
        self.assertIn('[0, 0] 连带滞留 1', route['why'])
        apps = {x['id']: x for x in self.db.all('application')}
        self.assertTrue(all(x['state'] == 'grouped' and x['cycle'] == 'g' for x in apps.values()))

    def test_only_first_candidate_reported_yields_tandem_layout(self):
        self.register()
        result = self.group('tandem', {'app-A': [[650, 10]], 'app-B': [[250, 10]]})['result']
        self.assertEqual([m['position'] for m in result['members']], [[650, 10], [250, 10]])
        self.assertEqual(result['route']['collateral'], 1)
        self.assertEqual(result['route']['dependencies'], [{'blocking': 'A', 'blocked': 'B'}])
        self.assertIn('唯一可行', result['route']['why'])

    def test_only_second_candidate_reported_yields_side_by_side_layout(self):
        self.register()
        result = self.group('side', {'app-A': [[650, 10]], 'app-B': [[250, 260]]})['result']
        self.assertEqual([m['position'] for m in result['members']], [[650, 10], [250, 260]])
        self.assertEqual(result['route']['collateral'], 0)

    def test_three_ships_switch_to_second_candidate_to_keep_entry_clear(self):
        self.register(3)
        result = self.group('g', THREE)['result']
        self.assertEqual([m['position'] for m in result['members']],
                         [[650, 10], [250, 260], [450, 10]])
        self.assertEqual(result['exit_order'], ['A', 'B', 'C'])
        # A still blocks C (same transverse line), B keeps an independent passage.
        self.assertEqual(result['route']['dependencies'], [{'blocking': 'A', 'blocked': 'C'}])
        self.assertEqual(result['route']['collateral'], 1)

    def test_without_second_candidate_the_whole_group_stays_queued(self):
        self.register(3)
        first_choices = {'app-A': [[650, 10]], 'app-B': [[250, 10]], 'app-C': [[450, 10]]}
        # The static rectangle checks alone would sign this layout off.
        config = navigation.rules(self.db)
        selected = []
        for ident, position in [('A', [650, 10]), ('B', [250, 10]), ('C', [450, 10])]:
            navigation.check_berth(config, self.db.get('ship', ident), position, selected)
            selected.append((self.db.get('ship', ident), position))
        rejected = self.group('g', first_choices, 'NO_FEASIBLE_LAYOUT')
        self.assertEqual(rejected['detail']['evidence']['app-C'],
                         [{'rank': 0, 'position': [450, 10], 'reason': 'PASSAGE_BLOCKED', 'blocked_by': 'B'}])
        self.assertFalse(self.db.all('cycle'))
        self.assertTrue(all(x['state'] == 'queued' and x['cycle'] is None
                            for x in self.db.all('application')))

    def test_queue_head_cannot_be_skipped_and_modes_cannot_be_mixed(self):
        self.register(3)
        # Missing a candidate for B, the queue head's next application, keeps the queue waiting.
        self.group('g', {'app-A': [[650, 10]], 'app-C': [[450, 10]]}, 'QUEUE_WAITING')
        # An application outside the contiguous head cannot be pulled into the group.
        self.group('g', {'app-A': [[650, 10]], 'app-B': [[250, 10]], 'app-C': [[450, 10]],
                         'app-X': [[1, 1]]}, 'APPLICATION_UNAVAILABLE')
        self.s.run('navigation', 'group', 'MIXED_GROUP_MODE', id='g', direction='up',
                   candidates={'app-A': [[650, 10]]}, positions={'app-A': [650, 10]}, exit_order=['A'])
        self.assertFalse(self.db.all('cycle'))
        self.assertTrue(all(x['state'] == 'queued' for x in self.db.all('application')))

    def test_legacy_contract_kept_for_explicit_positions(self):
        self.register()
        result = self.s.run('navigation', 'group', id='old', direction='up',
                            positions={'app-A': [650, 10], 'app-B': [250, 10]}, exit_order=['A', 'B'])['result']
        self.assertNotIn('route', result)
        self.assertEqual(result['decisions'], [])

    def test_downstream_direction_plans_sweeps_toward_the_lower_gate(self):
        for index, ident in enumerate(('D', 'E')):
            self.s.run('navigation', 'register', id=ident, length=150, width=200, draft=29, category='A')
            self.s.run('navigation', 'apply', id=f'app-{ident}', ship=ident, direction='down',
                       sequence=index, priority=1)
        result = self.group('down-g', {'app-D': [[250, 10]], 'app-E': [[650, 260]]}, direction='down')['result']
        self.assertEqual([m['position'] for m in result['members']], [[250, 10], [650, 260]])
        self.assertEqual(result['exit_order'], ['D', 'E'])
        self.assertEqual(result['route']['collateral'], 0)

    def test_preference_breaks_collateral_ties_deterministically(self):
        self.register()
        # Both B candidates are on the independent transverse line: equal collateral, first wins.
        result = self.group('tie', {'app-A': [[650, 10]], 'app-B': [[250, 260], [250, 270]]})['result']
        self.assertEqual(result['route']['preference'], [0, 0])
        self.assertEqual(result['members'][1]['position'], [250, 260])
        self.assertEqual(len(result['route']['considered']), 2)

    # ---- live navigation -----------------------------------------------

    def enter_both(self, cycle, plan, split=(40, 22)):
        self.s.plan(plan, [('fill', amount) for amount in split], cycle)
        self.s.move_device('lower', 'open')
        self.s.passage(cycle, 'A', 'lower', 'enter')
        self.s.passage(cycle, 'B', 'lower', 'enter')
        self.s.move_device('lower', 'closed')

    def fill(self, plan, split=(40, 22)):
        for index, amount in enumerate(split):
            self.s.transfer(plan, index, 'fill', amount)

    def exit_attempt(self, cycle, ship, code='OK'):
        return self.s.run('navigation', 'exit', code, id=cycle, ship=ship, side='upper',
                          operator='调度员', authorization=self.s.state('cycle', cycle)['authorization'],
                          receipt=f'pass-{self.s.counter+1}')

    def test_side_by_side_lets_b_leave_while_a_is_draft_detained_and_replays_idempotently(self):
        self.register()
        cycle = self.group('side', {'app-A': [[650, 10]], 'app-B': [[250, 260]]})['result']['id']
        self.enter_both(cycle, 'side-water')
        self.fill('side-water')
        # The planned exit order is only an initial arrangement and must not bind live exits.
        self.s.move_device('upper', 'open')
        detained = self.s.run('navigation', 'sound-draft', id='A', draft=94, observer='测量员')
        self.assertEqual(detained['result']['id'], 'A')
        blocked_a = self.exit_attempt(cycle, 'A', 'UNDER_KEEL')
        self.assertEqual(blocked_a['detail']['deficit'], '2')
        # A's failed receipt moves nothing: A still occupies the chamber, B can leave independently.
        self.assertEqual(self.db.db.execute('SELECT cycle FROM locations WHERE ship=?', ('A',)).fetchone()[0], cycle)
        b_exit = self.exit_attempt(cycle, 'B')
        self.assertEqual(self.db.get('application', 'app-B')['state'], 'completed')
        self.assertEqual(self.db.get('application', 'app-A')['state'], 'grouped')
        self.assertEqual(self.db.db.execute('SELECT count(*) FROM locations').fetchone()[0], 1)
        # Reopening the store and resending the original command returns the original receipt.
        command_id = f'demo:{b_exit["seq"]}'
        request = self.db.db.execute('SELECT request FROM events WHERE command=?', (command_id,)).fetchone()[0]
        request = json.loads(request)
        counter = self.s.counter
        self.db.db.close()
        reopened = store.Store(self.path)
        self.addCleanup(reopened.db.close)
        replay = reopened.command('navigation', 'exit', request['data'], command_id=command_id,
                                  at=request['at'], received=request['received'],
                                  expected=request['expected'])
        self.assertEqual(replay, b_exit)
        self.assertEqual(reopened.db.execute('SELECT count(*) FROM locations').fetchone()[0], 1)
        self.db = reopened
        self.s = demo.Scenario(reopened)
        self.s.counter = counter
        # A recovers on a fresh measurement and only then leaves; chamber frees on the last exit.
        self.s.run('navigation', 'sound-draft', id='A', draft=90, observer='测量员')
        a_exit = self.exit_attempt(cycle, 'A')
        self.assertEqual(self.db.get('application', 'app-A')['state'], 'completed')
        self.assertEqual(self.db.get('cycle', cycle)['phase'], 'completed')
        self.assertEqual(self.db.db.execute('SELECT count(*) FROM locations').fetchone()[0], 0)
        self.assertEqual(self.db.db.execute('SELECT count(*) FROM chamber').fetchone()[0], 0)
        self.s.move_device('upper', 'closed')
        self.assertTrue(audit.check(self.db)['ok'])

    def test_tandem_blocks_b_until_a_actually_leaves(self):
        self.register()
        cycle = self.group('tandem', {'app-A': [[650, 10]], 'app-B': [[250, 10]]})['result']['id']
        self.enter_both(cycle, 'tandem-water')
        self.fill('tandem-water')
        self.s.move_device('upper', 'open')
        self.s.run('navigation', 'sound-draft', id='A', draft=94, observer='测量员')
        b_refused = self.exit_attempt(cycle, 'B', 'PASSAGE_BLOCKED')
        self.assertEqual(b_refused['detail'], {'ship': 'B', 'blocked_by': 'A'})
        # Refusal changes neither occupancy nor application state.
        self.assertEqual(self.db.get('application', 'app-B')['state'], 'grouped')
        self.assertEqual(self.db.db.execute('SELECT count(*) FROM locations').fetchone()[0], 2)
        cycle_record = self.db.get('cycle', cycle)
        b_member = next(m for m in cycle_record['members'] if m['ship'] == 'B')
        self.assertEqual(b_member['detention']['code'], 'PASSAGE_BLOCKED')
        self.assertEqual(b_member['detention']['detail']['blocked_by'], 'A')
        self.s.run('navigation', 'sound-draft', id='A', draft=90, observer='测量员')
        self.exit_attempt(cycle, 'A')
        self.exit_attempt(cycle, 'B')
        self.assertEqual(self.db.get('cycle', cycle)['phase'], 'completed')
        self.assertEqual(self.db.db.execute('SELECT count(*) FROM locations').fetchone()[0], 0)
        self.assertEqual(self.db.db.execute('SELECT count(*) FROM chamber').fetchone()[0], 0)
        self.s.move_device('upper', 'closed')
        self.assertTrue(audit.check(self.db)['ok'])

    def test_projected_level_cannot_release_ship_before_last_measured_transfer(self):
        self.register()
        cycle = self.group('g', {'app-A': [[650, 10]], 'app-B': [[250, 260]]})['result']['id']
        self.enter_both(cycle, 'p')
        self.s.transfer('p', 0, 'fill', 40)
        # Chamber already projects near upper-pool level, but the joint plan is not finished.
        self.assertEqual(self.s.state('cycle', cycle)['phase'], 'transfer')
        not_ready = self.exit_attempt(cycle, 'B', 'CYCLE_NOT_READY')
        self.assertEqual(not_ready['code'], 'CYCLE_NOT_READY')
        self.assertEqual(self.db.db.execute('SELECT count(*) FROM locations').fetchone()[0], 2)
        self.s.transfer('p', 1, 'fill', 22)
        self.assertEqual(self.s.state('cycle', cycle)['phase'], 'exit')
        self.s.move_device('upper', 'open')
        self.exit_attempt(cycle, 'B')
        self.s.run('navigation', 'sound-draft', id='A', draft=90, observer='测量员')
        self.exit_attempt(cycle, 'A')
        self.s.move_device('upper', 'closed')
        self.assertTrue(audit.check(self.db)['ok'])

    def test_review_chain_still_carries_routed_cycles_and_kept_facts(self):
        self.register()
        cycle = self.group('g', TWO)['result']['id']
        self.enter_both(cycle, 'water')
        self.fill('water')
        self.s.move_device('upper', 'open')
        self.s.run('navigation', 'sound-draft', id='A', draft=94, observer='测量员')
        pause = self.s.run('navigation', 'review', id=cycle, pause=True)
        self.assertEqual(pause['result']['status'], 'paused')
        self.assertEqual(self.db.db.execute('SELECT count(*) FROM locations').fetchone()[0], 2)
        self.s.run('navigation', 'review', id=cycle)
        self.s.run('navigation', 'sound-draft', id='A', draft=90, observer='测量员')
        self.exit_attempt(cycle, 'B')
        self.exit_attempt(cycle, 'A')
        self.s.move_device('upper', 'closed')
        self.assertTrue(audit.check(self.db)['ok'])


if __name__ == '__main__':
    unittest.main()
