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
MD_FIENDSMITH_MAIN = [60764609, 98567237, 28803166, 97651498]  # 刻魔鍛冶師, 刻魔的詠聖, 紅淚之魔 落淚之日, 魔轟神路里
MD_FIENDSMITH_EXTRA = [71818935, 2463794, 49867899, 46640168, 82135803, 79559912, 4731783]  # 閉鎖天之月, 鎮魂棺, 大聖棺, 落淚之日, 震怒之日, DDD怒濤大王凱撒, 無光之影阿-寶·阿·庫
MD_GRAVE_ROLLBACK_MAIN = [6351147, 81439173, 35726888, 83764718]
MD_SKY_GOD_MAIN = [59094601]
MD_SPRIGHT_MAIN = [76145933, 13533678, 75922381, 2311090, 15443125]  # 衛星閃靈·藍靈, 噴流靈, 紅靈, 胡蘿蔔靈, 起動
MD_LINK1_BRIDGES = [60303245, 34755994, 41999284, 94259633]  # 獨角兔, 聖魔之少女阿耳忒彌斯, 連接栗子球, 納祭之魔阿尼瑪
MD_RANK2_LINK_EXTRA = [54498517, 27381364, 72329844, 65741786, 29301450, 24269961, 86066372, 98127546]
MD_SELENE_MAIN = [72270339, 423585, 75014062, 14824019]  # 黑魔女, 召喚僧, 魔導書庫, 魔導書士
MD_SELENE_EXTRA = [34755994, 45819647, 86066372, 9839945, 73309655, 65741786, 29301450]  # 阿耳忒彌斯, 神聖魔皇后塞勒涅, 訪問碼語者, 靈使Link-2, I:P, S:P
MD_UNCHAINED_MAIN = [67680512, 29477860, 8728498]  # 破械神 沙巴拉, 雙極, 唱導
MD_UNCHAINED_EXTRA = [24269961, 67680512, 29479265, 79559912, 4731783, 65741786, 29301450, 98127546]  # 破械神王閻摩, 破械神羅寂剎, 破械雙王神, DDD怒濤大王凱撒, 阿-寶·阿·庫, I:P, S:P, 冥神

# Dedicated MD-legal Archetype Bridge Seeds (v3.3)
MD_GMX_DINO_MAIN = [20049870, 29927283, 2618725, 39706423, 56034579, 83528184, 18795635, 38984832, 74378580, 1463589, 44335251, 38572779, 36042004, 98022050, 47325505, 38179121, 18940556]
MD_GMX_DINO_EXTRA = [1595137, 56311997, 82706696, 75191028, 42752141, 74294676, 35103106, 65741786, 29301450, 98127546]

MD_LABRYNTH_MAIN = [1225009, 2347656, 81497285, 5380979, 92714517, 2511, 74018812, 37629703]
MD_LABRYNTH_EXTRA = [71607202, 22850702, 24269961, 67680512, 29479265, 93039339, 4731783, 65741786, 29301450]

MD_BRANDED_MAIN = [68468459, 62962630, 44362883, 36637374, 95515789, 45883110, 32731036, 60242223]
MD_BRANDED_EXTRA = [44146295, 70534340, 87746184, 38811586, 24915933, 51409648, 41373230, 11321089, 70369116, 65741786, 29301450]

MD_MEGALITH_ROCK_MAIN = [63056220, 90444325, 8805651, 78990927, 69003792, 84504242, 29876299, 44293356, 92919429, 94689206]
MD_MEGALITH_ROCK_EXTRA = [32530043, 79606837, 80532587, 73898890, 84815190, 9464441, 73079836, 85692042, 65741786, 29301450, 98127546]

MD_MIMIGHOUL_RANK1_MAIN = [11677278, 13204145, 19338434, 23920796, 81522098, 55537983, 86809440, 43066927, 50415441, 80551022, 59293853]
MD_MIMIGHOUL_RANK1_EXTRA = [16955631, 42940335, 8491961, 65305468, 26973555, 33909817, 41999284, 94259633, 65741786, 29301450]

MD_WHITE_FOREST_MAIN = [25592142, 61980241, 38648860, 98385955, 24779554, 99289828, 66328392, 94845588, 72270339, 80845034, 24878656, 65504487, 69925461]
MD_WHITE_FOREST_EXTRA = [77313225, 41924516, 14307929, 73391962, 46396218, 84815190, 22850702, 42566602, 50091196, 63436931, 65741786, 29301450]

