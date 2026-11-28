"""Architecture 3: Block-Diagonal Pair-Factor GLFT Covariance Portfolio Maker (`BlockPairGLFTBot`).

Quantitative Paradigm (Multi-Asset Avellaneda-Stoikov / GLFT Optimal Control `r = F - gamma * Sigma * q`):
- Exploits the exact empirical 8x8 covariance structure discovered on Train Chunks 0..11:
  the 5 leaders have pairwise correlation `|rho| <= 0.03` (mutually orthogonal!), so the 8x8 covariance
  matrix decomposes cleanly into THREE 2x2 cointegrated factor blocks + TWO 1x1 standalone blocks:
    * Block 1: `(AVGO, NBIS)` with factor inventory `Q_fac = q_AVGO + 0.4065 * q_NBIS`
    * Block 2: `(NVDA, SNDK)` with factor inventory `Q_fac = q_NVDA + 0.4248 * q_SNDK`
    * Block 3: `(MU,   CRWV)` with factor inventory `Q_fac = q_MU   + 1.1180 * q_CRWV`
    * Standalone: `(VRT)`, `(AMD)`
- Cross-Hedging Reservation Skew + Cubic Barrier GLFT Penalty `gamma_3 * (q / 100)^3`!
"""
from __future__ import annotations

import math
import os
from collections import deque
from typing import Dict, Optional

from strat_common_exec import (
    EPS,
    MAX_OPEN_VOL,
    POS_LIMIT,
    SmartOptibookEngine,
    TICK,
    ceil_tick,
    detect_intact_leader_walls,
    floor_tick,
    r1,
)

LEADERS = ("AMD", "AVGO", "MU", "NVDA", "VRT")
FOLLOWERS = ("CRWV", "NBIS", "SNDK")


