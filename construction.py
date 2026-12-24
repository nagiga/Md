"""
construction.py — Closed-Loop Demand Construction & Backward-Chaining Resource Planner.
Implements the demand-driven loop:
  Fixed Starting Hand -> Explore Legal Lines -> Goal Reached?
    - Yes -> Record & Compact/Optimize Route (verified via fresh ocgcore replay)
    - No  -> Analyze Missing Resources -> Search Full MD Card Pool ->
             Can we legally acquire the card?
               - Yes -> Add to Main/Extra -> Re-verify from original starting hand
               - No  -> Backward-chain acquisition bridge (up to 3 hops) -> Full-pool search
"""
from __future__ import annotations

from collections import Counter, deque
from itertools import chain, combinations, islice
import re

from discovery import CandidatePackage, OpenPlanner
from ocg_bridge import CardDB

LINK, XYZ, SYNCHRO, TUNER = 0x4000000, 0x800000, 0x2000, 0x1000
MAX_BACKWARD_HOPS = 3


def candidate_hands(package, grave, mandatory=(), maximum=5, index=None):
    """Enumerate opening hands, prioritizing 1-card starters when maximum<=2 or multi-copy+bridge combos otherwise."""
    remaining = Counter(package.main_deck) - Counter(grave)
    fixed = Counter(mandatory)
    if fixed - remaining:
        return
    # Sort distinct candidates so true starters (search/extend/mill, non-brick) come first when enumerating 1-2 card hands
    if index is not None and maximum <= 2:
        def _starter_key(code):
            tags = index.tags.get(code, set())
            m = index.db.get(code)
            is_pend_only = bool(m and (m.ctype & 0x1000000) and not (tags & {"search", "extend", "mill"}))
            has_starter = bool(tags & {"search", "extend", "mill"})
            has_both = bool(("search" in tags) and ("extend" in tags or "mill" in tags))
            score = (0 if has_both else 1 if has_starter else 2) + (2 if is_pend_only else 0)
            return (score, -len(index.targets.get(code, ())), code)
        ordered_codes = sorted((remaining - fixed).keys(), key=_starter_key)
        pool = []
        for c in ordered_codes:
            pool.extend([c] * (remaining - fixed)[c])
    else:
        pool = list((remaining - fixed).elements())
    yielded = set()
    # Yield a compact multi-copy + added-bridge hand early (up to `maximum` cards) when hand size allows (>= 3)
    if not mandatory and maximum >= 3 and len(pool) <= 60:
        multi = [c for c, cnt in remaining.items() if cnt >= 2]
        bridges = [c for c in dict.fromkeys(package.added_main) if remaining[c] >= 1 and c not in multi]
        if multi and bridges:
            for mc in multi[:2]:
                need_m = min(remaining[mc], 3)
                rem_slots = max(0, maximum - need_m)
                if rem_slots > 0 and len(bridges) >= min(2, rem_slots):
                    cand = [mc] * need_m + bridges[:rem_slots]
                    key = tuple(sorted(cand))
                    if key not in yielded and not (Counter(cand) - remaining):
                        yielded.add(key)
                        yield cand
    for n in range(max(0, 1 - len(mandatory)), maximum - len(mandatory) + 1):
        for indices in combinations(range(len(pool)), n):
            if any(i and pool[i - 1] == pool[i] and i - 1 not in indices for i in indices):
                continue
            cand = list(mandatory) + [pool[i] for i in indices]
            key = tuple(sorted(cand))
            if key not in yielded:
                yielded.add(key)
                yield cand


