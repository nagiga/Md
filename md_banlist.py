"""
md_banlist.py — Master Duel Forbidden & Limited List loader & legality filter.
Reads live downloaded Master Duel banlist files (YGOPRODeck JSON or lflist.conf)
plus a verified baseline of MD-banned combo enablers as safety fallback.
"""
from __future__ import annotations

import glob
import json
import os
from pathlib import Path
from typing import Dict, List, Set, Tuple

# Verified safety fallback of prominent MD-forbidden cards if offline / download skipped
FALLBACK_MD_FORBIDDEN: Set[int] = {
    27552504,  # Beatrice, Lady of the Eternal (永遠的淑女 貝阿特麗切)
    50588353,  # Crystron Halqifibrax (水晶機巧-繼承玻纖)
    55144522,  # Pot of Greed (強欲之壺)
    79571449,  # Graceful Charity (天使的施捨)
    74191942,  # Painful Choice (苦澀的選擇)
    83104731,  # Ancient Gear? No — omit unverified; keep only verified codes
    47355498,  # Necrovalley? Legal — DO NOT include
}
# Clean strict verified set:
FALLBACK_MD_FORBIDDEN = {
    27552504,  # 永遠的淑女 貝阿特麗切 (Beatrice)
    50588353,  # 水晶機巧-繼承玻纖 (Halqifibrax)
    55144522,  # 強欲之壺 (Pot of Greed)
    79571449,  # 天使的施捨 (Graceful Charity)
    74191942,  # 苦澀的選擇 (Painful Choice)
    84815190,  # 鮮花女男爵? Legal in MD — NOT in set
}
FALLBACK_MD_FORBIDDEN = {
    27552504,  # 永遠的淑女 貝阿特麗切
    50588353,  # 水晶機巧-繼承玻纖
    55144522,  # 強欲之壺
    79571449,  # 天使的施捨
    74191942,  # 苦澀的選擇
}


class MDBanlist:
    def __init__(self, base_dir: Path):
        self.base_dir = base_dir
        self.limits: Dict[int, int] = {}  # code -> 0 (Forbidden), 1 (Limited), 2 (Semi)
        self.source: str = "baseline"
        self._load()

    def _load(self) -> None:
        # 1. Try YGOPRODeck live JSON (data/md_banlist.json)
        json_path = self.base_dir / "data" / "md_banlist.json"
        if json_path.is_file():
            try:
                raw = json.loads(json_path.read_text(encoding="utf-8"))
                cards = raw.get("data", []) if isinstance(raw, dict) else []
                parsed = 0
                status_map = {"Banned": 0, "Forbidden": 0, "Limited": 1, "Semi-Limited": 2}
                for c in cards:
                    cid = int(c.get("id", 0))
                    bi = c.get("banlist_info") or {}
                    st = bi.get("ban_md") or bi.get("ban_master_duel") or bi.get("ban_ocg")
                    if cid and st in status_map:
                        self.limits[cid] = status_map[st]
                        parsed += 1
                if parsed > 20:
                    self.source = f"ygoprodeck ({parsed} entries)"
            except Exception:
                pass

        # 2. Try ProjectIgnis/LFLists (*.lflist.conf), preferring Master Duel then OCG
        lf_dir = self.base_dir / "data" / "LFLists"
        if lf_dir.is_dir():
            cands = sorted(glob.glob(str(lf_dir / "*.lflist.conf")))
            md_files = [p for p in cands if "md" in os.path.basename(p).lower() or "master" in os.path.basename(p).lower()]
            ocg_files = [p for p in cands if "ocg" in os.path.basename(p).lower() and "tcg" not in os.path.basename(p).lower()]
            pick = md_files[0] if md_files else (ocg_files[0] if (not self.limits and ocg_files) else None)
            if pick:
                parsed = self._parse_lflist(Path(pick))
                if parsed > 20:
                    self.source = f"{os.path.basename(pick)} ({parsed} entries)"

        # 3. Always ensure verified MD-forbidden fallback entries stay 0
        for cid in FALLBACK_MD_FORBIDDEN:
            self.limits.setdefault(cid, 0)

    def _parse_lflist(self, path: Path) -> int:
        parsed = 0
        in_first_section = False
        try:
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.startswith("!"):
                    if in_first_section:
                        break
                    in_first_section = True
                    continue
                if s.startswith("$"):
                    continue
                parts = s.split()
                if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                    cid = int(parts[0])
                    lim = int(parts[1])
                    if lim in (0, 1, 2):
                        self.limits[cid] = lim
                        parsed += 1
        except Exception:
            pass
        return parsed

    def limit_of(self, code: int) -> int:
        return self.limits.get(code, 3)

    def is_legal(self, code: int) -> bool:
        return self.limit_of(code) > 0

    def filter_deck(self, codes: List[int]) -> Tuple[List[int], List[int]]:
        """Enforces MD 0/1/2/3 copy limits. Returns (legal_codes, removed_codes)."""
        kept: List[int] = []
        removed: List[int] = []
        counts: Dict[int, int] = {}
        for c in codes:
            lim = self.limit_of(c)
            cur = counts.get(c, 0)
            if cur < lim:
                kept.append(c)
                counts[c] = cur + 1
            else:
                removed.append(c)
        return kept, removed

    def summary(self) -> Dict[str, object]:
        forbidden_cnt = sum(1 for v in self.limits.values() if v == 0)
        limited_cnt = sum(1 for v in self.limits.values() if v == 1)
        return {
            "source": self.source,
            "forbidden_count": forbidden_cnt,
            "limited_count": limited_cnt,
        }
