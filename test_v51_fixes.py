"""
test_v51_fixes.py — Regression tests for all 11 v5.0 -> v5.1 bug fixes and closed-loop DemandPlanner.
"""
import struct
import unittest

from ocg_bridge import (
    decode_place,
    CardDB, CardMeta, DuelTrace,
    LOCATION_HAND, LOCATION_MZONE, LOCATION_SZONE, LOCATION_GRAVE, LOCATION_EXTRA,
    MSG_MOVE, MSG_CHAINING,
)
from discovery import OpenIndex
from solver import _record_best_endboard


def _make_db():
    db = CardDB([])
    cards = [
        CardMeta(
            code=84815190, name="鮮花女男爵",
            desc="1 Tuner + 1+ non-Tuner monsters\nOnce per turn (Quick Effect): Negate the activation.",
            setcode=0, ctype=0x2021, level=10, attribute=0x8, race=0x1, attack=3000, defense=2400,
            name_en="Baronne de Fleur",
        ),
        CardMeta(
            code=25592142, name="白森林的阿斯忒瑞亞",
            desc="You can send 1 Spell/Trap; Special Summon 1 'White Forest' monster from your Deck.",
            setcode=0x1b1, ctype=0x1021, level=2, attribute=0x10, race=0x2, attack=0, defense=0,
            name_en="Astellar of the White Forest",
        ),
        CardMeta(
            code=98385955, name="白森林的森厄維",
            desc="If this card is Normal or Special Summoned: Add 1 'White Forest' Spell/Trap from your Deck to your hand.",
            setcode=0x1b1, ctype=0x1021, level=4, attribute=0x10, race=0x2, attack=1500, defense=200,
            name_en="Silvy of the White Forest",
        ),
        CardMeta(
            code=99289828, name="白森林的傳說",
            desc="Add 1 'White Forest' monster from your Deck to your hand.",
            setcode=0x1b1, ctype=0x2, level=0, attribute=0, race=0, attack=0, defense=0,
            name_en="Tales of the White Forest",
        ),
        CardMeta(
            code=92714517, name="拉比林斯迷宮歡迎歡迎大歡迎",
            desc="Special Summon 1 'Labrynth' monster from your hand, Deck, or GY.",
            setcode=0x117e, ctype=0x4, level=0, attribute=0, race=0, attack=0, defense=0,
            name_en="Big Welcome Labrynth",
        ),
        CardMeta(
            code=2511, name="白銀之城的狂時鐘",
            desc="(Quick Effect): You can discard this card; this turn you can activate 1 Normal Trap the turn it was Set.",
            setcode=0x17e, ctype=0x21, level=1, attribute=0x20, race=0x8, attack=0, defense=0,
            name_en="Labrynth Cooclock",
        ),
        CardMeta(
            code=68468459, name="阿不思的落胤",
            desc="Fusion Summon 1 Fusion Monster.",
            setcode=0, ctype=0x21, level=4, attribute=0x20, race=0x2000, attack=1800, defense=0,
            name_en="Fallen of Albaz",
        ),
    ]
    for c in cards:
        db.cards[c.code] = c
    return db


