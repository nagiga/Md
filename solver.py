"""
solver.py — Multi-Route Replay-Forking Search Engine on top of `ocgcore`,
with Auto-Bridge deck completion (archetype setcode + verified generic bridges).
"""
from __future__ import annotations

import heapq
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from ocg_bridge import CardDB, OCGCoreRuntime

# Verified official passcodes for modular generic bridges
BRIDGE_FIENDSMITH_MAIN = [
    60764609,  # 刻印群魔的刻魔鍛冶師
    98567237,  # 刻魔的詠聖
    82135803,  # 刻魔 震怒之日
]
BRIDGE_FIENDSMITH_EXTRA = [
    71818935,  # 閉鎖天之月
    2463794,   # 刻魔的鎮魂棺
    49867899,  # 刻魔的大聖棺
    46640168,  # 刻魔 落淚之日
    27552504,  # 永遠的淑女 貝阿特麗切
]
BRIDGE_ROLLBACK_MAIN = [
    6351147,   # 事務回滾
    81439173,  # 愚蠢的埋葬
    35726888,  # 愚蠢的副葬
    83764718,  # 死者蘇生
]
BRIDGE_SKY_GOD_MAIN = [
    59094601,  # 蘇生的天空神
]
BRIDGE_GENERIC_EXTRA = [
    66011101,  # No.60 刻不知之杜加雷斯
    54498517,  # 巨大噴流衛星閃靈
    13533678,  # 衛星閃靈·噴流靈
    65741786,  # I：P百變萊娜
    29301450,  # S：P小夜騎士
    60303245,  # 轉生炎獸 獨角兔
    24269961,  # 破械神王 閻摩
]


def _extract_setcodes(sc: int) -> Set[int]:
    out: Set[int] = set()
    for shift in (0, 16, 32, 48):
        v = (sc >> shift) & 0xFFFF
        if v:
            out.add(v)
            base = v & 0x0FFF
            if base:
                out.add(base)
    return out


def auto_bridge_deck(
    card_db: CardDB,
    main_deck: List[int],
    extra_deck: List[int],
    hand_codes: List[int],
    init_grave: List[int],
    goal_codes: List[int],
) -> Tuple[List[int], List[int], List[int], List[int]]:
    """
    Expands a partial deck with:
      1. Archetype (setcode) core monsters/extra monsters matching hand/grave/goal.
      2. Verified generic bridges (Fiendsmith + Beatrice + Rollback / Sky God / Rank-2 / Link).
    Returns (new_main, new_extra, added_main, added_extra).
    """
    new_main = list(main_deck)
    new_extra = list(extra_deck)
    main_set = set(new_main)
    extra_set = set(new_extra)
    added_main: List[int] = []
    added_extra: List[int] = []

    def add_card(code: int, force_extra: Optional[bool] = None) -> None:
        meta = card_db.get(code)
        is_ex = force_extra if force_extra is not None else (meta.is_extra if meta else False)
        if is_ex:
            if code not in extra_set and len(new_extra) < 15:
                new_extra.append(code)
                extra_set.add(code)
                added_extra.append(code)
        else:
            if code not in main_set and len(new_main) < 60:
                new_main.append(code)
                main_set.add(code)
                added_main.append(code)

    # 1. Same-archetype (setcode) auto-completion
    seed_codes = list(dict.fromkeys(hand_codes + init_grave + goal_codes))
    target_setcodes: Set[int] = set()
    for scode in seed_codes:
        m = card_db.get(scode)
        if m and m.setcode:
            target_setcodes.update(_extract_setcodes(m.setcode))

    if target_setcodes:
        arch_main: List[int] = []
        arch_extra: List[int] = []
        for cid, m in card_db.cards.items():
            if not m.setcode:
                continue
            if _extract_setcodes(m.setcode) & target_setcodes:
                if m.is_extra:
                    if cid not in extra_set:
                        arch_extra.append(cid)
                else:
                    # Prioritize monsters (0x1) & quick-play/normal spells (0x2)
                    if cid not in main_set and (m.ctype & 0x3):
                        arch_main.append(cid)
        for cid in arch_main[:10]:
            add_card(cid, force_extra=False)
        for cid in arch_extra[:6]:
            add_card(cid, force_extra=True)

    # 2. Check if goal contains high-level main-deck boss or Slifer (10000020)
    has_slifer = 10000020 in goal_codes
    has_big_main_goal = any(
        (card_db.get(g) is not None and not card_db.get(g).is_extra and card_db.get(g).level >= 7)
        for g in goal_codes
    )
    has_lv2_starter = any(
        (card_db.get(h) is not None and card_db.get(h).level == 2)
        for h in hand_codes
    )

    if has_slifer:
        for cid in BRIDGE_SKY_GOD_MAIN:
            add_card(cid, force_extra=False)

    if has_slifer or has_big_main_goal or len(new_main) < 12:
        for cid in BRIDGE_ROLLBACK_MAIN + BRIDGE_FIENDSMITH_MAIN:
            add_card(cid, force_extra=False)
        for cid in BRIDGE_FIENDSMITH_EXTRA:
            add_card(cid, force_extra=True)

    if has_lv2_starter or len(new_extra) < 12:
        for cid in BRIDGE_GENERIC_EXTRA:
            add_card(cid, force_extra=True)

    return new_main, new_extra, added_main, added_extra


def goal_matched_count(field_codes: List[int], goal_codes: List[int]) -> int:
    fc = Counter(field_codes)
    gc = Counter(goal_codes)
    return sum(min(fc[k], gc[k]) for k in gc)


