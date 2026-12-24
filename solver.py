"""
solver.py — Master Duel-legal Multi-Route Combo Discovery & Verification Engine.
Combines:
  1. Master Duel Banlist enforcement (auto-excludes MD forbidden cards)
  2. Full-Pool Effect Graph multi-package discovery
  3. Optional LLM (Gemini / OpenAI) creative bridge ideation
  4. 100% real-rule `ocgcore` multi-route verification with multi-round deepening
"""
from __future__ import annotations

import heapq
import time
from collections import Counter
from dataclasses import dataclass, field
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
    max_nodes: int = 20000  # 0 = unlimited (multi-round deepening)
    max_depth: int = 60
    md_banlist: bool = True
    auto_bridge: bool = True
    ai_provider: str = ""   # "", "gemini", "openai"
    ai_api_key: str = ""
    ai_model: str = ""


@dataclass
class _PackageState:
    pkg: CandidatePackage
    heap: List[Tuple[float, int, List[Dict[str, Any]], List[Dict[str, Any]]]] = field(default_factory=list)
    order: int = 0
    seen_visits: Dict[Tuple, int] = field(default_factory=dict)
    closest_snap: Dict[str, List[int]] = field(default_factory=dict)
    closest_match: int = -1


def _run_package_slice(
    runtime: OCGCoreRuntime,
    st: _PackageState,
    cfg: SearchConfig,
    slice_budget: int,
    visit_cap: int,
    seen_route_keys: set,
    routes: List[Dict[str, Any]],
    is_cancelled: Callable[[], bool],
    on_progress: Optional[Callable[[Dict[str, Any]], None]],
    t0: float,
    total_nodes_ref: List[int],
    pkg_idx: int,
    pkg_total: int,
    round_num: int,
) -> None:
    pkg = st.pkg
    slice_nodes = 0
    stage_label = f"第 {round_num} 輪 · 驗證 {pkg_idx}/{pkg_total}：{pkg.name}"

    while st.heap and (slice_budget == 0 or slice_nodes < slice_budget):
        if is_cancelled() or len(routes) >= cfg.max_routes:
            break
        if cfg.max_nodes > 0 and total_nodes_ref[0] >= cfg.max_nodes:
            break

        _score, _ord, action_log, labels_log = heapq.heappop(st.heap)
        slice_nodes += 1
        total_nodes_ref[0] += 1

        if on_progress and total_nodes_ref[0] % 40 == 0:
            on_progress({
                "nodes": total_nodes_ref[0],
                "queue_len": len(st.heap),
                "routes_found": len(routes),
                "routes": list(routes),
                "ms": int((time.time() - t0) * 1000),
                "stage": stage_label,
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
            if matched > st.closest_match:
                st.closest_match = matched
                st.closest_snap = snap

            if is_win(snap["field"], cfg.goal_codes, cfg.exact):
                step_texts = [s["label"] if isinstance(s, dict) else s for s in labels_log]
                rkey = tuple(step_texts)
                if rkey not in seen_route_keys:
                    seen_route_keys.add(rkey)
                    routes.append({
                        "package_name": pkg.name,
                        "strategy": pkg.strategy,
                        "rationale": pkg.rationale,
                        "added_main": [{"code": c, "name": runtime.card_db.name_of(c)} for c in pkg.added_main],
                        "added_extra": [{"code": c, "name": runtime.card_db.name_of(c)} for c in pkg.added_extra],
                        "steps": step_texts,
                        "steps_rich": labels_log,
                        "start_hand": [{"code": c, "name": runtime.card_db.name_of(c)} for c in cfg.hand_codes],
                        "final_field": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["field"]],
                        "final_hand": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["hand"]],
                        "final_grave": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["grave"]],
                        "final_banish": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["banish"]],
                    })
                    if on_progress:
                        on_progress({
                            "nodes": total_nodes_ref[0],
                            "queue_len": len(st.heap),
                            "routes_found": len(routes),
                            "routes": list(routes),
                            "ms": int((time.time() - t0) * 1000),
                            "stage": stage_label,
                        })
                    if len(routes) >= cfg.max_routes:
                        break
                continue

            if dec is None or len(action_log) >= cfg.max_depth:
                continue

            sig = state_signature(snap, dec.msg_type)
            visits = st.seen_visits.get(sig, 0)
            if visits >= visit_cap:
                continue
            st.seen_visits[sig] = visits + 1

            for opt in dec.options:
                st.order += 1
                next_log = action_log + [{"resp_type": opt["resp_type"], "resp": opt["resp"]}]
                opt_code = int(opt.get("code") or (opt.get("codes") or [0])[0] or 0)
                next_labels = labels_log + [{"label": opt["label"], "code": opt_code, "codes": list(opt.get("codes") or ([opt_code] if opt_code else []))}]
                prio = len(next_log) - matched * 2.5
                heapq.heappush(st.heap, (prio, st.order, next_log, next_labels))
        finally:
            sess.close()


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
            if not banlist.is_released(c):
                banned_warnings.append(f"已排除 MD 尚未實裝卡：{runtime.card_db.name_of(c)}")
            elif banlist.limit_of(c) == 0:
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
    visit_cap = max(4, min(cfg.max_routes, 12))

    # Persistent state per package for multi-round round-robin deepening
    states: List[_PackageState] = []
    for pkg in packages:
        st = _PackageState(
            pkg=pkg,
            closest_snap={"field": [], "hand": cfg.hand_codes, "grave": cfg.init_grave, "banish": []},
        )
        heapq.heappush(st.heap, (0.0, 0, [], []))
        states.append(st)

    round_num = 0
    base_slice = 8000 if len(states) > 1 else 0
    while any(st.heap for st in states):
        if is_cancelled() or len(routes) >= cfg.max_routes:
            break
        if cfg.max_nodes > 0 and total_nodes_ref[0] >= cfg.max_nodes:
            break
        round_num += 1
        for idx, st in enumerate(states, 1):
            if not st.heap or is_cancelled() or len(routes) >= cfg.max_routes:
                continue
            if cfg.max_nodes > 0 and total_nodes_ref[0] >= cfg.max_nodes:
                break
            if cfg.max_nodes > 0:
                rem = cfg.max_nodes - total_nodes_ref[0]
                slice_budget = min(rem, base_slice) if base_slice > 0 else rem
            else:
                slice_budget = base_slice
            _run_package_slice(
                runtime, st, cfg, slice_budget, visit_cap, seen_route_keys, routes,
                is_cancelled, on_progress, t0, total_nodes_ref, idx, len(states), round_num,
            )

    best_closest: Dict[str, List[int]] = {"field": [], "hand": cfg.hand_codes, "grave": cfg.init_grave, "banish": []}
    for st in states:
        if goal_matched_count(st.closest_snap["field"], cfg.goal_codes) >= goal_matched_count(best_closest["field"], cfg.goal_codes):
            best_closest = st.closest_snap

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