MD_GOD_HORUS_MAIN = [84941194, 16528181, 47330808, 11335209, 15771991, 78665705, 41044418, 59094601, 5253985]
MD_GOD_HORUS_EXTRA = [42166000, 73082255, 30741334, 74997493, 66011101, 65741786, 29301450]

EGYPTIAN_GOD_IDS = {10000000, 10000001, 10000002, 10000010, 10000011, 10000012, 10000020, 10000021, 10000022, 15771991, 42166000}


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
            for qm in re.findall(r'["「『]([^"「『」』]{3,20})["」』]', src):
                quoted_terms.add(qm.lower())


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

    # Detect specific user archetypes across hand, grave, goal, and base deck to prepend dedicated high-ceiling Extra Deck axes
    all_seed_ids = set(seeds) | set(base_main) | set(base_extra)
    all_seed_sc = set(setcodes)
    for c in base_main + base_extra:
        m = card_db.get(c)
        if m:
            all_seed_sc.update(_extract_setcodes(m.setcode))

    if 0x1dd in all_seed_sc or bool(all_seed_ids & {29927283, 1595137}):
        packages.append(_make_package(
            name="專屬軸：GMX＋恐龍融合／進化帝連動軸",
            strategy="axis_gmx_dino",
            card_db=card_db, banlist=banlist, base_main=base_main, base_extra=base_extra,
            cand_main=MD_GMX_DINO_MAIN + arch_m[:10] + MD_FIENDSMITH_MAIN,
            cand_extra=MD_GMX_DINO_EXTRA + MD_FIENDSMITH_EXTRA[:5],
            rationale="以研究員塞蘭→新世龍丹串聯 GMX 融合、恐龍組件、進化帝超量與刻魔額外。",
        ))
    if 0x17e in all_seed_sc or 0x117e in all_seed_sc:
        packages.append(_make_package(
            name="專屬軸：白銀城＋破械／死亡主播／混沌雙翼惡魔軸",
            strategy="axis_labrynth_fiend",
            card_db=card_db, banlist=banlist, base_main=base_main, base_extra=base_extra,
            cand_main=MD_LABRYNTH_MAIN + arch_m[:10] + MD_UNCHAINED_MAIN + MD_FIENDSMITH_MAIN,
            cand_extra=MD_LABRYNTH_EXTRA + MD_FIENDSMITH_EXTRA[:6],
            rationale="結合白銀城惡魔本家、魔界特派員死亡主播、破械神王閻摩、混沌雙翼與刻魔額外。",
        ))
    if (0x15d in all_seed_sc or 0x164 in all_seed_sc or bool(all_seed_ids & {68468459, 95515789, 45883110})):
        packages.append(_make_package(
            name="專屬軸：烙印＋深淵之獸融合連動軸",
            strategy="axis_branded_fusion",
            card_db=card_db, banlist=banlist, base_main=base_main, base_extra=base_extra,
            cand_main=MD_BRANDED_MAIN + arch_m[:12],
            cand_extra=MD_BRANDED_EXTRA + arch_e[:6],
            rationale="以烙印融合、赫之聖女、深淵之獸與捕食植物青鎖龍森蚺連續展開多隻融合大怪。",
        ))
    if 0x138 in all_seed_sc:
        packages.append(_make_package(
            name="專屬軸：巨石遺物＋御影志士／虹光宣告者儀式岩石軸",
            strategy="axis_megalith_rock",
            card_db=card_db, banlist=banlist, base_main=base_main, base_extra=base_extra,
            cand_main=MD_MEGALITH_ROCK_MAIN + arch_m[:10] + MD_FIENDSMITH_MAIN,
            cand_extra=MD_MEGALITH_ROCK_EXTRA + MD_FIENDSMITH_EXTRA[:4],
            rationale="以巨石遺物儀式連鎖搭御影志士、積木龍、虹光之宣告者、大儺主水與鮮花女男爵。",
        ))
    if 0x1b7 in all_seed_sc:
        packages.append(_make_package(
            name="專屬軸：迷擬寶箱鬼（寶箱）＋Rank 1 未來龍皇／刻魔軸",
            strategy="axis_mimighoul_rank1",
            card_db=card_db, banlist=banlist, base_main=base_main, base_extra=base_extra,
            cand_main=MD_MIMIGHOUL_RANK1_MAIN + arch_m[:10] + MD_FIENDSMITH_MAIN,
            cand_extra=MD_MIMIGHOUL_RANK1_EXTRA + MD_FIENDSMITH_EXTRA[:5],
            rationale="以迷擬寶箱鬼串聯巨怪、王座、LL 吟誦椋鳥、未來龍皇霍普與刻魔 Link 展開。",
        ))
    if (0x1b1 in all_seed_sc or 0x1bc in all_seed_sc or 24878656 in all_seed_ids):
        packages.append(_make_package(
            name="專屬軸：白森林＋聖徒＋玩具箱同步融合軸",
            strategy="axis_white_forest_azamina",
            card_db=card_db, banlist=banlist, base_main=base_main, base_extra=base_extra,
            cand_main=MD_WHITE_FOREST_MAIN + arch_m[:10] + MD_FIENDSMITH_MAIN,
            cand_extra=MD_WHITE_FOREST_EXTRA + MD_FIENDSMITH_EXTRA[:3],
            rationale="以白森林協調、聖徒融合、罪寶的欺騙與玩具箱組件串聯多段同步與三色康終場。",
        ))
    if bool(all_seed_ids & EGYPTIAN_GOD_IDS) or has_slifer:
        packages.append(_make_package(
            name="專屬軸：三幻神＋荷魯斯／真血公／神史萊姆軸",
            strategy="axis_egyptian_god_horus",
            card_db=card_db, banlist=banlist, base_main=base_main, base_extra=base_extra,
            cand_main=MD_GOD_HORUS_MAIN + MD_GRAVE_ROLLBACK_MAIN + MD_FIENDSMITH_MAIN,
            cand_extra=MD_GOD_HORUS_EXTRA + MD_FIENDSMITH_EXTRA[:5],
            rationale="以荷魯斯王之棺零通召鋪場並疊真血公／指導王／鎖龍蛇，銜接三幻神或神史萊姆。",
        ))

    # Axis 1: Full Archetype + Cross-Engine Hybrid (Archetype + Fiendsmith + Spright + Link-4 Bosses)
    packages.append(_make_package(
        name="軸 1：本家＋刻魔＋衛星閃靈全聯動軸",
        strategy="axis_hybrid_full",
        card_db=card_db,
        banlist=banlist,
        base_main=base_main,
        base_extra=base_extra,
        cand_main=arch_m[:14] + MD_FIENDSMITH_MAIN + MD_SPRIGHT_MAIN + MD_UNCHAINED_MAIN,
        cand_extra=arch_e[:4] + MD_FIENDSMITH_EXTRA + [24269961, 54498517, 27381364, 65741786, 29301450],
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


# Open discovery uses no curated card IDs. Text matches propose candidates only.
# Only a new duel with the proposed deck can establish a route.
class OpenIndex:
    _quotes = re.compile(r'["「“『]([^"」”』\n]{1,100})["」”』]')
    _levels = re.compile(r'level\s*(\d{1,2})\b|([0-9]{1,2})星', re.I)
    _races = ("warrior", "spellcaster", "fairy", "fiend", "zombie", "machine",
              "aqua", "pyro", "rock", "winged beast", "plant", "insect",
              "thunder", "dragon", "beast", "beast-warrior", "dinosaur", "fish",
              "sea serpent", "reptile", "psychic", "divine-beast", "creator god",
              "wyrm", "cyberse", "illusion")
    _attrs = ("earth", "water", "fire", "wind", "light", "dark", "divine")
    _tags = {
        "mill": r"send [^.]{0,120}deck to (?:the |your )?gy|卡[組组].{0,25}送去墓地",
        "revive": r"special summon [^.]{0,120}from (?:your|the|either) gy|(?:in|from) your gy[^.]{0,90}special summon|墓地.{0,35}特殊召喚",
        "extend": r"special summon [^.]{0,100}from (?:your|the) (?:hand|deck)|special summon this card|特殊召喚",
        "search": r"add [^.]{0,115}deck to your hand|加入手牌",
        "trigger": r"if this card is (?:sent|discarded)|if this card is in your gy|此卡.{0,8}送去墓地",
        "summoned": r"if this card is (?:normal|special|link|synchro|xyz|fusion) summoned|召喚成功",
        "empty": r"if you control no monsters|自己場上沒有怪獸",
        "tribute": r"tribute [^.;]+;|解放.{0,16}發動",
        "discard": r"discard [^.;]+;|捨棄|丟棄",
        "fusion": r"fusion summon|融合召喚|融合召唤",
        "ritual": r"ritual summon|儀式召喚|仪式召唤",
        "hopt": r'you can only (?:use|activate|special summon) [^.;]{0,60}"[^"]+"[^.;]{0,30}once per turn|這個卡名的.{0,20}1回合只能(?:使用|發動|特殊召喚)1次|这个卡名的.{0,20}1回合只能(?:使用|发动|特殊召唤)1次',
        "any_mill": r"send 1 (?:card|monster) from your deck to the gy",
        "any_revive": r"special summon 1 (?:monster|non-link monster) from (?:your |either )?gy",
        "same_trait_ss": r"same (?:type|attribute)[^.;]{0,45}from your (?:hand, )?deck|from your (?:hand, )?deck[^.;]{0,45}same (?:type|attribute)",
        "give_opp": r"special summon [^.;]{0,60}to your opponent's (?:field|zone)",
        "disrupt": r"quick effect.{0,120}(?:negate|destroy|banish|return|send)|during either player's turn.{0,80}(?:negate|destroy|banish)",
        "lock": r"cannot special summon|you can only special summon|只能特殊召喚",
    }

    def __init__(self, db):
        from collections import defaultdict
        self.db = db
        self.by_name, self.by_set, self.links = (defaultdict(set) for _ in range(3))
        self.targets, self.sources = defaultdict(set), defaultdict(set)
        self.tags, self.material, self.cards = {}, {}, []
        self.lock_race, self.lock_attr, self.lock_whole_turn = {}, {}, set()
        patterns = {k: re.compile(v, re.S) for k, v in self._tags.items()}
        for code, c in db.cards.items():
            if c.ctype & (0x4000 | 0x8000000):
                continue
            self.cards.append(code)
            for name in (c.name, c.name_en, c.name_ja, c.name_zh):
                if name:
                    self.by_name[CardDB._norm(name)].add(code)
            for sc in _extract_setcodes(c.setcode):
                self.by_set[sc].add(code)
            desc = (c.desc or "").lower()
            self.tags[code] = {k for k, pat in patterns.items() if pat.search(desc)}
            if "lock" in self.tags[code]:
                m_lock = re.search(r"(?:cannot special summon|can only special summon)[^.;]{0,70}except ([a-z\- ]+?) monsters", desc)
                if m_lock:
                    lt = m_lock.group(1)
                    l_races = {1 << i for i, rname in enumerate(self._races) if rname in lt}
                    l_attrs = {1 << i for i, aname in enumerate(self._attrs) if aname in lt}
                    if l_races:
                        self.lock_race[code] = l_races
                    if l_attrs:
                        self.lock_attr[code] = l_attrs
                    if re.search(r"the turn you activate|發動的回合|发动的回合", desc) and not re.search(r"for the rest of this turn|回合結束前|回合结束前", desc):
                        self.lock_whole_turn.add(code)
            if c.is_extra:
                line = desc.split("\n", 1)[0].split(".", 1)[0]
                tokens = set(re.findall(r"[a-z]+(?:-[a-z]+)*", line))
                is_generic_synchro = bool(c.ctype & 0x2000) and ("tuner" in tokens) and ("non-tuner" in tokens)
                is_generic_other = bool(re.search(r"\b[1-4]\+? (?:effect |non-link |non-tuner )?monsters?\b", line))
                self.material[code] = (
                    {int(a or b) for a, b in self._levels.findall(line)},
                    {1 << i for i, race in enumerate(self._races) if race in tokens or
                     (" " in race and race in line)},
                    {1 << i for i, attr in enumerate(self._attrs) if attr in tokens},
                    is_generic_other or is_generic_synchro,
                )
        # Index unresolved quoted family names; cap at 80 instead of wiping large archetypes to empty!
        terms = {}
        requests = defaultdict(set)
        for code in self.cards:
            for quoted in self._quotes.findall(db.cards[code].desc or ""):
                phrase = CardDB._norm(quoted)
                if len(phrase) >= 3 and phrase not in self.by_name:
                    requests[phrase[:3]].add(phrase)
        for name, codes in self.by_name.items():
            for j in range(len(name) - 2):
                for term in requests.get(name[j:j + 3], ()):
                    matches = terms.setdefault(term, set())
                    if len(matches) < 80 and term in name:
                        for c_id in codes:
                            if len(matches) < 80:
                                matches.add(c_id)
        for code in self.cards:
            for name in self._quotes.findall(db.cards[code].desc or ""):
                term = CardDB._norm(name)
                if not term:
                    continue
                for other in self.by_name.get(term) or terms.get(term, ()):
                    self.targets[code].add(other)
                    self.sources[other].add(code)
                    if code != other:
                        self.links[code].add(other)
                        self.links[other].add(code)

    def neighbors(self, codes):
        weights = {}
        for code in set(codes):
            card = self.db.get(code)
            if not card:
                continue
            for sc in _extract_setcodes(card.setcode):
                for other in self.by_set.get(sc, ()):
                    weights[other] = max(weights.get(other, 0), 36)
            for other in self.links.get(code, ()):
                weights[other] = 90
        return weights

    def material_score(self, extra, monster, has_tuner=True, has_fusion=True):
        if not monster.ctype & 1 or extra.code not in self.material:
            return 0
        levels, races, attrs, generic = self.material[extra.code]
        level = monster.level if not monster.ctype & (0x800000 | 0x4000000) else 0
        # Synchro strictly requires a Tuner in the active pool (or this monster is a Tuner)
        if extra.ctype & 0x2000:
            if not has_tuner and not (monster.ctype & 0x1000):
                return 0
            synchro_bonus = 0
            if generic and level and level < extra.level:
                synchro_bonus = 24 if (monster.ctype & 0x1000) else 14
            return (
                19 * (level in levels)
                + 18 * (monster.race in races)
                + 14 * (monster.attribute in attrs)
                + 5 * generic
                + synchro_bonus
            )
        # Xyz requires matching Level
        if extra.ctype & 0x800000:
            if level and level == extra.level:
                return 30 + 12 * (monster.race in races) + 10 * (monster.attribute in attrs)
            return 0
        # Fusion requires a Fusion mechanism unless directly linked by archetype/name
        if extra.ctype & 0x40:
            if not has_fusion:
                return 0
            return 16 * (monster.race in races) + 12 * (monster.attribute in attrs) + 10 * generic
        # Link: reward summonable stepping-stone Links (Link-1/2/3)
        step_bonus = 0
        if extra.ctype & 0x4000000:
            if (not races or monster.race in races) and (not attrs or monster.attribute in attrs):
                if extra.level <= 2:
                    step_bonus = 18 if (self.tags.get(extra.code, set()) & {"extend", "search", "mill", "revive", "fusion"}) else 10
                elif extra.level == 3:
                    step_bonus = 8
        return (
            19 * (level in levels)
            + 18 * (monster.race in races)
            + 14 * (monster.attribute in attrs)
            + 6 * generic
            + step_bonus
        )


class OpenPlanner:
    """One job's forward/backward ranking and bounded frontier of revised decks."""
    def __init__(self, index, banlist, main, extra, hand, grave, goals):
        self.i, self.ban = index, banlist
        self.main, self.extra = list(main), list(extra)
        self.start = list(dict.fromkeys((hand or main) + grave))
        from collections import Counter
        self.goals = list(dict.fromkeys(goals))
        self.goal_counts = Counter(goals)
        self.backward = index.neighbors(self.goals)
        self.seen = set()
        self.exposures = {}
        self.considered = set()
        self.base = set(main + extra)
        self.generations = 0
        self.observed = set()
        self.reverse_material = {}
        for goal in self.goals:
            target = index.db.get(goal)
            if not target or not target.is_extra:
                continue
            for code in index.cards:
                score = index.material_score(target, index.db.get(code))
                if score:
                    self.reverse_material[code] = max(score, self.reverse_material.get(code, 0))

    def rank(self, focus, grave, cancelled):
        i = self.i
        forward = i.neighbors(focus)
        near = set()
        for code in sorted(set(forward) | set(self.backward)):
            near.update(i.links.get(code, ()))
        active = [i.db.get(c) for c in set(focus) if i.db.get(c)]
        effects = set().union(*(i.tags.get(c, set()) for c in focus))
        has_tuner = any(m.ctype & 0x1000 for m in active) or any(
            (cm := i.db.get(fc)) and (cm.ctype & 0x1000) and not cm.is_extra
            for fc, w in forward.items() if w >= 36
        )
        has_fusion = ("fusion" in effects) or any(
            "fusion" in i.tags.get(fc, ()) for fc, w in forward.items() if w >= 36
        )
        scores = []
        for idx, code in enumerate(i.cards):
            if idx % 256 == 0 and cancelled():
                return []
            if code in self.base or (self.ban and not self.ban.is_legal(code)):
                continue
            c = i.db.get(code)
            tags = i.tags[code]
            left, right = forward.get(code, 0), self.backward.get(code, 0)
            score = left + right + 60 * bool(left and right) + 24 * (code in near)
            score += self.reverse_material.get(code, 0)
            if c.is_extra:
                score += max((i.material_score(c, m, has_tuner=has_tuner, has_fusion=has_fusion) for m in active), default=0)
            if ("mill" in effects or "discard" in effects) and "trigger" in tags:
                score += 18
            if ("trigger" in effects or "revive" in effects) and "mill" in tags:
                score += 15
            if grave and "revive" in tags:
                score += 19
            if "extend" in effects and "summoned" in tags:
                score += 9
            if "empty" in tags and self.start:
                score -= 6
            if "tribute" in tags and len(active) < 2:
                score -= 4
            if score <= 0 and not tags.intersection({"extend", "search", "mill", "revive", "fusion", "ritual"}):
                continue
            # Prioritize combo-enabling effects (Fusion/Ritual/Extender/Searcher/Miller) over passive cards
            score += (
                28 * ("fusion" in tags)
                + 24 * ("ritual" in tags)
                + 16 * ("extend" in tags)
                + 14 * ("search" in tags)
                + 10 * ("mill" in tags)
                + 10 * ("revive" in tags)
                - 4 * ("lock" in tags)
            )
            self.considered.add(code)
            scores.append((score, code))
        return scores

    def propose(self, focus, grave, keep, reason, cancelled, variants=1):
        scores = self.rank(focus, grave, cancelled)
        result = []
        for _ in range(variants):
            if cancelled():
                break
            ranked = sorted(scores, key=lambda x: (
                -x[0] + min(65, self.exposures.get(x[1], 0) * 22),
                (x[1] * 2654435761 + self.generations * 987654321) % 4294967296))
            diverse = []
            mechanics = set()
            for score, code in ranked:
                card = self.i.db.get(code)
                kind = card.ctype & (0x40 | 0x2000 | 0x800000 | 0x4000000)
                if kind == 0x4000000:
                    kind = (kind, card.level)
                if kind and kind not in mechanics and score > 0:
                    diverse.append(code)
                    mechanics.add(kind)
            main, extra = self.main.copy(), self.extra.copy()
            used = set(main + extra)
            main_limit = min(60, len(main) + len(keep) + 6 + 2 * self.generations)
            extra_limit = 15
            for code in list(keep) + diverse + [c for _, c in ranked]:
                if code in used or code not in self.i.tags or (self.ban and not self.ban.is_legal(code)):
                    continue
                card = self.i.db.get(code)
                deck = extra if card.is_extra else main
                limit = extra_limit if card.is_extra else main_limit
                if len(deck) < limit:
                    deck.append(code)
                    used.add(code)
                if len(main) >= main_limit and len(extra) >= extra_limit:
                    break
            added_m, added_e = main[len(self.main):], extra[len(self.extra):]
            key = tuple(sorted(main)), tuple(sorted(extra))
            for code in added_m + added_e:
                self.exposures[code] = self.exposures.get(code, 0) + 1
            if key in self.seen or not (added_m or added_e):
                continue
            self.seen.add(key)
            self.generations += 1
            result.append(CandidatePackage(
                f"自由探索 {self.generations}", "open", main, extra, added_m, added_e,
                reason + f" · 候選主牌 +{len(added_m)}／額外 +{len(added_e)}"))
        return result