class DemandPlanner(OpenPlanner):
    def __init__(self, index, banlist, main, extra, hand, grave, goals):
        super().__init__(index, banlist, main, extra, hand, grave, goals)
        self.initial_grave = Counter(grave)
        self.reasons = []
        self.probes = 0
        self.last_rank = None
        self.seen.add((tuple(sorted(main)), tuple(sorted(extra))))

    def rank(self, focus, grave, cancelled):
        key = (frozenset(focus), bool(grave))
        if self.last_rank is None or self.last_rank[0] != key:
            self.last_rank = key, super().rank(focus, grave, cancelled)
        return self.last_rank[1]

    def legal(self, c):
        return c in self.i.tags and (not self.ban or self.ban.is_legal(c))

    def cap(self, code):
        return min(3, self.ban.limit_of(code)) if self.ban else 3

    def references(self, code, text):
        for match in self.i._quotes.finditer(text):
            term = CardDB._norm(match.group(1))
            named = self.i.by_name.get(term)
            group = named or {
                c for c in self.i.targets.get(code, ())
                if term in CardDB._norm(self.i.db.get(c).name_en or self.i.db.get(c).name)
            }
            prefix = text[:match.start()]
            count = re.search(r'([123])\s*(?:copies of\s*)?$', prefix, re.I)
            yield sorted(c for c in group if self.legal(c)), int(count[1]) if count else 1

    def plans(self, focus, grave, keep, hand, field, cancelled, initial=False):
        """Yield demand-driven decks with explicit reachability check & backward-chaining."""
        db = self.i.db
        scores = self.rank(focus, grave, cancelled)
        if cancelled():
            return
        ordered = [c for _, c in sorted(scores, key=lambda pair: (-pair[0], pair[1]))]
        priority = {c: i for i, c in enumerate(ordered)}

        def order(c):
            return (0 if c in focus else 1, priority.get(c, len(ordered)), c)

        monsters = [
            c for c in dict.fromkeys(list(focus) + ordered)
            if self.legal(c) and db.get(c).ctype & 1
        ]
        known = set(monsters)
        monsters.extend(
            c for c in self.i.cards
            if c not in known and db.get(c).ctype & 1 and self.legal(c)
        )
        extra = [c for c in ordered if db.get(c).is_extra] if len(self.extra) < 15 else []
        targets = list(dict.fromkeys(self.goals + [c for c in self.extra if c not in field] + extra))
        if not targets:
            targets = [None]
        if not initial:
            targets = targets[:1] + extra[:3]
        if not extra and len(targets) == 1:
            targets *= 3

        base = Counter(self.main + self.extra)
        occupied = Counter(hand) + self.initial_grave
        observed = Counter(keep)

        for variant, target in enumerate(targets):
            if cancelled():
                return
            self.probes += 1
            wanted = base | observed
            room = [60 - len(self.main), 15 - len(self.extra)]
            for x, n in (wanted - base).items():
                room[int(bool(db.get(x).is_extra))] -= n
            if min(room) < 0 or not any(room):
                return

            reasons_by_code = {}
            visiting = set()
            hop_of = {}
            # Cards already legally reachable in this hypothesis (hand, field, grave, or reached via an added bridge)
            reachable = set(hand) | set(field) | set(grave) | (set(focus) - set(self.goals))
            pending = deque()

            def require(c, number, why, hop=0) -> int:
                """Adds up to `number` copies of `c` into `wanted`. Returns actual copies added."""
                if not self.legal(c):
                    return 0
                zone = int(bool(db.get(c).is_extra))
                amount = min(self.cap(c), number, wanted[c] + room[zone])
                added = max(0, amount - wanted[c])
                if added > 0:
                    room[zone] -= added
                    wanted[c] = amount
                    reasons_by_code[c] = (why, amount)
                if c not in visiting and (c in self.base or wanted[c]):
                    visiting.add(c)
                    hop_of[c] = hop
                    pending.append(c)
                return added

            def pick(options, count, why, reserve=False, hop=0) -> list[int]:
                """Selects up to `count` distinct/legal cards; only decrements `count` when a card actually satisfies demand."""
                picked = []
                if count <= 0:
                    return picked

                def distinct():
                    seen_opt = set()
                    for c in options:
                        if c not in seen_opt and self.legal(c) and (wanted[c] or room[int(bool(db.get(c).is_extra))]):
                            seen_opt.add(c)
                            yield c

                pool = list(islice(distinct(), variant + count + len(occupied) + 4))
                if not pool:
                    return picked
                offset = variant % len(pool)
                pool = pool[offset:] + pool[:offset]
                chosen = Counter()
                for _ in range(3):
                    progress = False
                    for c in pool:
                        start = occupied[c] if reserve else 0
                        if start + chosen[c] >= self.cap(c):
                            continue
                        zone = int(bool(db.get(c).is_extra))
                        needed_qty = start + chosen[c] + 1
                        already_has = wanted[c] >= needed_qty
                        if not already_has and room[zone] <= 0:
                            continue
                        chosen[c] += 1
                        added = require(c, needed_qty, why, hop=hop)
                        if added > 0 or (already_has and not reserve):
                            picked.append(c)
                            count -= 1
                            progress = True
                            if not count:
                                return picked
                    if not progress:
                        break
                return picked

            def can_legally_acquire(c) -> bool:
                """Checks if Main Deck card `c` is already in reachable zones or directly reachable from current reachable cards."""
                if c in reachable:
                    return True
                srcs = self.i.sources.get(c, ())
                if any(s in reachable for s in srcs):
                    return True
                # Same-setcode searcher/extender already reachable
                cm = db.get(c)
                if cm and cm.setcode:
                    for s in reachable:
                        sm = db.get(s)
                        if sm and sm.setcode and (sm.setcode & 0xFFFF) == (cm.setcode & 0xFFFF):
                            if self.i.tags.get(s, set()) & {"search", "extend", "mill", "revive"}:
                                return True
                return False

            # Graveyard trigger reuse
            if grave and any("trigger" in self.i.tags.get(x, ()) for x in grave):
                pick((x for x in ordered if "revive" in self.i.tags[x]), 1, "墓地再利用")

            for code in list(focus) + list(keep) + self.goals:
                qty = self.goal_counts.get(code, 1) if code in self.goals else 1
                require(code, qty, "保留路徑", hop=0)
            if target:
                require(target, 1, "候選召喚", hop=0)

            while pending and any(room):
                if cancelled():
                    return
                c = pending.popleft()
                cur_hop = hop_of.get(c, 0)
                m, tags = db.get(c), self.i.tags[c]
                desc = m.desc or ""
                material = desc.split("\n", 1)[0].split(".", 1)[0] if m.is_extra else ""

                # 1. Explicit named materials on Extra Deck monsters
                if material and ("monster" in material.lower() or "+" in material or "怪獸" in material):
                    for group, n in self.references(c, material):
                        pick(sorted(group, key=order), n, "指定素材", hop=cur_hop + 1)

                # 2. Deck targets referenced in card text (search/summon/mill from Deck)
                for clause in re.split(r"[.。\n]", desc):
                    if not re.search(r'\bdeck\b|牌組|卡組|卡组|デッキ', clause, re.I):
                        continue
                    if re.search(r"shuffle .* into (?:the |your )?deck", clause, re.I):
                        continue
                    for group, n in self.references(c, clause):
                        if re.search(r'\bexcept\b|以外', clause, re.I):
                            group = [x for x in group if x != c]
                        def _action_key(x):
                            t = self.i.tags.get(x, ())
                            act_tier = (
                                0 if ("fusion" in t or "ritual" in t)
                                else 1 if ("extend" in t or "search" in t)
                                else 2 if ("mill" in t or "revive" in t)
                                else 3
                            )
                            return (act_tier, order(x))
                        qty = max(n, 2) if (len(group) >= 3 and room[0] >= 4) else n
                        added_targets = pick(sorted(group, key=_action_key), qty, "牌組內保留", reserve=True, hop=cur_hop + 1)
                        reachable.update(added_targets)

                # 3. GY trigger / revive dependency
                if "trigger" in tags and c not in grave and c not in hand:
                    outlets = [x for x in ordered if "mill" in self.i.tags[x] and x != c]
                    pick(sorted(outlets, key=lambda x: c not in self.i.targets.get(x, ())), 1, "送墓手段", hop=cur_hop + 1)
                if "revive" in tags and not grave and c in focus:
                    pick((x for x in ordered if "mill" in self.i.tags[x] and x != c), 1, "準備墓地", hop=cur_hop + 1)

                # 4. Flowchart core: 能否合法取得該卡 -> 可以 (direct) / 不行 (反推取得手段 up to MAX_BACKWARD_HOPS)
                if not m.is_extra and c not in hand and c not in field:
                    if can_legally_acquire(c):
                        reachable.add(c)
                    elif cur_hop < MAX_BACKWARD_HOPS:
                        # 反推取得手段: find full-pool bridge that can search, mill, extend, or revive `c`
                        direct_bridges = [
                            x for x in self.i.sources.get(c, ())
                            if x != c and self.i.tags[x] & {"mill", "extend", "search", "revive"}
                        ]
                        # Also consider Extra Deck searchers/millers/extenders matching current board/hand
                        if not direct_bridges:
                            direct_bridges = [
                                x for x in ordered[:80]
                                if x != c and self.i.tags[x] & {"search", "mill", "extend", "revive"}
                                and (c in self.i.targets.get(x, ()) or (m.setcode and db.get(x).setcode and (m.setcode & 0xFFFF) == (db.get(x).setcode & 0xFFFF)))
                            ]
                        # For Main Deck goal monsters that can be Special Summoned:
                        # Path 0: Generic Pendulum Scale Pair (for any Level 2-11 monster, ideal for multi-copy goals like x2/x3!)
                        if (
                            c in self.goals
                            and (m.ctype & 1)
                            and 2 <= m.level <= 11
                            and not re.search(r"cannot be special summoned", desc, re.I)
                            and (self.goal_counts.get(c, 1) >= 2 or (variant % 4 == 0 and not direct_bridges))
                        ):
                            def _clean_scale(code):
                                cm = db.get(code)
                                if not cm or not (cm.ctype & 0x1000000) or cm.is_extra:
                                    return False
                                if "lock" in self.i.tags.get(code, ()) or not self.legal(code):
                                    return False
                                ptext = re.split(r"---+|\[\s*Monster Effect\s*\]", cm.desc or "", maxsplit=1)[0]
                                if re.search(
                                    r"cannot\s+pendulum\s+summon|scale\s+becomes|cannot\s+activate|不能靈擺召喚|不能灵摆召唤|刻度變成|刻度变成",
                                    ptext,
                                    re.I,
                                ):
                                    return False
                                return True

                            low_scales = [
                                x for x in self.i.cards
                                if _clean_scale(x) and 0 < db.get(x).lscale < m.level
                            ]
                            high_scales = [
                                x for x in self.i.cards
                                if _clean_scale(x) and db.get(x).lscale > m.level
                            ]
                            if low_scales and high_scales:
                                low_scales.sort(key=lambda x: (0 if self.i.tags.get(x, set()) & {"search", "extend"} else 1, db.get(x).lscale, x))
                                high_scales.sort(key=lambda x: (0 if self.i.tags.get(x, set()) & {"search", "extend"} else 1, -db.get(x).lscale, x))
                                lp = pick(low_scales, 1, "反推靈擺低刻度", hop=cur_hop + 1)
                                hp = pick(high_scales, 1, "反推靈擺高刻度", hop=cur_hop + 1)
                                if lp and hp:
                                    reachable.add(c)
                        # Path 0b: Generic Race / Tuner support when goal has no archetype setcode
                        if c in self.goals and (m.ctype & 1) and not m.setcode and not direct_bridges:
                            race_name = ""
                            if m.race:
                                for ri, rn in enumerate(self.i._races):
                                    if m.race == (1 << ri):
                                        race_name = rn
                                        break
                            trait_sup = [
                                x for x in self.i.cards
                                if x != c and self.legal(x)
                                and (self.i.tags.get(x, set()) & {"extend", "revive", "search"})
                                and (
                                    (race_name and race_name in (db.get(x).desc or "").lower())
                                    or ((m.ctype & TUNER) and "tuner" in (db.get(x).desc or "").lower())
                                )
                            ]
                            if trait_sup:
                                trait_sup.sort(key=order)
                                pick(trait_sup, 1, "反推種族/協調支援", hop=cur_hop + 1)
                        # Path 1: Generic Extra Deck same-Type/Attribute Deck Special Summoners (e.g. Mannequin Cat, Summon Sorceress) + give_opp
                        if c in self.goals and (m.ctype & 1) and not re.search(r"cannot be special summoned", desc, re.I):
                            trait_ss = [
                                x for x in self.i.cards
                                if db.get(x).is_extra and "same_trait_ss" in self.i.tags.get(x, ()) and self.legal(x)
                            ]
                            if trait_ss and (variant % 3 == 0):
                                trait_ss.sort(key=order)
                                chosen_ts = pick(trait_ss, 2, "反推同屬性/種族牌組特召", hop=cur_hop + 1)
                                if chosen_ts:
                                    reachable.add(c)
                                    # If the chosen bridge triggers on opponent's field summon, also include a give_opp bridge
                                    need_give = any(
                                        "opponent's field" in (db.get(ts).desc or "").lower()
                                        and "give_opp" not in self.i.tags.get(ts, ())
                                        for ts in chosen_ts
                                    )
                                    if need_give:
                                        givers = [
                                            x for x in self.i.cards
                                            if x not in chosen_ts and "give_opp" in self.i.tags.get(x, ()) and self.legal(x)
                                            and (db.get(x).is_extra or db.get(x).attribute == m.attribute or db.get(x).race == m.race)
                                        ]
                                        if givers:
                                            givers.sort(key=order)
                                            pick(givers, 1, "反推給對手場上觸發", hop=cur_hop + 1)
                        # Path 2: Generic Extra Deck Mill + Revive bridges (scales up to goal_counts[c] distinct bridges!)
                        if c in self.goals and (m.ctype & 1) and not re.search(r"cannot be special summoned", desc, re.I):
                            need_copies = min(3, max(1, self.goal_counts.get(c, 1)))
                            lv_pat = re.compile(rf"send\s+1\s+level\s+{m.level}\s+monster\s+from\s+your\s+deck\s+to\s+the\s+gy", re.I) if m.level else None
                            race_name_p2 = ""
                            if m.race:
                                for ri, rn in enumerate(self.i._races):
                                    if m.race == (1 << ri):
                                        race_name_p2 = rn
                                        break
                            extra_millers = [
                                x for x in self.i.cards
                                if db.get(x).is_extra and self.legal(x)
                                and (
                                    "any_mill" in self.i.tags.get(x, ())
                                    or (lv_pat is not None and lv_pat.search(db.get(x).desc or ""))
                                )
                            ]
                            extra_revivers = [
                                x for x in self.i.cards
                                if db.get(x).is_extra and self.legal(x)
                                and (
                                    "any_revive" in self.i.tags.get(x, ())
                                    or (race_name_p2 and re.search(rf"special\s+summon\s+1\s+{race_name_p2}\s+monster.*from\s+your.*gy", db.get(x).desc or "", re.I))
                                )
                            ]
                            if extra_millers and extra_revivers:
                                extra_millers.sort(key=order)
                                extra_revivers.sort(key=order)
                                pick(extra_millers, need_copies, "反推通用堆墓", hop=cur_hop + 1)
                                pick(extra_revivers, need_copies, "反推通用復活", hop=cur_hop + 1)
                                reachable.add(c)
                if not m.is_extra:
                    continue

                # 5. Extra Deck material deficit analysis
                levels, races, attrs, generic = self.i.material[c]
                amount = re.match(r'\s*(\d+)', material)
                minimum = min(int(amount[1]), 6) if amount else 2
                if m.ctype & XYZ:
                    levels = levels or {m.level}

                def matches(x):
                    mat = db.get(x)
                    return (
                        x != c
                        and (not levels or (mat.level in levels and not mat.ctype & (LINK | XYZ)))
                        and (not races or mat.race in races)
                        and (not attrs or mat.attribute in attrs)
                    )

                board = [x for x in field if self.legal(x) and matches(x)]
                deficit = max(0, minimum - len(board))
                if not deficit:
                    continue

                if m.ctype & SYNCHRO:
                    tuners = [x for x in monsters if db.get(x).ctype & TUNER]
                    others = {}
                    for x in monsters:
                        card = db.get(x)
                        if not card.ctype & (LINK | XYZ | TUNER) and x != c:
                            others.setdefault(card.level, []).append(x)
                    pairs = [
                        (x, others[m.level - db.get(x).level])
                        for x in tuners
                        if m.level - db.get(x).level in others
                    ]
                    if pairs:
                        # Prefer pairs where tuner or body is already reachable/in focus
                        pairs.sort(key=lambda pair: (0 if pair[0] in reachable else 1, order(pair[0])))
                        tuner, bodies = pairs[variant % min(len(pairs), 6)]
                        require(tuner, 1, "同步協調", hop=cur_hop + 1)
                        pick(bodies, 1, "同步等級差", hop=cur_hop + 1)
                elif levels or races or attrs or generic or m.ctype & LINK:
                    def pool():
                        for x in monsters:
                            if x in board or x in self.goals or not matches(x):
                                continue
                            if levels or races or attrs or x in hand or not db.get(x).is_extra:
                                yield x

                    actionable = (
                        x for x in pool()
                        if x in reachable or x in self.i.targets.get(c, ())
                        or self.i.tags[x] & {"extend", "revive", "trigger"}
                    )
                    pick(chain(actionable, pool()), deficit, f"素材缺口 {deficit}", hop=cur_hop + 1)
                    if m.ctype & LINK and m.level > minimum:
                        links = [
                            x for x in extra
                            if x != c and matches(x) and db.get(x).ctype & LINK
                            and 1 < db.get(x).level <= m.level - minimum + 1
                        ]
                        if links:
                            pick(links, 1, "補足連結值", hop=cur_hop + 1)

                if sum(wanted.values()) >= 75:
                    break

            # 6. Fill remaining Extra Deck slots up to 15 with a summonable 3-tier ladder (踏板 + 中繼 + 終端)
            if room[1] > 0:
                deck_monsters = [db.get(x) for x in wanted if db.get(x) and (db.get(x).ctype & 1)]
                deck_races = {dm.race for dm in deck_monsters if dm.race}
                deck_attrs = {dm.attribute for dm in deck_monsters if dm.attribute}
                deck_levels = Counter(dm.level for dm in deck_monsters if not (dm.ctype & (LINK | XYZ)) and dm.level)
                tuner_levels = {dm.level for dm in deck_monsters if (dm.ctype & TUNER) and dm.level}
                non_tuner_levels = {dm.level for dm in deck_monsters if not (dm.ctype & (LINK | XYZ | TUNER)) and dm.level}
                has_tuner = bool(tuner_levels)
                has_fusion = any("fusion" in self.i.tags.get(x, ()) for x in wanted)
                deck_setcodes = set()
                for x in wanted:
                    xm = db.get(x)
                    if xm and xm.setcode:
                        sc = xm.setcode
                        while sc:
                            part = sc & 0xFFFF
                            if part:
                                deck_setcodes.add(part)
                            sc >>= 16

                def _summonable_extra(ec: int) -> bool:
                    em = db.get(ec)
                    if not em or not em.is_extra or wanted[ec] or not self.legal(ec):
                        return False
                    levels, races, attrs, generic = self.i.material.get(ec, (set(), set(), set(), False))
                    race_ok = (not races) or bool(races & deck_races)
                    attr_ok = (not attrs) or bool(attrs & deck_attrs)
                    same_set = False
                    if em.setcode:
                        sc = em.setcode
                        while sc:
                            if (sc & 0xFFFF) in deck_setcodes:
                                same_set = True
                                break
                            sc >>= 16
                    if em.ctype & 0x40:  # Fusion
                        if not has_fusion:
                            return False
                        return same_set or (race_ok and attr_ok and (bool(races or attrs) or generic))
                    if em.ctype & SYNCHRO:
                        if not has_tuner or not race_ok or not attr_ok:
                            return False
                        return any(tl + nl == em.level for tl in tuner_levels for nl in non_tuner_levels) or any(
                            tl < em.level for tl in tuner_levels
                        )
                    if em.ctype & XYZ:
                        return (em.level in deck_levels) and race_ok and attr_ok
                    if em.ctype & LINK:
                        return (race_ok and attr_ok) and (generic or bool(races or attrs) or same_set)
                    return False

                # Re-score summonable Extra Deck candidates against ALL current deck_monsters
                # (including newly added Extra Deck monsters that change Race/Attribute, e.g., Cyberse -> Fiend!)
                scored_sp = []
                seen_sp = set()
                for ec in chain(extra, self.i.cards):
                    if ec in seen_sp or not _summonable_extra(ec):
                        continue
                    seen_sp.add(ec)
                    em = db.get(ec)
                    et = self.i.tags.get(ec, ())
                    m_sc = max(
                        (self.i.material_score(em, dm, has_tuner=has_tuner, has_fusion=has_fusion) for dm in deck_monsters),
                        default=0,
                    )
                    act_sc = (
                        (26 if has_fusion else 4) * ("fusion" in et)
                        + 24 * ("disrupt" in et)
                        + 20 * ("extend" in et)
                        + 18 * ("search" in et)
                        + 16 * ("revive" in et)
                        + 12 * ("mill" in et)
                    )
                    # Reward cross-archetype Extra bridges that unlock a new engine from current Extra/Main monsters
                    base_prio = max(0, 60 - priority.get(ec, 60)) if ec in priority else 0
                    scored_sp.append((m_sc + act_sc + base_prio, ec))
                scored_sp.sort(key=lambda pair: (-pair[0], pair[1]))
                summonable_pool = [ec for _, ec in scored_sp[:48]]

                tier1_step = []   # 踏板: Link-1/2, low-Lv Synchro, Xyz/Fusion extenders
                tier2_mid = []    # 中繼: Link-2/3, mid-Lv Synchro, Xyz/Fusion climbers
                tier3_boss = []   # 終端: Link-3/4, high-Lv Synchro, Boss Fusion/Xyz
                for ec in summonable_pool:
                    em = db.get(ec)
                    et = self.i.tags.get(ec, ())
                    is_ext = bool(et & {"extend", "search", "mill", "revive", "fusion"})
                    if (em.ctype & LINK and em.level <= 2) or (em.ctype & SYNCHRO and em.level <= 6) or (is_ext and not (em.ctype & LINK and em.level >= 4)):
                        tier1_step.append(ec)
                    elif (em.ctype & LINK and em.level == 3) or (em.ctype & SYNCHRO and em.level <= 8) or (em.ctype & (XYZ | 0x40) and em.attack < 2800):
                        tier2_mid.append(ec)
                    else:
                        tier3_boss.append(ec)

                def _fill_distinct_extra(pool_list, limit_cnt, why_label, allow_repeat_non_hopt=False):
                    if limit_cnt <= 0 or not pool_list:
                        return
                    off = variant % len(pool_list)
                    rotated = pool_list[off:] + pool_list[:off]
                    added_n = 0
                    # Pass 1: 1 copy per distinct Extra Deck monster
                    for ec in rotated:
                        if added_n >= limit_cnt or room[1] <= 0:
                            break
                        if wanted[ec] > 0:
                            continue
                        if require(ec, 1, why_label, hop=1) > 0:
                            added_n += 1
                    # Pass 2: Non-HOPT stepping-stones/extenders can legally be repeated (up to 2 copies)
                    if allow_repeat_non_hopt and added_n < limit_cnt and room[1] > 0:
                        for ec in rotated:
                            if added_n >= limit_cnt or room[1] <= 0:
                                break
                            if "hopt" in self.i.tags.get(ec, ()):
                                continue
                            if wanted[ec] < min(2, self.cap(ec)):
                                if require(ec, wanted[ec] + 1, why_label + "(無卡名一回合一次複數)", hop=1) > 0:
                                    added_n += 1

                boss_reserve = min(4, max(2, room[1] // 3)) if tier3_boss else 0
                if room[1] > boss_reserve and tier1_step:
                    _fill_distinct_extra(tier1_step, min(5, room[1] - boss_reserve), "額外踏板", allow_repeat_non_hopt=True)
                if room[1] > boss_reserve and tier2_mid:
                    _fill_distinct_extra(tier2_mid, min(4, room[1] - boss_reserve), "額外中繼", allow_repeat_non_hopt=True)
                if room[1] > 0 and tier3_boss:
                    _fill_distinct_extra(tier3_boss, room[1], "額外終端")
                if room[1] > 0 and summonable_pool:
                    _fill_distinct_extra(summonable_pool, room[1], "額外候補")

                # 6b. 1-hop Deck-target ammo resolution for newly added cross-archetype Extra bridges
                # (e.g. a newly added Fiend/Warrior/Spellcaster Link-1/2 pulls its own searchable/summonable Deck targets)
                new_extra_bridges = [
                    ec for ec in wanted
                    if db.get(ec) and db.get(ec).is_extra and ec not in visiting
                    and (self.i.tags.get(ec, set()) & {"extend", "search", "mill", "revive", "fusion"})
                ]
                for ec in new_extra_bridges[:5]:
                    if room[0] <= 0:
                        break
                    edesc = db.get(ec).desc or ""
                    for clause in re.split(r"[.。\n]", edesc):
                        if not re.search(r'\bdeck\b|牌組|卡組|卡组|デッキ', clause, re.I):
                            continue
                        if re.search(r"shuffle .* into (?:the |your )?deck", clause, re.I):
                            continue
                        for group, n in self.references(ec, clause):
                            group = [x for x in group if x != ec and not db.get(x).is_extra]
                            if not group:
                                continue
                            def _b_key(x):
                                t = self.i.tags.get(x, ())
                                return (0 if (t & {"extend", "search", "fusion", "revive"}) else 1, order(x))
                            pick(sorted(group, key=_b_key), min(max(n, 1), 2), "跨軸額外彈藥", reserve=True, hop=2)
                            if room[0] <= 0:
                                break

            main, ex = self.main.copy(), self.extra.copy()
            for code in (wanted - base).elements():
                deck = ex if db.get(code).is_extra else main
                if len(deck) < (15 if deck is ex else 60):
                    deck.append(code)
            key = tuple(sorted(main)), tuple(sorted(ex))
            if key in self.seen:
                continue
            self.seen.add(key)
            self.generations += 1
            reasons = [
                f"{why} → {db.name_of(code)} ×{num}"
                for code, (why, num) in reasons_by_code.items()
                if code in main[len(self.main):] or code in ex[len(self.extra):]
            ]
            why = "；".join(reasons[:6])
            if not initial:
                why = "局面回饋 · " + why
            self.reasons = reasons[:6]
            yield CandidatePackage(
                f"需求構築 {self.generations}",
                "demand",
                main,
                ex,
                main[len(self.main):],
                ex[len(self.extra):],
                why,
            )


def replay_reduced(runtime, route, grave, main, extra, cancelled):
    """Reject a cut unless a fresh session reproduces the entire visible line."""
    hand = [x["code"] for x in route["start_hand"]]
    session = runtime.create_session(main, extra, hand, grave)
    expected = route["steps_rich"]

    def key(item):
        return (item["label"], tuple(item.get("codes") or ([item["code"]] if item.get("code") else [])))

    try:
        pos = 0
        while not cancelled():
            dec = session.step_until_decision()
            if getattr(session, "incomplete", False):
                return False
            for auto in getattr(session, "auto_steps", ()):
                if pos >= len(expected) or key(expected[pos]) != key(auto):
                    return False
                pos += 1
            if pos == len(expected):
                if dec is not None and dec.msg_type != 11:
                    return False
                snap = session.snapshot()
                trace = getattr(session, "trace", None)
                if trace and (
                    list(getattr(trace, "draws", ())) != route["draws"]
                    or [(u["code"], u["action"]) for u in trace.used.values()]
                    != [(u["code"], u["action"]) for u in route["hand_usage"]]
                    or [runtime.card_db.name_of(c) for c in trace.links] != route["link_path"]
                ):
                    return False
                return all(
                    snap[zone] == [c["code"] for c in route["final_" + zone]]
                    for zone in ("field", "hand", "grave", "banish")
                )
            if not dec:
                return False
            match = next((o for o in dec.options if key(o) == key(expected[pos])), None)
            if match is None:
                return False
            pos += 1
            if getattr(session, "trace", None):
                session.trace.step = pos
            session.send_response(match)
        return False
    finally:
        session.close()


def compact(runtime, route, grave, cancelled):
    """Compacts unused supplements while preserving draws and falling back to half-batch cuts."""
    keep = set(route.get("draws") or ())
    for step in route["steps_rich"]:
        keep.update(step.get("codes") or ())
        if step.get("code"):
            keep.add(step.get("code"))
    for zone in ("start_hand", "final_hand", "final_field", "final_grave", "final_banish"):
        keep.update(c["code"] for c in route[zone])

    # Verify suffix alignment first
    prefixes = {}
    supplements = {}
    for zone in ("main", "extra"):
        original = route["deck"][zone]
        supps = route["added_" + zone]
        prefix = len(original) - len(supps)
        if original[prefix:] != [c["code"] for c in supps]:
            return route, 0
        prefixes[zone] = original[:prefix]
        supplements[zone] = supps

    def try_cut(drop_main_idx: set[int], drop_extra_idx: set[int]) -> tuple[dict | None, int]:
        added_m = [c for i, c in enumerate(supplements["main"]) if i not in drop_main_idx]
        added_e = [c for i, c in enumerate(supplements["extra"]) if i not in drop_extra_idx]
        new_main = prefixes["main"] + [c["code"] for c in added_m]
        new_extra = prefixes["extra"] + [c["code"] for c in added_e]
        if new_main == route["deck"]["main"] and new_extra == route["deck"]["extra"]:
            return None, 0
        if replay_reduced(runtime, route, grave, new_main, new_extra, cancelled):
            removed = len(drop_main_idx) + len(drop_extra_idx)
            return dict(
                route,
                deck={"main": new_main, "extra": new_extra},
                added_main=added_m,
                added_extra=added_e,
                reduced=removed,
            ), 1
        return None, 1

    cand_m = [i for i, c in enumerate(supplements["main"]) if c["code"] not in keep]
    cand_e = [i for i, c in enumerate(supplements["extra"]) if c["code"] not in keep]
    if not cand_m and not cand_e or cancelled():
        return route, 0

    spent = 0
    # 1. Try full removal of all unused supplements first
    res, s = try_cut(set(cand_m), set(cand_e))
    spent += s
    if res is not None:
        return res, spent

    # 2. Fallback: keep Main Deck order intact (often draw/excavate-sensitive) and trim unused Extra first
    if cand_e and not cancelled():
        res_e, s = try_cut(set(), set(cand_e))
        spent += s
        if res_e is not None:
            # Also try trimming the trailing half of unused Main Deck supplements
            if len(cand_m) >= 2 and not cancelled():
                half_m = set(cand_m[len(cand_m) // 2:])
                res_both, s2 = try_cut(half_m, set(cand_e))
                spent += s2
                if res_both is not None:
                    return res_both, spent
            return res_e, spent

    # 3. Fallback: trim trailing half of unused Main Deck supplements
    if len(cand_m) >= 2 and not cancelled():
        res_m, s = try_cut(set(cand_m[len(cand_m) // 2:]), set())
        spent += s
        if res_m is not None:
            return res_m, spent

    return route, spent
