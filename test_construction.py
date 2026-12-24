"""Offline fixtures. Only the synthetic session decides if a plan works."""
from types import SimpleNamespace
import unittest

from construction import DemandPlanner, candidate_hands, compact
from discovery import OpenIndex
from ocg_bridge import CardDB, CardMeta, DecisionPoint
from solver import SearchConfig, search_all_routes


class Session:
    def __init__(self, main, extra, hand, grave):
        self.hand = list(hand)
        self.ready = (hand == [1, 2] and {3, 4} <= set(main) and {5, 6} <= set(extra))
        self.field = []

    def step_until_decision(self):
        opts = []
        if self.ready and not self.field:
            opts.append(dict(label="resolve", code=6, resp_type="int", resp=6))
        return DecisionPoint(11, 0, opts)

    def send_response(self, opt):
        assert self.ready
        self.field.append(opt["resp"])
        self.hand.clear()

    def snapshot(self):
        return dict(hand=self.hand[:], field=self.field[:], grave=[], banish=[])

    def close(self):
        pass


class Construction(unittest.TestCase):
    def setUp(self):
        self.db = CardDB([])
        for code, name, desc in [
            (1, "Start", 'Special Summon 1 "Runner" from your Deck.'),
            (2, "Partner", ""),
            (3, "Runner", 'Send 1 "Seed" from your Deck to the GY.'),
            (4, "Seed", ""),
            (5, "Bridge", '2 Warrior monsters'),
            (6, "Finish", '"Bridge" + 1 Effect Monster'),
            (7, "Spare", ""),
        ]:
            kind = 0x4000021 if code in (5,6) else 0x21
            self.db.cards[code] = CardMeta(code,name,desc,ctype=kind,level=2,race=1)
        self.calls = []
        def create(*args):
            self.calls.append(args)
            return Session(*args)
        self.rt = SimpleNamespace(ready=True, card_db=self.db, create_session=create)
        self.cfg = SearchConfig([1,2], [], [1,2], [], [6], max_routes=1, max_nodes=100)

    def plan(self, main=None, ban=None):
        planner = DemandPlanner(OpenIndex(self.db), ban, main or [1,2], [], [1,2], [], [])
        return next(planner.plans([1,2], [], [], [1,2], [], lambda:False, True))

    def test_two_starters_recursive(self):
        result = search_all_routes(self.rt,self.cfg)
        self.assertFalse(result["error"])
        self.assertTrue(all(args[2] == [1,2] for args in self.calls))
        route = result["routes"][0]
        self.assertEqual(route["build_mode"], "auto")
        self.assertEqual(set(route["deck"]["main"]), {1,2,3,4})
        self.assertEqual(set(route["deck"]["extra"]), {5,6})
        self.assertEqual(len(route["hand_usage"]), 2)
        self.assertEqual(route["strategy"], "demand")

    def test_same_name_reserved(self):
        self.db.cards[1].desc = 'Special Summon 2 "Start" from your Deck.'
        self.assertEqual(self.plan().main_deck.count(1),3)
        ban = SimpleNamespace(limit_of=lambda c:2, is_legal=lambda c:True)
        self.assertEqual(self.plan(ban=ban).main_deck.count(1),2)

    def test_long_cycle(self):
        self.db.cards[1].desc = 'Add 1 "Step100" from your Deck to your hand.'
        for c in range(100,118):
            text = f'Add 1 "Step{c+1 if c<117 else 100}" from your Deck to your hand.'
            self.db.cards[c] = CardMeta(c,f"Step{c}",text,ctype=2)
        self.assertTrue(set(range(100,118)) <= set(self.plan().main_deck))

    def test_last_slot(self):
        for c in range(100,157):
            self.db.cards[c] = CardMeta(c,str(c),"",ctype=2)
        package = self.plan([1,2]+list(range(100,157)))
        self.assertEqual(len(package.main_deck),60)
        self.assertEqual(package.added_main,[3])

    def test_fixed_no_injection(self):
        self.cfg.build_mode = "fixed"
        self.assertIn("固定",search_all_routes(self.rt,self.cfg)["error"])
        self.assertFalse(self.calls)
        self.cfg.extra_deck = [6]
        self.assertFalse(search_all_routes(self.rt,self.cfg)["routes"])
        self.assertEqual(self.calls,[([1,2],[6],[1,2],[])])
        self.cfg.main_deck.extend([3,4])
        self.cfg.extra_deck.append(5)
        self.assertTrue(search_all_routes(self.rt,self.cfg)["routes"])

    def test_reverse(self):
        self.cfg.hand_codes = []
        self.cfg.build_mode = "reverse"
        result = search_all_routes(self.rt,self.cfg)
        self.assertFalse(result["error"])
        self.assertIn(1,result["exploration"]["hand_sizes"])
        self.assertEqual([x["code"] for x in result["routes"][0]["start_hand"]],[1,2])

    def test_multiset(self):
        pkg = SimpleNamespace(main_deck=[1,1,2,3])
        self.assertEqual(list(candidate_hands(pkg,[3])),[[1],[2],[1,1],[1,2],[1,1,2]])

    def test_compaction_rechecks_hidden_dependencies(self):
        route = search_all_routes(self.rt,self.cfg)["routes"][0]
        self.assertEqual(compact(self.rt,route,[],lambda:False), (route,1))
        padded = dict(route, deck=dict(route["deck"],main=[1,2,3,4,7]),
                      added_main=[dict(code=7)],added_extra=[])
        cleaned, spent = compact(self.rt,padded,[],lambda:False)
        self.assertEqual(spent,1)
        self.assertEqual(cleaned["deck"]["main"],[1,2,3,4])
        self.assertEqual(cleaned["reduced"],1)

    def test_no_goal_still_builds(self):
        self.cfg.goal_codes = []
        result = search_all_routes(self.rt,self.cfg)
        self.assertTrue(result["routes"])
        self.assertTrue(all(args[2] == [1,2] for args in self.calls))

    def test_draw_is_not_an_original_starter(self):
        import struct
        from ocg_bridge import DuelTrace
        trace = DuelTrace([1,2])
        trace.observe(90,struct.pack("<BBI",0,1,1),self.db)
        trace.observe(90,struct.pack("<BBI",1,1,4),self.db)
        trace.mark(1,2,"effect")
        self.assertEqual(trace.draws,[1])
        self.assertFalse(trace.used)
