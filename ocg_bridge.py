"""
ocg_bridge.py — Python ctypes binding to YGOPro/EDOPro `ocgcore` + SQLite `cards.cdb`
loader + ProjectIgnis/CardScripts Lua loader + binary message decoder.

Zero external dependencies (Python 3.10+ stdlib only).
"""
from __future__ import annotations

import ctypes
import glob
import os
import platform
import sqlite3
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from md_banlist import MDBanlist

# --- Standard ocgcore Location & Position constants ---
LOCATION_DECK    = 0x01
LOCATION_HAND    = 0x02
LOCATION_MZONE   = 0x04
LOCATION_SZONE   = 0x08
LOCATION_GRAVE   = 0x10
LOCATION_REMOVED = 0x20
LOCATION_EXTRA   = 0x40
LOCATION_OVERLAY = 0x80

POS_FACEUP_ATTACK   = 0x1
POS_FACEDOWN_ATTACK = 0x2
POS_FACEUP_DEFENSE  = 0x4
POS_FACEDOWN_DEFENSE = 0x8

# --- Standard ocgcore Message IDs ---
MSG_RETRY              = 1
MSG_HINT               = 2
MSG_WIN                = 5
MSG_SELECT_BATTLECMD   = 10
MSG_SELECT_IDLECMD     = 11
MSG_SELECT_EFFECTYN    = 12
MSG_SELECT_YESNO       = 13
MSG_SELECT_OPTION      = 14
MSG_SELECT_CARD        = 15
MSG_SELECT_CHAIN       = 16
MSG_SELECT_PLACE       = 18
MSG_HINT = 2
MSG_WAITING = 3
MSG_SELECT_SUM = 23
MSG_SELECT_POSITION    = 19
MSG_SELECT_TRIBUTE     = 20
MSG_SORT_CHAIN         = 21
MSG_SELECT_COUNTER     = 22
MSG_SORT_CARD          = 25
MSG_SELECT_SUM         = 23
MSG_SELECT_DISFIELD    = 24
MSG_SELECT_UNSELECT_CARD = 26
MSG_NEW_TURN           = 40
MSG_NEW_PHASE          = 41
MSG_MOVE               = 50
MSG_SUMMONING          = 60
MSG_SPSUMMONING        = 62
MSG_CHAINING           = 70

# --- ocgcore card_data C struct (ProjectIgnis / YGOPro standard layout) ---
class CardDataC(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_uint32),
        ("alias", ctypes.c_uint32),
        ("setcode", ctypes.c_uint64),
        ("type", ctypes.c_uint32),
        ("level", ctypes.c_uint32),
        ("attribute", ctypes.c_uint32),
        ("race", ctypes.c_uint32),
        ("attack", ctypes.c_int32),
        ("defense", ctypes.c_int32),
        ("lscale", ctypes.c_uint32),
        ("rscale", ctypes.c_uint32),
        ("link_marker", ctypes.c_uint32),
    ]


@dataclass
class CardMeta:
    code: int
    name: str
    desc: str
    alias: int = 0
    setcode: int = 0
    ctype: int = 0
    level: int = 0
    attribute: int = 0
    race: int = 0
    attack: int = 0
    defense: int = 0
    lscale: int = 0
    rscale: int = 0
    link_marker: int = 0
    name_zh: str = ""
    name_ja: str = ""
    name_en: str = ""
    search_blob: str = ""

    @property
    def is_extra(self) -> bool:
        return bool(self.ctype & (0x40 | 0x2000 | 0x800000 | 0x4000000))


class CardDB:
    """Reads one or more YGOPro/EDOPro `cards.cdb` SQLite databases."""
    def __init__(self, cdb_paths: List[str]):
        self.cards: Dict[int, CardMeta] = {}
        for p in cdb_paths:
            if not os.path.isfile(p):
                continue
            conn = sqlite3.connect(p)
            cur = conn.cursor()
            try:
                rows = cur.execute(
                    "SELECT d.id, t.name, t.desc, d.alias, d.setcode, d.type, d.level, "
                    "d.attribute, d.race, d.atk, d.def "
                    "FROM datas d LEFT JOIN texts t ON d.id = t.id"
                ).fetchall()
            except sqlite3.Error:
                conn.close()
                continue
            for r in rows:
                code, name, desc, alias, setcode, ctype, lv_raw, attr, race, atk, dfn = r
                lv = lv_raw & 0xFF
                lscale = (lv_raw >> 24) & 0xFF
                rscale = (lv_raw >> 16) & 0xFF
                link_marker = dfn if (ctype & 0x4000000) else 0
                self.cards[int(code)] = CardMeta(
                    code=int(code),
                    name=name or str(code),
                    desc=desc or "",
                    alias=int(alias or 0),
                    setcode=int(setcode or 0),
                    ctype=int(ctype or 0),
                    level=lv,
                    attribute=int(attr or 0),
                    race=int(race or 0),
                    attack=int(atk or 0),
                    defense=int(dfn or 0),
                    lscale=lscale,
                    rscale=rscale,
                    link_marker=link_marker,
                )
            conn.close()

    def get(self, code: int) -> Optional[CardMeta]:
        return self.cards.get(code)

    def name_of(self, code: int) -> str:
        c = self.cards.get(code)
        return c.name if c else str(code)

    @staticmethod
    def _norm(s: str) -> str:
        return (
            s.lower()
            .replace("　", " ")
            .replace("☆", "")
            .replace("★", "")
            .replace("・", "")
            .replace("·", "")
            .replace("－", "-")
        )

    def _rebuild_search_blob(self, c: CardMeta, extra_alias: str = "") -> None:
        parts = [c.name, c.name_zh, c.name_ja, c.name_en, extra_alias, str(c.code)]
        c.search_blob = self._norm(" ".join(p for p in parts if p))

    def load_i18n_dir(self, i18n_dir: Path) -> None:
        if not i18n_dir.is_dir():
            for c in self.cards.values():
                if not c.name_en:
                    c.name_en = c.name
                self._rebuild_search_blob(c)
            return

        cc = None
        try:
            from opencc import OpenCC
            cc = OpenCC("s2twp")
        except Exception:
            cc = None

        def read_names(cdb_path: Path) -> Dict[int, str]:
            if not cdb_path.is_file():
                return {}
            out: Dict[int, str] = {}
            conn = sqlite3.connect(str(cdb_path))
            try:
                for cid, cname in conn.execute("SELECT id, name FROM texts"):
                    if cname:
                        out[int(cid)] = str(cname)
            except sqlite3.Error:
                pass
            finally:
                conn.close()
            return out

        en_map = read_names(i18n_dir / "en.cdb")
        ja_map = read_names(i18n_dir / "ja.cdb")
        tw_map = read_names(i18n_dir / "zh_tw.cdb")
        cn_map = read_names(i18n_dir / "zh_cn.cdb")

        for cid, c in self.cards.items():
            c.name_en = en_map.get(cid, c.name_en or c.name)
            c.name_ja = ja_map.get(cid, c.name_ja)
            raw_cn = cn_map.get(cid, "")
            if cid in tw_map:
                c.name_zh = tw_map[cid]
            elif raw_cn:
                c.name_zh = cc.convert(raw_cn) if cc else raw_cn
            if c.name_zh:
                c.name = c.name_zh
            elif c.name_ja:
                c.name = c.name_ja
            self._rebuild_search_blob(c, extra_alias=raw_cn)

    def search(self, query: str, limit: int = 60, allow_fn: Any = None) -> List[Dict[str, Any]]:
        q_norm = self._norm(query.strip())
        tokens = [t for t in q_norm.split() if t]
        out = []
        for c in self.cards.values():
            if allow_fn is not None and not allow_fn(c.code):
                continue
            blob = c.search_blob or self._norm(f"{c.name} {c.name_zh} {c.name_ja} {c.name_en} {c.code}")
            if not tokens or all(t in blob for t in tokens):
                subs = [x for x in (c.name_ja, c.name_en) if x and x != c.name]
                out.append({
                    "code": c.code,
                    "name": c.name,
                    "sub": " / ".join(subs),
                    "extra": c.is_extra,
                    "level": c.level,
                })
                if len(out) >= limit:
                    break
        return out


