"""
solver.py — Master Duel-legal Closed-Loop Demand Construction & Multi-Route Verification Engine (v5.1).
Fixes all v5.0 bottlenecks:
  - Progressive deepening slices (60 -> 240 -> 600+) instead of hard-capping at 24 nodes when planner is active
  - Balanced Extra Deck ranking (rewards Fusion/Synchro/Xyz/Link extra_used + endboard score, never crushing non-Link decks)
  - Closed-loop feedback from live ocgcore states into DemandPlanner (reachability check + 3-hop backward chaining)
"""
from __future__ import annotations

import heapq
import re
import time
from collections import Counter, deque
from dataclasses import dataclass, field, replace
from functools import lru_cache
from itertools import islice
from typing import Any, Callable, Dict, List, Optional, Tuple

from construction import DemandPlanner, candidate_hands, compact
from discovery import (
    CandidatePackage,
    EffectGraphIndex,
    OpenIndex,
    generate_ai_packages,
    generate_graph_packages,
)
from ocg_bridge import CardDB, OCGCoreRuntime

_GRAPH_CACHE: Dict[int, EffectGraphIndex] = {}

SELF_NEGATE_RE = re.compile(
    r"(?:效果無效|効果は無効|effects? (?:are|is) negated|無效化(?:並|且)?特殊召喚|不會被[^。\n]{0,12}破壞|破壊されない|cannot be destroyed)",
    re.IGNORECASE,
)
REAL_NEGATE_KEYWORDS = (
    "發動無效", "発動を無効", "negate the activation",
    "效果無效並破壞", "効果を無効にし破壊", "negate the effect", "negate that effect",
    "對手.*無效", "相手.*無効",
)
FLOODGATE_KEYWORDS = ("不能特殊召喚", "特殊召喚できない", "不能發動", "発動できない", "cannot activate", "cannot special summon")
QUICK_KEYWORDS = ("對手回合", "相手ターン", "雙方回合", "お互いのターン", "quick effect", "誘發即時", "フリーチェーン")
REMOVAL_KEYWORDS = (
    "破壞", "破壊", "destroy", "除外", "banish", "彈回", "返回手牌", "返回卡組",
    "裏側", "控制權", "送去墓地", "墓地へ送る", "墓地送", "無效", "無効", "negate",
)


@lru_cache(maxsize=2)
def _open_index(db):
    return OpenIndex(db)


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
    if not goal_codes:
        return False
    if goal_matched_count(field_codes, goal_codes) < len(goal_codes):
        return False
    if exact and len(field_codes) != len(goal_codes):
        return False
    return True


def endboard_score(snap: Dict[str, List[int]], card_db: CardDB) -> Tuple[float, str]:
    score = 0.0
    disruptions = 0
    total_atk = 0
    backrow_cnt = 0
    extra_cnt = 0

    mzone = snap.get("mzone")
    szone = snap.get("szone")
    if mzone is None and szone is None:
        mzone, szone = [], []
        for code in snap.get("field", []):
            m = card_db.get(code)
            if m and not (m.ctype & 0x1):
                szone.append(code)
            else:
                mzone.append(code)

    for code in (mzone or []):
        m = card_db.get(code)
        if not m:
            score += 3.0
            continue
        atk = max(0, int(m.attack or 0))
        total_atk += atk
        score += (atk / 1000.0) * 6.0
        if m.is_extra:
            extra_cnt += 1
            score += 5.0 + min(max(m.level, 1), 12) * 3.5

        clean_desc = SELF_NEGATE_RE.sub("", (m.desc or "")).lower()
        has_neg = any(re.search(k, clean_desc) for k in REAL_NEGATE_KEYWORDS)
        has_flood = any(k in clean_desc for k in FLOODGATE_KEYWORDS)
        has_quick_rem = any(k in clean_desc for k in QUICK_KEYWORDS) and any(k in clean_desc for k in REMOVAL_KEYWORDS)
        if has_neg:
            disruptions += 1
            score += 28.0
        elif has_flood:
            disruptions += 1
            score += 24.0
        elif has_quick_rem:
            disruptions += 1
            score += 24.0

    for code in (szone or []):
        backrow_cnt += 1
        score += 10.0
        m = card_db.get(code)
        if m:
            clean_desc = SELF_NEGATE_RE.sub("", (m.desc or "")).lower()
            is_trap_or_qp = bool(m.ctype & 0x4) or bool(m.ctype & 0x10000)
            if is_trap_or_qp and (
                any(re.search(k, clean_desc) for k in REAL_NEGATE_KEYWORDS)
                or any(k in clean_desc for k in REMOVAL_KEYWORDS)
                or any(k in clean_desc for k in FLOODGATE_KEYWORDS)
            ):
                disruptions += 1
                score += 20.0

    mon_cnt = len(mzone or [])
    if mon_cnt >= 2:
        score += (mon_cnt - 1) * 10.0
    score += len(snap.get("hand", [])) * 1.0
    score += min(len(snap.get("grave", [])), 8) * 0.2
    label = f"強度 {score:.1f}（{disruptions} 干擾 · {extra_cnt} 額外 · 總攻 {total_atk} · {backrow_cnt} 後台）"
    return round(score, 2), label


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
    max_nodes: int = 20000
    max_depth: int = 0
    md_banlist: bool = True
    auto_bridge: bool = True
    ai_provider: str = ""
    ai_api_key: str = ""
    ai_model: str = ""
    templates: bool = False
    require_hand: bool = True
    prefer_links: bool = True
    build_mode: str = "auto"
    max_hand_size: int = 5


