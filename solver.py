"""
solver.py — Master Duel-legal Multi-Route Combo Discovery & Verification Engine.
Combines:
  1. Master Duel Banlist enforcement (auto-excludes MD forbidden cards)
  2. Full-Pool Effect Graph multi-package discovery
  3. Optional LLM (Gemini / OpenAI) creative bridge ideation
  4. 100% real-rule `ocgcore` multi-route verification
"""
from __future__ import annotations

import heapq
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from discovery import (
    CandidatePackage,
    EffectGraphIndex,
    generate_ai_packages,
    generate_graph_packages,
)
from ocg_bridge import OCGCoreRuntime

_GRAPH_CACHE: Dict[int, EffectGraphIndex] = {}


def _get_graph(runtime: OCGCoreRuntime) -> EffectGraphIndex:
    key = id(runtime.card_db)
    g = _GRAPH_CACHE.get(key)
    if g is None:
        g = EffectGraphIndex(runtime.card_db)
        _GRAPH_CACHE[key] = g
    return g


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
    md_banlist: bool = True
    auto_bridge: bool = True
    ai_provider: str = ""   # "", "gemini", "openai"
    ai_api_key: str = ""
    ai_model: str = ""


def _search_single_package(
    runtime: OCGCoreRuntime,
    pkg: CandidatePackage,
    cfg: SearchConfig,
    node_budget: int,
    seen_route_keys: set,
    routes: List[Dict[str, Any]],
    is_cancelled: Callable[[], bool],
    on_progress: Optional[Callable[[Dict[str, Any]], None]],
    t0: float,
    total_nodes_ref: List[int],
    pkg_idx: int,
    pkg_total: int,
) -> Dict[str, List[int]]:
    heap: List[Tuple[float, int, List[Dict[str, Any]], List[str]]] = []
    order = 0
    heapq.heappush(heap, (0.0, order, [], []))
    seen_visits: Dict[Tuple, int] = {}
    visit_cap = max(1, min(cfg.max_routes, 4))
    local_nodes = 0
    closest_snap: Dict[str, List[int]] = {"field": [], "hand": cfg.hand_codes, "grave": cfg.init_grave, "banish": []}
    closest_match = -1

    while heap and (node_budget == 0 or local_nodes < node_budget):
        if is_cancelled() or len(routes) >= cfg.max_routes:
            break

        _score, _ord, action_log, labels_log = heapq.heappop(heap)
        local_nodes += 1
        total_nodes_ref[0] += 1

        if on_progress and total_nodes_ref[0] % 40 == 0:
            on_progress({
                "nodes": total_nodes_ref[0],
                "queue_len": len(heap),
                "routes_found": len(routes),
                "routes": list(routes),
                "ms": int((time.time() - t0) * 1000),
                "stage": f"驗證 {pkg_idx}/{pkg_total}：{pkg.name}",
            })

        sess = runtime.create_session(pkg.main_deck, pkg.extra_deck, cfg.hand_codes, cfg.init_grave)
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
                        "package_name": pkg.name,
                        "strategy": pkg.strategy,
                        "rationale": pkg.rationale,
                        "added_main": [{"code": c, "name": runtime.card_db.name_of(c)} for c in pkg.added_main],
                        "added_extra": [{"code": c, "name": runtime.card_db.name_of(c)} for c in pkg.added_extra],
                        "steps": labels_log,
                        "final_field": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["field"]],
                        "final_hand": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["hand"]],
                        "final_grave": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["grave"]],
                        "final_banish": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["banish"]],
                    })
                    if on_progress:
                        on_progress({
                            "nodes": total_nodes_ref[0],
                            "queue_len": len(heap),
                            "routes_found": len(routes),
                            "routes": list(routes),
                            "ms": int((time.time() - t0) * 1000),
                            "stage": f"驗證 {pkg_idx}/{pkg_total}：{pkg.name}",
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

    return closest_snap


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

    banlist = getattr(runtime, "banlist", None) if cfg.md_banlist else None
    base_main = list(cfg.main_deck)
    base_extra = list(cfg.extra_deck)
    banned_warnings: List[str] = []

    if banlist:
        base_main, rm_m = banlist.filter_deck(base_main)
        base_extra, rm_e = banlist.filter_deck(base_extra)
        for c in dict.fromkeys(rm_m + rm_e):
            if banlist.limit_of(c) == 0:
                banned_warnings.append(f"已依 MD 禁卡表排除禁止卡：{runtime.card_db.name_of(c)}")

    packages: List[CandidatePackage] = []
    ai_note: Optional[str] = None

    # 1. Optional AI Brainstorming packages first (highest creativity)
    if cfg.ai_provider and cfg.ai_api_key:
        if on_progress:
            on_progress({"nodes": 0, "routes_found": 0, "stage": "正在呼叫 AI 發想 MD 合法展開方案…"})
        ai_pkgs, ai_note = generate_ai_packages(
            runtime.card_db,
            banlist,
            base_main,
            base_extra,
            cfg.hand_codes,
            cfg.init_grave,
            cfg.goal_codes,
            cfg.ai_provider,
            cfg.ai_api_key,
            cfg.ai_model,
        )
        packages.extend(ai_pkgs)

    # 2. Full-Pool Effect Graph packages
    if cfg.auto_bridge:
        graph = _get_graph(runtime)
        packages.extend(generate_graph_packages(
            runtime.card_db,
            graph,
            banlist,
            base_main,
            base_extra,
            cfg.hand_codes,
            cfg.init_grave,
            cfg.goal_codes,
        ))

    if not packages:
        packages.append(CandidatePackage(
            name="使用者原牌組",
            strategy="user_deck",
            main_deck=base_main,
            extra_deck=base_extra,
            added_main=[],
            added_extra=[],
        ))

    routes: List[Dict[str, Any]] = []
    seen_route_keys: set = set()
    total_nodes_ref = [0]
    per_pkg_budget = 0 if cfg.max_nodes == 0 else max(1500, cfg.max_nodes // max(1, len(packages)))
    # In unlimited mode with multiple packages, cap each package slice so we actually explore all packages!
    if cfg.max_nodes == 0 and len(packages) > 1:
        per_pkg_budget = 6000

    best_closest: Dict[str, List[int]] = {"field": [], "hand": cfg.hand_codes, "grave": cfg.init_grave, "banish": []}
    for idx, pkg in enumerate(packages, 1):
        if is_cancelled() or len(routes) >= cfg.max_routes:
            break
        snap = _search_single_package(
            runtime, pkg, cfg, per_pkg_budget, seen_route_keys, routes,
            is_cancelled, on_progress, t0, total_nodes_ref, idx, len(packages),
        )
        if goal_matched_count(snap["field"], cfg.goal_codes) >= goal_matched_count(best_closest["field"], cfg.goal_codes):
            best_closest = snap

    # Aggregate unique auto-added cards for overview
    all_added_m: Dict[int, str] = {}
    all_added_e: Dict[int, str] = {}
    for p in packages:
        for c in p.added_main:
            all_added_m[c] = runtime.card_db.name_of(c)
        for c in p.added_extra:
            all_added_e[c] = runtime.card_db.name_of(c)

    return {
        "cancelled": is_cancelled(),
        "routes": routes,
        "nodes": total_nodes_ref[0],
        "ms": int((time.time() - t0) * 1000),
        "packages_tested": [
            {"name": p.name, "strategy": p.strategy, "rationale": p.rationale, "added_count": len(p.added_main) + len(p.added_extra)}
            for p in packages
        ],
        "auto_added": {
            "main": [{"code": c, "name": n} for c, n in all_added_m.items()],
            "extra": [{"code": c, "name": n} for c, n in all_added_e.items()],
        },
        "warnings": banned_warnings + ([ai_note] if ai_note else []),
        "closest": {
            k: [{"code": c, "name": runtime.card_db.name_of(c)} for c in v]
            for k, v in best_closest.items()
        },
        "error": None if routes else f"已以 MD 規則實測 {len(packages)} 套展開方案（共 {total_nodes_ref[0]} 狀態），尚未找到合法路線。可嘗試提高狀態上限、增加起手或開啟 AI 輔助發想。",
    }
