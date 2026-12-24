"""Exercise core event decoding separately from search/ranking. No real cards required."""
import struct
import unittest
from types import SimpleNamespace
from ocg_bridge import (
    CardMeta, CardDB, DuelTrace, DecisionPoint, MSG_MOVE, MSG_CHAINING,
    LOCATION_EXTRA, LOCATION_HAND, LOCATION_GRAVE, LOCATION_MZONE,
    decode_place,
)
from solver import SearchConfig, search_all_routes


def move(t, db, code, src, dst, seq=0, dest=0, pos=1, reason=0):
    t.observe(MSG_MOVE, struct.pack("<IBBBBBBBBI", code, 0, src, seq, 1,
                                   0, dst, dest, pos, reason), db)


class Replay:
    def __init__(self, db, hand, depth, use):
        self.db, self.depth, self.use = db, depth, use
        self.trace = DuelTrace(hand)
        self.n = 0

    def step_until_decision(self):
        opts = []
        if self.n <= self.depth:
            opts.append(dict(label="play "+str(self.n), resp_type="int", resp=self.n))
        return DecisionPoint(11, 0, opts)

    def send_response(self, act):
        if self.n == 0:
            if self.use:
                move(self.trace, self.db, 10, LOCATION_HAND, LOCATION_MZONE)
        else:
            move(self.trace, self.db, 100+self.n, LOCATION_EXTRA, LOCATION_MZONE)
            self.trace.observe(63, b"", self.db)
        self.n += 1

    def snapshot(self):
        return dict(field=[99+self.n] if self.n else [], grave=[], banish=[],
                    hand=[] if self.n and self.use else [10])

    def close(self):
        pass


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.db = CardDB([])
        self.db.cards[10] = CardMeta(10, "Starter", "", ctype=1)
        self.db.cards[100] = CardMeta(100, "Other", "", ctype=1)
        for n in range(1, 12):
            self.db.cards[100+n] = CardMeta(100+n, f"Link{n}", "", ctype=0x4000021, level=2)

    def solve(self, depth, use=True, goals=None, **kw):
        rt = SimpleNamespace(ready=True, card_db=self.db,
            create_session=lambda m,e,h,g: Replay(self.db,h,depth,use))
        cfg = SearchConfig([10,100], list(range(101,112)), [10], [], goals or [],
                           auto_bridge=False, max_routes=1, **kw)
        return search_all_routes(rt, cfg)

    def test_no_threshold_or_two_link_cutoff(self):
        for depth in (0,1,2,3,5,11):
            with self.subTest(depth=depth):
                result = self.solve(depth)
                route = result['routes'][0]
                self.assertEqual(route['link_count'],depth)
                self.assertEqual(route['hand_usage'][0]['step'],1)
                self.assertEqual(result['stop_reason'],'frontier')

    def test_unused_card_never_counts_as_a_starter(self):
        for goals in ([],[102]):
            result = self.solve(3,False,goals)
            self.assertEqual(result['routes'],[])
            self.assertIn("0/1",result['error'])
            self.assertTrue(self.solve(3,False,goals,require_hand=False)['routes'])

    def test_global_budget_distinct_from_link_count(self):
        self.assertEqual(self.solve(5,max_nodes=4)['stop_reason'],'budget')
        self.assertEqual(self.solve(5,goals=[102])['stop_reason'],'routes')

    def test_not_a_link(self):
        t = DuelTrace([10])
        move(t,self.db,101,LOCATION_GRAVE,LOCATION_MZONE)
        t.observe(63,b"",self.db)
        move(t,self.db,102,LOCATION_EXTRA,LOCATION_MZONE)
        move(t,self.db,102,LOCATION_MZONE,LOCATION_GRAVE)
        t.observe(63,b"",self.db)
        self.assertFalse(t.links)
        for _ in range(2):
            move(t,self.db,101,LOCATION_EXTRA,LOCATION_MZONE)
            t.observe(63,b"",self.db)
        self.assertEqual(t.links,[101,101])

    def test_set_and_substitute_do_not_count(self):
        t = DuelTrace([10])
        move(t,self.db,10,LOCATION_HAND,LOCATION_MZONE,pos=8)
        move(t,self.db,10,1,LOCATION_HAND)
        move(t,self.db,10,LOCATION_HAND,LOCATION_MZONE)
        self.assertFalse(t.used)

    def test_cost_and_hand_effect_each_once(self):
        t = DuelTrace([10,10])
        move(t,self.db,10,LOCATION_HAND,LOCATION_GRAVE,reason=0x40)
        data = struct.pack("<IBBBB",10,0,LOCATION_HAND,0,1)
        t.observe(MSG_CHAINING,data,self.db)
        t.observe(MSG_CHAINING,data,self.db)
        self.assertEqual(len(t.used),2)

    def test_zones(self):
        opts = decode_place(struct.pack("<BBI",0,1,0xffffff9f)).options
        self.assertEqual([o['resp'][-1] for o in opts],[5,6])

    def test_over_90_decisions(self):
        class LongChain(Replay):
            def step_until_decision(self):
                return DecisionPoint(11, 0, [] if self.n == 96 else [
                    dict(label=str(self.n), code=self.n, resp_type='int', resp=self.n)])
            def send_response(self, act):
                if self.n==0:
                    move(self.trace,self.db,10,LOCATION_HAND,LOCATION_MZONE)
                elif self.n % 10 == 5:
                    move(self.trace,self.db,101,LOCATION_EXTRA,LOCATION_MZONE)
                    self.trace.observe(63,b"",self.db)
                self.n+=1
            def snapshot(self):
                return dict(hand=[10] if not self.n else [],field=[101] if self.n else [],banish=[],grave=[])
        rt = SimpleNamespace(ready=True,card_db=self.db,
            create_session=lambda m,e,h,g:LongChain(self.db,h,0,True))
        out = search_all_routes(rt, SearchConfig([10],[101],[10],[],[],auto_bridge=False,max_nodes=110))
        self.assertEqual(out['nodes'],97)
        self.assertEqual(out['routes'][0]['link_count'],10)