@dataclass
class _PackageState:
    pkg: CandidatePackage
    hand_codes: List[int]
    heap: List[Tuple[float, int, List[Dict[str, Any]], List[Dict[str, Any]]]] = field(default_factory=list)
    order: int = 0
    seen_visits: Dict[Tuple, int] = field(default_factory=dict)
    extra_visits: Counter = field(default_factory=Counter)
    closest_snap: Dict[str, List[int]] = field(default_factory=dict)
    closest_match: float = -1.0
    max_links: int = 0
    max_extra: int = 0
    max_used: int = 0
    observations: dict = field(default_factory=dict)


def _action_priority_bonus(label: str) -> float:
    if not label:
        return 0.0
    if label.startswith(("是（", "連鎖發動", "發動效果")):
        return -24.0
    if label.startswith(("確認素材完成召喚", "選擇：", "選取素材", "同步/儀式素材")):
        return -22.0
    if label.startswith("特殊召喚"):
        return -12.0
    if label.startswith("通常召喚"):
        return -8.0
    if label.startswith(("裡側守備蓋放", "變更表示形式", "否（", "不連鎖", "取消")):
        return +32.0
    return 0.0


def _record_best_endboard(
    best_by_field: Dict[Tuple[int, ...], Dict[str, Any]],
    routes: List[Dict[str, Any]],
    max_routes: int,
    route_obj: Dict[str, Any],
) -> bool:
    fkey = tuple(sorted(x["code"] for x in route_obj["final_field"]))
    if not fkey:
        return False

    def rank(r):
        # Balanced ranking: when prefer_links ("優先多額外展開") is enabled,
        # reward ALL Extra Deck summons (Fusion/Synchro/Xyz/Link) + endboard score,
        # using link_count only as a tie-breaker so non-Link archetypes are never crushed.
        extra_used = r.get("extra_used", 0)
        combined = r["score"] + (extra_used * 14.0 if r.get("prefer_links") else 0.0)
        return (
            -int(r.get("extra_count", 0) > 0 or extra_used > 0),
            -round(combined, 2),
            -(r.get("link_count", 0) if r.get("prefer_links") else 0),
            len(r.get("draws", [])),
            len(r.get("added_main", [])),
            len(r.get("added_extra", [])),
            len(r["steps"]),
        )

    prev = best_by_field.get(fkey)
    if prev is not None and rank(prev) <= rank(route_obj):
        return False

    best_by_field[fkey] = route_obj
    if (
        routes
        and len(routes) >= max_routes
        and rank(route_obj) >= rank(routes[-1])
        and all(r is not prev for r in routes)
        and any(
            r.get("extra_count", 0) or r.get("extra_used", 0) or len(r["final_field"]) >= 2 or len(r["steps"]) >= 3
            for r in routes
        )
    ):
        return False

    all_vals = list(best_by_field.values())
    real_combos = [
        r for r in all_vals
        if r.get("extra_count", 0) > 0 or r.get("extra_used", 0) > 0
        or len(r.get("final_field", [])) >= 2 or len(r.get("steps", [])) >= 3
    ]
    pool = real_combos if real_combos else all_vals
    ranked_all = sorted(pool, key=rank)
    kept: List[Dict[str, Any]] = []
    for cand in ranked_all:
        c_steps = cand["steps"]
        is_prefix = any(
            len(c_steps) < len(k["steps"]) and k["steps"][:len(c_steps)] == c_steps
            for k in kept
        )
        if not is_prefix:
            kept.append(cand)
            if len(kept) >= max_routes:
                break
    routes[:] = kept
    return True


