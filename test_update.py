import unittest
from unittest.mock import Mock
from test_solver import FakeRuntime, FakeSession
from ocg_bridge import DuelSession, LOCATION_EXTRA, LOCATION_GRAVE, CardMeta
from solver import SearchConfig, search_all_routes

class UpdateTests(unittest.TestCase):
    def test_fifth_starter(self):
        rt = FakeRuntime()
        for code in range(1, 6):
            rt.card_db.cards[code] = CardMeta(code, str(code), "", ctype=1)
        def create(main, extra, hand, grave):
            sess = FakeSession(rt.card_db)
            if hand != [5]:
                sess.step = 3
            return sess
        rt.create_session = create
        cfg = SearchConfig([1,2,3,4,5], [], [], [], [93672138], auto_bridge=False)
        result = search_all_routes(rt, cfg)
        self.assertEqual(result["routes"][0]["start_hand"][0]["code"], 5)

    def test_grave_subtracts_one(self):
        rt = Mock()
        sess = DuelSession(rt, [], [42,42], [], [42])
        locations = [call.args[4] for call in rt.lib.new_card.call_args_list if call.args[1] == 42]
        self.assertCountEqual(locations, [LOCATION_EXTRA, LOCATION_GRAVE])
        sess.close()

    def test_forbidden_start(self):
        rt = FakeRuntime()
        rt.banlist = Mock()
        rt.banlist.limit_of.return_value = 0
        cfg = SearchConfig([], [], [36326160], [], [])
        self.assertEqual(search_all_routes(rt, cfg)["nodes"], 0)

    def test_initial_copy_limit(self):
        cfg = SearchConfig([], [], [36326160]*2, [36326160]*2, [])
        self.assertIn("需要 4 張", search_all_routes(FakeRuntime(), cfg)["error"])

    def test_first_result_and_budget(self):
        cfg = SearchConfig([], [], [36326160], [], [93672138], auto_bridge=False, max_routes=1)
        self.assertEqual(len(search_all_routes(FakeRuntime(), cfg)["routes"]), 1)
        cfg.max_nodes = 1
        self.assertTrue(search_all_routes(FakeRuntime(), cfg)["budget_hit"])

    def test_top_boards(self):
        from solver import _record_best_endboard
        stored, visible = {}, []
        for code, score in [(1, 3), (2, 2), (3, 1), (3, 5)]:
            board = dict(final_field=[dict(code=code)], score=score, extra_count=1, steps=[str(code)])
            _record_best_endboard(stored, visible, 2, board)
        self.assertEqual([x['score'] for x in visible], [5, 3])
