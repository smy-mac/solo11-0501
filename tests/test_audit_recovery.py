"""Handover recovery anomalies replayed on temporary SQLite copies.

The production command rules are never touched here: each scenario first runs
real public commands, then a copied database is edited the way a recovered
journal might be (commit order swapped, or a ledger line moved to another
commit), and the audit must still find the anomaly and judge which transfer
receipts remain usable handover vouchers.
"""
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from shiplock import audit, demo, equipment, navigation, store, water


class Commands:
    """Issue public business commands with fresh identities on an open store."""

    def __init__(self, db, prefix):
        self.db = db
        self.prefix = prefix
        self.count = 0

    def run(self, domain, operation, **data):
        self.count += 1
        module = {'navigation': navigation, 'water': water, 'equipment': equipment}[domain]
        kind, ident = module.COMMANDS[operation][0](data)
        expected = (self.db.get(kind, ident, True) or {}).get('version', 0)
        result = self.db.command(domain, operation, data, command_id=f'{self.prefix}:{self.count}',
                                 at=demo.CLOCK, received=demo.CLOCK, expected=expected)
        if not result['ok']:
            raise AssertionError(result)
        return result

    def configure(self):
        for domain, operation, body in json.loads(demo.FIXTURE.read_text()):
            self.run(domain, operation, **body)

    def move(self, device, position):
        action = f'{self.prefix}-act-{self.count + 1}'
        self.run('equipment', 'issue', id=device, position=position, action=action, operator='值班员')
        generation = self.db.get('device', device)['generation']
        self.run('equipment', 'receipt', id=device, action=action, receipt=action,
                 generation=generation, outcome='completed')

    def transfer(self, plan, index, path, litres, receipt):
        self.move(path, 'open')
        result = self.run('water', 'transfer', id=plan, segment=f'{plan}:{index}',
                          litres=litres, receipt=receipt)
        self.move(path, 'closed')
        return result


def seq_of(db, operation, **data):
    for seq, request in db.db.execute('SELECT seq,request FROM events ORDER BY seq'):
        request = json.loads(request)
        if request['operation'] == operation and all(request['data'].get(k) == v for k, v in data.items()):
            return seq
    raise AssertionError(f'no {operation} event matching {data}')


def reorder_events(path, order):
    """Rewrite the commit log with the given old seqs in their new positions.

    Only the commit sequence (and the seq inside each receipt) is adjusted;
    commands, requests and business changes move with their event, and the
    materialized entities are left untouched.
    """
    db = sqlite3.connect(path)
    try:
        rows = {seq: (command, request, response, changes) for seq, command, request, response, changes
                in db.execute('SELECT seq,command,request,response,changes FROM events')}
        if sorted(order) != sorted(rows):
            raise AssertionError('order must be a permutation of the existing seqs')
        db.execute('DELETE FROM events')
        for new_seq, old_seq in enumerate(order, 1):
            command, request, response, changes = rows[old_seq]
            response = json.loads(response)
            response['seq'] = new_seq
            db.execute('INSERT INTO events VALUES(?,?,?,?,?)',
                       (new_seq, command, request, store.encode(response), changes))
        db.commit()
    finally:
        db.close()


def move_ledger_line(path, line_id, from_seq, to_seq):
    """Relocate one ledger line into another commit's change set, keeping every
    other change and the materialized entities exactly as they were."""
    db = sqlite3.connect(path)
    try:
        frames = {seq: json.loads(changes) for seq, changes in db.execute('SELECT seq,changes FROM events')}
        moved = None
        for index, (kind, entity) in enumerate(frames[from_seq]):
            if kind == 'ledger' and entity['id'] == line_id:
                moved = frames[from_seq].pop(index)
                break
        if moved is None:
            raise AssertionError(f'no ledger line {line_id} in commit {from_seq}')
        frames[to_seq].append(moved)
        for seq, changes in frames.items():
            db.execute('UPDATE events SET changes=? WHERE seq=?', (store.encode(changes), seq))
        db.commit()
    finally:
        db.close()


def swap(db_path, db, first_op, first_id, second_op, second_id):
    """Swap two events in the commit log of a copied database."""
    first = seq_of(db, first_op, id=first_id)
    second = seq_of(db, second_op, id=second_id)
    count = db.db.execute('SELECT count(*) FROM events').fetchone()[0]
    order = list(range(1, count + 1))
    order[first - 1], order[second - 1] = second, first
    reorder_events(db_path, order)
    return first, second  # the events now sit at each other's old positions