@dataclass
class DecisionPoint:
    msg_type: int
    player: int
    options: List[Dict[str, Any]]
    raw: bytes = b""


class BinReader:
    def __init__(self, buf: bytes):
        self.buf = buf
        self.pos = 0

    def remaining(self) -> int:
        return len(self.buf) - self.pos

    def u8(self) -> int:
        v = self.buf[self.pos]
        self.pos += 1
        return v

    def u16(self) -> int:
        v = struct.unpack_from("<H", self.buf, self.pos)[0]
        self.pos += 2
        return v

    def u32(self) -> int:
        v = struct.unpack_from("<I", self.buf, self.pos)[0]
        self.pos += 4
        return v

    def u64(self) -> int:
        v = struct.unpack_from("<Q", self.buf, self.pos)[0]
        self.pos += 8
        return v


def decode_idle_cmd(buf: bytes, card_db: CardDB) -> DecisionPoint:
    """Decodes MSG_SELECT_IDLECMD (11) into actionable Python choices."""
    r = BinReader(buf)
    player = r.u8()
    options: List[Dict[str, Any]] = []

    def read_list(cmd_id: int, label: str, has_desc: bool = False):
        cnt = r.u8()
        for idx in range(cnt):
            code = r.u32()
            con = r.u8()
            loc = r.u8()
            seq = r.u8()
            desc = r.u32() if has_desc else 0
            resp_int = (idx << 16) + cmd_id
            options.append({
                "cmd": cmd_id,
                "label": f"{label} {card_db.name_of(code)}",
                "code": code,
                "loc": loc,
                "seq": seq,
                "desc": desc,
                "resp_type": "int",
                "resp": resp_int,
            })

    read_list(0, "通常召喚")
    read_list(1, "特殊召喚")
    read_list(2, "變更表示形式")
    read_list(3, "裡側守備蓋放")
    read_list(4, "蓋放魔陷")
    read_list(5, "發動效果", has_desc=True)
    # bp_flag, ep_flag, shuffle_flag
    if r.remaining() >= 2:
        _bp = r.u8()
        _ep = r.u8()
    return DecisionPoint(msg_type=MSG_SELECT_IDLECMD, player=player, options=options, raw=buf)


def decode_select_card(buf: bytes, card_db: CardDB, is_tribute: bool = False) -> DecisionPoint:
    """Decodes MSG_SELECT_CARD (15) / MSG_SELECT_TRIBUTE (20)."""
    r = BinReader(buf)
    player = r.u8()
    cancelable = r.u8()
    min_c = r.u8()
    max_c = r.u8()
    cnt = r.u8()
    cards = []
    for i in range(cnt):
        code = r.u32()
        con = r.u8()
        loc = r.u8()
        seq = r.u8()
        sub = r.u8() if not is_tribute else 0
        cards.append({"idx": i, "code": code, "loc": loc, "seq": seq, "name": card_db.name_of(code)})

    from itertools import combinations
    options: List[Dict[str, Any]] = []
    seen_code_combos = set()
    # Cap combinations on large pools to keep branching bounded, and dedup identical card copies (2-of/3-of in Deck)
    pick_indices = list(range(min(len(cards), 16)))
    k_values = sorted({min_c, min(max_c, min_c + 1), min(max_c, len(pick_indices))}, reverse=True)
    for k in k_values:
        for comb in combinations(pick_indices, k):
            codes_key = tuple(sorted(cards[i]["code"] for i in comb))
            if codes_key in seen_code_combos:
                continue
            seen_code_combos.add(codes_key)
            payload = bytes([len(comb)]) + bytes(comb)
            picked_names = "、".join(cards[i]["name"] for i in comb)
            options.append({
                "label": f"選擇：{picked_names}",
                "codes": [cards[i]["code"] for i in comb],
                "resp_type": "bytes",
                "resp": payload,
            })
            if len(options) >= 16:
                break
    if cancelable:
        options.append({"label": "取消選擇", "resp_type": "int", "resp": -1})
    return DecisionPoint(msg_type=MSG_SELECT_TRIBUTE if is_tribute else MSG_SELECT_CARD, player=player, options=options, raw=buf)