def _run_package_slice(
    runtime: OCGCoreRuntime,
    st: _PackageState,
    cfg: SearchConfig,
    max_board_mode: bool,
    slice_budget: int,
    visit_cap: int,
    seen_route_keys: set,
    best_by_field: Dict[Tuple[int, ...], Dict[str, Any]],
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
    mode_tag = "探索最大終場" if max_board_mode else "驗證"
    stage_label = f"第 {round_num} 輪 · {mode_tag} {pkg_idx}/{pkg_total}：{pkg.name}"

    while st.heap and (slice_budget == 0 or slice_nodes < slice_budget):
        if is_cancelled():
            break
        if not max_board_mode and len(routes) >= cfg.max_routes:
            break
        if cfg.max_nodes > 0 and total_nodes_ref[0] >= cfg.max_nodes:
            break

        # Interleaved diversity pop: every 8th step, explore the shallowest sibling branch
        # so the solver never gets trapped inside Choice #1's subtree when sibling choices exist.
        if slice_nodes > 0 and slice_nodes % 6 == 0 and len(st.heap) > 1:
            _bi = min(range(len(st.heap)), key=lambda i: (len(st.heap[i][2]), st.heap[i][0]))
            st.heap[_bi], st.heap[-1] = st.heap[-1], st.heap[_bi]
            _score, _ord, action_log, labels_log = st.heap.pop()
            heapq.heapify(st.heap)
        else:
            _score, _ord, action_log, labels_log = heapq.heappop(st.heap)
        slice_nodes += 1
        total_nodes_ref[0] += 1

        if on_progress and (total_nodes_ref[0] == 1 or total_nodes_ref[0] % 10 == 0):
            on_progress({
                "nodes": total_nodes_ref[0],
                "queue_len": len(st.heap),
                "routes_found": len(routes),
                "routes": list(routes),
                "ms": int((time.time() - t0) * 1000),
                "stage": stage_label,
            })

        sess = runtime.create_session(pkg.main_deck, pkg.extra_deck, st.hand_codes, cfg.init_grave)
        try:
            dec = sess.step_until_decision()
            trace = getattr(sess, "trace", None)
            replay_ok = True
            full_rich_labels: List[Dict[str, Any]] = list(getattr(sess, "auto_steps", []) or [])
            for idx_act, act in enumerate(action_log):
                if is_cancelled():
                    return
                if dec is None:
                    replay_ok = False
                    break
                if idx_act < len(labels_log):
                    lbl_item = labels_log[idx_act]
                    if isinstance(lbl_item, dict) and not any(
                        opt.get("resp") == act["resp"] and opt.get("resp_type") == act["resp_type"]
                        and opt.get("label") == lbl_item["label"]
                        and (opt.get("code") or (opt.get("codes") or [0])[0] or 0) == lbl_item["code"]
                        for opt in dec.options
                    ):
                        replay_ok = False
                        break
                    full_rich_labels.append(
                        lbl_item if isinstance(lbl_item, dict) else {"label": str(lbl_item), "code": 0, "codes": []}
                    )
                if trace is not None:
                    trace.step = len(full_rich_labels)
                sess.send_response(act)
                dec = sess.step_until_decision()
                full_rich_labels.extend(getattr(sess, "auto_steps", []) or [])

            if not replay_ok:
                continue

            snap = sess.snapshot()
            settled = dec is None or dec.msg_type == 11
            if getattr(sess, "incomplete", False):
                continue
            if trace is not None:
                uses = list(trace.used.values())
                links = list(trace.links)
                extra_summons = list(trace.extra)
            else:
                spent = Counter(st.hand_codes) - Counter(snap["hand"])
                uses = [dict(code=c, action="離開手牌", step=0) for c in spent.elements()]
                links = []
                extra_summons = []

            used_ok = (
                not cfg.require_hand
                or (not cfg.hand_codes and cfg.build_mode != "reverse")
                or len(uses) == len(st.hand_codes)
            )
            eligible = settled and used_ok
            if settled:
                st.max_used = max(st.max_used, len(uses))
                if used_ok:
                    st.max_links = max(st.max_links, len(links))
                    st.max_extra = max(st.max_extra, len(extra_summons))

            evidence = {
                "deck": {"main": pkg.main_deck, "extra": pkg.extra_deck},
                "build_mode": cfg.build_mode,
                "hand_usage": [dict(u, name=runtime.card_db.name_of(u["code"])) for u in uses],
                "draws": list(getattr(trace, "draws", ())),
                "link_count": len(links),
                "link_path": [runtime.card_db.name_of(c) for c in links],
                "extra_path": [runtime.card_db.name_of(c) for c in extra_summons],
                "prefer_links": cfg.prefer_links,
            }

            if (
                settled
                and action_log
                and pkg.strategy in ("user_deck", "open", "demand")
                and cfg.auto_bridge
                and len(st.observations) < 8
            ):
                field_codes = snap.get("mzone", snap["field"])
                focus = tuple(dict.fromkeys(field_codes + snap["grave"] + snap["hand"] + snap["banish"]))
                if focus:
                    prefix = tuple(dict.fromkeys(st.hand_codes + list(focus) + [
                        code for item in full_rich_labels if isinstance(item, dict)
                        for code in (item.get("codes") or [item.get("code")]) if code
                    ]))
                    visible = Counter(field_codes + snap["grave"] + snap["hand"] + snap["banish"])
                    needed = Counter(prefix) | visible | Counter(st.hand_codes + cfg.init_grave)
                    keep = tuple((needed & Counter(pkg.main_deck + pkg.extra_deck)).elements())
                    st.observations.setdefault((focus, tuple(snap["grave"]), tuple(field_codes)), keep)

            step_texts = [s["label"] if isinstance(s, dict) else s for s in (full_rich_labels or labels_log)]

            if max_board_mode:
                bscore, blabel = endboard_score(snap, runtime.card_db)
                if bscore > st.closest_match:
                    st.closest_match = bscore
                    st.closest_snap = snap
                if eligible and snap["field"] and action_log:
                    used_extra_codes = {
                        int(s["code"]) for s in (full_rich_labels or labels_log)
                        if isinstance(s, dict) and s.get("code")
                        and (cm := runtime.card_db.get(int(s["code"]))) and cm.is_extra
                    }
                    field_extra_cnt = sum(1 for c in snap["field"] if (m := runtime.card_db.get(c)) and m.is_extra)
                    extra_used_cnt = len(extra_summons) if trace is not None else max(len(used_extra_codes), field_extra_cnt)
                    bscore_adj = round(bscore + min(extra_used_cnt, 15) * 3.0, 2)
                    blabel_adj = blabel.replace(f"強度 {bscore:.1f}（", f"強度 {bscore_adj:.1f}（額外登場 {extra_used_cnt} 次 · ")
                    route_obj = {
                        **evidence,
                        "package_name": pkg.name,
                        "strategy": pkg.strategy,
                        "rationale": pkg.rationale,
                        "score": bscore_adj,
                        "score_label": blabel_adj,
                        "extra_used": extra_used_cnt,
                        "extra_count": field_extra_cnt,
                        "added_main": [{"code": c, "name": runtime.card_db.name_of(c)} for c in pkg.added_main],
                        "added_extra": [{"code": c, "name": runtime.card_db.name_of(c)} for c in pkg.added_extra],
                        "steps": step_texts,
                        "steps_rich": full_rich_labels or labels_log,
                        "start_hand": [{"code": c, "name": runtime.card_db.name_of(c)} for c in st.hand_codes],
                        "final_field": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["field"]],
                        "final_hand": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["hand"]],
                        "final_grave": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["grave"]],
                        "final_banish": [{"code": c, "name": runtime.card_db.name_of(c)} for c in snap["banish"]],
                    }
                    if _record_best_endboard(best_by_field, routes, cfg.max_routes, route_obj) and on_progress:
                        on_progress({
                            "nodes": total_nodes_ref[0],
                            "queue_len": len(st.heap),
                            "routes_found": len(routes),
                            "routes": list(routes),
                            "ms": int((time.time() - t0) * 1000),
                            "stage": stage_label,
                        })
                matched_metric = bscore
            else:
                matched = goal_matched_count(snap["field"], cfg.goal_codes)
                matched_metric = float(matched)
                if matched > st.closest_match:
                    st.closest_match = float(matched)
                    st.closest_snap = snap

                if eligible and is_win(snap["field"], cfg.goal_codes, cfg.exact):
                    rkey = (tuple(st.hand_codes), tuple(step_texts))
                    if rkey not in seen_route_keys:
                        seen_route_keys.add(rkey)
                        routes.append({
                            **evidence,
                            "package_name": pkg.name,
                            "strategy": pkg.strategy,
                            "rationale": pkg.rationale,
                            "extra_used": len(extra_summons),
                            "added_main": [{"code": c, "name": runtime.card_db.name_of(c)} for c in pkg.added_main],
                            "added_extra": [{"code": c, "name": runtime.card_db.name_of(c)} for c in pkg.added_extra],
                            "steps": step_texts,
                            "steps_rich": full_rich_labels or labels_log,
                            "start_hand": [{"code": c, "name": runtime.card_db.name_of(c)} for c in st.hand_codes],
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

            if dec is None or (cfg.max_depth > 0 and len(action_log) >= cfg.max_depth):
                continue

            if dec.msg_type != 11 and len(action_log) >= 8:
                tail = action_log[-8:]
                if tail[:2] * 4 == tail and labels_log[-8:-6] * 4 == labels_log[-8:]:
                    continue

            # Deduplicate stable boards without exploding on irrelevant empty MMZ slot permutations
            if dec.msg_type == 11:
                sig = (
                    state_signature(snap, dec.msg_type),
                    tuple(sorted(trace.used)) if trace else (),
                    tuple((o.get("cmd"), o.get("code"), o.get("desc"), o.get("loc")) for o in dec.options),
                )
                visits = st.seen_visits.get(sig, 0)
                if visits >= visit_cap:
                    continue
                st.seen_visits[sig] = visits + 1

            opts = dec.options
            if max_board_mode and len(opts) > 1:
                active_opts = [
                    o for o in opts
                    if not o["label"].startswith(("裡側守備蓋放", "變更表示形式", "取消選取", "取消選擇"))
                ]
                if active_opts:
                    opts = active_opts

            for opt in opts:
                st.order += 1
                next_log = action_log + [{"resp_type": opt["resp_type"], "resp": opt["resp"]}]
                opt_code = int(opt.get("code") or (opt.get("codes") or [0])[0] or 0)
                next_labels = labels_log + [{
                    "label": opt["label"],
                    "code": opt_code,
                    "codes": list(opt.get("codes") or ([opt_code] if opt_code else [])),
                }]
                act_bonus = _action_priority_bonus(opt["label"])
                if max_board_mode:
                    gy_momentum = min(len(snap.get("grave", [])), 12) * 2.5
                    extra_on_field = sum(
                        1 for c in snap.get("field", [])
                        if (cm := runtime.card_db.get(c)) and cm.is_extra
                    ) * 16.0
                    extra_momentum = len(extra_summons) * 32.0 + sum(
                        1 for s in next_labels
                        if isinstance(s, dict) and s.get("code")
                        and (cm := runtime.card_db.get(s["code"])) and cm.is_extra
                    ) * 8.0
                    depth_momentum = min(len(next_log), 64) * 3.2
                    prio = -(matched_metric * 1.0 + extra_on_field + gy_momentum + extra_momentum + depth_momentum) + act_bonus
                else:
                    goal_extra_mom = min(len(extra_summons), 3) * 10.0 + (
                        8.0 if (opt_code and (cm := runtime.card_db.get(opt_code)) and cm.is_extra) else 0.0
                    )
                    prio = len(next_log) * 0.35 + act_bonus - matched_metric * 25.0 - goal_extra_mom
                    if opt_code in cfg.goal_codes:
                        prio -= 40.0
                    elif opt_code:
                        _gtags = _open_index(runtime.card_db).tags.get(opt_code, ())
                        if _gtags & {"same_trait_ss", "any_mill", "any_revive", "give_opp"}:
                            prio -= 45.0
                if opt_code:
                    _oidx = _open_index(runtime.card_db)
                    # Novelty exploration bonus: actively try unseen/rarely-tried Extra Deck cards instead of repeating one routine
                    if opt.get("cmd") == 1 and opt.get("loc") == 64:
                        seen_ex_n = st.extra_visits[opt_code]
                        prio -= 24.0 / (1.0 + seen_ex_n)
                        st.extra_visits[opt_code] += 1
                    if opt.get("cmd") == 5 and "lock" in _oidx.tags.get(opt_code, ()):
                        prio += 8
                        # Pure rule-based lock ordering:
                        # - Whole-turn locks ("the turn you activate") cannot be bypassed by ordering -> +90.
                        # - Rest-of-turn locks ("for the rest of this turn") CAN be bypassed by ordering -> only defer (+25)
                        #   while an unsatisfied goal monster conflicts, and apply 0 penalty once goals are already on field!
                        if cfg.goal_codes:
                            lr = _oidx.lock_race.get(opt_code)
                            la = _oidx.lock_attr.get(opt_code)
                            on_field = set(snap.get("field", ()))
                            for gc in cfg.goal_codes:
                                if gc in on_field:
                                    continue
                                gm = runtime.card_db.get(gc)
                                if gm and (gm.ctype & 1):
                                    if (lr and gm.race and gm.race not in lr) or (la and gm.attribute and gm.attribute not in la):
                                        prio += 90.0 if (opt_code in _oidx.lock_whole_turn) else 25.0
                                        break
                if cfg.require_hand and (cfg.hand_codes or cfg.build_mode == "reverse") and not used_ok:
                    prio -= 55 * len(uses)
                    if opt_code in cfg.hand_codes and opt.get("loc") == 2 and opt.get("cmd") in (0, 1, 5):
                        prio -= 50
                if cfg.prefer_links:
                    prio -= (20 * len(extra_summons) if max_board_mode else 6 * min(len(extra_summons), 3))
                    if opt.get("cmd") == 1 and opt.get("loc") == 64:
                        prio -= 18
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
    if not cfg.hand_codes and not cfg.goal_codes and not cfg.main_deck:
        return {"error": "請指定牌組、起手或終場目標。", "routes": [], "nodes": 0}
    if not runtime.ready:
        return {
            "error": "尚未偵測到編譯完成的 ocgcore / CardScripts / cards.cdb。",
            "routes": [],
            "nodes": 0,
        }

    if cfg.build_mode not in ("auto", "fixed", "reverse"):
        return {"error": "不支援的構築模式", "routes": [], "nodes": 0}
    reverse = cfg.build_mode == "reverse"
    if reverse and (not cfg.goal_codes or cfg.hand_codes):
        return {"error": "逆向構築請清空起手並指定終場。", "routes": [], "nodes": 0}
    if cfg.build_mode == "fixed":
        cfg = replace(cfg, auto_bridge=False, ai_provider="", ai_api_key="", templates=False)
        stock = Counter(cfg.main_deck + cfg.extra_deck)
        if any(n > 3 for n in stock.values()):
            return {"error": "固定牌組同名卡超過三張。", "routes": [], "nodes": 0}
        for deck, extra in ((cfg.main_deck, False), (cfg.extra_deck, True)):
            for code in deck:
                card = runtime.card_db.get(code)
                if not card or bool(card.is_extra) != extra:
                    return {"error": "固定牌組含未知卡或主牌與額外位置錯誤。", "routes": [], "nodes": 0}
        if (Counter(cfg.hand_codes + cfg.init_grave) | Counter(cfg.goal_codes)) - stock:
            return {"error": "固定牌組缺少指定卡片或張數不足，未補牌。", "routes": [], "nodes": 0}
    if reverse:
        cfg = replace(cfg, auto_bridge=True, require_hand=True)

    max_board_mode = len(cfg.goal_codes) == 0
    banlist = getattr(runtime, "banlist", None) if cfg.md_banlist else None
    base_main = list(cfg.main_deck)
    base_extra = list(cfg.extra_deck)
    initial = Counter(cfg.hand_codes + cfg.init_grave)
    for code, count in (initial | Counter(cfg.goal_codes)).items():
        meta = runtime.card_db.get(code)
        if meta and meta.is_extra and code in cfg.hand_codes:
            return {"error": "額外怪獸不能放在起手：" + meta.name, "routes": [], "nodes": 0}
        limit = banlist.limit_of(code) if banlist else 3
        if count > limit:
            return {"error": f"{runtime.card_db.name_of(code)} 需要 {count} 張，允許 {limit} 張。", "routes": [], "nodes": 0}
        deck = base_extra if meta and meta.is_extra else base_main
        required = count if cfg.auto_bridge and meta else initial[code]
        deck.extend([code] * max(0, required - deck.count(code)))

    banned_warnings: List[str] = []
    if banlist:
        base_main, rm_m = banlist.filter_deck(base_main)
        base_extra, rm_e = banlist.filter_deck(base_extra)
        if cfg.build_mode == "fixed" and (rm_m or rm_e):
            return {"error": "固定牌組含禁限卡或未實裝卡，請先調整牌組。", "routes": [], "nodes": 0}
        for c in dict.fromkeys(rm_m + rm_e):
            if not banlist.is_released(c):
                banned_warnings.append(f"已排除 MD 尚未實裝卡：{runtime.card_db.name_of(c)}")
            elif banlist.limit_of(c) == 0:
                banned_warnings.append(f"已依 MD 禁卡表排除禁止卡：{runtime.card_db.name_of(c)}")

    packages: List[CandidatePackage] = []
    ai_note: Optional[str] = None
    if cfg.ai_provider and cfg.ai_api_key and not is_cancelled():
        if on_progress:
            on_progress({"nodes": 0, "routes_found": 0, "stage": "正在呼叫 AI 發想 MD 合法展開方案…"})
        ai_pkgs, ai_note = generate_ai_packages(
            runtime.card_db, banlist, base_main, base_extra,
            cfg.hand_codes, cfg.init_grave, cfg.goal_codes,
            cfg.ai_provider, cfg.ai_api_key, cfg.ai_model,
        )
        packages.extend(ai_pkgs)

    planner = None
    if len(base_main) > 60 or len(base_extra) > 15:
        return {"error": "主牌最多 60 張，額外最多 15 張。請先騰出空位。", "routes": [], "nodes": 0}
    original = CandidatePackage("原始牌組", "user_deck", base_main, base_extra, [], [])
    generated = []
    pending_plans = None
    if cfg.auto_bridge and not is_cancelled() and (len(base_main) < 60 or len(base_extra) < 15):
        if on_progress:
            on_progress({"stage": "分析缺少資源並搜尋全卡池解決手段…", "nodes": 0})
        planner = DemandPlanner(
            _open_index(runtime.card_db), banlist, base_main, base_extra,
            cfg.hand_codes, cfg.init_grave, cfg.goal_codes,
        )
        pending_plans = planner.plans(
            planner.start, cfg.init_grave, [], cfg.hand_codes, [], is_cancelled, initial=True
        )
        generated.extend(islice(pending_plans, 3))
        generated.extend(planner.propose(planner.start, cfg.init_grave, [], "全卡池跨系列候選", is_cancelled, variants=2))
        if cfg.templates and not is_cancelled():
            packages.extend(generate_graph_packages(
                runtime.card_db, _get_graph(runtime), banlist, base_main, base_extra,
                cfg.hand_codes, cfg.init_grave, cfg.goal_codes,
            ))
    packages = [original] + generated + packages

    states: List[_PackageState] = []
    tested = set()

    def enqueue(pkg, starter=None):
        if starter:
            hand_variants = [list(starter)]
        elif cfg.hand_codes:
            hand_variants = [list(cfg.hand_codes)]
        else:
            remaining = Counter(base_main) - Counter(cfg.init_grave)
            if not remaining or set(remaining).issubset(cfg.goal_codes):
                remaining = Counter(pkg.main_deck) - Counter(cfg.init_grave)
            preferred, others = [], []
            for c in remaining:
                m = runtime.card_db.get(c)
                if m and ((m.ctype & 1 and m.level <= 4) or m.ctype & 2):
                    preferred.append(c)
                else:
                    others.append(c)
            hand_variants = [[c] for c in (preferred + others)]

        for hv in hand_variants:
            key = (tuple(pkg.main_deck), tuple(pkg.extra_deck), tuple(hv))
            if key in tested:
                continue
            tested.add(key)
            st = _PackageState(
                pkg=pkg,
                hand_codes=hv,
                closest_snap={"field": [], "hand": hv, "grave": cfg.init_grave, "banish": []},
            )
            heapq.heappush(st.heap, (0.0, 0, [], []))
            states.append(st)

    reverse_sources = deque()

    def register(pkg):
        if reverse:
            reverse_sources.append((pkg, candidate_hands(pkg, cfg.init_grave, maximum=max(1, min(5, int(cfg.max_hand_size or 5))), index=(planner.i if planner is not None else None))))
        else:
            enqueue(pkg)

    for pkg in packages:
        register(pkg)

    feedback = deque()
    hand_sizes = set()
    dynamic_count = 0
    checked = set()
    peak_links = peak_extra = peak_used = 0
    best_closest = {"field": [], "hand": cfg.hand_codes, "grave": cfg.init_grave, "banish": []}
    best_metric = -1.0

    def stats():
        return {
            "probes": planner.probes if planner else 0,
            "needs": list(planner.reasons) if planner else [],
            "hand_sizes": sorted(hand_sizes),
            "max_links": max([peak_links] + [st.max_links for st in states]),
            "max_extra": max([peak_extra] + [st.max_extra for st in states]),
            "max_used": max([peak_used] + [st.max_used for st in states]),
            "tested": len(checked),
            "replanned": dynamic_count,
            "candidates": len(planner.considered) if planner else 0,
        }

    def report(data):
        if on_progress:
            on_progress(dict(data, exploration=stats()))

    routes: List[Dict[str, Any]] = []
    seen_route_keys: set = set()
    best_by_field: Dict[Tuple[int, ...], Dict[str, Any]] = {}
    total_nodes_ref = [0]
    visit_cap = max(4, min(cfg.max_routes, 12))

    round_num = 0
    while any(st.heap for st in states) or reverse_sources or pending_plans or feedback:
        if is_cancelled():
            break
        if not max_board_mode and len(routes) >= cfg.max_routes:
            break
        if cfg.max_nodes > 0 and total_nodes_ref[0] >= cfg.max_nodes:
            break
        round_num += 1
        active_count = sum(bool(st.heap) for st in states)

        # Cap concurrent active states to 16 so deep combos aren't diluted across 48 tiny slices
        if pending_plans and (round_num > 1 or not states) and active_count < 12 and len(reverse_sources) < 12:
            revised = next(pending_plans, None)
            if revised is None:
                pending_plans = None
            else:
                packages.append(revised)
                register(revised)
        if reverse_sources and active_count < 24:
            for _ in range(6):
                if not reverse_sources or is_cancelled():
                    break
                pkg, source = reverse_sources.popleft()
                starter = next(source, None)
                if starter:
                    enqueue(pkg, starter)
                    reverse_sources.append((pkg, source))
        if feedback and active_count < 16 and not is_cancelled():
            focus, grave, keep, starter, board = feedback.popleft()
            revised = next(planner.plans(focus, grave, keep, starter, board, is_cancelled), None)
            if revised is None:
                reason = "局面回饋：" + "、".join(runtime.card_db.name_of(c) for c in focus[:4])
                candidates = planner.propose(focus, grave, keep, reason, is_cancelled)
                revised = candidates[0] if candidates else None
            if revised:
                packages.append(revised)
                enqueue(revised, starter)
                dynamic_count += 1

        # Progressive deepening: quick feedback on round 1 (60), then deep dives (240 -> 600 -> 1200)
        if len(states) > 1:
            if round_num == 1:
                base_slice = 60 if cfg.hand_codes else (min(30, max(1, cfg.max_nodes // len(states))) if cfg.max_nodes else 30)
            elif round_num == 2:
                base_slice = 240
            elif round_num == 3:
                base_slice = 600
            else:
                base_slice = 1200
        else:
            base_slice = 15000 if (max_board_mode and cfg.max_nodes == 0) else 0

        for idx, st in enumerate(list(states), 1):
            if not st.heap or is_cancelled():
                continue
            if not max_board_mode and len(routes) >= cfg.max_routes:
                break
            if cfg.max_nodes > 0 and total_nodes_ref[0] >= cfg.max_nodes:
                break
            if cfg.max_nodes > 0:
                rem = cfg.max_nodes - total_nodes_ref[0]
                slice_budget = min(rem, base_slice) if base_slice > 0 else rem
            else:
                slice_budget = base_slice
            checked.add(id(st.pkg))
            hand_sizes.add(len(st.hand_codes))
            _run_package_slice(
                runtime, st, cfg, max_board_mode, slice_budget, visit_cap,
                seen_route_keys, best_by_field, routes,
                is_cancelled, report if on_progress else None, t0, total_nodes_ref, idx, len(states), round_num,
            )

            if planner and not is_cancelled():
                for (focus, grave, board), keep in reversed(st.observations.items()):
                    signature = (
                        tuple(sorted(focus)), tuple(sorted(grave)), tuple(st.hand_codes),
                        tuple(sorted(keep)), tuple(sorted(board)),
                    )
                    if signature in planner.observed:
                        continue
                    planner.observed.add(signature)
                    feedback.append((focus, grave, keep, st.hand_codes, board))
                    break
            st.observations.clear()

            peak_links = max(peak_links, st.max_links)
            peak_extra = max(peak_extra, st.max_extra)
            peak_used = max(peak_used, st.max_used)
            if st.closest_match >= best_metric:
                best_metric = st.closest_match
                best_closest = st.closest_snap
        states = [st for st in states if st.heap]

    if cfg.auto_bridge:
        for ix, route in enumerate(routes):
            if is_cancelled() or (cfg.max_nodes and total_nodes_ref[0] >= cfg.max_nodes):
                break
            cleaned, spent = compact(runtime, route, cfg.init_grave, is_cancelled)
            routes[ix] = cleaned
            total_nodes_ref[0] += spent

    if not max_board_mode:
        routes.sort(key=lambda r: (
            len(r["start_hand"]), len(r["draws"]),
            len(r["added_main"]), len(r["added_extra"]), len(r["steps"]),
        ))

    first = routes[0] if routes else {}
    detail = ""
    if not routes and cfg.require_hand and cfg.hand_codes and stats()["max_used"] < len(cfg.hand_codes):
        detail = f"未確認指定起手全部參與（最多 {stats()['max_used']}/{len(cfg.hand_codes)} 張）。"
    budget_hit = bool(
        cfg.max_nodes and total_nodes_ref[0] >= cfg.max_nodes
        and (any(st.heap for st in states) or pending_plans or feedback or reverse_sources)
    )
    stop_reason = (
        "cancelled" if is_cancelled() else
        "routes" if not max_board_mode and len(routes) >= cfg.max_routes else
        "budget" if budget_hit else "frontier"
    )
    if cfg.auto_bridge and len(base_main) == 60:
        banned_warnings.append("主牌已滿，未替換指定卡片。")
    if cfg.auto_bridge and len(base_extra) == 15:
        banned_warnings.append("額外牌組已滿，未替換指定卡片。可移除部分卡片再探索。")

    return {
        "exploration": stats(),
        "cancelled": is_cancelled(),
        "budget_hit": stop_reason == "budget",
        "stop_reason": stop_reason,
        "mode": "max_endboard" if max_board_mode else "target_goal",
        "routes": routes,
        "nodes": total_nodes_ref[0],
        "ms": int((time.time() - t0) * 1000),
        "packages_tested": [
            {"name": p.name, "strategy": p.strategy, "rationale": p.rationale, "added_count": len(p.added_main) + len(p.added_extra)}
            for p in packages if id(p) in checked
        ],
        "auto_added": {
            "main": first.get("added_main", []),
            "extra": first.get("added_extra", []),
        },
        "warnings": banned_warnings + ([ai_note] if ai_note else []),
        "closest": {
            k: [{"code": c, "name": runtime.card_db.name_of(c)} for c in v]
            for k, v in best_closest.items()
        },
        "error": None if routes else detail + f"本次搜尋 {len(checked)} 套牌組、{total_nodes_ref[0]} 個狀態，尚未找到符合條件的路線。搜尋範圍有限，可調整條件或增加上限。",
    }