class AuditRecovery(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name)

    def build(self, name, prefix, script):
        path = self.dir / name
        with store.Store(path) as db:
            commands = Commands(db, prefix)
            commands.configure()
            script(commands)
        return path

    @staticmethod
    def vouchers(result):
        return {v['receipt']: v for v in result['vouchers']}

    def test_over_commitment_stays_on_record_after_release(self):
        # Saving holds 40 with ample room downstream: A reserves 35 via bleed and
        # is released, then B reserves 10 via bleed and is released.
        def script(c):
            c.run('water', 'plan', id='A', segments=[dict(path='bleed', litres=35)])
            c.run('water', 'release', id='A')
            c.run('water', 'plan', id='B', segments=[dict(path='bleed', litres=10)])
            c.run('water', 'release', id='B')
        source = self.build('original.sqlite', 's1', script)
        with store.Store(source) as db:
            latest = db.db.execute('SELECT max(seq) FROM events').fetchone()[0]
            for seq in range(1, latest + 1):
                self.assertTrue(audit.check(db, seq)['ok'], seq)
            self.assertTrue(audit.check(db)['ok'])
            release_b = seq_of(db, 'release', id='B')
        # In the copy, B's issuance is committed before A's release.
        swapped = self.dir / 'swapped.sqlite'
        shutil.copy(source, swapped)
        with store.Store(swapped) as db:
            plan_b, release_a = swap(swapped, db, 'release', 'A', 'plan', 'B')
            self.assertTrue(audit.check(db, plan_b - 1)['ok'])
            finding = ['commitment', 'saving', 'out', plan_b, 45, 40, ['A', 'B']]
            for seq in range(plan_b, release_b + 1):
                result = audit.check(db, seq)
                self.assertFalse(result['ok'], seq)
                self.assertIn(finding, result['differences'])
            self.assertIsNone(audit.check(db, plan_b)['disputes'][0]['resolved'])
            result = audit.check(db)
            self.assertFalse(result['ok'])
            self.assertIn(finding, result['differences'])
            (episode,) = result['disputes']
            self.assertEqual(episode['resolved'], release_a)
            self.assertEqual(result['rebased'], {'saving': release_b})
            self.assertEqual(result['vouchers'], [])

    def test_ledger_line_must_land_with_its_own_receipt(self):
        # From the fixture state, transfer 5 litres through fill: upper 420 -> 415,
        # chamber 40 -> 45, both ledger lines and the segment fulfilment landing
        # with the transfer's own commit.
        holder = {}
        def script(c):
            c.run('water', 'plan', id='F', segments=[dict(path='fill', litres=5)])
            holder['transfer'] = c.transfer('F', 0, 'fill', 5, 'F-receipt')
        source = self.build('transfer.sqlite', 's2', script)
        transfer_seq = holder['transfer']['seq']
        with store.Store(source) as db:
            result = audit.check(db)
            self.assertTrue(result['ok'], result['differences'])
            self.assertEqual(result['volumes']['upper'], 415)
            self.assertEqual(result['volumes']['chamber'], 45)
            lines = result['state']['ledger']
            self.assertEqual(lines['F-receipt:source']['pool'], 'upper')
            self.assertEqual(lines['F-receipt:source']['delta'], -5)
            self.assertEqual(lines['F-receipt:source']['volume'], 415)
            self.assertEqual(lines['F-receipt:destination']['pool'], 'chamber')
            self.assertEqual(lines['F-receipt:destination']['delta'], 5)
            self.assertEqual(lines['F-receipt:destination']['volume'], 45)
            self.assertEqual(result['state']['segment']['F:0']['transferred'], 5)
            voucher = self.vouchers(result)['F-receipt']
            self.assertEqual(voucher['status'], 'verified')
            self.assertEqual(voucher['basis'], transfer_seq)
            close_seq = min(seq for seq, request in db.db.execute('SELECT seq,request FROM events')
                            if json.loads(request)['operation'] == 'receipt'
                            and json.loads(request)['data'].get('id') == 'fill' and seq > transfer_seq)
        # In the copy, the chamber credit line enters the ledger with the later
        # valve-close completion event instead of the transfer's own commit.
        moved = self.dir / 'moved.sqlite'
        shutil.copy(source, moved)
        move_ledger_line(moved, 'F-receipt:destination', transfer_seq, close_seq)
        with store.Store(moved) as db:  # reopened after the valve close
            early = audit.check(db, transfer_seq)
            self.assertFalse(early['ok'])
            self.assertIn(['ledger', 'F-receipt'], early['differences'])
            self.assertIn(['ledger_frame', 'F-receipt', transfer_seq], early['differences'])
            late = audit.check(db)
            self.assertFalse(late['ok'])
            # Totals, segment balances and both ledger lines reconcile at the
            # latest cross-section, yet the line entered from the wrong commit.
            kinds = {d[0] for d in late['differences']}
            self.assertNotIn('balance', kinds)
            self.assertNotIn('segment', kinds)
            self.assertNotIn('ledger', kinds)
            self.assertEqual(late['volumes']['upper'], 415)
            self.assertEqual(late['volumes']['chamber'], 45)
            self.assertIn(['ledger_origin', 'F-receipt:destination', close_seq, transfer_seq],
                          late['differences'])
            self.assertIn(['ledger_frame', 'F-receipt', transfer_seq], late['differences'])
            voucher = self.vouchers(late)['F-receipt']
            self.assertEqual(voucher['status'], 'pending')
            self.assertEqual(voucher['reason'], 'frame')
            self.assertIsNone(voucher['basis'])

    def test_handover_vouchers_after_rebased_opening(self):
        # The A/B order-swapped journal, then public commands issue C (1 litre
        # via bleed) and an unrelated 5-litre fill transfer.
        def script(c):
            c.run('water', 'plan', id='A', segments=[dict(path='bleed', litres=35)])
            c.run('water', 'release', id='A')
            c.run('water', 'plan', id='B', segments=[dict(path='bleed', litres=10)])
            c.run('water', 'release', id='B')
        source = self.build('dispute.sqlite', 's3', script)
        with store.Store(source) as db:
            plan_b, _ = swap(source, db, 'release', 'A', 'plan', 'B')
            release_b = seq_of(db, 'release', id='B')
            handover = Commands(db, 's3x')
            handover.run('water', 'plan', id='C', segments=[dict(path='bleed', litres=1)])
            handover.transfer('C', 0, 'bleed', 1, 'C-receipt')
            handover.run('water', 'plan', id='F', segments=[dict(path='fill', litres=5)])
            fill = handover.transfer('F', 0, 'fill', 5, 'F-receipt')
            result = audit.check(db)
        # The 45-litre over-commitment stays on record...
        self.assertFalse(result['ok'])
        self.assertIn(['commitment', 'saving', 'out', plan_b, 45, 40, ['A', 'B']], result['differences'])
        # ...but no transfer touched the disputed pool during the dispute and
        # both promises were revoked, so the opening basis is re-established at
        # B's release: C and the uninvolved fill receipt are both verified.
        self.assertEqual(result['rebased'], {'saving': release_b})
        vouchers = self.vouchers(result)
        self.assertEqual(vouchers['C-receipt']['status'], 'verified')
        self.assertIsNone(vouchers['C-receipt']['reason'])
        self.assertEqual(vouchers['C-receipt']['basis'], release_b)
        self.assertEqual(vouchers['F-receipt']['status'], 'verified')
        self.assertEqual(vouchers['F-receipt']['basis'], fill['seq'])

    def test_transfer_during_dispute_is_not_washed_clean(self):
        # B transfers 5 litres while A's 35-litre promise is still outstanding
        # in the recovered order; later releases and reconciled balances cannot
        # wash that receipt back into a verified voucher.
        holder = {}
        def script(c):
            c.run('water', 'plan', id='A', segments=[dict(path='bleed', litres=35)])
            c.run('water', 'release', id='A')
            c.run('water', 'plan', id='B', segments=[dict(path='bleed', litres=10)])
            holder['transfer'] = c.transfer('B', 0, 'bleed', 5, 'B-receipt')
            c.run('water', 'release', id='B')
        source = self.build('wash.sqlite', 's4', script)
        with store.Store(source) as db:
            self.assertTrue(audit.check(db)['ok'])
            release_a = seq_of(db, 'release', id='A')
            count = db.db.execute('SELECT count(*) FROM events').fetchone()[0]
        # Move A's release behind B's transfer and the valve close.
        order = [seq for seq in range(1, count + 1) if seq != release_a]
        order.insert(len(order) - 1, release_a)
        reorder_events(source, order)
        with store.Store(source) as db:
            result = audit.check(db)
            self.assertFalse(result['ok'])
            # Plan B now sits at the position A's release used to occupy.
            self.assertIn(['commitment', 'saving', 'out', release_a, 45, 40, ['A', 'B']],
                          result['differences'])
            self.assertEqual(result['volumes']['saving'], 35)
            voucher = self.vouchers(result)['B-receipt']
            self.assertEqual(voucher['status'], 'pending')
            self.assertEqual(voucher['reason'], 'dispute')
            self.assertIsNone(voucher['basis'])
            self.assertEqual(result['rebased'], {'saving': None})


if __name__ == '__main__':
    unittest.main()
