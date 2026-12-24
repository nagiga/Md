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
        # When finishable=1 with remaining selectable cards, keep BOTH finish (-1) and extra selections (Pendulum x3 / 2+ material Link/Xyz)
        self.assertEqual(len(dec.options), 3)
        self.assertEqual(dec.options[0]["resp"], -1)
        self.assertEqual(dec.options[1]["resp"], bytes([1, 0]))
        self.assertEqual(dec.options[2]["resp"], bytes([1, 1]))
        # When finishable=0, it lists distinct material choices
        payload_nf = struct.pack("<BBBBBB", 0, 0, 0, 1, 1, 2) + buf[6:]
        dec_nf = decode_select_unselect_card(payload_nf, db)
        self.assertEqual(len(dec_nf.options), 2)
        self.assertEqual(dec_nf.options[0]["resp"], bytes([1, 0]))
        self.assertEqual(dec_nf.options[1]["resp"], bytes([1, 1]))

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


    def test_auto_resolve_place_not_overwritten(self):
        import ctypes, struct
        from ocg_bridge import DuelSession, MSG_SELECT_PLACE, MSG_SELECT_IDLECMD, CardDB

        sent = []
        class _FakeLib:
            def __init__(self):
                self.calls = 0
                self.msgs = [
                    bytes([MSG_SELECT_PLACE, 0, 1]) + struct.pack("<I", 0),
                    bytes([MSG_SELECT_IDLECMD, 0, 0, 0, 0, 0, 0, 0, 0, 0]),
                ]
            def process(self, ptr):
                if self.calls < len(self.msgs):
                    return 0x10000 | len(self.msgs[self.calls])
                return 0x20000
            def get_message(self, ptr, buf):
                m = self.msgs[self.calls]
                self.calls += 1
                ctypes.memmove(buf, m, len(m))
                return len(m)
            def set_responsei(self, ptr, val):
                sent.append(("int", val))
            def set_responseb(self, ptr, buf):
                sent.append(("bytes", bytes(buf.raw)))

        s = DuelSession.__new__(DuelSession)
        s.lib = _FakeLib()
        s.ptr = 1
        s.rt = type("RT", (), {"card_db": CardDB.__new__(CardDB)})()
        s.rt.card_db.cards = {}
        dec = s.step_until_decision()
        self.assertIsNotNone(dec)
        self.assertEqual(dec.msg_type, MSG_SELECT_IDLECMD)
        self.assertEqual(sent, [("bytes", bytes([0, 4, 0]))])


    def test_mid_summon_not_deduped_and_counter_decode(self):
        from ocg_bridge import DecisionPoint, decode_select_counter, MSG_SELECT_UNSELECT_CARD, MSG_SELECT_IDLECMD
        # 1. Selene removes 3 Spell Counters across 2 cards (2 + 3 available -> picks 2 + 1)
        payload = struct.pack("<BHHB", 0, 0x01, 3, 2)
        payload += struct.pack("<IBBBH", 45819647, 0, 4, 5, 2)
        payload += struct.pack("<IBBBH", 72270339, 0, 4, 0, 3)
        dec = decode_select_counter(payload)
        self.assertEqual(dec.options[0]["resp"], struct.pack("<HH", 2, 1))

        # 2. Verify solver does NOT block 6+ Extra Deck MSG_SELECT_UNSELECT_CARD chains on same board
        db = CardDB([])
        db.cards[1001] = CardMeta(code=1001, name="StarterA", desc="", ctype=0x21, level=2, attack=500)
        db.cards[1002] = CardMeta(code=1002, name="StarterB", desc="", ctype=0x21, level=2, attack=500)
        for idx in range(6):
            db.cards[2000 + idx] = CardMeta(
                code=2000 + idx, name=f"LinkBoss{idx}",
                desc="Quick Effect: destroy 1 card." if idx == 5 else "",
                ctype=0x4000021, level=2 + (idx // 2), attack=1000 + idx * 400
            )

        class MultiLinkSession:
            def __init__(self):
                self.stage = "idle"
                self.target = None
                self.mats = 0
                self.field = [1001, 1002]
            def close(self): pass
            def snapshot(self):
                return {"field": list(self.field), "mzone": list(self.field), "szone": [], "hand": [], "grave": [], "banish": []}
            def step_until_decision(self):
                if self.stage == "idle":
                    opts = [
                        {"label": f"特殊召喚 LinkBoss{i}", "code": 2000 + i, "resp_type": "int", "resp": i}
                        for i in range(6)
                    ]
                    return DecisionPoint(MSG_SELECT_IDLECMD, 0, opts)
                if self.stage == "mat":
                    if self.mats < 2:
                        return DecisionPoint(MSG_SELECT_UNSELECT_CARD, 0, [
                            {"label": f"選取素材：M{self.mats}", "code": 1001 + self.mats, "resp_type": "bytes", "resp": bytes([1, self.mats])}
                        ])
                    return DecisionPoint(MSG_SELECT_UNSELECT_CARD, 0, [
                        {"label": "確認素材完成召喚", "resp_type": "int", "resp": -1}
                    ])
                return None
            def send_response(self, act):
                if self.stage == "idle":
                    self.target = 2000 + act["resp"]
                    self.stage = "mat"
                    self.mats = 0
                elif self.stage == "mat":
                    if act["resp"] == -1:
                        self.field = [self.target]
                        self.stage = "done"
                    else:
                        self.mats += 1

        class FakeRT:
            ready = True
            card_db = db
            banlist = None
            def create_session(self, *a, **kw): return MultiLinkSession()

        res = search_all_routes(FakeRT(), SearchConfig(
            main_deck=[1001, 1002], extra_deck=[2000 + i for i in range(6)],
            hand_codes=[1001], init_grave=[], goal_codes=[],
            max_routes=6, max_nodes=200, md_banlist=False, auto_bridge=False
        ))
        final_codes = {r["final_field"][0]["code"] for r in res["routes"]}
        # All 6 Link monsters (including LinkBoss5!) must complete material selection!
        self.assertIn(2005, final_codes)
        self.assertEqual(len(final_codes), 6)



    def test_deep_combo_dives_past_first_link2(self):
        from ocg_bridge import DecisionPoint, MSG_SELECT_IDLECMD, MSG_SELECT_EFFECTYN
        db = CardDB([])
        db.cards[101] = CardMeta(code=101, name="Ki-sikil", desc="", ctype=0x21, level=2, attack=500)
        db.cards[102] = CardMeta(code=102, name="Lil-la", desc="", ctype=0x21, level=2, attack=500)
        db.cards[201] = CardMeta(code=201, name="EvilTwin Ki-sikil", desc="Quick Effect: destroy 1 card.", ctype=0x4000021, level=2, attack=1100)
        db.cards[202] = CardMeta(code=202, name="EvilTwin Lil-la", desc="Quick Effect: destroy 1 card.", ctype=0x4000021, level=2, attack=1100)
        db.cards[203] = CardMeta(code=203, name="Trouble Sunny", desc="Quick Effect: send to GY, summon 2.", ctype=0x4000021, level=4, attack=3300)
        # 8 competing 1-Extra dead-end Link-2s (like S:P, I:P, Dharc, etc.)
        for i in range(8):
            db.cards[300 + i] = CardMeta(code=300 + i, name=f"DeadEndLink{i}", desc="Quick Effect: banish 1.", ctype=0x4000021, level=2, attack=1600)

        class DeepComboSession:
            def __init__(self):
                self.field = [101, 102]
                self.grave = []
                self.pending_revive = False
                self.auto_steps = []
            def close(self): pass
            def snapshot(self):
                return {"field": list(self.field), "mzone": list(self.field), "szone": [], "hand": [], "grave": list(self.grave), "banish": []}
            def step_until_decision(self):
                self.auto_steps = []
                if self.pending_revive:
                    return DecisionPoint(MSG_SELECT_EFFECTYN, 0, [
                        {"label": "是（發動 EvilTwin Ki-sikil）", "resp_type": "int", "resp": 1},
                        {"label": "否（跳過 EvilTwin Ki-sikil）", "resp_type": "int", "resp": 0},
                    ])
                opts = []
                if self.field == [101, 102]:
                    for i in range(8):
                        opts.append({"label": f"特殊召喚 DeadEndLink{i}", "code": 300 + i, "resp_type": "int", "resp": 300 + i})
                    opts.append({"label": "特殊召喚 EvilTwin Ki-sikil", "code": 201, "resp_type": "int", "resp": 201})
                elif 201 in self.field and 102 in self.field:
                    opts.append({"label": "特殊召喚 EvilTwin Lil-la", "code": 202, "resp_type": "int", "resp": 202})
                elif 201 in self.field and 202 in self.field:
                    opts.append({"label": "特殊召喚 Trouble Sunny", "code": 203, "resp_type": "int", "resp": 203})
                return DecisionPoint(MSG_SELECT_IDLECMD, 0, opts) if opts else None
            def send_response(self, act):
                if self.pending_revive:
                    self.pending_revive = False
                    if act["resp"] == 1:
                        self.field.append(102)
                        self.grave.remove(102)
                elif act["resp"] == 201:
                    self.field = [201]
                    self.grave = [101, 102]
                    self.pending_revive = True
                elif act["resp"] == 202:
                    self.field = [201, 202]
                    self.grave = [101, 102]
                elif act["resp"] == 203:
                    self.field = [203, 201]
                else:
                    self.field = [act["resp"]]
                    self.grave = [101, 102]

        class FakeRT:
            ready = True
            card_db = db
            banlist = None
            def create_session(self, *a, **kw): return DeepComboSession()

        # With ONLY 30 nodes budget (small slice!), solver MUST dive past all 8 dead-end Link-2s and reach 2-Extra Trouble Sunny + EvilTwin!
        res = search_all_routes(FakeRT(), SearchConfig(
            main_deck=[101, 102], extra_deck=[201, 202, 203] + [300 + i for i in range(8)],
            hand_codes=[101], init_grave=[], goal_codes=[],
            max_routes=5, max_nodes=30, md_banlist=False, auto_bridge=False
        ))
        top = res["routes"][0]
        self.assertGreaterEqual(top["extra_count"], 2)
        all_route_codes = {c["code"] for r in res["routes"] for c in r["final_field"]}
        self.assertIn(203, all_route_codes)


if __name__ == "__main__":
    unittest.main()