def is_win(field_codes: List[int], goal_codes: List[int], exact: bool) -> bool:
    if goal_matched_count(field_codes, goal_codes) < len(goal_codes):
        return False
    if exact and len(field_codes) != len(goal_codes):
        return False
    return True


def state_signature(snap: Dict[str, List[int]], decision_msg: int) -> Tuple:
    return (
        tuple(sorted(snap["field"])),
        tuple(sorted(snap["hand"])),
        tuple(sorted(snap["grave"])),
        tuple(sorted(snap["banish"])),
        decision_msg,
    )


@dataclass
class SearchConfig:
    main_deck: List[int]
    extra_deck: List[int]
    hand_codes: List[int]
    init_grave: List[int]
    goal_codes: List[int]
    exact: bool = False
    max_routes: int = 10
    max_nodes: int = 20000  # 0 = unlimited
    max_depth: int = 35
    auto_bridge: bool = True


def search_all_routes(
    runtime: OCGCoreRuntime,
    cfg: SearchConfig,
    is_cancelled: Callable[[], bool] = lambda: False,
    on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    t0 = time.time()
    if not cfg.hand_codes or not cfg.goal_codes:
        return {"error": "請至少指定 1 張起手與 1 張終場目標。", "routes": [], "nodes": 0}
    if not runtime.ready:
        return {
            "error": "尚未偵測到編譯完成的 ocgcore / CardScripts / cards.cdb。",
            "routes": [],
            "nodes": 0,
        }

    eff_main = list(cfg.main_deck)
    eff_extra = list(cfg.extra_deck)
    added_main: List[int] = []
    added_extra: List[int] = []
    if cfg.auto_bridge:
        eff_main, eff_extra, added_main, added_extra = auto_bridge_deck(
            runtime.card_db, eff_main, eff_extra, cfg.hand_codes, cfg.init_grave, cfg.goal_codes
        )

    auto_added_info = {
        "main": [{"code": c, "name": runtime.card_db.name_of(c)} for c in added_main],
        "extra": [{"code": c, "name": runtime.card_db.name_of(c)} for c in added_extra],
    }

    heap: List[Tuple[float, int, List[Dict[str, Any]], List[str]]] = []
    order = 0
    heapq.heappush(heap, (0.0, order, [], []))
    seen_visits: Dict[Tuple, int] = {}
    visit_cap = max(1, min(cfg.max_routes, 4))
    routes: List[Dict[str, Any]] = []
    seen_route_keys: set = set()
    nodes = 0
    closest_snap: Dict[str, List[int]] = {"field": [], "hand": cfg.hand_codes, "grave": cfg.init_grave, "banish": []}
    closest_match = -1

    while heap and (cfg.max_nodes == 0 or nodes < cfg.max_nodes):
        if is_cancelled():
            return {
                "cancelled": True,
                "routes": routes,
                "nodes": nodes,
                "ms": int((time.time() - t0) * 1000),
                "auto_added": auto_added_info,
                "closest": closest_snap,
            }

        _score, _ord, action_log, labels_log = heapq.heappop(heap)
        nodes += 1

        if on_progress and nodes % 50 == 0:
            on_progress({
                "nodes": nodes,
                "queue_len": len(heap),
                "routes_found": len(routes),
                "ms": int((time.time() - t0) * 1000),
                "auto_added": auto_added_info,
            })

        sess = runtime.create_session(eff_main, eff_extra, cfg.hand_codes, cfg.init_grave)
        try:
            dec = sess.step_until_decision()
            replay_ok = True
            for act in action_log:
                if dec is None:
                    replay_ok = False
                    break
                sess.send_response(act)
                dec = sess.step_until_decision()

            if not replay_ok:
                continue

            snap = sess.snapshot()
            matched = goal_matched_count(snap["field"], cfg.goal_codes)
            if matched > closest_match:
                closest_match = matched
                closest_snap = snap

            if is_win(snap["field"], cfg.goal_codes, cfg.exact):
                rkey = tuple(labels_log)
                if rkey not in seen_route_keys:
                    seen_route_keys.add(rkey)
                    routes.append({
                        "steps": labels_log,
                        "final_field": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["field"]],
                        "final_hand": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["hand"]],
                        "final_grave": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["grave"]],
                        "final_banish": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["banish"]],
                    })
                    if len(routes) >= cfg.max_routes:
                        break
                continue

            if dec is None or len(action_log) >= cfg.max_depth:
                continue

            sig = state_signature(snap, dec.msg_type)
            visits = seen_visits.get(sig, 0)
            if visits >= visit_cap:
                continue
            seen_visits[sig] = visits + 1

            for opt in dec.options:
                order += 1
                next_log = action_log + [{"resp_type": opt["resp_type"], "resp": opt["resp"]}]
                next_labels = labels_log + [opt["label"]]
                prio = len(next_log) - matched * 2.5
                heapq.heappush(heap, (prio, order, next_log, next_labels))
        finally:
            sess.close()

    return {
        "routes": routes,
        "nodes": nodes,
        "ms": int((time.time() - t0) * 1000),
        "auto_added": auto_added_info,
        "closest": {
            k: [{"code": c, "name": runtime.card_db.name_of(c)} for c in v]
            for k, v in closest_snap.items()
        },
        "error": None if routes else "在目前牌組與自動補牌條件下，ocgcore 未找到達成終場的合法路線。",
    }