class TestV51Fixes(unittest.TestCase):
    def test_duel_trace_cost_material_set_then_activate_and_shuffle_mask(self):
        db = _make_db()
        tr = DuelTrace([2511, 92714517, 68468459])
        tr.step = 1
        # 1. Cooclock sent from HAND(0) to GRAVE via REASON_COST (0x80)
        msg_cost = struct.pack("<IBBBBBBBBI", 2511, 0, LOCATION_HAND, 0, 0, 0, LOCATION_GRAVE, 0, 1, 0x80)
        tr.observe(MSG_MOVE, msg_cost, db)
        self.assertIn(0, tr.used)

        # 2. Big Welcome Set from HAND(0) to SZONE(seq=2) face-down (pos=0x8) -> NOT used yet!
        tr.step = 2
        msg_set = struct.pack("<IBBBBBBBBI", 92714517, 0, LOCATION_HAND, 0, 0, 0, LOCATION_SZONE, 2, 0x8, 0)
        tr.observe(MSG_MOVE, msg_set, db)
        self.assertNotIn(1, tr.used)

        # 3. Big Welcome flipped/activated via MSG_CHAINING at SZONE(seq=2) -> NOW marked used!
        tr.step = 3
        msg_chain = struct.pack("<IBBBB", 92714517 | 0x80000000, 0, LOCATION_SZONE, 2, 0)
        tr.observe(MSG_CHAINING, msg_chain, db)
        self.assertIn(1, tr.used)
        self.assertEqual(tr.used[1]["action"], "蓋放後發動")

        # 4. MSG_SHUFFLE_HAND with high-bit flag (0x80000000) must still preserve Albaz slot
        msg_shuf = struct.pack("<BBI", 0, 1, 68468459 | 0x80000000)
        tr.observe(33, msg_shuf, db)
        self.assertEqual(tr.slots, [2])

        # 5. Albaz sent from HAND(0) to GRAVE as Fusion MATERIAL (REASON_MATERIAL=0x100000)
        tr.step = 4
        msg_mat = struct.pack("<IBBBBBBBBI", 68468459, 0, LOCATION_HAND, 0, 0, 0, LOCATION_GRAVE, 1, 1, 0x100000)
        tr.observe(MSG_MOVE, msg_mat, db)
        self.assertIn(2, tr.used)

    def test_open_index_generic_synchro_material_score(self):
        db = _make_db()
        idx = OpenIndex(db)
        baronne = db.get(84815190)
        astellar = db.get(25592142)
        self.assertTrue(idx.material[84815190][3])  # generic=True
        self.assertGreater(idx.material_score(baronne, astellar), 0)

    def test_balanced_extra_ranking_does_not_crush_non_link(self):
        best = {}
        routes = []
        r_link = {
            "final_field": [{"code": 41999284, "name": "連接栗子球"}],
            "score": 20.0, "extra_used": 1, "extra_count": 1, "link_count": 1,
            "prefer_links": True, "draws": [], "added_main": [], "added_extra": [],
            "steps": ["a", "b", "c"],
        }
        r_fusion = {
            "final_field": [{"code": 44146295, "name": "冰劍龍"}, {"code": 70534340, "name": "神炎龍"}],
            "score": 160.0, "extra_used": 3, "extra_count": 2, "link_count": 0,
            "prefer_links": True, "draws": [], "added_main": [], "added_extra": [],
            "steps": ["x", "y", "z", "w"],
        }
        _record_best_endboard(best, routes, 5, r_link)
        _record_best_endboard(best, routes, 5, r_fusion)
        self.assertEqual(routes[0]["score"], 160.0)


    def test_hopt_tag_distinguishes_repeatable_extra(self):
        db = CardDB([])
        db.cards[1] = CardMeta(
            code=1, name="無卡名一回合一次額外",
            desc='2 monsters\nOnce per turn: You can Special Summon 1 monster.',
            ctype=0x4000021, level=2,
        )
        db.cards[2] = CardMeta(
            code=2, name="有卡名一回合一次額外",
            desc='2 monsters\nYou can only use each effect of "Test Boss" once per turn.',
            ctype=0x4000021, level=2,
        )
        idx = OpenIndex(db)
        self.assertNotIn("hopt", idx.tags[1])
        self.assertIn("hopt", idx.tags[2])

    def test_decode_place_opponent_zone(self):
        # All player-0 zones blocked (bits 0..15 = 0xFFFF), opponent MZONE #2 open (bit 17 = 0)
        mask = 0xFFFFFFFF ^ (1 << 17)
        buf = struct.pack("<BBI", 0, 1, mask)
        dp = decode_place(buf)
        self.assertEqual(dp.options[0]["resp"], bytes([1, LOCATION_MZONE, 1]))
        self.assertIn("對手怪獸區", dp.options[0]["label"])

if __name__ == "__main__":
    unittest.main()
