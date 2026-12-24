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


    def test_max_endboard_no_goal(self):
        """Starting with 1 card and NO goal_codes should automatically rank strongest endboards."""
        from solver import SearchConfig, search_all_routes

        class _MockSess:
            def __init__(self, hand):
                self.hand = list(hand)
                self.field = []
                self.step = 0
            def step_until_decision(self):
                if self.step == 0:
                    return type("D", (), {
                        "msg_type": 11,
                        "options": [
                            {"label": "通常召喚 直播☆雙子 姬絲基勒", "code": 36326160, "resp_type": "int", "resp": 0},
                            {"label": "特殊召喚 邪惡★雙子剋星 麻煩·桑妮", "code": 93672138, "resp_type": "int", "resp": 1},
                        ],
                    })()
                return None
            def send_response(self, act):
                self.step += 1
                if act["resp"] == 0:
                    self.field.append(36326160)
                else:
                    self.field.append(93672138)
            def snapshot(self):
                return {"field": list(self.field), "hand": [], "grave": [], "banish": []}
            def close(self):
                pass

        class _MockRT:
            ready = True
            banlist = None
            def __init__(self):
                from ocg_bridge import CardDB, CardMeta
                self.card_db = CardDB.__new__(CardDB)
                self.card_db.cards = {
                    36326160: CardMeta(code=36326160, name="直播☆雙子 姬絲基勒", desc="", ctype=0x21, level=2, attack=500),
                    93672138: CardMeta(code=93672138, name="邪惡★雙子剋星 麻煩·桑妮", desc="對手回合解放並破壞", ctype=0x4000021, level=4, attack=3300),
                }
            def create_session(self, m, e, h, g):
                return _MockSess(h)

        res = search_all_routes(_MockRT(), SearchConfig(
            main_deck=[36326160], extra_deck=[93672138],
            hand_codes=[36326160], init_grave=[], goal_codes=[],
            max_routes=5, max_nodes=100, auto_bridge=False, md_banlist=False,
        ))
        self.assertEqual(res["mode"], "max_endboard")
        # Trivial 1-card Normal Summon slap is filtered out once an Extra Deck route exists
        self.assertEqual(len(res["routes"]), 1)
        self.assertEqual(res["routes"][0]["final_field"][0]["code"], 93672138)
        self.assertEqual(res["routes"][0]["extra_count"], 1)


    def test_decode_extra_summon_prompts(self):
        import struct
        from ocg_bridge import CardDB, CardMeta, decode_select_unselect_card, decode_select_sum
        db = CardDB.__new__(CardDB)
        db.cards = {
            36326160: CardMeta(code=36326160, name="直播☆雙子 姬絲基勒", desc="", ctype=0x21, level=2),
            73810864: CardMeta(code=73810864, name="直播☆雙子 璃拉", desc="", ctype=0x21, level=2),
        }
        # MSG_SELECT_UNSELECT_CARD: player=0, finishable=1, cancelable=1, min=1, max=2, select_cnt=2
        buf = bytearray([0, 1, 1, 1, 2, 2])
        buf += struct.pack("<IBBBB", 36326160, 0, 4, 0, 0)
        buf += struct.pack("<IBBBB", 73810864, 0, 4, 1, 0)
        buf += bytes([0])  # unselect_cnt=0
        dec = decode_select_unselect_card(bytes(buf), db)
        self.assertEqual(len(dec.options), 3)
        self.assertEqual(dec.options[0]["resp"], -1)
        self.assertEqual(dec.options[1]["resp"], bytes([1, 0]))
        self.assertEqual(dec.options[2]["resp"], bytes([1, 1]))

        # MSG_SELECT_SUM: mode=0 (exact), player=0, acc=4, min=2, max=2, must=0, sel=2 (lv2 + lv2)
        sbuf = bytearray([0, 0]) + struct.pack("<I", 4) + bytearray([2, 2, 0, 2])
        sbuf += struct.pack("<IBBBI", 36326160, 0, 4, 0, 2)
        sbuf += struct.pack("<IBBBI", 73810864, 0, 4, 1, 2)
        sdec = decode_select_sum(bytes(sbuf), db)
        self.assertEqual(len(sdec.options), 1)
        self.assertEqual(sdec.options[0]["resp"], bytes([2, 0, 1]))


    def test_skip_notification_messages(self):
        import struct
        from ocg_bridge import _skip_notification_msg, MSG_SELECT_CHAIN
        buf = bytearray()
        buf += bytes([60]) + bytes(8)   # MSG_SUMMONING (9 bytes)
        buf += bytes([61])              # MSG_SUMMONED (1 byte)
        buf += bytes([50]) + bytes(16)  # MSG_MOVE (17 bytes)
        buf += bytes([2]) + bytes(6)    # MSG_HINT (7 bytes)
        chain_offset = len(buf)
        buf += bytes([MSG_SELECT_CHAIN, 0, 0, 0])
        pos = 0
        while pos < len(buf) and buf[pos] != MSG_SELECT_CHAIN:
            step = _skip_notification_msg(bytes(buf), pos)
            self.assertIsNotNone(step)
            pos += step
        self.assertEqual(pos, chain_offset)

if __name__ == "__main__":
    unittest.main()