def decode_select_chain(buf: bytes, card_db: CardDB) -> DecisionPoint:
    r = BinReader(buf)
    player = r.u8()
    chain_count = r.u8()
    _spe_count = r.u8()
    _hint0 = r.u32()
    _hint1 = r.u32()
    options: List[Dict[str, Any]] = []
    has_forced = False
    for i in range(chain_count):
        if r.remaining() < 14:
            break
        _edesc = r.u8()
        item_forced = r.u8()
        if item_forced:
            has_forced = True
        code = r.u32()
        con = r.u8()
        loc = r.u8()
        seq = r.u8()
        sub = r.u8()
        desc = r.u32()
        options.append({
            "label": f"連鎖發動 {card_db.name_of(code)}",
            "code": code,
            "resp_type": "int",
            "resp": i,
        })
    if not has_forced:
        options.append({"label": "不連鎖", "resp_type": "int", "resp": -1})
    return DecisionPoint(msg_type=MSG_SELECT_CHAIN, player=player, options=options, raw=buf)


def decode_yesno(buf: bytes, msg_type: int, card_db: CardDB) -> DecisionPoint:
    r = BinReader(buf)
    player = r.u8()
    code = r.u32() if msg_type == MSG_SELECT_EFFECTYN and r.remaining() >= 4 else 0
    label_prefix = f"發動 {card_db.name_of(code)}" if code else "確認"
    options = [
        {"label": f"是（{label_prefix}）", "resp_type": "int", "resp": 1},
        {"label": f"否（跳過 {label_prefix}）", "resp_type": "int", "resp": 0},
    ]
    return DecisionPoint(msg_type=msg_type, player=player, options=options, raw=buf)


def decode_option(buf: bytes) -> DecisionPoint:
    r = BinReader(buf)
    player = r.u8()
    cnt = r.u8()
    options = [{"label": f"效果選項 {i + 1}", "resp_type": "int", "resp": i} for i in range(cnt)]
    return DecisionPoint(msg_type=MSG_SELECT_OPTION, player=player, options=options, raw=buf)


def decode_position(buf: bytes, card_db: CardDB) -> DecisionPoint:
    r = BinReader(buf)
    player = r.u8()
    code = r.u32()
    positions = r.u8()
    options = []
    if positions & POS_FACEUP_ATTACK:
        options.append({"label": f"{card_db.name_of(code)} 攻擊表示", "resp_type": "int", "resp": POS_FACEUP_ATTACK})
    if positions & POS_FACEUP_DEFENSE:
        options.append({"label": f"{card_db.name_of(code)} 守備表示", "resp_type": "int", "resp": POS_FACEUP_DEFENSE})
    if not options:
        options.append({"label": f"{card_db.name_of(code)} 預設表示", "resp_type": "int", "resp": positions or 1})
    return DecisionPoint(msg_type=MSG_SELECT_POSITION, player=player, options=options, raw=buf)


def decode_place(buf: bytes) -> DecisionPoint:
    r = BinReader(buf)
    player = r.u8()
    count = r.u8()
    flag_mask = r.u32()
    # Pick first valid open zone bit (bit == 0 means available)
    options = []
    for target_p, loc, base_shift, prefix in (
        (player, LOCATION_MZONE, 0, "怪獸區"),
        (player, LOCATION_SZONE, 8, "魔陷區"),
        (1 - player, LOCATION_MZONE, 16, "對手怪獸區"),
        (1 - player, LOCATION_SZONE, 24, "對手魔陷區"),
    ):
        for seq in range(7 if loc == LOCATION_MZONE else 5):
            if not ((flag_mask >> (base_shift + seq)) & 1):
                options.append({
                    "label": f"放置於 {prefix} #{seq + 1}",
                    "resp_type": "bytes",
                    "resp": bytes([target_p, loc, seq]),
                })
                if len(options) >= 2:
                    break
        if options:
            break
    if not options:
        options.append({"label": "預設區域", "resp_type": "bytes", "resp": bytes([player, LOCATION_MZONE, 0])})
    return DecisionPoint(msg_type=MSG_SELECT_PLACE, player=player, options=options, raw=buf)




def decode_select_unselect_card(buf: bytes, card_db: CardDB) -> DecisionPoint:
    """Decodes MSG_SELECT_UNSELECT_CARD (26) used by Link/Xyz/modern Extra Deck summons."""
    r = BinReader(buf)
    player = r.u8()
    finishable = r.u8()
    cancelable = r.u8()
    _min_c = r.u8()
    _max_c = r.u8()
    select_cnt = r.u8()
    select_cards = []
    for i in range(select_cnt):
        if r.remaining() < 8:
            break
        code = r.u32()
        con = r.u8()
        loc = r.u8()
        seq = r.u8()
        sub = r.u8()
        select_cards.append({"idx": i, "code": code, "loc": loc, "seq": seq, "name": card_db.name_of(code)})

    options: List[Dict[str, Any]] = []
    if finishable:
        options.append({"label": "確認素材完成召喚", "resp_type": "int", "resp": -1, "_finishable": True})
    seen_mat_keys = set()
    for c in select_cards[:12]:
        key = (c["code"], c["loc"])
        if key in seen_mat_keys:
            continue
        seen_mat_keys.add(key)
        options.append({
            "label": f"選取素材：{c['name']}",
            "code": c["code"],
            "resp_type": "bytes",
            "resp": bytes([1, c["idx"]]),
        })
    if cancelable and not finishable:
        options.append({"label": "取消選取", "resp_type": "int", "resp": -1, "_cancel": True})
    if not options:
        options.append({"label": "確認", "resp_type": "int", "resp": -1})
    return DecisionPoint(msg_type=MSG_SELECT_UNSELECT_CARD, player=player, options=options, raw=buf)


