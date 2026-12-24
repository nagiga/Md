"""
discovery.py — Full-Pool Effect Graph Discovery + Optional LLM (Gemini / OpenAI)
Combo Bridge Generator, strictly filtered through Master Duel Banlist before
100% verification in `ocgcore`.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from md_banlist import MDBanlist
from ocg_bridge import CardDB, CardMeta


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


@dataclass
class CandidatePackage:
    name: str
    strategy: str
    main_deck: List[int]
    extra_deck: List[int]
    added_main: List[int]
    added_extra: List[int]
    rationale: str = ""


class EffectGraphIndex:
    """
    Scans all cards in `CardDB` at startup to build a fast capability & synergy index:
    - Archetype (setcode) groups
    - Millers (send Monster / Trap / any card from Deck to GY)
    - Revivers (Special Summon from GY)
    - Extra Deck monsters grouped by Level/Rank/Link/Race/Attribute
    """
    def __init__(self, card_db: CardDB):
        self.card_db = card_db
        self.by_setcode: Dict[int, List[int]] = {}
        self.mill_monster: List[int] = []
        self.mill_trap: List[int] = []
        self.revive_gy: List[int] = []
        self.extra_by_rank: Dict[int, List[int]] = {}
        self.extra_by_race: Dict[int, List[int]] = {}
        self.generic_links: List[int] = []
        self._build()

    def _build(self) -> None:
        for cid, c in self.card_db.cards.items():
            # Skip tokens & skill cards (0x4000 token)
            if c.ctype & 0x4000:
                continue
            for sc in _extract_setcodes(c.setcode):
                self.by_setcode.setdefault(sc, []).append(cid)

            desc_l = (c.desc or "").lower()
            is_xyz = bool(c.ctype & 0x800000)
            is_link = bool(c.ctype & 0x4000000)

            if is_xyz and c.level:
                self.extra_by_rank.setdefault(c.level, []).append(cid)
            if c.is_extra and c.race:
                self.extra_by_race.setdefault(c.race, []).append(cid)

            # Classify generic Link-1/2/3/4 monsters with broad material lines
            if is_link and any(p in desc_l for p in (
                "2+ monsters", "2 monsters", "2+ effect monsters", "2 effect monsters",
                "1+ monsters", "monsters with different names", "2 level 2"
            )):
                self.generic_links.append(cid)

            # Classify mill / foolish effects
            if ("send" in desc_l and "from your deck to the gy" in desc_l) or ("從卡組" in c.desc and "送去墓地" in c.desc):
                if "trap" in desc_l or "陷阱" in c.desc:
                    self.mill_trap.append(cid)
                if "monster" in desc_l or "怪獸" in c.desc:
                    self.mill_monster.append(cid)

            # Classify GY revival effects
            if (
                ("special summon" in desc_l and "from your gy" in desc_l)
                or ("從自己墓地" in c.desc and "特殊召喚" in c.desc)
            ):
                self.revive_gy.append(cid)


# Curated MD-legal bridge seeds (always classified by card_db.is_extra & checked against MDBanlist!)
MD_FIENDSMITH_MAIN = [60764609, 98567237, 28803166]  # 刻魔鍛冶師, 刻魔的詠聖, 紅淚之魔 落淚之日
MD_FIENDSMITH_EXTRA = [71818935, 2463794, 49867899, 46640168, 82135803]  # 閉鎖天之月, 鎮魂棺, 大聖棺, 落淚之日(融合), 震怒之日(融合)
MD_GRAVE_ROLLBACK_MAIN = [6351147, 81439173, 35726888, 83764718]
MD_SKY_GOD_MAIN = [59094601]
MD_SPRIGHT_MAIN = [13533678, 76145142, 76145933]  # 衛星閃靈·噴流靈, 藍靈, 紅靈 (auto-checked against db/banlist)
MD_LINK1_BRIDGES = [60303245, 34755994, 41999284, 94259633]  # 獨角兔, 聖魔之少女阿耳忒彌斯, 連接栗子球, 納祭之魔阿尼瑪
MD_RANK2_LINK_EXTRA = [54498517, 66011101, 65741786, 29301450, 24269961, 86066372, 98127546]
MD_SELENE_MAIN = [72270339, 983995, 75014062, 14824019]  # 黑魔女, 召喚僧, 魔導書庫, 魔導書士
MD_SELENE_EXTRA = [34755994, 45819647, 86066372, 9839945, 73309655, 65741786, 29301450]  # 阿耳忒彌斯, 神聖魔皇后塞勒涅, 訪問碼語者, 靈使Link-2, I:P, S:P
MD_UNCHAINED_MAIN = [67680512, 29477860, 8728498]  # 破械神 沙巴拉, 雙極, 唱導
MD_UNCHAINED_EXTRA = [24269961, 65741786, 29301450, 98127546, 86066372]  # 破械神王閻摩, I:P, S:P, 冥神, 訪問碼語者  # 巨大噴流, 杜加雷斯, I:P, S:P, 破械神王閻摩, 訪問碼語者, 冥神


def _make_package(
    name: str,
    strategy: str,
    card_db: CardDB,
    banlist: Optional[MDBanlist],
    base_main: List[int],
    base_extra: List[int],
    cand_main: List[int],
    cand_extra: List[int],
    rationale: str = "",
) -> CandidatePackage:
    new_main = list(base_main)
    new_extra = list(base_extra)
    main_cnt: Dict[int, int] = {}
    extra_cnt: Dict[int, int] = {}
    for c in new_main:
        main_cnt[c] = main_cnt.get(c, 0) + 1
    for c in new_extra:
        extra_cnt[c] = extra_cnt.get(c, 0) + 1

    added_m: List[int] = []
    added_e: List[int] = []

    def try_add(code: int, fallback_extra: bool = False) -> None:
        if banlist and not banlist.is_legal(code):
            return
        lim = banlist.limit_of(code) if banlist else 3
        meta = card_db.get(code)
        if meta is None and len(card_db.cards) > 100:
            return
        # Always trust real card_db.is_extra so Fusion/Link/Xyz/Synchro NEVER land in Main Deck and Main monsters NEVER land in Extra!
        is_ex = meta.is_extra if meta is not None else fallback_extra
        if is_ex:
            if extra_cnt.get(code, 0) < min(1, lim) and len(new_extra) < 15:
                new_extra.append(code)
                extra_cnt[code] = extra_cnt.get(code, 0) + 1
                added_e.append(code)
        else:
            if main_cnt.get(code, 0) < min(2, lim) and len(new_main) < 60:
                new_main.append(code)
                main_cnt[code] = main_cnt.get(code, 0) + 1
                added_m.append(code)

    for c in cand_main:
        try_add(c, fallback_extra=False)
    for c in cand_extra:
        try_add(c, fallback_extra=True)

    return CandidatePackage(
        name=name,
        strategy=strategy,
        main_deck=new_main,
        extra_deck=new_extra,
        added_main=added_m,
        added_extra=added_e,
        rationale=rationale,
    )


def generate_graph_packages(
    card_db: CardDB,
    graph: EffectGraphIndex,
    banlist: Optional[MDBanlist],
    base_main: List[int],
    base_extra: List[int],
    hand_codes: List[int],
    init_grave: List[int],
    goal_codes: List[int],
) -> List[CandidatePackage]:
    """Generates multiple MD-legal candidate packages from the full-card-pool Effect Graph."""
    seeds = list(dict.fromkeys(hand_codes + init_grave + goal_codes))
    setcodes: Set[int] = set()
    starter_levels: Set[int] = set()
    starter_races: Set[int] = set()
    goal_races: Set[int] = set()
    has_slifer = 10000020 in goal_codes
    has_high_main_goal = False

    for c in hand_codes:
        m = card_db.get(c)
        if m:
            setcodes.update(_extract_setcodes(m.setcode))
            if m.level:
                starter_levels.add(m.level)
            if m.race:
                starter_races.add(m.race)
    for c in goal_codes:
        m = card_db.get(c)
        if m:
            setcodes.update(_extract_setcodes(m.setcode))
            if m.race:
                goal_races.add(m.race)
            if not m.is_extra and m.level >= 7:
                has_high_main_goal = True

    # Collect archetype core cards (both direct setcode AND cross-referenced archetypes mentioned in card text/name, e.g. Live☆Twin <-> Evil★Twin)
    arch_m: List[int] = []
    arch_e: List[int] = []
    quoted_terms: Set[str] = set()
    for c in seeds:
        m = card_db.get(c)
        if not m:
            continue
        for src in (m.name, m.name_en, m.name_ja, m.desc):
            if not src:
                continue
            for qm in re.findall(r'["「『]([^"「『」』]{2,20})["」』]', src):
                quoted_terms.add(qm.lower())
            # Also capture distinctive token after space/separator in starter name (e.g. "Ki-sikil", "姬絲基勒")
            for tok in re.split(r"[\s☆★・·\-]+", src if src != m.desc else ""):
                if len(tok) >= 3:
                    quoted_terms.add(tok.lower())

    # 1. Direct setcode cards ALWAYS come first so core archetype starters/extenders (e.g. Live☆Twin Lil-la) are guaranteed in Deck!
    for sc in setcodes:
        for cid in graph.by_setcode.get(sc, []):
            m = card_db.get(cid)
            if not m or (banlist and not banlist.is_legal(cid)):
                continue
            if m.is_extra:
                if cid not in arch_e:
                    arch_e.append(cid)
            elif m.ctype & 0x3:
                if cid not in arch_m:
                    arch_m.append(cid)

    # 2. Cross-referenced archetype cards (e.g. Evil★Twin Links referenced by Live☆Twin) come second
    if quoted_terms:
        for cid, cm in card_db.cards.items():
            if banlist and not banlist.is_legal(cid):
                continue
            blob = f"{cm.name} {cm.name_en} {cm.name_ja}".lower()
            if any(qt in blob for qt in quoted_terms):
                if cm.is_extra:
                    if cid not in arch_e:
                        arch_e.append(cid)
                elif cm.ctype & 0x3:
                    if cid not in arch_m:
                        arch_m.append(cid)

    packages: List[CandidatePackage] = []

    # Package 1: Archetype Core + Rank/Race-matched Extra Deck from Effect Graph
    rank_extra: List[int] = []
    for lv in sorted(starter_levels):
        for cid in graph.extra_by_rank.get(lv, []):
            if not banlist or banlist.is_legal(cid):
                rank_extra.append(cid)
    race_extra: List[int] = []
    for r in starter_races | goal_races:
        for cid in graph.extra_by_race.get(r, []):
            if not banlist or banlist.is_legal(cid):
                race_extra.append(cid)

    # Axis 1: Full Archetype + Cross-Engine Hybrid (Archetype + Fiendsmith + Spright + Link-4 Bosses)
    packages.append(_make_package(
        name="軸 1：本家＋刻魔＋衛星閃靈全聯動軸",
        strategy="axis_hybrid_full",
        card_db=card_db,
        banlist=banlist,
        base_main=base_main,
        base_extra=base_extra,
        cand_main=arch_m[:16] + MD_FIENDSMITH_MAIN + MD_SPRIGHT_MAIN,
        cand_extra=arch_e[:6] + MD_FIENDSMITH_EXTRA + MD_RANK2_LINK_EXTRA[:5] + MD_LINK1_BRIDGES[:2],
        rationale="同時串聯本家、刻魔與衛星閃靈三大引擎，追求多隻額外大怪最大終場。",
    ))

    # Axis 2: Pure Archetype + Rank/Race Extra Deck
    packages.append(_make_package(
        name="軸 2：本家核心＋同星數／種族額外軸",
        strategy="axis_archetype_core",
        card_db=card_db,
        banlist=banlist,
        base_main=base_main,
        base_extra=base_extra,
        cand_main=arch_m[:20],
        cand_extra=arch_e[:10] + MD_LINK1_BRIDGES[:2] + rank_extra[:3] + race_extra[:3],
        rationale="以本家跨字段完整主／額外搭配同星數超量與同種族額外。",
    ))

    # Axis 3: Fiendsmith (刻魔) Axis
    packages.append(_make_package(
        name="軸 3：刻魔（閉鎖天之月→鎮魂棺→大聖棺→震怒之日）",
        strategy="axis_fiendsmith",
        card_db=card_db,
        banlist=banlist,
        base_main=base_main,
        base_extra=base_extra,
        cand_main=arch_m[:12] + MD_FIENDSMITH_MAIN,
        cand_extra=MD_FIENDSMITH_EXTRA + arch_e[:5] + MD_RANK2_LINK_EXTRA[:5],
        rationale="任意 2 怪進閉鎖天之月轉刻魔軸，產出震怒之日／落淚之日／I:P／S:P。",
    ))

    # Axis 4: Spright / Rank-2 Axis
    packages.append(_make_package(
        name="軸 4：衛星閃靈＋Rank 2 展開軸",
        strategy="axis_spright_rank2",
        card_db=card_db,
        banlist=banlist,
        base_main=base_main,
        base_extra=base_extra,
        cand_main=arch_m[:12] + MD_SPRIGHT_MAIN,
        cand_extra=[54498517] + arch_e[:6] + MD_RANK2_LINK_EXTRA + rank_extra[:3],
        rationale="以巨大噴流衛星閃靈與閃靈本家補點連續特召並堆疊多隻額外。",
    ))

    # Axis 5: Spellcaster / Selene (神聖魔皇后) / Link-4 Climb Axis
    packages.append(_make_package(
        name="軸 5：魔法使／神聖魔皇后塞勒涅＋訪問碼語者軸",
        strategy="axis_selene_spellcaster",
        card_db=card_db,
        banlist=banlist,
        base_main=base_main,
        base_extra=base_extra,
        cand_main=arch_m[:8] + MD_SELENE_MAIN,
        cand_extra=MD_SELENE_EXTRA + arch_e[:4] + MD_LINK1_BRIDGES,
        rationale="透過阿耳忒彌斯／靈使進神聖魔皇后塞勒涅蘇生魔法使並攀升 Link-4。",
    ))

    # Axis 6: Unchained (破械) / Fiend Link Axis
    packages.append(_make_package(
        name="軸 6：破械神王閻摩＋惡魔／泛用 Link 攀升軸",
        strategy="axis_unchained_link",
        card_db=card_db,
        banlist=banlist,
        base_main=base_main,
        base_extra=base_extra,
        cand_main=arch_m[:8] + MD_UNCHAINED_MAIN,
        cand_extra=MD_UNCHAINED_EXTRA + arch_e[:5] + graph.generic_links[:4],
        rationale="透過破械神王閻摩、I:P、S:P 與冥神探索多段破壞與 Link 干擾終場。",
    ))

    # Axis 7: Graveyard Mill + Transaction Rollback / Revive Axis (MD-legal)
    mill_revive_m: List[int] = list(arch_m[:8])
    if has_slifer:
        mill_revive_m.extend(MD_SKY_GOD_MAIN)
    mill_revive_m.extend(MD_GRAVE_ROLLBACK_MAIN)
    mill_revive_m.extend(MD_FIENDSMITH_MAIN)
    for cid in graph.mill_trap[:3] + graph.mill_monster[:3] + graph.revive_gy[:3]:
        if cid not in mill_revive_m:
            mill_revive_m.append(cid)
    packages.append(_make_package(
        name="軸 7：墓地堆墓＋事務回滾／蘇生軸（MD 合法）",
        strategy="axis_grave_rollback",
        card_db=card_db,
        banlist=banlist,
        base_main=base_main,
        base_extra=base_extra,
        cand_main=mill_revive_m,
        cand_extra=arch_e[:5] + MD_FIENDSMITH_EXTRA + MD_RANK2_LINK_EXTRA,
        rationale="組合 MD 合法堆墓、事務回滾、刻魔與杜加雷斯蘇生橋梁探索特殊終場。",
    ))

    return packages


def generate_ai_packages(
    card_db: CardDB,
    banlist: Optional[MDBanlist],
    base_main: List[int],
    base_extra: List[int],
    hand_codes: List[int],
    init_grave: List[int],
    goal_codes: List[int],
    ai_provider: str,
    ai_api_key: str,
    ai_model: str = "",
) -> Tuple[List[CandidatePackage], Optional[str]]:
    """
    Calls Gemini or OpenAI API to brainstorm up to 3 distinct Master Duel-legal
    combo packages bridging `hand_codes` -> `goal_codes`, resolves card names/passcodes
    against `card_db`, filters out any MD-banned cards, and returns CandidatePackages
    for 100% `ocgcore` verification.
    """
    if not ai_api_key or not ai_provider:
        return [], None

    hand_str = ", ".join(f"{card_db.name_of(c)} ({c})" for c in hand_codes) or "Any 1-card starter in Master Duel"
    grave_str = ", ".join(f"{card_db.name_of(c)} ({c})" for c in init_grave) or "None"
    goal_str = ", ".join(f"{card_db.name_of(c)} ({c})" for c in goal_codes) or "Maximize endboard strength (highest negates/interruptions/boss monsters)"

    prompt = (
        "You are an expert Yu-Gi-Oh! Master Duel combo theorist. "
        "Propose up to 3 distinct, creative, strictly MASTER DUEL LEGAL (no MD-banned cards like Beatrice or Halqifibrax) "
        "combo packages to reach the Goal Endboard from the Starting Hand.\n"
        f"Starting Hand: {hand_str}\n"
        f"Starting Graveyard: {grave_str}\n"
        f"Goal Endboard: {goal_str}\n\n"
        "Respond ONLY with valid JSON matching this schema:\n"
        '{"packages": [{"name": "short Traditional Chinese title", "rationale": "1 sentence Traditional Chinese idea", '
        '"main": ["card passcode or exact English/Chinese name", ...], '
        '"extra": ["card passcode or exact English/Chinese name", ...]}]}'
    )

    try:
        if ai_provider == "gemini":
            model = ai_model.strip()
            if not model or model.lower().startswith(("gpt-", "o1", "o3", "o4")) or model.lower() in ("gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"):
                model = "gemini-flash-latest"
            payload_bytes = json.dumps({
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7},
            }).encode("utf-8")

            def _call_gemini(mname: str) -> Dict[str, Any]:
                mname = mname.replace("models/", "")
                u = f"https://generativelanguage.googleapis.com/v1beta/models/{mname}:generateContent?key={ai_api_key}"
                rq = urllib.request.Request(u, data=payload_bytes, headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(rq, timeout=40) as rp:
                    return json.loads(rp.read().decode("utf-8"))

            try:
                data = _call_gemini(model)
            except urllib.error.HTTPError as he:
                if he.code == 404:
                    # Live-discover available generateContent Gemini model from user's API key
                    list_url = f"https://generativelanguage.googleapis.com/v1beta/models?key={ai_api_key}"
                    with urllib.request.urlopen(list_url, timeout=10) as lr:
                        models_json = json.loads(lr.read().decode("utf-8"))
                    cands = [
                        m["name"].replace("models/", "")
                        for m in models_json.get("models", [])
                        if "generateContent" in (m.get("supportedGenerationMethods") or [])
                        and "gemini" in m.get("name", "").lower()
                        and "embedding" not in m.get("name", "").lower()
                    ]
                    flash_cands = [c for c in cands if "flash" in c.lower()]
                    picked = (flash_cands or cands or ["gemini-3.8-flash"])[0]
                    data = _call_gemini(picked)
                else:
                    raise
            text = data["candidates"][0]["content"]["parts"][0]["text"]
        elif ai_provider == "openai":
            model = ai_model.strip()
            if not model or model.lower().startswith("gemini"):
                model = "gpt-4o-mini"
            url = "https://api.openai.com/v1/chat/completions"
            payload = {
                "model": model,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.7,
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {ai_api_key}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=40) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = data["choices"][0]["message"]["content"]
        else:
            return [], f"不支援的 AI 供應商：{ai_provider}"

        # Parse JSON (strip markdown fences if any)
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
        parsed = json.loads(text)
        raw_pkgs = parsed.get("packages", [])
    except Exception as e:
        return [], f"AI 發想呼叫失敗（將改用純效果圖譜搜尋）：{e}"

    def resolve_item(item: Any) -> Optional[int]:
        if isinstance(item, int):
            return item if card_db.get(item) else None
        s = str(item).strip()
        if s.isdigit():
            cid = int(s)
            return cid if card_db.get(cid) else None
        hits = card_db.search(s, limit=1)
        return hits[0]["code"] if hits else None

    out: List[CandidatePackage] = []
    if not isinstance(raw_pkgs, list):
        raw_pkgs = []
    for i, rp in enumerate(raw_pkgs[:3]):
        if not isinstance(rp, dict):
            continue
        raw_m = rp.get("main") if isinstance(rp.get("main"), list) else []
        raw_e = rp.get("extra") if isinstance(rp.get("extra"), list) else []
        m_codes = [c for x in raw_m if (c := resolve_item(x)) is not None]
        e_codes = [c for x in raw_e if (c := resolve_item(x)) is not None]
        out.append(_make_package(
            name=f"AI 方案 {i + 1}：{rp.get('name', 'AI 發想軸')}",
            strategy="ai_brainstorm",
            card_db=card_db,
            banlist=banlist,
            base_main=base_main,
            base_extra=base_extra,
            cand_main=m_codes,
            cand_extra=e_codes,
            rationale=str(rp.get("rationale", "")),
        ))
    return out, None
