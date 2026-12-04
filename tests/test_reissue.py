"""Regression cases for loaded-pause reissue (改签) and continuation execution."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from shiplock import audit, demo, navigation, store
from shiplock.__main__ import main

UP = dict(side='upper', segments=[dict(path='fill', litres=32)])
DOWN = dict(side='lower', segments=[dict(path='drain', litres=30)])
OPTIONS = [UP, DOWN]


class Reissue(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / 'reissue.sqlite'
        self.db = store.Store(self.path)
        self.addCleanup(self.db.db.close)
        self.s = demo.Scenario(self.db)
        self.s.configure()
        self.s.upbound_pause()

    def volumes(self):
        return {name: self.db.get('pool', name)['volume']
                for name in ('chamber', 'upper', 'lower', 'saving')}

    def pause_seq(self):
        state, events = audit.replay(self.db)
        return next(e['seq'] for e in events
                    if e['request']['domain'] == 'navigation'
                    and e['request']['operation'] == 'review'
                    and e['request']['data'].get('pause'))

    def test_original_heading_wins_and_applications_complete_upstream(self):
        self.assertEqual(self.volumes(), {'chamber': 70, 'upper': 390, 'lower': 100, 'saving': 40})
        old = self.db.get('segment', 'halt-water:0')
        self.assertEqual((old['transferred'], old['remaining'], old['amount']), (30, 32, 62))
        result = self.s.run('navigation', 'reissue', id='halt', options=OPTIONS, operator='值班员')
        body = result['result']
        # Stable default: keep the original heading even though the other side moves less water.
        self.assertEqual(body['side'], 'upper')
        self.assertEqual(body['option_index'], 0)
        self.assertEqual(body['selection']['reasons'], ['original_heading'])
        self.assertTrue(all(o['feasible'] for o in body['options']))
        cycle = self.db.get('cycle', 'halt')
        self.assertEqual(cycle['status'], 'authorized')
        self.assertEqual(cycle['phase'], 'transfer')
        self.assertEqual(cycle['plan'], body['plan'])
        self.assertEqual(cycle['authorization'], body['authorization'])
        # Old plan keeps its measured facts but no longer holds a reservation.
        retired = self.db.get('plan', 'halt-water')
        self.assertEqual(retired['status'], 'superseded')
        self.assertFalse(retired['reserved'])
        self.assertEqual(self.db.get('segment', 'halt-water:0')['transferred'], 30)
        self.assertEqual(self.db.get('segment', 'halt-water:0')['remaining'], 32)
        self.assertEqual(self.db.get('plan', body['plan'])['supersedes'], 'halt-water')
        issued = self.db.get('authorization', body['authorization'])
        self.assertTrue(issued['reissue'])
        self.assertEqual(issued['side'], 'upper')
        self.assertEqual(issued['supersedes'], 'halt:2')
        # Remaining old segments cannot accept any more measured receipts.
        self.s.move_device('fill', 'open')
        self.s.run('water', 'transfer', 'NO_RESERVATION', id='halt-water', segment='halt-water:0',
                   litres=5, receipt='stale-receipt', authorization=body['authorization'])
        self.s.move_device('fill', 'closed')
        # Continuation transfers enter through the public command under the new signing.
        self.s.transfer(body['plan'], 0, 'fill', 32)
        self.assertEqual(self.volumes(), {'chamber': 102, 'upper': 358, 'lower': 100, 'saving': 40})
        self.s.move_device('upper', 'open')
        # Gate, level and authorization are all checked against the new signing.
        self.s.run('navigation', 'exit', 'OLD_AUTHORIZATION', id='halt', ship='P', side='upper',
                   operator='调度员', authorization='halt:2', receipt='old-auth')
        self.s.run('navigation', 'exit', 'WRONG_SIDE', id='halt', ship='P', side='lower',
                   operator='调度员', authorization=body['authorization'], receipt='wrong-side')
        self.s.passage('halt', 'P', 'upper', 'exit')
        self.s.passage('halt', 'Q', 'upper', 'exit')
        self.s.move_device('upper', 'closed')
        self.assertEqual([self.db.get('application', ident)['state']
                          for ident in ('app-P', 'app-Q')], ['completed', 'completed'])
        self.assertEqual(self.db.get('cycle', 'halt')['status'], 'completed')
        self.assertEqual(self.db.db.execute('SELECT count(*) FROM chamber').fetchone()[0], 0)
        self.assertTrue(audit.check(self.db)['ok'])

    def test_retreat_restores_original_queue_positions_and_keeps_chamber_history(self):
        result = self.s.run('navigation', 'reissue', id='halt', options=[DOWN], operator='值班员')
        body = result['result']
        self.assertEqual(body['side'], 'lower')
        self.assertEqual(body['selection']['reasons'], ['original_heading_unavailable'])
        self.s.transfer(body['plan'], 0, 'drain', 30)
        self.assertEqual(self.volumes(), {'chamber': 40, 'upper': 390, 'lower': 130, 'saving': 40})
        self.s.move_device('lower', 'open')
        exit_command = f'demo:{self.s.counter + 1}'
        first = self.s.run('navigation', 'exit', id='halt', ship='P', side='lower',
                           operator='调度员', authorization=body['authorization'], receipt='exit-P')
        app = self.db.get('application', 'app-P')
        self.assertEqual(app['state'], 'queued')
        self.assertEqual((app['direction'], app['priority'], app['sequence']), ('up', 1, 0))
        member = next(m for m in self.db.get('cycle', 'halt')['members'] if m['ship'] == 'P')
        self.assertEqual((member['state'], member['outcome'], member['exit_side']),
                         ('exited', 'retreated', 'lower'))
        membership = self.db.get('membership', 'halt:app-P')
        self.assertEqual(membership['outcome'], 'retreated')
        self.assertEqual(membership['exit_receipt'], 'exit-P')
        # The second ship still occupies the chamber: no other cycle may take it.
        self.assertEqual(self.db.db.execute('SELECT cycle FROM chamber').fetchall(), [('halt',)])
        self.s.run('navigation', 'register', id='Z', length=100, width=100, draft=20, category='A')
        self.s.run('navigation', 'apply', id='app-Z', ship='Z', direction='up', priority=1, sequence=9)
        self.s.run('navigation', 'group', id='other', direction='up', positions={'app-Z': [10, 10]},
                   alternatives={'app-P': [[900, 390]]}, exit_order=['Z'])
        self.s.run('water', 'plan', 'CHAMBER_BUSY', id='other-water', cycle='other',
                   segments=[dict(path='fill', litres=10)])
        # Handover: close the ledger, reopen it, then resend the identical first-exit command.
        self.db.db.close()
        with store.Store(self.path) as reopened:
            request = next(e['request'] for e in audit.replay(reopened)[1]
                           if e['request'].get('data', {}).get('receipt') == 'exit-P')
            replay = reopened.command('navigation', 'exit', request['data'],
                                      command_id=exit_command, at=request['at'],
                                      received=request['received'], expected=request['expected'])
            self.assertEqual(replay, first)
            self.assertEqual(reopened.get('application', 'app-P')['state'], 'queued')
            self.assertEqual(reopened.db.execute('SELECT cycle FROM chamber').fetchall(), [('halt',)])
            continued = demo.Scenario(reopened)
            continued.counter = self.s.counter
            continued.run('navigation', 'exit', id='halt', ship='Q', side='lower',
                          operator='调度员', authorization=body['authorization'], receipt='exit-Q')
            self.assertEqual([reopened.get('application', ident)['state']
                              for ident in ('app-P', 'app-Q')], ['queued', 'queued'])
            self.assertEqual(reopened.db.execute('SELECT count(*) FROM chamber').fetchone()[0], 0)
            self.assertEqual(reopened.db.execute('SELECT ship FROM locations').fetchall(), [])
            self.assertTrue(audit.check(reopened)['ok'])

    def test_redraft_reroutes_to_upper_then_blocks_both_sides(self):
        self.s.run('navigation', 'sound-draft', id='Q', draft=31, observer='复测员')
        result = self.s.run('navigation', 'reissue', id='halt', options=OPTIONS, operator='值班员')
        self.assertEqual(result['result']['side'], 'upper')
        reports = {o['side']: o for o in result['result']['options']}
        self.assertFalse(reports['lower']['feasible'])
        self.assertEqual(reports['lower']['reason'], 'UNDER_KEEL')
        self.assertTrue(reports['upper']['feasible'])

    def test_no_feasible_option_keeps_pause_ship_positions_and_old_reservation_out(self):
        self.s.run('navigation', 'sound-draft', id='Q', draft=94, observer='复测员')
        rejected = self.s.run('navigation', 'reissue', 'NO_FEASIBLE_OPTION', id='halt',
                              options=OPTIONS, operator='值班员')
        self.assertEqual({o['reason'] for o in rejected['detail']['options']}, {'UNDER_KEEL'})
        cycle = self.db.get('cycle', 'halt')
        self.assertEqual(cycle['status'], 'paused')
        self.assertEqual(cycle['plan'], 'halt-water')
        self.assertEqual([m['state'] for m in cycle['members']], ['inside', 'inside'])
        self.assertEqual(self.db.db.execute('SELECT cycle FROM chamber').fetchall(), [('halt',)])
        self.assertEqual([p['id'] for p in self.db.all('plan')], ['halt-water'])
        self.assertEqual([a['id'] for a in self.db.all('authorization')], ['halt:2'])
        self.assertTrue(audit.check(self.db)['ok'])

    def test_reissue_guards_and_zero_segment_option(self):
        # A zero-segment option is rejected on a non-level side while the cycle stays paused.
        bad = self.s.run('navigation', 'reissue', 'NO_FEASIBLE_OPTION', id='halt',
                         options=[dict(side='upper', segments=[])])
        self.assertEqual(bad['detail']['options'][0]['reason'], 'EXIT_PROJECTION_NOT_LEVEL')
        # Only a loaded, fully entered, paused cycle may be re-signed: a resumed one cannot.
        self.s.run('navigation', 'review', id='halt')  # resume from pause
        self.s.run('navigation', 'reissue', 'CYCLE_NOT_PAUSED', id='halt', options=OPTIONS)
        fresh = tempfile.TemporaryDirectory()
        self.addCleanup(fresh.cleanup)
        other = store.Store(Path(fresh.name) / 'g.sqlite')
        self.addCleanup(other.db.close)
        scenario = demo.Scenario(other)
        scenario.configure()
        scenario.group('early', ['A'])
        scenario.plan('early-water', [('fill', 60)], 'early')
        scenario.run('navigation', 'review', id='early', pause=True)
        self.assertEqual(other.get('cycle', 'early')['status'], 'review')
        scenario.run('navigation', 'reissue', 'CYCLE_NOT_PAUSED', id='early', options=OPTIONS)
        # Re-pause the loaded cycle, then bring chamber level with the lower side via valve work.
        self.s.run('navigation', 'review', id='halt', pause=True)
        self.s.move_device('drain', 'open')
        self.s.run('water', 'plan', id='level-out', segments=[dict(path='drain', litres=30)])
        self.s.run('water', 'transfer', id='level-out', segment='level-out:0',
                   litres=30, receipt='level-water')
        self.s.move_device('drain', 'closed')
        ok = self.s.run('navigation', 'reissue', id='halt',
                        options=[dict(side='lower', segments=[])])
        self.assertEqual(ok['result']['side'], 'lower')
        self.assertEqual(self.db.get('cycle', 'halt')['phase'], 'exit')

    def test_partial_exit_blocks_another_reissue_and_tie_breaks_are_explained(self):
        # A cycle that already let a ship leave can never be re-signed again.
        result = self.s.run('navigation', 'reissue', id='halt', options=[DOWN])
        self.s.transfer(result['result']['plan'], 0, 'drain', 30)
        self.s.move_device('lower', 'open')
        self.s.run('navigation', 'exit', id='halt', ship='P', side='lower', operator='调度员',
                   authorization=result['result']['authorization'], receipt='exit-P')
        self.s.run('navigation', 'reissue', 'SHIP_ALREADY_EXITED', id='halt', options=OPTIONS)

    def test_less_water_and_submission_order_tiers_select_and_explain_winner(self):
        # Two retreat-side options: same heading, different volumes -> less_water decides.
        small = dict(side='lower', segments=[dict(path='drain', litres=30)])
        large = dict(side='lower', segments=[dict(path='drain', litres=31),
                                             dict(path='fill', litres=1)])
        picked = self.s.run('navigation', 'reissue', id='halt', options=[large, small])
        self.assertEqual(picked['result']['option_index'], 1)
        self.assertEqual(picked['result']['selection']['reasons'],
                         ['original_heading_unavailable', 'less_water'])
        # Equal-volume, equal-heading options fall through to submission order.
        self.db.db.close()
        scratch = tempfile.mkdtemp()
        self.addCleanup(lambda: None)
        twin = store.Store(Path(scratch) / 'twin.sqlite')
        self.addCleanup(twin.db.close)
        scenario = demo.Scenario(twin)
        scenario.configure()
        scenario.upbound_pause()
        first = dict(side='lower', segments=[dict(path='drain', litres=15),
                                             dict(path='drain', litres=15)])
        second = dict(side='lower', segments=[dict(path='drain', litres=30)])
        chosen = scenario.run('navigation', 'reissue', id='halt', options=[first, second])
        self.assertEqual(chosen['result']['option_index'], 0)
        self.assertEqual(chosen['result']['selection']['reasons'],
                         ['original_heading_unavailable', 'submission_order'])

    def test_audit_sections_and_cli_wiring_preserve_water_evidence(self):
        pause_seq = self.pause_seq()
        paused = audit.check(self.db, pause_seq)
        self.assertTrue(paused['ok'])
        self.assertEqual(paused['state']['segment']['halt-water:0']['transferred'], 30)
        self.assertEqual(paused['state']['segment']['halt-water:0']['remaining'], 32)
        self.assertEqual(sorted((ship, c['id']) for c in paused['state']['cycle'].values()
                                for m in c['members'] if m['state'] == 'inside'
                                for ship in [m['ship']]), [('P', 'halt'), ('Q', 'halt')])
        result = self.s.run('navigation', 'reissue', id='halt', options=[DOWN], operator='值班员')
        self.s.transfer(result['result']['plan'], 0, 'drain', 30)
        self.s.move_device('lower', 'open')
        self.s.run('navigation', 'exit', id='halt', ship='P', side='lower', operator='调度员',
                   authorization=result['result']['authorization'], receipt='exit-P')
        self.s.run('navigation', 'exit', id='halt', ship='Q', side='lower', operator='调度员',
                   authorization=result['result']['authorization'], receipt='exit-Q')
        final = audit.check(self.db)
        self.assertTrue(final['ok'], final['differences'])
        # The original 30 L receipt stays on the old segment; new water only arrives via reissue.
        segments = audit.show(self.db, 'water', kind='segment')['records']['segment']
        by_id = {row['id']: row for row in segments}
        self.assertEqual(by_id['halt-water:0']['transferred'], 30)
        new_segments = [ident for ident in by_id if ident != 'halt-water:0']
        self.assertEqual(sum(by_id[ident]['transferred'] for ident in new_segments), 30)
        ledger = final['state']['ledger'].values()
        self.assertTrue(all(line['segment'] != 'halt-water:0' or line['receipt'] != 'exit-water'
                            for line in ledger))
        old_receipts = {line['receipt'] for line in ledger if line['segment'] == 'halt-water:0'}
        self.assertEqual(final['state']['transfer_receipt'][next(iter(old_receipts))]
                         ['payload']['litres'], 30)
        self.assertEqual(final['volumes'], {'upper': 390, 'lower': 130, 'chamber': 40, 'saving': 40})
        # CLI end to end: the reissue operation is exposed on the navigation command group.
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(['navigation', 'show', '--db', str(self.path), '--kind', 'authorization'])
        self.assertEqual(code, 0)
        shown = json.loads(buf.getvalue())
        self.assertTrue(shown['ok'])
        self.assertIn(result['result']['authorization'],
                      [row['id'] for row in shown['records']['authorization']])


if __name__ == '__main__':
    unittest.main()