def decode_select_sum(buf: bytes, card_db: CardDB) -> DecisionPoint:
    """Decodes MSG_SELECT_SUM (23) used by Synchro / Ritual summons."""
    r = BinReader(buf)
    select_mode = r.u8()  # 0 = exact sum == acc, 1 = sum >= acc
    player = r.u8()
    acc = r.u32()
    min_c = r.u8()
    max_c = r.u8()
    must_cnt = r.u8()
    must_cards = []
    must_sum = 0
    for i in range(must_cnt):
        if r.remaining() < 11:
            break
        code = r.u32()
        _con, _loc, _seq = r.u8(), r.u8(), r.u8()
        oparam = r.u32()
        must_sum += (oparam & 0xFFFF)
        must_cards.append({"code": code, "name": card_db.name_of(code)})

    sel_cnt = r.u8() if r.remaining() >= 1 else 0
    sel_cards = []
    for i in range(sel_cnt):
        if r.remaining() < 11:
            break
        code = r.u32()
        _con, _loc, _seq = r.u8(), r.u8(), r.u8()
        oparam = r.u32()
        v1 = oparam & 0xFFFF
        v2 = (oparam >> 16) & 0xFFFF
        vals = [v1] + ([v2] if v2 and v2 != v1 else [])
        sel_cards.append({"idx": i, "code": code, "name": card_db.name_of(code), "vals": vals})

    from itertools import combinations, product
    options: List[Dict[str, Any]] = []
    need_min = max(0, min_c - must_cnt)
    need_max = min(len(sel_cards), max(need_min, (max_c - must_cnt) if max_c else len(sel_cards)))
    pick_pool = list(range(min(len(sel_cards), 10)))

    for k in range(need_min, min(need_max, 4) + 1):
        for comb in combinations(pick_pool, k):
            val_lists = [sel_cards[i]["vals"] for i in comb]
            ok = False
            for chosen_vals in product(*val_lists):
                total = must_sum + sum(chosen_vals)
                if (select_mode == 0 and total == acc) or (select_mode == 1 and total >= acc):
                    ok = True
                    break
            if ok:
                indices = list(range(must_cnt)) + [must_cnt + i for i in comb]
                payload = bytes([len(indices)]) + bytes(indices)
                names = [c["name"] for c in must_cards] + [sel_cards[i]["name"] for i in comb]
                codes = [c["code"] for c in must_cards] + [sel_cards[i]["code"] for i in comb]
                options.append({
                    "label": "同步/儀式素材：" + "＋".join(names),
                    "codes": codes,
                    "resp_type": "bytes",
                    "resp": payload,
                })
                if len(options) >= 16:
                    break
        if len(options) >= 16:
            break

    if not options:
        options.append({"label": "取消", "resp_type": "int", "resp": -1})
    return DecisionPoint(msg_type=MSG_SELECT_SUM, player=player, options=options, raw=buf)





def decode_select_counter(buf: bytes) -> DecisionPoint:
    """Decodes MSG_SELECT_COUNTER (22) (e.g. Selene removing 3 Spell Counters)."""
    r = BinReader(buf)
    player = r.u8()
    _ctype = r.u16()
    need = r.u16()
    cnt = r.u8()
    avails: List[int] = []
    for _ in range(cnt):
        if r.remaining() < 9:
            break
        _code = r.u32()
        _con, _loc, _seq = r.u8(), r.u8(), r.u8()
        avails.append(r.u16())
    rem = need
    picks: List[int] = []
    for av in avails:
        take = min(rem, av)
        picks.append(take)
        rem -= take
    payload = b"".join(struct.pack("<H", x) for x in picks)
    return DecisionPoint(
        msg_type=MSG_SELECT_COUNTER,
        player=player,
        options=[{"label": f"移除 {need} 個計數器", "resp_type": "bytes", "resp": payload}],
        raw=buf,
    )


def _skip_notification_msg(raw: bytes, pos: int) -> Optional[int]:
    """
    Returns the byte length of a non-decision ygopro-core notification message at raw[pos],
    or None if unknown/truncated. Allows step_until_decision() to walk multi-message buffers
    and reach trailing MSG_SELECT_* prompts (e.g. MSG_SUMMONING + MSG_SUMMONED + MSG_SELECT_CHAIN).
    """
    mlen = len(raw)
    if pos >= mlen:
        return None
    m = raw[pos]
    rem = mlen - pos
    # Fixed-size notification messages (Fluorohydride/ygopro-core wire sizes)
    fixed = {
        1: 1,    # MSG_RETRY
        2: 7,    # MSG_HINT (type u8, player u8, data u32)
        3: 1,    # MSG_WAITING
        5: 3,    # MSG_WIN
        32: 2,   # MSG_SHUFFLE_DECK
        34: 2,   # MSG_REFRESH_DECK
        35: 2,   # MSG_SWAP_GRAVE_DECK
        37: 1,   # MSG_REVERSE_DECK
        38: 7,   # MSG_DECK_TOP
        40: 2,   # MSG_NEW_TURN
        41: 3,   # MSG_NEW_PHASE
        50: 17,  # MSG_MOVE
        53: 10,  # MSG_POS_CHANGE
        54: 9,   # MSG_SET
        55: 17,  # MSG_SWAP
        56: 5,   # MSG_FIELD_DISABLED
        60: 9,   # MSG_SUMMONING
        61: 1,   # MSG_SUMMONED
        62: 9,   # MSG_SPSUMMONING
        63: 1,   # MSG_SPSUMMONED
        64: 9,   # MSG_FLIPSUMMONING
        65: 1,   # MSG_FLIPSUMMONED
        70: 17,  # MSG_CHAINING
        71: 2,   # MSG_CHAINED
        72: 2,   # MSG_CHAIN_SOLVING
        73: 2,   # MSG_CHAIN_SOLVED
        74: 1,   # MSG_CHAIN_END
        75: 2,   # MSG_CHAIN_NEGATED
        76: 2,   # MSG_CHAIN_DISABLED
        91: 6,   # MSG_DAMAGE
        92: 6,   # MSG_RECOVER
        93: 9,   # MSG_EQUIP
        94: 6,   # MSG_LPUPDATE
        95: 5,   # MSG_UNEQUIP
        96: 9,   # MSG_CARD_TARGET
        97: 9,   # MSG_CANCEL_TARGET
        100: 6,  # MSG_PAY_LPCOST
        101: 8,  # MSG_ADD_COUNTER
        102: 8,  # MSG_REMOVE_COUNTER
        110: 9,  # MSG_ATTACK
        111: 18, # MSG_BATTLE
        112: 1,  # MSG_ATTACK_DISABLED
        113: 1,  # MSG_DAMAGE_STEP_START
        114: 1,  # MSG_DAMAGE_STEP_END
        120: 5,  # MSG_MISSED_EFFECT
        160: 10, # MSG_CARD_HINT
        165: 7,  # MSG_PLAYER_HINT
    }
    if m in fixed:
        sz = fixed[m]
        return sz if sz <= rem else None
    # Variable-size notification messages
    if m in (30, 42) and rem >= 3:  # MSG_CONFIRM_DECKTOP / MSG_CONFIRM_EXTRATOP
        cnt = raw[pos + 2]
        sz = 3 + 7 * cnt
        return sz if sz <= rem else None
    if m == 31 and rem >= 4:  # MSG_CONFIRM_CARDS (player u8, skip_panel u8, count u8, 7B*cnt)
        cnt = raw[pos + 3]
        sz = 4 + 7 * cnt
        return sz if sz <= rem else None
    if m in (33, 39, 80, 81, 90) and rem >= 3:  # MSG_SHUFFLE_HAND / EXTRA / CARD_SELECTED / RANDOM_SELECTED / DRAW
        cnt = raw[pos + 2]
        sz = 3 + 4 * cnt
        return sz if sz <= rem else None
    if m == 36 and rem >= 3:  # MSG_SHUFFLE_SET_CARD
        cnt = raw[pos + 2]
        sz = 3 + 8 * cnt
        return sz if sz <= rem else None
    if m == 83 and rem >= 2:  # MSG_BECOME_TARGET
        cnt = raw[pos + 1]
        sz = 2 + 4 * cnt
        return sz if sz <= rem else None
    if m in (130, 131) and rem >= 3:  # MSG_TOSS_COIN / MSG_TOSS_DICE
        cnt = raw[pos + 2]
        sz = 3 + cnt
        return sz if sz <= rem else None
    return None


