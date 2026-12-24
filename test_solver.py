"""Offline unit tests for YDK parsing, ocgcore binary decoders, and multi-route solver."""
import struct
import unittest

from ocg_bridge import (
    CardDB,
    CardMeta,
    MSG_SELECT_IDLECMD,
    decode_idle_cmd,
    decode_select_card,
    parse_ydk,
)
from solver import SearchConfig, goal_matched_count, is_win, search_all_routes


class FakeCardDB(CardDB):
    def __init__(self):
        self.cards = {
            36326160: CardMeta(36326160, "直播☆雙子 姬絲基勒", ""),
            73810864: CardMeta(73810864, "直播☆雙子 璃拉", ""),
            93672138: CardMeta(93672138, "邪惡★雙子剋星 麻煩·桑妮", ""),
        }


class FakeSession:
    """Simulates a 2-branch combo tree to verify multi-route collection & dedup."""
    def __init__(self, card_db):
        self.card_db = card_db
        self.step = 0
        self.branch = None
        self.field = []

    def close(self):
        pass

    def snapshot(self):
        return {"field": list(self.field), "hand": [36326160] if not self.field else [], "grave": [], "banish": []}

    def step_until_decision(self):
        from ocg_bridge import DecisionPoint
        if self.step == 0:
            return DecisionPoint(MSG_SELECT_IDLECMD, 0, [
                {"label": "路線 A：通常召喚小紅", "resp_type": "int", "resp": 1},
                {"label": "路線 B：發動秘密口令", "resp_type": "int", "resp": 2},
            ])
        if self.step == 1:
            return DecisionPoint(MSG_SELECT_IDLECMD, 0, [
                {"label": f"完成終場（分支 {self.branch}）", "resp_type": "int", "resp": 3},
            ])
        return None

    def send_response(self, opt):
        self.step += 1
        if self.step == 1:
            self.branch = "A" if opt["resp"] == 1 else "B"
            self.field = [36326160]
        elif self.step == 2:
            self.field = [93672138]


class FakeRuntime:
    ready = True
    def __init__(self):
        self.card_db = FakeCardDB()
    def create_session(self, *_args, **_kwargs):
        return FakeSession(self.card_db)


class TestOCGCoreSolver(unittest.TestCase):
    def test_parse_ydk(self):
        ydk = "#created\n#main\n36326160\n73810864\n#extra\n93672138\n!side\n14558127\n"
        m, e = parse_ydk(ydk)
        self.assertEqual(m, [36326160, 73810864])
        self.assertEqual(e, [93672138])

    def test_decode_idle_cmd(self):
        db = FakeCardDB()
        # player=0, summon_cnt=1 (code=36326160, con=0, loc=2, seq=0), others=0, bp=0, ep=1
        buf = struct.pack("<BBIBBB", 0, 1, 36326160, 0, 2, 0) + bytes([0, 0, 0, 0, 0, 0, 1])
        dp = decode_idle_cmd(buf, db)
        self.assertEqual(len(dp.options), 1)
        self.assertIn("直播☆雙子 姬絲基勒", dp.options[0]["label"])

    def test_decode_select_card(self):
        db = FakeCardDB()
        buf = struct.pack("<BBBBBIBBBB", 0, 0, 1, 1, 1, 73810864, 0, 1, 0, 0)
        dp = decode_select_card(buf, db)
        self.assertEqual(len(dp.options), 1)
        self.assertEqual(dp.options[0]["resp"], bytes([1, 0]))

    def test_multi_route_collection(self):
        rt = FakeRuntime()
        cfg = SearchConfig(
            main_deck=[36326160, 73810864],
            extra_deck=[93672138],
            hand_codes=[36326160],
            init_grave=[],
            goal_codes=[93672138],
            max_routes=5,
        )
        res = search_all_routes(rt, cfg)
        self.assertIsNone(res["error"])
        self.assertEqual(len(res["routes"]), 2)


    def test_http_healthz_and_status(self):
        import json, threading, urllib.request
        from server import create_server
        srv = create_server(host="127.0.0.1", port=0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertIn("ready", data)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_trilingual_search(self):
        db = FakeCardDB()
        db.cards[10000020] = CardMeta(
            10000020,
            "奧西里斯之天空龍",
            "",
            name_zh="奧西里斯之天空龍",
            name_ja="オシリスの天空竜",
            name_en="Slifer the Sky Dragon",
        )
        for q in ("天空龍", "オシリス", "slifer", "10000020"):
            hits = db.search(q)
            self.assertTrue(any(h["code"] == 10000020 for h in hits), f"query failed: {q}")

    def test_md_banlist_and_effect_graph(self):
        from pathlib import Path
        from md_banlist import MDBanlist
        from discovery import EffectGraphIndex, generate_graph_packages
        db = FakeCardDB()
        db.cards[36326160].setcode = 0x152
        db.cards[36326160].level = 2
        db.cards[36326160].ctype = 0x21
        db.cards[73810864].setcode = 0x152
        db.cards[73810864].ctype = 0x21
        db.cards[10000020] = CardMeta(10000020, "奧西里斯之天空龍", "", ctype=0x21, level=10)
        db.cards[27552504] = CardMeta(27552504, "永遠的淑女 貝阿特麗切", "send 1 card from your Deck to the GY", ctype=0x800021, level=6)
        bl = MDBanlist(Path("/nonexistent"))
        self.assertFalse(bl.is_legal(27552504))  # Beatrice must be MD-banned
        graph = EffectGraphIndex(db)
        pkgs = generate_graph_packages(db, graph, bl, [36326160, 10000020], [], [36326160], [], [10000020])
        self.assertGreaterEqual(len(pkgs), 2)
        for p in pkgs:
            self.assertNotIn(27552504, p.extra_deck)  # Never inject MD-banned Beatrice
        self.assertTrue(any(59094601 in p.main_deck and 6351147 in p.main_deck for p in pkgs))

if __name__ == "__main__":
    unittest.main()
