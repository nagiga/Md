"""Build resource hypotheses. Only the solver may accept a successful line."""
from collections import Counter, deque
from itertools import combinations, chain, islice
import re

from discovery import CandidatePackage, OpenPlanner
from ocg_bridge import CardDB

LINK, XYZ, SYNCHRO, TUNER = 0x4000000, 0x800000, 0x2000, 0x1000


def candidate_hands(package, grave, mandatory=(), maximum=5):
    """Enumerate by increasing hand size, respecting multiplicity and occupied zones."""
    remaining = Counter(package.main_deck) - Counter(grave)
    fixed = Counter(mandatory)
    if fixed - remaining:
        return
    pool = list((remaining - fixed).elements())
    for n in range(max(0, 1-len(mandatory)), maximum-len(mandatory)+1):
        # Avoid storing all k-subsets or replaying equivalent copies.
        for indices in combinations(range(len(pool)), n):
            if any(i and pool[i-1] == pool[i] and i-1 not in indices for i in indices):
                continue
            yield list(mandatory) + [pool[i] for i in indices]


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
            group = named or {c for c in self.i.targets.get(code, ())
                              if term in CardDB._norm(self.i.db.get(c).name_en or self.i.db.get(c).name)}
            prefix = text[:match.start()]
            count = re.search(r'([123])\s*(?:copies of\s*)?$', prefix, re.I)
            yield sorted(c for c in group if self.legal(c)), int(count[1]) if count else 1

    def plans(self, focus, grave, keep, hand, field, cancelled, initial=False):
        """Yield small connected decks first, then rotate substitutes within each need."""
        db = self.i.db
        scores = self.rank(focus, grave, cancelled)
        if cancelled():
            return
        ordered = [c for _,c in sorted(scores, key=lambda pair:(-pair[0], pair[1]))]
        priority = {c:i for i,c in enumerate(ordered)}
        def order(c):
            return (0 if c in focus else 1, priority.get(c, len(ordered)), c)
        monsters = [c for c in dict.fromkeys(list(focus)+ordered)
                    if self.legal(c) and db.get(c).ctype & 1]
        # Unnamed vanilla bodies and tuners may be absent from the scored list.
        known = set(monsters)
        monsters.extend(c for c in self.i.cards if c not in known and
                        db.get(c).ctype & 1 and self.legal(c))
        extra = [c for c in ordered if db.get(c).is_extra] if len(self.extra)<15 else []
        # Consider intermediate bosses too, even when no endboard was supplied.
        targets = list(dict.fromkeys(self.goals + [c for c in self.extra if c not in field] + extra))
        if not targets:
            targets = [None]
        # Live feedback is interleaved with replay. The initial stream covers
        # every ranked boss, so feedback only needs to explore local alternatives.
        if not initial:
            targets = targets[:1] + extra[:2]
        if not extra and len(targets) == 1:
            targets *= 3
        base = Counter(self.main+self.extra)
        occupied = Counter(hand) + self.initial_grave
        observed = Counter(keep)
        for variant, target in enumerate(targets):
            if cancelled():
                return
            self.probes += 1
            wanted = base | observed
            room = [60-len(self.main), 15-len(self.extra)]
            for x,n in (wanted-base).items():
                room[int(bool(db.get(x).is_extra))] -= n
            if min(room) < 0 or not any(room):
                return
            reasons_by_code, visiting = {}, set()
            pending = deque()
            def require(c, number, why):
                if not self.legal(c):
                    return
                zone = int(bool(db.get(c).is_extra))
                amount = min(self.cap(c), number, wanted[c]+room[zone])
                if amount > wanted[c]:
                    room[zone] -= amount - wanted[c]
                    wanted[c] = amount
                    reasons_by_code[c] = (why,amount)
                if c not in visiting and (c in self.base or wanted[c]):
                    visiting.add(c)
                    pending.append(c)

            def pick(options, count, why, reserve=False):
                # Try distinct names first, then another legal copy when needed.
                if count <= 0:
                    return
                def distinct():
                    seen = set()
                    for c in options:
                        if c not in seen and self.legal(c) and (wanted[c] or room[int(bool(db.get(c).is_extra))]):
                            seen.add(c)
                            yield c
                pool = list(islice(distinct(), variant + count + len(occupied)))
                if not pool:
                    return
                offset = variant % len(pool)
                pool = pool[offset:] + pool[:offset]
                chosen = Counter()
                for _ in range(3):
                    for c in pool:
                        start = occupied[c] if reserve else 0
                        if start + chosen[c] >= self.cap(c):
                            continue
                        chosen[c] += 1
                        require(c, start + chosen[c], why)
                        count -= 1
                        if not count:
                            return

            # Main-deck cards requiring a graveyard setup need a mill outlet first.
            # Prefer a card we can reach from the current field or hand.
            if grave and any("trigger" in self.i.tags.get(x, ()) for x in grave):
                pick((x for x in ordered if "revive" in self.i.tags[x]), 1, "墓地再利用")
            for code in list(focus)+list(keep)+self.goals:
                require(code, 1, "保留路徑")
            if target:
                require(target, 1, "候選召喚")
            # Follow outgoing effects, explicit materials and incoming access paths.
            # Each ID is expanded once per deck to terminate circular references.
            while pending and any(room):
                if cancelled():
                    return
                c = pending.popleft()
                m, tags = db.get(c), self.i.tags[c]
                desc = m.desc or ""
                material = desc.split("\n", 1)[0].split(".", 1)[0] if m.is_extra else ""
                if material and ("monster" in material.lower() or "+" in material or "怪獸" in material):
                    for group, n in self.references(c, material):
                        pick(sorted(group,key=order), n, "指定素材")
                for clause in re.split(r"[.。\n]", desc):
                    if not re.search(r'\bdeck\b|牌組|卡組|卡组|デッキ', clause, re.I):
                        continue
                    if re.search(r"shuffle .* into (?:the |your )?deck", clause, re.I):
                        continue
                    for group, n in self.references(c, clause):
                        if re.search(r'\bexcept\b|以外', clause, re.I):
                            group = [x for x in group if x != c]
                        pick(sorted(group,key=order), n, "牌組內保留", reserve=True)
                if "trigger" in tags and c not in grave and c not in hand:
                    outlets = [x for x in ordered if "mill" in self.i.tags[x] and x != c]
                    pick(sorted(outlets, key=lambda x:c not in self.i.targets.get(x, ())), 1, "送墓手段")
                if "revive" in tags and not grave and c in focus:
                    pick((x for x in ordered if "mill" in self.i.tags[x] and x != c), 1, "準備墓地")
                # For a required main-deck card, find an effect that can fetch,
                # send or summon it. That effect may itself need extra materials.
                if not m.is_extra and c not in hand and c not in field:
                    access = [x for x in self.i.sources.get(c, ()) if x != c and
                              self.i.tags[x] & {"mill","extend","search","revive"}]
                    if access:
                        pick(sorted(access,key=order), 1, "取得手段")
                if not m.is_extra:
                    continue
                levels, races, attrs, generic = self.i.material[c]
                amount = re.match(r'\s*(\d+)', material)
                minimum = min(int(amount[1]), 6) if amount else 2
                if m.ctype & XYZ:
                    levels = levels or {m.level}
                def matches(x):
                    mat = db.get(x)
                    return (x != c and (not levels or
                            (mat.level in levels and not mat.ctype & (LINK|XYZ)))
                            and (not races or mat.race in races)
                            and (not attrs or mat.attribute in attrs))
                board = [x for x in field if self.legal(x) and matches(x)]
                deficit = max(0, minimum-len(board))
                if not deficit:
                    continue
                if m.ctype & SYNCHRO:
                    tuners = [x for x in monsters if db.get(x).ctype & TUNER]
                    others = {}
                    for x in monsters:
                        card = db.get(x)
                        if not card.ctype & (LINK|XYZ|TUNER) and x != c:
                            others.setdefault(card.level, []).append(x)
                    pairs = [(x,others[m.level-db.get(x).level]) for x in tuners
                             if m.level-db.get(x).level in others]
                    if pairs:
                        tuner, bodies = pairs[variant % len(pairs)]
                        require(tuner,1,"同步協調")
                        pick(bodies,1,"同步等級差")
                elif levels or races or attrs or generic or m.ctype & LINK:
                    def pool():
                        for x in monsters:
                            if x in board or x in self.goals or not matches(x):
                                continue
                            if levels or races or attrs or x in hand or not db.get(x).is_extra:
                                yield x
                    actionable = (x for x in pool() if x in hand or x in self.i.targets.get(c, ())
                                  or self.i.tags[x] & {"extend","revive","trigger"})
                    pick(chain(actionable, pool()), deficit, f"素材缺口 {deficit}")
                    if m.ctype & LINK and m.level > minimum:
                        links = [x for x in extra if x != c and matches(x) and db.get(x).ctype & LINK and
                                 1 < db.get(x).level <= m.level-minimum+1]
                        if links:
                            pick(links, 1, "補足連結值")
                if sum(wanted.values()) >= 75:
                    break
            main, ex = self.main.copy(), self.extra.copy()
            for code in (wanted-base).elements():
                deck = ex if db.get(code).is_extra else main
                if len(deck)<(15 if deck is ex else 60):
                    deck.append(code)
            key = tuple(sorted(main)), tuple(sorted(ex))
            if key in self.seen:
                continue
            self.seen.add(key)
            self.generations += 1
            reasons = [f"{why} → {db.name_of(code)} ×{num}" for code,(why,num) in
                       reasons_by_code.items() if code in main[len(self.main):] or code in ex[len(self.extra):]]
            why = "；".join(reasons[:6])
            if not initial:
                why = "局面回饋 · " + why
            self.reasons = reasons[:6]
            yield CandidatePackage(f"需求構築 {self.generations}", "demand", main, ex,
                                   main[len(self.main):], ex[len(self.extra):], why)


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
                if trace and (list(getattr(trace, "draws", ())) != route["draws"] or
                              [(u["code"],u["action"]) for u in trace.used.values()] !=
                              [(u["code"],u["action"]) for u in route["hand_usage"]] or
                              [runtime.card_db.name_of(c) for c in trace.links] != route["link_path"]):
                    return False
                return all(snap[zone] == [c["code"] for c in route["final_"+zone]]
                           for zone in ("field","hand","grave","banish"))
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
    """One conservative batch removal, never altering user-supplied cards."""
    keep = set()
    for step in route["steps_rich"]:
        keep.update(step.get("codes") or ())
        keep.add(step.get("code"))
    for zone in ("start_hand","final_hand","final_field","final_grave","final_banish"):
        keep.update(c["code"] for c in route[zone])
    deck, added = {}, {}
    for zone in ("main","extra"):
        original = route["deck"][zone]
        supplements = route["added_"+zone]
        prefix = len(original) - len(supplements)
        if original[prefix:] != [c["code"] for c in supplements]:
            return route, 0
        added[zone] = [c for c in supplements if c["code"] in keep]
        deck[zone] = original[:prefix] + [c["code"] for c in added[zone]]
    if deck == route["deck"] or cancelled():
        return route, 0
    removed = sum(len(route["deck"][z])-len(deck[z]) for z in deck)
    if replay_reduced(runtime,route,grave,deck["main"],deck["extra"],cancelled):
        return dict(route, deck=deck, added_main=added["main"], added_extra=added["extra"],
                    reduced=removed), 1
    return route, 1