class OCGCoreRuntime:
    """Loads libocgcore (.so/.dylib/.dll) and manages Lua script & card_data callbacks."""
    def __init__(self, base_dir: str):
        self.base_dir = Path(base_dir)
        self.lib_path = self._find_library()
        self.script_dirs = self._find_script_dirs()
        self.cdb_paths = self._find_cdbs()
        self.card_db = CardDB(self.cdb_paths)
        self.card_db.load_i18n_dir(self.base_dir / "data" / "i18n")
        self.banlist = MDBanlist(self.base_dir)
        self.lib: Optional[ctypes.CDLL] = None
        self._script_buffers: List[ctypes.Array] = []
        self._cb_refs: List[Any] = []
        if self.lib_path:
            self._init_lib(self.lib_path)

    def _find_library(self) -> Optional[str]:
        sys_name = platform.system()
        names = ["ocgcore.dll"] if sys_name == "Windows" else ["libocgcore.dylib", "libocgcore.so"]
        for d in [self.base_dir / "bin", self.base_dir / "build", self.base_dir / "build" / "Release"]:
            for n in names:
                p = d / n
                if p.is_file():
                    return str(p)
        return None

    def _find_script_dirs(self) -> List[Path]:
        roots = [self.base_dir / "data" / "CardScripts", self.base_dir / "data" / "CardScripts" / "official"]
        return [p for p in roots if p.is_dir()]

    def _find_cdbs(self) -> List[str]:
        pats = [
            str(self.base_dir / "data" / "BabelCDB" / "*.cdb"),
            str(self.base_dir / "data" / "*.cdb"),
        ]
        out: List[str] = []
        for pat in pats:
            out.extend(sorted(glob.glob(pat)))
        return out

    @property
    def ready(self) -> bool:
        return self.lib is not None and len(self.card_db.cards) > 0 and len(self.script_dirs) > 0

    def status(self) -> Dict[str, Any]:
        return {
            "ready": self.ready,
            "lib_path": self.lib_path,
            "cdb_count": len(self.cdb_paths),
            "card_count": len(self.card_db.cards),
            "script_dirs": [str(p) for p in self.script_dirs],
            "banlist": self.banlist.summary(),
        }

    def _init_lib(self, path: str) -> None:
        lib = ctypes.CDLL(path)
        self.lib = lib

        # Optional C++ ABI-safe helper compiled into libocgcore (handles uint16_t setcode[16] vs uint64_t)
        fill_fn = getattr(lib, "fill_card_data", None)
        if fill_fn is not None:
            fill_fn.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint64,
                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                ctypes.c_int32, ctypes.c_int32,
                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
            ]
            fill_fn.restype = None

        # Callback types
        CARD_READER_T = ctypes.CFUNCTYPE(ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)
        SCRIPT_READER_T = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int))
        MSG_HANDLER_T = ctypes.CFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32)

        def card_reader(code: int, data_ptr: Any) -> int:
            c = self.card_db.get(code)
            if not c or not data_ptr:
                return 0
            if fill_fn is not None:
                fill_fn(
                    data_ptr,
                    c.code, c.alias, (c.setcode & 0xFFFFFFFFFFFFFFFF),
                    c.ctype, c.level, c.attribute, c.race,
                    c.attack, c.defense,
                    c.lscale, c.rscale, c.link_marker,
                )
            else:
                d = ctypes.cast(data_ptr, ctypes.POINTER(CardDataC)).contents
                d.code = c.code
                d.alias = c.alias
                d.setcode = c.setcode
                d.type = c.ctype
                d.level = c.level
                d.attribute = c.attribute
                d.race = c.race
                d.attack = c.attack
                d.defense = c.defense
                d.lscale = c.lscale
                d.rscale = c.rscale
                d.link_marker = c.link_marker
            return 0

        def script_reader(name_b: bytes, len_ptr: Any) -> int:
            name = name_b.decode("utf-8", errors="ignore").lstrip("./")
            base = os.path.basename(name)
            for sd in self.script_dirs:
                for cand in (sd / name, sd / base, sd / "official" / base):
                    if cand.is_file():
                        raw = cand.read_bytes()
                        buf = ctypes.create_string_buffer(raw, len(raw))
                        self._script_buffers.append(buf)
                        if len(self._script_buffers) > 512:
                            self._script_buffers = self._script_buffers[-256:]
                        len_ptr.contents.value = len(raw)
                        return ctypes.addressof(buf)
            len_ptr.contents.value = 0
            return 0

        def msg_handler(_duel: Any, _msg_type: int) -> int:
            return 0

        cb_card = CARD_READER_T(card_reader)
        cb_script = SCRIPT_READER_T(script_reader)
        cb_msg = MSG_HANDLER_T(msg_handler)
        self._cb_refs = [cb_card, cb_script, cb_msg]

        lib.set_card_reader(cb_card)
        lib.set_script_reader(cb_script)
        lib.set_message_handler(cb_msg)

        lib.create_duel.argtypes = [ctypes.c_uint32]
        lib.create_duel.restype = ctypes.c_void_p
        lib.end_duel.argtypes = [ctypes.c_void_p]
        lib.start_duel.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.set_player_info.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_int32, ctypes.c_int32, ctypes.c_int32]
        lib.new_card.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint8]
        lib.process.argtypes = [ctypes.c_void_p]
        lib.process.restype = ctypes.c_uint32
        lib.get_message.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.get_message.restype = ctypes.c_int32
        lib.set_responsei.argtypes = [ctypes.c_void_p, ctypes.c_int32]
        lib.set_responseb.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.query_field_card.argtypes = [ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int32]
        lib.query_field_card.restype = ctypes.c_int32

    def create_session(
        self,
        main_deck: List[int],
        extra_deck: List[int],
        hand_codes: List[int],
        init_grave: List[int],
        seed: int = 12345,
    ) -> "DuelSession":
        if not self.ready:
            raise RuntimeError("ocgcore 尚未建置完成，請先執行 build_ocgcore.sh / build_ocgcore.ps1")
        return DuelSession(self, main_deck, extra_deck, hand_codes, init_grave, seed)