class BlockPairGLFTBot(SmartOptibookEngine):
    FOL_POS_LIMIT = 60
    BASE_CLIP = 30
    ENTRY_HSP = 0.040
    EXIT_HSP = 0.037
    GAMMA_ID_FOL = 0.00032
    GAMMA_CUBIC_FOL = 0.018
    GAMMA_FAC = 0.00030
    ALPHA_RATE = 0.0015
    W_OU = {"SNDK": 1.00, "NBIS": 0.85, "CRWV": 0.60}
    MOM_WT = {"SNDK": 0.00, "NBIS": 0.28, "CRWV": 0.28}

    SPECS = {
        "SNDK": ("NVDA", 0.4248, 2.40, 0.50),
        "NBIS": ("AVGO", 0.4065, 0.40, 1.00),
        "CRWV": ("MU",   1.1180, 0.00, 1.00),
    }
    LEAD_TO_FOL = {"NVDA": ("SNDK", 0.4248), "AVGO": ("NBIS", 0.4065), "MU": ("CRWV", 1.1180)}

    LEAD_CFG = {
        "AVGO": (0.085, 0.115, 0.065, 65, 24, False),
        "NVDA": (0.055, 0.095, 0.025, 60, 24, False),
        "VRT":  (0.042, 0.042, 0.022, 65, 30, False),
        "MU":   (0.042, 0.042, 0.022, 65, 30, False),
    }

    def __init__(self, ex, folder=None):
        self._init_core(ex)
        self.alpha: Dict[str, float] = {}
        self.obs: Dict[str, int] = {}
        self.mid_hist: Dict[str, deque] = {s: deque(maxlen=350) for s in self.insts}
        self.lead_hist: Dict[str, deque] = {s: deque(maxlen=650) for s in LEADERS}
        self.lead_ema: Dict[str, Dict[float, float]] = {s: {} for s in LEADERS}
        self.t_start: Optional[float] = None
        raw_sess = float(os.environ.get("SESSION_DURATION_SEC", "0") or 0.0)
        # Only arm final-75s endgame glidepath for real long sessions (>=10 min)
        self.session_sec = raw_sess if raw_sess >= 600.0 else 0.0
        self.last_t: Optional[float] = None

    def _fol_reservation_skew(self, q_fol: int, q_lead: int, beta: float) -> float:
        u = q_fol / 100.0
        q_fac = q_lead + beta * q_fol
        return self.GAMMA_ID_FOL * q_fol + self.GAMMA_CUBIC_FOL * (u * u * u) + self.GAMMA_FAC * beta * q_fac

    def _lead_reservation_skew(self, lead: str, q_lead: int, positions: dict) -> float:
        base_g = 0.0020 if lead == "AMD" else 0.0011
        u = q_lead / 100.0
        skew = base_g * q_lead + 0.012 * (u * u * u)
        if lead in self.LEAD_TO_FOL:
            fol, beta = self.LEAD_TO_FOL[lead]
            q_fol = int(positions.get(fol, 0))
            q_fac = q_lead + beta * q_fol
            skew += max(-0.024, min(0.024, self.GAMMA_FAC * q_fac))
        return skew

    def step(self):
        now = self.now()
        if self.t_start is None:
            self.t_start = now
        dt = 0.20 if self.last_t is None else max(0.05, min(1.0, now - self.last_t))
        self.last_t = now

        cap_scale = 1.0
        endgame_skew_mult = 1.0
        endgame_ioc = False
        if self.session_sec > 0.0:
            rem = self.session_sec - (now - self.t_start)
            if rem <= 75.0:
                cap_scale = max(0.0, (rem - 12.0) / 63.0)
                endgame_skew_mult = 3.0
                endgame_ioc = rem <= 10.0

        books, bbo_mids, intact_hm, lead_px, micro, sobi = {}, {}, {}, {}, {}, {}
        for s in self.insts:
            b, a, _ = self.clean_book(s)
            books[s] = (b, a)
            if b and a:
                bb, bv = b[0]
                ba, av = a[0]
                mid = 0.5 * (bb + ba)
                bbo_mids[s] = mid
                self.mid_hist[s].append((now, mid))
                bvc, avc = min(bv, 110), min(av, 110)
                micro[s] = (bb * avc + ba * bvc) / max(1, bvc + avc) - mid
                cut = 800 if s in FOLLOWERS else 2200
                sb = sum(v for _, v in b if v < cut)
                sa = sum(v for _, v in a if v < cut)
                sobi[s] = (sb - sa) / (sb + sa) if (sb + sa) > 0 else 0.0

                if s in LEADERS:
                    info = detect_intact_leader_walls(b, a)
                    if info is not None:
                        intact_hm[s] = info
                        lead_px[s] = info[0]
                    else:
                        lead_px[s] = mid
                    hm = lead_px[s]
                    for hl in (0.50, 1.00):
                        al = 1.0 - math.exp(-dt * math.log(2.0) / hl)
                        self.lead_ema[s][hl] = (1.0 - al) * self.lead_ema[s].get(hl, hm) + al * hm
                    self.lead_hist[s].append((now, hm, self.lead_ema[s][0.50], self.lead_ema[s][1.00]))

        positions = self.ex.get_positions()
        eff_pos_lim = max(0, int(round(self.FOL_POS_LIMIT * cap_scale)))
        fol_plan = []

        for s in ("NBIS", "CRWV", "SNDK"):
            lead, beta, lag_s, hl_s = self.SPECS[s]
            if s not in bbo_mids or lead not in lead_px:
                continue
            hist = self.lead_hist[lead]
            col = 2 if hl_s == 0.50 else 3
            lag_ema = lead_px[lead]
            if hist:
                lag_ema = hist[0][col]
                for rec in reversed(hist):
                    if rec[0] <= now - lag_s + 1e-6:
                        lag_ema = rec[col]
                        break

            cur_m = bbo_mids[s]
            raw_a = cur_m - beta * lag_ema
            n = self.obs.get(s, 0) + 1
            self.obs[s] = n
            if n == 1:
                self.alpha[s] = raw_a
            elif n <= 20:
                self.alpha[s] = ((n - 1) * self.alpha[s] + raw_a) / n
            else:
                r = 1.0 - (1.0 - self.ALPHA_RATE) ** (dt / 0.20)
                self.alpha[s] = (1.0 - r) * self.alpha[s] + r * raw_a

            u_ou = (self.alpha[s] + beta * lag_ema) - cur_m
            upcoming = beta * (lead_px[lead] - lag_ema)
            mom_term = 0.0
            if self.MOM_WT[s] != 0.0:
                m_1s = cur_m
                for ts, mp in reversed(self.mid_hist[s]):
                    if now - ts >= 0.8:
                        m_1s = mp
                        break
                mom_term = self.MOM_WT[s] * (cur_m - m_1s)

            fv = cur_m + self.W_OU[s] * u_ou + upcoming + mom_term + 0.28 * micro[s] + 0.05 * sobi[s]
            bids, asks = books[s]
            bb, ba = bids[0][0], asks[0][0]
            pos = int(positions.get(s, 0))
            q_lead = int(positions.get(lead, 0))
            res = fv - self._fol_reservation_skew(pos, q_lead, beta) * endgame_skew_mult

            b_hsp = self.ENTRY_HSP if pos >= 0 else self.EXIT_HSP
            a_hsp = self.ENTRY_HSP if pos <= 0 else self.EXIT_HSP
            raw_bp = floor_tick(res - b_hsp)
            raw_ap = ceil_tick(res + a_hsp)
            bp = raw_bp if raw_bp >= ba - EPS else min(raw_bp, r1(bb + TICK))
            ap = raw_ap if raw_ap <= bb + EPS else max(raw_ap, r1(ba - TICK))
            if bp >= ap - EPS:
                if pos >= 0:
                    bp = r1(ap - TICK)
                else:
                    ap = r1(bp + TICK)

            ot_b = ot_a = "limit"
            if endgame_ioc:
                bv = max(0, -pos)
                av = max(0, pos)
                if bv > 0:
                    bp = r1(ba + 0.5)
                    ot_b = "ioc"
                if av > 0:
                    ap = max(TICK, r1(bb - 0.5))
                    ot_a = "ioc"
                fol_plan.append((abs(pos), s, fv, bids, asks, (bp, bv) if bv > 0 else None, (ap, av) if av > 0 else None, ot_b, ot_a))
                continue

            cross_b = sum(v for p, v in asks if p <= bp + EPS)
            cross_a = sum(v for p, v in bids if p >= ap - EPS)

            if cross_b > 0 and pos < eff_pos_lim:
                bv = min(eff_pos_lim - pos, cross_b + self.BASE_CLIP)
            elif fv - bp >= 0.025 and pos < eff_pos_lim:
                bv = min(eff_pos_lim - pos, max(-pos, self.BASE_CLIP) if pos < 0 else self.BASE_CLIP)
            else:
                bv = max(0, -pos)

            if cross_a > 0 and pos > -eff_pos_lim:
                av = min(eff_pos_lim + pos, cross_a + self.BASE_CLIP)
            elif ap - fv >= 0.025 and pos > -eff_pos_lim:
                av = min(eff_pos_lim + pos, max(pos, self.BASE_CLIP) if pos > 0 else self.BASE_CLIP)
            else:
                av = max(0, pos)

            if bv + av > MAX_OPEN_VOL:
                if cross_b > cross_a or pos < 0:
                    bv = min(bv, MAX_OPEN_VOL); av = max(0, min(av, MAX_OPEN_VOL - bv))
                elif cross_a > cross_b or pos > 0:
                    av = min(av, MAX_OPEN_VOL); bv = max(0, min(bv, MAX_OPEN_VOL - av))
                else:
                    bv = min(bv, 100); av = min(av, 100)

            urg = max(cross_b * max(0.01, fv - ba), cross_a * max(0.01, bb - fv))
            fol_plan.append((urg, s, fv, bids, asks, (bp, bv) if bv > 0 else None, (ap, av) if av > 0 else None, ot_b, ot_a))

        fol_plan.sort(key=lambda x: x[0], reverse=True)
        for _, s, fv, bids, asks, wb, wa, ot_b, ot_a in fol_plan:
            self.execute_quote_pair(s, fv, bids, asks, wb, wa, ot_b, ot_a, reserve=0, keep_touch_hyst=not endgame_ioc)

        positions = self.ex.get_positions()
        for s in ("AVGO", "NVDA", "VRT", "MU"):
            if self.budget(reserve=2) <= 0:
                break
            bids, asks = books.get(s, ([], []))
            if not bids or not asks:
                continue
            bb, ba = bids[0][0], asks[0][0]
            pos = int(positions.get(s, 0))
            shsp, mhsp, xhsp, raw_cap, mclip, pure_ioc = self.LEAD_CFG[s]
            cap = int(round(raw_cap * cap_scale))

            if endgame_ioc:
                wb_ioc = (r1(ba + 0.5), -pos) if pos < 0 else None
                wa_ioc = (max(TICK, r1(bb - 0.5)), pos) if pos > 0 else None
                self.execute_quote_pair(s, 0.5 * (bb + ba), bids, asks, wb_ioc, wa_ioc, "ioc", "ioc", reserve=2)
                continue

            if s not in intact_hm:
                if pos == 0:
                    continue
                fv = 0.5 * (bb + ba)
                wb, wa = bb - 1.0, ba + 1.0
            else:
                hm, wb, wa = intact_hm[s]
                fv = hm + 0.22 * micro[s] + 0.03 * sobi[s]

            res = fv - self._lead_reservation_skew(s, pos, positions) * endgame_skew_mult
            sb_px = min(r1(wa - TICK), floor_tick(res - shsp))
            sa_px = max(r1(wb + TICK), ceil_tick(res + shsp))
            cross_b = sum(v for p, v in asks if p <= sb_px + EPS and p < wa - EPS) if s in intact_hm else 0
            cross_a = sum(v for p, v in bids if p >= sa_px - EPS and p > wb + EPS) if s in intact_hm else 0

            want_b = want_a = None
            ot_b = ot_a = "limit"
            if cross_b > 0 and pos < cap:
                if pure_ioc:
                    want_b = (sb_px, min(cap - pos, cross_b)); ot_b = "ioc"
                else:
                    want_b = (sb_px, min(cap - pos, cross_b + mclip))
            elif not pure_ioc and s in intact_hm and pos < cap:
                mb_px = min(r1(wa - TICK), floor_tick(res - mhsp), r1(bb + TICK))
                if mb_px > wb + EPS and mb_px > bb + EPS:
                    want_b = (mb_px, min(mclip, cap - pos))

            if cross_a > 0 and pos > -cap:
                if pure_ioc:
                    want_a = (sa_px, min(cap + pos, cross_a)); ot_a = "ioc"
                else:
                    want_a = (sa_px, min(cap + pos, cross_a + mclip))
            elif not pure_ioc and s in intact_hm and pos > -cap:
                ma_px = max(r1(wb + TICK), ceil_tick(res + mhsp), r1(ba - TICK))
                if ma_px < wa - EPS and ma_px < ba - EPS:
                    want_a = (ma_px, min(mclip, cap + pos))

            if pos > 0 and ot_a != "ioc":
                raw_xa = max(r1(wb + TICK), ceil_tick(res + xhsp))
                exit_a = raw_xa if raw_xa <= bb + EPS else max(raw_xa, r1(ba - TICK))
                want_a = (exit_a, pos) if want_a is None else (min(want_a[0], exit_a), max(pos, want_a[1]))
            elif pos < 0 and ot_b != "ioc":
                raw_xb = min(r1(wa - TICK), floor_tick(res - xhsp))
                exit_b = raw_xb if raw_xb >= ba - EPS else min(raw_xb, r1(bb + TICK))
                want_b = (exit_b, -pos) if want_b is None else (max(want_b[0], exit_b), max(-pos, want_b[1]))

            self.execute_quote_pair(s, fv, bids, asks, want_b, want_a, ot_b, ot_a, reserve=2)
