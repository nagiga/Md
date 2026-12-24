"""Offline model: no real card IDs, templates, network, or native library."""
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from discovery import OpenPlanner, OpenIndex
from ocg_bridge import CardDB, CardMeta, DecisionPoint
from solver import SearchConfig, search_all_routes


def pool():
    db = CardDB([])
    for code, name, text in (
        (11, "Spring", 'Fetch "Branch".'),
        (12, "Branch", 'Fetch "Leaf".'),
        (13, "Leaf", 'Fetch "Orchid".'),
        (14, "Orchid", ""),
        (15, "Tower", ""),
    ):
        db.cards[code] = CardMeta(code, name, text, ctype=0x21, level=2)
    db.cards[15].ctype |= 0x4000000
    return db


class Chain:
    def __init__(self, main, extra, hand, grave):
        self.available = set(main + extra)
        self.field = []
        self.hand = list(hand)

    def step_until_decision(self):
        code = 12 + len(self.field)
        options = []
        if code in self.available and code <= 15:
            options.append(dict(code=code, label=str(code), resp_type='int', resp=code))
        return DecisionPoint(11, 0, options)

    def send_response(self, act):
        assert act['resp'] in self.available
        self.hand.clear()  # Spring is expended to start the chain.
        self.field.append(act['resp'])

    def snapshot(self):
        return dict(hand=self.hand[:], field=self.field[:], grave=[], banish=[])

    def close(self):
        pass


class OpenTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        def create(*args):
            self.calls.append(args)
            return Chain(*args)
        self.rt = SimpleNamespace(ready=True, card_db=pool(), create_session=create)
        self.cfg = SearchConfig([11], [15], [11], [], [15], max_nodes=80, max_routes=1)

    def test_new_deck_from_observation(self):
        history = []
        with patch('solver.generate_graph_packages', side_effect=AssertionError("template called")):
            out = search_all_routes(self.rt, self.cfg, on_progress=history.append)
        self.assertFalse(out['error'])
        self.assertNotIn(14, self.calls[1][0])
        self.assertIn(14, self.calls[-1][0])
        self.assertTrue(all(args[2] == [11] for args in self.calls))
        self.assertGreater(out["exploration"]["replanned"], 0)
        self.assertEqual(out["routes"][0]["steps"], ["12","13","14","15"])
        self.assertIn("局面回饋", out["routes"][0]["rationale"])
        self.assertEqual(out['auto_added']['main'], out['routes'][0]['added_main'])
        self.assertTrue(history[-1]['exploration']['tested'] >= 2)

    def test_no_injection(self):
        self.cfg.auto_bridge = False
        out = search_all_routes(self.rt, self.cfg)
        self.assertEqual(out['routes'], [])
        self.assertEqual(self.calls[0][0], [11])
        self.assertEqual(out['exploration']['replanned'], 0)

    def test_budget(self):
        self.cfg.max_nodes = 2
        result = search_all_routes(self.rt, self.cfg)
        self.assertTrue(result['budget_hit'])
        self.assertEqual(len(self.calls), 2)

    def test_banned_feedback(self):
        self.rt.banlist = SimpleNamespace(is_legal=lambda c: c!=14, limit_of=lambda c: 0 if c==14 else 3,
                                         filter_deck=lambda codes: (codes, []))
        self.assertFalse(search_all_routes(self.rt, self.cfg)['routes'])
        self.assertFalse(any(14 in args[0] for args in self.calls))

    def test_reverse_material_and_copies(self):
        db = self.rt.card_db
        db.cards[15].desc = '2 Level 2 Fiend monsters'
        db.cards[14].race = 8
        planner = OpenPlanner(OpenIndex(db), None, [11], [15]*3, [11], [], [15]*3)
        self.assertGreater(planner.reverse_material[14], planner.reverse_material[13])
        self.cfg.goal_codes = [15]*3
        out = search_all_routes(self.rt, self.cfg)
        self.assertFalse(out['routes'])
        self.assertTrue(all(args[1].count(15) == 3 for args in self.calls))

    def test_full_deck(self):
        planner = OpenPlanner(OpenIndex(pool()), None, list(range(101,161)),
                              list(range(201,216)), [11], [], [15])
        self.assertEqual(planner.propose([11], [], [], "", lambda:False), [])

    def test_pending_prompt_is_not_a_win(self):
        class Pending(Chain):
            def step_until_decision(self):
                self.field = [15]
                return DecisionPoint(16, 0, [])
        self.rt.create_session = Pending
        self.assertFalse(search_all_routes(self.rt, self.cfg)['routes'])

    def test_cancel_before_planning(self):
        out = search_all_routes(self.rt, self.cfg, is_cancelled=lambda:True)
        self.assertTrue(out['cancelled'])
        self.assertFalse(self.calls)

    def test_template_opt_in(self):
        self.cfg.templates = True
        with patch("solver.generate_graph_packages", return_value=[]) as gen:
            search_all_routes(self.rt, self.cfg)
        gen.assert_called_once()

    def test_http_search(self):
        import json, threading, time, urllib.request
        import server
        srv = server.create_server('127.0.0.1', 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%s/api/search" % srv.server_port
        try:
            with patch.object(server, 'RUNTIME', self.rt):
                body = json.dumps(dict(main_deck=[11], extra_deck=[15], hand_codes=[11],
                                       goal_codes=[15], max_routes=1)).encode()
                with urllib.request.urlopen(base, body, timeout=3) as r:
                    job = json.load(r)["job_id"]
                until = time.monotonic()+3
                while time.monotonic() < until:
                    with urllib.request.urlopen(base+'/'+job, timeout=3) as r:
                        data = json.load(r)
                    if data['done']:
                        break
                    time.sleep(.01)
                self.assertTrue(data['done'])
                self.assertEqual(data['routes'][0]['strategy'], 'open')
                self.assertGreater(data['exploration']['replanned'], 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_families_and_effects(self):
        db = pool()
        db.cards[11].desc = 'Discard 1 card; Special Summon 1 "Maple" monster from your Deck.'
        db.cards[19] = CardMeta(19, 'Maple Fruit', 'If this card is sent to the GY: Draw.', ctype=1)
        db.cards[20] = CardMeta(20, 'Other', 'If this card is sent to the GY: Draw.', ctype=1)
        index = OpenIndex(db)
        self.assertIn(19, index.links[11])
        self.assertEqual(index.tags[11], {'discard', 'extend'})
        scores = dict((c, s) for s,c in OpenPlanner(index,None,[11],[],[11],[],[]).rank([11],[],lambda:False))
        self.assertGreater(scores[19],scores[20])
        self.assertGreater(scores[20],0)

    def test_native_when_installed(self):
        import server
        if not server.RUNTIME.ready:
            self.skipTest("Requires built ocgcore, scripts and cards.cdb")
        cfg = SearchConfig([36326160], [9205573], [36326160], [], [9205573],
                           max_routes=1, max_nodes=300, templates=False)
        result = search_all_routes(server.RUNTIME, cfg)
        self.assertTrue(result['routes'], result['error'])
        self.assertEqual(result['routes'][0]['strategy'], 'open')

    def test_goal_only_tries_new_starters(self):
        self.rt.card_db.cards[15].desc = 'Requires "Spring".'
        self.rt.card_db.cards[15].ctype = 1
        cfg = SearchConfig([15], [], [], [], [15], max_nodes=100, max_routes=10)
        search_all_routes(self.rt, cfg)
        self.assertIn([11], [args[2] for args in self.calls])

    def test_material_diversity(self):
        db = pool()
        for n in range(100, 130):
            db.cards[n] = CardMeta(n, str(n), '2 Level 2 monsters', ctype=0x800001,level=2)
        db.cards[140] = CardMeta(140, 'Bridge', '2 monsters', ctype=0x4000001, level=2)
        planner = OpenPlanner(OpenIndex(db), None, [11], [], [11], [], [])
        pkg = planner.propose([11],[],[], "", lambda:False)[0]
        self.assertIn(140, pkg.extra_deck)
        self.assertTrue(any(100 <= c < 130 for c in pkg.extra_deck))