class DuelTrace:
    """Per-replay evidence derived from ocgcore moves, chains, set-then-activated traps, and summons."""
    def __init__(self, hand):
        self.draws = []
        self.opening = list(hand)
        self.slots = list(range(len(hand)))
        self.set_slots = {}  # szone seq -> opening slot index for Set-then-Activated cards (e.g. Labrynth Cooclock)
        self.used = {}
        self.pending = {}
        self.links = []
        self.extra = []
        self.step = 0

    def mark(self, code, seq, action):
        if seq >= len(self.slots):
            return
        slot = self.slots[seq]
        if slot is not None and self.opening[slot] == code:
            self.used.setdefault(slot, dict(code=code, action=action, step=self.step))

    def mark_slot(self, slot, code, action):
        if slot is not None and slot < len(self.opening) and self.opening[slot] == code:
            self.used.setdefault(slot, dict(code=code, action=action, step=self.step))

    def observe(self, msg, data, db):
        if msg == MSG_MOVE and len(data) >= 16:
            code, src, loc, seq, _, dst, zone, dest_seq, pos, reason = struct.unpack_from("<IBBBBBBBBI", data)
            code &= 0x7fffffff
            if src == 0 and loc == LOCATION_HAND and zone != LOCATION_HAND:
                slot = self.slots[seq] if seq < len(self.slots) else None
                if zone in (LOCATION_MZONE, LOCATION_SZONE) and (pos & 5):
                    self.mark(code, seq, "從手牌出場" if zone == LOCATION_MZONE else "從手牌發動")
                elif zone == LOCATION_SZONE and not (pos & 5):
                    if slot is not None:
                        self.set_slots[dest_seq] = slot
                elif reason & (0x8 | 0x40 | 0x80 | 0x4000 | 0x100000) and zone not in (LOCATION_MZONE, LOCATION_SZONE):
                    # RELEASE(0x8), EFFECT(0x40), COST(0x80), DISCARD(0x4000), MATERIAL(0x100000)
                    self.mark(code, seq, "支付代價／素材／捨棄")
                if seq < len(self.slots):
                    self.slots.pop(seq)
            if src == 0 and loc == LOCATION_SZONE and zone != LOCATION_SZONE:
                s_slot = self.set_slots.pop(seq, None)
                if s_slot is not None and (reason & (0x8 | 0x40 | 0x80 | 0x4000 | 0x100000)):
                    self.mark_slot(s_slot, code, "蓋放後使用")
            if dst == 0 and zone == LOCATION_HAND and loc != LOCATION_HAND:
                self.slots.insert(min(dest_seq, len(self.slots)), None)
            if src == 0 and loc == LOCATION_MZONE:
                self.pending.pop(seq, None)
            if loc == LOCATION_EXTRA and dst == 0 and zone == LOCATION_MZONE:
                meta = db.get(code)
                if meta and meta.is_extra:
                    self.pending[dest_seq] = code
        elif msg == MSG_CHAINING and len(data) >= 8:
            c_code = struct.unpack_from("<I", data)[0] & 0x7fffffff
            c_ctrl, c_loc, c_seq = data[4], data[5], data[6]
            if c_ctrl == 0 and c_loc == LOCATION_HAND:
                self.mark(c_code, c_seq, "手牌效果")
            elif c_ctrl == 0 and c_loc == LOCATION_SZONE:
                s_slot = self.set_slots.pop(c_seq, None)
                if s_slot is not None:
                    self.mark_slot(s_slot, c_code, "蓋放後發動")
        elif msg == 63:  # MSG_SPSUMMONED
            self.extra.extend(self.pending.values())
            for c in self.pending.values():
                meta = db.get(c)
                if meta and (meta.ctype & 0x4000000):
                    self.links.append(c)
            self.pending.clear()
        elif msg == 90 and len(data) >= 2 and data[0] == 0:  # MSG_DRAW
            count = data[1]
            if len(data) >= 2 + count * 4:
                self.draws.extend(c & 0x7fffffff for c in struct.unpack_from(f"<{count}I", data, 2))
                self.slots.extend([None] * count)
        elif msg == 33 and len(data) >= 2 and data[0] == 0:  # MSG_SHUFFLE_HAND
            cnt = data[1]
            if len(data) >= 2 + 4 * cnt:
                codes = [c & 0x7fffffff for c in struct.unpack_from(f"<{cnt}I", data, 2)]
                by_code = {}
                for slot in self.slots:
                    if slot is not None:
                        by_code.setdefault(self.opening[slot], []).append(slot)
                known = {c: slots for c, slots in by_code.items() if len(slots) == codes.count(c)}
                self.slots = [known[c].pop() if c in known else None for c in codes]


