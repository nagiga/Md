"""
solver.py — Multi-Route Replay-Forking Search Engine on top of `ocgcore`.
Collects ALL distinct winning routes (up to `max_routes`), with canonical
state deduplication, live progress callback, and instant cancellation.
"""
from __future__ import annotations

import heapq
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from ocg_bridge import OCGCoreRuntime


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
            "error": "尚未偵測到編譯完成的 ocgcore / CardScripts / cards.cdb。請先在本機執行 build_ocgcore.sh（macOS/Linux）或 build_ocgcore.ps1（Windows）。",
            "routes": [],
            "nodes": 0,
        }

    # Priority queue items: (score, tie_breaker, action_log, labels_log)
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
            })

        # Replay deterministically from clean ocgcore session
        sess = runtime.create_session(cfg.main_deck, cfg.extra_deck, cfg.hand_codes, cfg.init_grave)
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
                # Prioritize shorter lines + more goal cards already on board
                prio = len(next_log) - matched * 2.5
                heapq.heappush(heap, (prio, order, next_log, next_labels))
        finally:
            sess.close()

    return {
        "routes": routes,
        "nodes": nodes,
        "ms": int((time.time() - t0) * 1000),
        "closest": {
            k: [{"code": c, "name": runtime.card_db.name_of(c)} for c in v]
            for k, v in closest_snap.items()
        },
        "error": None if routes else "在目前牌組與起手條件下，ocgcore 未找到達成終場的合法路線。",
    }