class DuelSession:
    """Single isolated ocgcore duel instance supporting deterministic action replay."""
    def __init__(
        self,
        rt: OCGCoreRuntime,
        main_deck: List[int],
        extra_deck: List[int],
        hand_codes: List[int],
        init_grave: List[int],
        seed: int = 12345,
    ):
        self.rt = rt
        self.trace = DuelTrace(hand_codes)
        self.monster_slots: List[int] = []
        self.incomplete: bool = False
        self.lib = rt.lib
        assert self.lib is not None
        self.ptr = self.lib.create_duel(seed)
        # Player 0 (user, Turn 1) & Player 1 (passive dummy opponent)
        self.lib.set_player_info(self.ptr, 0, 8000, 0, 0)
        self.lib.set_player_info(self.ptr, 1, 8000, 0, 0)

        # Put hand_codes into HAND, init_grave into GRAVE, remaining main_deck into DECK
        rem_main = list(main_deck)
        for code in hand_codes:
            if code in rem_main:
                rem_main.remove(code)
            self.lib.new_card(self.ptr, code, 0, 0, LOCATION_HAND, 0, POS_FACEUP_ATTACK)
        for code in init_grave:
            if code in rem_main:
                rem_main.remove(code)
            self.lib.new_card(self.ptr, code, 0, 0, LOCATION_GRAVE, 0, POS_FACEUP_ATTACK)
        for code in rem_main:
            self.lib.new_card(self.ptr, code, 0, 0, LOCATION_DECK, 0, POS_FACEDOWN_DEFENSE)
        for code in extra_deck:
            self.lib.new_card(self.ptr, code, 0, 0, LOCATION_EXTRA, 0, POS_FACEDOWN_DEFENSE)

        # Give opponent 5 dummy vanilla cards in deck so duel doesn't auto-end
        for _ in range(5):
            self.lib.new_card(self.ptr, 89631139, 1, 1, LOCATION_DECK, 0, POS_FACEDOWN_DEFENSE)

        # Master Rule 5 (revision 5 << 16)
        self.lib.start_duel(self.ptr, (5 << 16))
        self.closed = False
        self.auto_steps: List[Dict[str, Any]] = []

    def close(self) -> None:
        if not self.closed and self.ptr:
            self.lib.end_duel(self.ptr)
            self.closed = True

    def query_zone_codes(self, loc: int, player: int = 0) -> List[int]:
        buf = ctypes.create_string_buffer(8192)
        n = self.lib.query_field_card(self.ptr, player, loc, 0x1, buf, 0)  # QUERY_CODE = 0x1
        raw = buf.raw[:n]
        r = BinReader(raw)
        codes: List[int] = []
        if loc == LOCATION_MZONE:
            self.monster_slots = []
        while r.remaining() >= 4:
            clen = r.u32()
            if loc == LOCATION_MZONE:
                self.monster_slots.append(0)
            if clen == 4:
                continue
            if r.remaining() >= clen - 4:
                flag_val = r.u32()
                if flag_val & 0x1:
                    codes.append(r.u32())
                    if loc == LOCATION_MZONE:
                        self.monster_slots[-1] = codes[-1]
                skip = (clen - 4) - (8 if (flag_val & 0x1) else 4)
                if skip > 0:
                    r.pos += skip
        return codes

    def snapshot(self) -> Dict[str, List[int]]:
        mzone = self.query_zone_codes(LOCATION_MZONE)
        szone = self.query_zone_codes(LOCATION_SZONE)
        return {
            "field": mzone + szone,
            "mzone": mzone,
            "szone": szone,
            "hand": self.query_zone_codes(LOCATION_HAND),
            "grave": self.query_zone_codes(LOCATION_GRAVE),
            "banish": self.query_zone_codes(LOCATION_REMOVED),
        }

    def step_until_decision(self) -> Optional[DecisionPoint]:
        self.auto_steps = []
        self.incomplete = False
        buf = ctypes.create_string_buffer(65536)
        for _ in range(256):
            res = self.lib.process(self.ptr)
            mlen = res & 0xFFFF
            if mlen == 0:
                if res & 0x20000:
                    return None
                continue
            self.lib.get_message(self.ptr, buf)
            raw = buf.raw[:mlen]
            pos = 0
            last_decision: Optional[DecisionPoint] = None
            auto_handled = False
            while pos < mlen:
                mtype = raw[pos]
                payload = raw[pos + 1:]
                if mtype == MSG_SELECT_IDLECMD:
                    last_decision = decode_idle_cmd(payload, self.rt.card_db)
                    break
                if mtype in (MSG_SELECT_CARD, MSG_SELECT_TRIBUTE):
                    dec_sc = decode_select_card(payload, self.rt.card_db, is_tribute=(mtype == MSG_SELECT_TRIBUTE))
                    non_cancel = [o for o in dec_sc.options if o.get("resp") != -1]
                    if dec_sc.player == 0 and len(non_cancel) == 1:
                        opt0 = non_cancel[0]
                        self.auto_steps.append({
                            "label": opt0["label"],
                            "code": int((opt0.get("codes") or [0])[0] or 0),
                            "codes": list(opt0.get("codes") or []),
                        })
                        self.send_response(opt0)
                        auto_handled = True
                        last_decision = None
                        pos = mlen
                        break
                    last_decision = dec_sc
                    break
                if mtype == MSG_SELECT_UNSELECT_CARD:
                    dec_u = decode_select_unselect_card(payload, self.rt.card_db)
                    non_cancel = [o for o in dec_u.options if not o.get("_cancel")]
                    if dec_u.player == 0 and len(non_cancel) == 1:
                        opt0 = non_cancel[0]
                        if not opt0.get("_finishable"):
                            self.auto_steps.append({
                                "label": opt0["label"],
                                "code": int(opt0.get("code") or 0),
                                "codes": [int(opt0["code"])] if opt0.get("code") else [],
                            })
                        self.send_response(opt0)
                        auto_handled = True
                        last_decision = None
                        pos = mlen
                        break
                    last_decision = dec_u
                    break
                if mtype == MSG_SELECT_SUM:
                    dec_s = decode_select_sum(payload, self.rt.card_db)
                    non_cancel = [o for o in dec_s.options if o.get("resp") != -1]
                    if dec_s.player == 0 and len(non_cancel) == 1:
                        opt0 = non_cancel[0]
                        self.auto_steps.append({
                            "label": opt0["label"],
                            "code": int((opt0.get("codes") or [0])[0] or 0),
                            "codes": list(opt0.get("codes") or []),
                        })
                        self.send_response(opt0)
                        auto_handled = True
                        last_decision = None
                        pos = mlen
                        break
                    last_decision = dec_s
                    break
                if mtype == MSG_SELECT_CHAIN:
                    dec_c = decode_select_chain(payload, self.rt.card_db)
                    if dec_c.player == 0 and len(dec_c.options) == 1:
                        # Auto-resolve when only 1 choice exists (e.g. forced single trigger or nothing to chain)
                        if dec_c.options[0].get("code"):
                            opt0 = dec_c.options[0]
                            self.auto_steps.append({"label": opt0["label"], "code": int(opt0["code"]), "codes": [int(opt0["code"])]})
                        self.send_response(dec_c.options[0])
                        auto_handled = True
                        last_decision = None
                        pos = mlen
                        break
                    last_decision = dec_c
                    break
                if mtype in (MSG_SELECT_EFFECTYN, MSG_SELECT_YESNO):
                    last_decision = decode_yesno(payload, mtype, self.rt.card_db)
                    break
                if mtype == MSG_SELECT_OPTION:
                    dec_o = decode_option(payload)
                    if len(dec_o.options) == 1:
                        self.send_response(dec_o.options[0])
                        auto_handled = True
                        last_decision = None
                        pos = mlen
                        break
                    last_decision = dec_o
                    break
                if mtype == MSG_SELECT_POSITION:
                    # Auto-pick Face-Up Attack (or first legal position) to avoid 2x branching per summon
                    dec_p = decode_position(payload, self.rt.card_db)
                    self.send_response(dec_p.options[0])
                    auto_handled = True
                    last_decision = None
                    pos = mlen
                    break
                if mtype in (MSG_SELECT_PLACE, MSG_SELECT_DISFIELD):
                    dec_pl = decode_place(payload)
                    # Smart zone pruning: only branch on EMZ choice (max 2) or max 2 representative MMZ slots after a Link
                    if (mtype == MSG_SELECT_PLACE and len(payload) >= 2 and payload[1] == 1 and dec_pl.player == 0
                            and len(dec_pl.options) > 1 and dec_pl.options[0]["resp"][1] == LOCATION_MZONE):
                        emz_opts = [o for o in dec_pl.options if o["resp"][2] >= 5]
                        if len(emz_opts) > 1:
                            dec_pl.options = emz_opts[:2]
                            last_decision = dec_pl
                            break
                        if getattr(self, "trace", None) and self.trace.links and len(dec_pl.options) > 1:
                            dec_pl.options = [dec_pl.options[0], dec_pl.options[-1]]
                            last_decision = dec_pl
                            break
                    self.send_response(dec_pl.options[0])
                    auto_handled = True
                    last_decision = None
                    pos = mlen
                    break
                if mtype == MSG_SELECT_COUNTER:
                    dec_cnt = decode_select_counter(payload)
                    self.send_response(dec_cnt.options[0])
                    auto_handled = True
                    last_decision = None
                    pos = mlen
                    break
                if mtype in (MSG_SORT_CHAIN, MSG_SORT_CARD):
                    self.send_response({"resp_type": "int", "resp": -1})
                    auto_handled = True
                    last_decision = None
                    pos = mlen
                    break
                if mtype == MSG_WIN:
                    return None
                if getattr(self, "trace", None) is not None:
                    self.trace.observe(mtype, payload, self.rt.card_db)
                skip = _skip_notification_msg(raw, pos)
                if skip and skip > 0:
                    pos += skip
                    continue
                break
            if last_decision is None and not auto_handled and (res & 0x10000):
                # Fallback for any rare unhandled waiting prompt so the duel does not stall
                self.send_response({"resp_type": "int", "resp": -1})
                continue
            if last_decision is not None:
                # Auto-pass opponent prompts
                if last_decision.player == 1:
                    self.send_response({"resp_type": "int", "resp": -1})
                    continue
                return last_decision
        self.incomplete = True
        return None

    def send_response(self, opt: Dict[str, Any]) -> None:
        if opt["resp_type"] == "int":
            self.lib.set_responsei(self.ptr, int(opt["resp"]))
        else:
            b = opt["resp"]
            buf = ctypes.create_string_buffer(b, len(b))
            self.lib.set_responseb(self.ptr, buf)


def parse_ydk(text: str) -> Tuple[List[int], List[int]]:
    main: List[int] = []
    extra: List[int] = []
    sec: Optional[str] = None
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s == "!side":
            break
        if s == "#main":
            sec = "main"
            continue
        if s == "#extra":
            sec = "extra"
            continue
        if s.startswith("#"):
            continue
        if s.isdigit() and sec in ("main", "extra"):
            (main if sec == "main" else extra).append(int(s))
    return main, extra
