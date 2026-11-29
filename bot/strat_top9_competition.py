"""Architecture 9: Multi-Team Tight-Book Maker, Wall-Backstop & Counterparty Toxicity Engine (`CompetitionTightBookBot`).

Designed specifically for the 45-team live Optibook competition (`0.10` 1-tick spreads, active sniper
teams + `PrudentPoultry` / `JazzyJellies` noise takers + `LivelyLasagnas` walls) while preserving strong
performance in wide-spread regimes:

1) Hard Taker vs. Maker Decoupling (Eliminates 1-Tick Taker Whipsaw Churn):
   - In tight books (`spread <= 0.15`), NEVER lets `microprice` or `0.8s BBO` flicker trigger a crossing
     taker order, and NEVER crosses the spread just to unwind inventory skew!
   - Fires aggressive `IOC` / crossing sweeps ONLY when pure fundamental leader-lag innovation (`upcoming`
     + verified informed counterparty flow) clears `>= 0.085` net of the opposite touch (`|upcoming| >= 0.06`).

2) Thin-Queue `0.10`-Book Joining + `LivelyLasagnas` Wall-Backstop Asymmetry + Strict Queue Lock:
   - When `spread >= 0.20`: penny-jumps `1` tick inside BBO (`queue = 0`).
   - When `spread == 0.10`: joins `bb` / `ba` on both followers and leaders (`MU`, `VRT`, `NVDA`, `AVGO`)
     when external queue depth is thin (`<= 95` lots — especially when backed 1-2 ticks away by a `>=2200`
     lot `LivelyLasagnas` wall!) and locks queue priority unless `unskewed_fv` turns adverse (`<= 1.8c` edge).

3) Live Glosten-Milgrom Counterparty Toxicity Tracker (`poll_new_trade_ticks` `buyer` / `seller`):
   - Identifies Optiver noise bots (`PrudentPoultry`, `JazzyJellies`, `GroovyGrapefruits`) and fades their
     prints instead of chasing 1-tick BBO flicker.
   - Learns online `5.0s` markouts per competing team name; when a positive-markout sharp team sweeps `>=15`
     lots, triggers a `1.2s` adverse-selection shield on the vulnerable side and leans Fair Value with them.

4) 30-Second Rolling Window `(lag_ema, fol_hm)` Adaptive Beta + Pair-GLFT Cross-Hedging + Endgame Flatten:
   - Inherits `Window30RegimeGLFTBot`'s gauge-invariant 30s slope-break tracker, `2x2` Pair-GLFT skew, and
     `SESSION_DURATION_SEC` final-75s endgame flattener.
"""
from __future__ import annotations

import math
from collections import defaultdict, deque
from typing import Dict, List, Optional, Tuple

from strat_common_exec import (
    EPS,
    MAX_OPEN_VOL,
    POS_LIMIT,
    TICK,
    ceil_tick,
    detect_follower_walls,
    detect_intact_leader_walls,
    floor_tick,
    r1,
)
from strat_top3_pair_glft import FOLLOWERS, LEADERS
from strat_top8_regime30_glft import Window30RegimeGLFTBot

NOISE_BOTS = frozenset({"PrudentPoultry", "JazzyJellies"})
ORACLE_BOT = "GroovyGrapefruits"
HOUSE_MM = "LivelyLasagnas"


class CounterpartyToxicityEngine:
    """Online 5-second markout learner per live Optibook participant (`buyer` / `seller`)."""

    def __init__(self):
        self.pending: deque = deque(maxlen=2500)  # (ts, inst, side_sign, price, vol, actor)
        self.sum_w: Dict[str, float] = defaultdict(lambda: 20.0)
        # Prior: noise bots slightly negative markout; unknown teams neutral 0.0
        self.sum_mk: Dict[str, float] = defaultdict(float)
        for nb in NOISE_BOTS:
            self.sum_w[nb] = 200.0
            self.sum_mk[nb] = -4.0  # -0.02/lot prior

    def on_ticks(self, now: float, inst: str, ticks: list, cur_mid: Optional[float]) -> Tuple[float, float, int]:
        """Process new public trade ticks for `inst`.
        Returns `(sharp_signed_vol, noise_signed_vol, toxic_shield_dir)` where `toxic_shield_dir` in {-1, 0, +1}."""
        # 1) Resolve matured >= 5.0s pending trades when cur_mid is available
        if cur_mid is not None:
            still = deque()
            while self.pending:
                ts, p_inst, sgn, px, vol, actor = self.pending[0]
                if now - ts < 5.0:
                    break
                self.pending.popleft()
                if p_inst == inst:
                    mk = sgn * (cur_mid - px)
                    w = min(40.0, float(vol))
                    self.sum_w[actor] = 0.995 * self.sum_w[actor] + w
                    self.sum_mk[actor] = 0.995 * self.sum_mk[actor] + w * mk
                elif now - ts < 12.0:
                    still.append((ts, p_inst, sgn, px, vol, actor))
            while still:
                self.pending.appendleft(still.pop())

        sharp_sv = 0.0
        noise_sv = 0.0
        shield_dir = 0

        for t in ticks:
            ag = getattr(t, "aggressor_side", "")
            if ag not in ("bid", "ask"):
                continue
            sgn = 1.0 if ag == "bid" else -1.0
            vol = float(getattr(t, "volume", 0) or 0)
            px = float(getattr(t, "price", 0.0) or 0.0)
            if vol <= 0 or px <= 0:
                continue
            buyer = str(getattr(t, "buyer", "") or "")
            seller = str(getattr(t, "seller", "") or "")
            actor = buyer if ag == "bid" else seller

            if actor in NOISE_BOTS:
                noise_sv += sgn * vol
                continue

            if actor and actor != HOUSE_MM:
                self.pending.append((now, inst, sgn, px, vol, actor))
                avg_mk = self.sum_mk[actor] / max(1.0, self.sum_w[actor])
                if avg_mk >= 0.020:
                    sharp_sv += sgn * vol * min(2.0, 1.0 + 10.0 * avg_mk)
                    if vol >= 15:
                        shield_dir = 1 if sgn > 0 else -1
                elif avg_mk <= -0.015:
                    noise_sv += sgn * vol
                else:
                    sharp_sv += 0.25 * sgn * vol
            else:
                # Anonymous ticks (live API / backtest CSVs carry no buyer/seller): no counterparty info,
                # so contribute NO sharp/noise signal (treating all anonymous aggressors as sharp = noise chasing).
                continue

        return sharp_sv, noise_sv, shield_dir


class CompetitionTightBookBot(Window30RegimeGLFTBot):
    POLLS_TRADE_TICKS = True

    FOL_POS_LIMIT = 60
    BASE_CLIP = 28
    ENTRY_HSP = 0.044
    EXIT_HSP = 0.036

    # Strict Taker Hurdles in tight <=0.15 books (stops 1-tick taker whipsaw churn!)
    TIGHT_SWEEP_EDGE = 0.085       # Must clear opposite touch by >= 8.5c of CLEAN fundamental edge!
    TIGHT_MIN_UPCOMING = 0.055     # Requires genuine recent leader move (never cross on static book noise!)
    MAX_JOIN_QUEUE_FOL = 140       # Join 0.10 BBO on followers only when existing queue <= 140 lots
    MAX_JOIN_QUEUE_LEAD = 90       # Join 0.10 BBO on leaders only when existing queue <= 90 lots

    # (sweep_hsp, maker_hsp, exit_hsp, cap, mclip, pure_ioc)
    LEAD_CFG = {
        "AVGO": (0.090, 0.105, 0.055, 60, 22, False),
        "NVDA": (0.065, 0.080, 0.025, 60, 24, False),
        "VRT":  (0.048, 0.045, 0.020, 65, 28, False),
        "MU":   (0.048, 0.045, 0.020, 65, 28, False),
    }

    def __init__(self, ex, folder=None):
        super().__init__(ex, folder)
        self.cp_engine = CounterpartyToxicityEngine()
        self.sharp_flow: Dict[str, float] = {s: 0.0 for s in self.insts}
        self.noise_flow: Dict[str, float] = {s: 0.0 for s in self.insts}
        self.shield_until: Dict[str, Tuple[float, int]] = {}  # inst -> (expiry_t, +1 buy sweep / -1 sell sweep)

    def _queue_locked_pair(
        self,
        inst: str,
        unskewed_fv: float,
        bids: List[Tuple[float, int]],
        asks: List[Tuple[float, int]],
        want_b: Optional[Tuple[float, int]],
        want_a: Optional[Tuple[float, int]],
        ot_b: str = "limit",
        ot_a: str = "limit",
        reserve: int = 0,
        shield_dir: int = 0,
    ):
        """Queue-priority lock for competitive 0.10 books:
        - Pulls vulnerable resting quote immediately if a sharp counterparty sweep (`shield_dir`) just fired
          OR if `unskewed_fv` moved within `1.8c` of our resting price.
        - Preserves resting BBO queue position against tiny 1-tick reservation wiggles."""
        if shield_dir > 0 and want_a is not None and ot_a == "limit" and bids and want_a[0] > bids[0][0] + EPS:
            # Sharp informed buyer just swept asks -> step ask back 1 tick out of harm's way!
            want_a = (r1(want_a[0] + TICK), want_a[1])
        elif shield_dir < 0 and want_b is not None and ot_b == "limit" and asks and want_b[0] < asks[0][0] - EPS:
            want_b = (max(TICK, r1(want_b[0] - TICK)), want_b[1])

        self.execute_quote_pair(
            inst,
            unskewed_fv,
            bids,
            asks,
            want_b,
            want_a,
            ot_b,
            ot_a,
            reserve=reserve,
            keep_touch_hyst=(ot_b == "limit" and ot_a == "limit"),
        )

    def step(self):
        now = self.now()
        if self.t_start is None:
            self.t_start = now
        dt = 0.05 if self.last_t is None else max(0.005, min(1.0, now - self.last_t))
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

        books, bbo_mids, intact_hm, fol_hm, lead_px, micro, sobi = {}, {}, {}, {}, {}, {}, {}
        decay_flow = math.exp(-dt / 1.0)

        for s in self.insts:
            b, a, _ = self.clean_book(s)
            books[s] = (b, a)
            mid = None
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
                else:
                    finfo = detect_follower_walls(b, a)
                    if finfo is not None:
                        fol_hm[s] = finfo[0]

            ticks = self.ex.poll_new_trade_ticks(s) if hasattr(self.ex, "poll_new_trade_ticks") else []
            sh_v, ns_v, sh_dir = self.cp_engine.on_ticks(now, s, ticks, mid)
            self.sharp_flow[s] = decay_flow * self.sharp_flow.get(s, 0.0) + sh_v
            self.noise_flow[s] = decay_flow * self.noise_flow.get(s, 0.0) + ns_v
            if sh_dir != 0:
                self.shield_until[s] = (now + 1.20, sh_dir)

        positions = self.ex.get_positions()
        eff_pos_lim = max(0, int(round(self.FOL_POS_LIMIT * cap_scale)))
        fol_plan = []
        live_betas: Dict[str, float] = {}

        for s in ("NBIS", "CRWV", "SNDK"):
            lead, b0, lag_s, hl_s = self.SPECS[s]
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
            bids, asks = books[s]
            bb, ba = bids[0][0], asks[0][0]
            spread = ba - bb
            is_tight_book = spread <= 0.15

            trk = self.trackers[s]
            trk.push_step(now, lag_ema, fol_hm.get(s, cur_m), spread / TICK, self.last_u_ou.get(s))
            b_old, b_new, lvl_break = trk.evaluate_30s_regime(now)
            if s in self.alpha_c and abs(b_new - b_old) > 1e-9 and trk.x0 is not None:
                self.alpha_c[s] -= (b_new - b_old) * (lag_ema - trk.x0)
            beta = b_new
            live_betas[s] = beta

            x_ref = trk.x0 if trk.x0 is not None else lag_ema
            raw_ac = cur_m - beta * (lag_ema - x_ref)
            n = self.obs.get(s, 0) + 1
            self.obs[s] = n
            if n == 1:
                self.alpha_c[s] = raw_ac
            elif n <= 20:
                self.alpha_c[s] = ((n - 1) * self.alpha_c[s] + raw_ac) / n
            else:
                base_r = 0.0080 if lvl_break else self.ALPHA_RATE
                r = 1.0 - (1.0 - base_r) ** (dt / 0.20)
                self.alpha_c[s] = (1.0 - r) * self.alpha_c[s] + r * raw_ac

            u_ou = (self.alpha_c[s] + beta * (lag_ema - x_ref)) - cur_m
            self.last_u_ou[s] = u_ou
            upcoming = beta * (lead_px[lead] - lag_ema)

            # Counterparty-aware flow adjustment: follow sharp teams, fade noise bots!
            sharp_imp = 0.045 * math.tanh(self.sharp_flow[s] / 45.0)
            noise_fade = -0.015 * math.tanh(self.noise_flow[s] / 40.0)

            mom_term = 0.0
            # In a tight 0.10 book dominated by PrudentPoultry/JazzyJellies, suppress noisy BBO mom unless leader moved!
            if self.MOM_WT[s] != 0.0 and (not is_tight_book or abs(upcoming) >= 0.05):
                m_1s = cur_m
                for ts, mp in reversed(self.mid_hist[s]):
                    if now - ts >= 0.8:
                        m_1s = mp
                        break
                mom_term = self.MOM_WT[s] * (cur_m - m_1s)

            clean_fv = cur_m + self.W_OU[s] * u_ou + upcoming + sharp_imp
            fv = clean_fv + mom_term + noise_fade + (0.18 if is_tight_book else 0.28) * micro[s] + 0.05 * sobi[s]

            pos = int(positions.get(s, 0))
            q_lead = int(positions.get(lead, 0))
            p_stress = self._p_regime_stress(trk, abs(sobi[s]))
            hsp_mult = 0.92 + 0.32 * p_stress
            gam_mult = 0.92 + 0.38 * p_stress

            skew = self._fol_reservation_skew(pos, q_lead, beta) * endgame_skew_mult * gam_mult
            res = fv - skew
            clean_res = clean_fv - skew

            if endgame_ioc:
                bv = max(0, -pos)
                av = max(0, pos)
                bp = r1(ba + 0.5) if bv > 0 else bb
                ap = max(TICK, r1(bb - 0.5)) if av > 0 else ba
                fol_plan.append((abs(pos), s, fv, bids, asks, (bp, bv) if bv > 0 else None, (ap, av) if av > 0 else None, "ioc", "ioc", 0))
                continue

            eff_entry_hsp = 0.052 if is_tight_book else self.ENTRY_HSP
            b_hsp = (eff_entry_hsp if pos >= 0 else self.EXIT_HSP) * hsp_mult
            a_hsp = (eff_entry_hsp if pos <= 0 else self.EXIT_HSP) * hsp_mult
            raw_bp = floor_tick(res - b_hsp)
            raw_ap = ceil_tick(res + a_hsp)

            # HARD TAKER GATE IN TIGHT BOOKS:
            # Never cross ba/bb in a 0.10 spread unless clean_res clears touch by >= TIGHT_SWEEP_EDGE AND leader moved!
            allow_cross_b = (not is_tight_book) or (
                (clean_res - ba) >= self.TIGHT_SWEEP_EDGE and (upcoming >= self.TIGHT_MIN_UPCOMING or self.sharp_flow[s] >= 25.0)
            )
            allow_cross_a = (not is_tight_book) or (
                (bb - clean_res) >= self.TIGHT_SWEEP_EDGE and (upcoming <= -self.TIGHT_MIN_UPCOMING or self.sharp_flow[s] <= -25.0)
            )

            if raw_bp >= ba - EPS:
                bp = raw_bp if allow_cross_b else r1(ba - TICK)
            else:
                bp = min(raw_bp, r1(bb + TICK))

            if raw_ap <= bb + EPS:
                ap = raw_ap if allow_cross_a else r1(bb + TICK)
            else:
                ap = max(raw_ap, r1(ba - TICK))

            if bp >= ap - EPS:
                if pos >= 0:
                    bp = r1(ap - TICK)
                else:
                    ap = r1(bp + TICK)

            cross_b = sum(v for p, v in asks if p <= bp + EPS)
            cross_a = sum(v for p, v in bids if p >= ap - EPS)

            # Queue-depth filter in tight 0.10 books: don't join new entry behind >140 lots of slow queue
            b_q_ok = (not is_tight_book) or (bp > bb + EPS) or (bids[0][1] <= self.MAX_JOIN_QUEUE_FOL) or (pos < 0)
            a_q_ok = (not is_tight_book) or (ap < ba - EPS) or (asks[0][1] <= self.MAX_JOIN_QUEUE_FOL) or (pos > 0)

            if cross_b > 0 and pos < eff_pos_lim:
                bv = min(eff_pos_lim - pos, cross_b + self.BASE_CLIP)
            elif fv - bp >= 0.025 and pos < eff_pos_lim and b_q_ok:
                bv = min(eff_pos_lim - pos, max(-pos, self.BASE_CLIP) if pos < 0 else self.BASE_CLIP)
            else:
                bv = max(0, -pos)

            if cross_a > 0 and pos > -eff_pos_lim:
                av = min(eff_pos_lim + pos, cross_a + self.BASE_CLIP)
            elif ap - fv >= 0.025 and pos > -eff_pos_lim and a_q_ok:
                av = min(eff_pos_lim + pos, max(pos, self.BASE_CLIP) if pos > 0 else self.BASE_CLIP)
            else:
                av = max(0, pos)

            if bv + av > MAX_OPEN_VOL:
                if cross_b > cross_a or pos < 0:
                    bv = min(bv, MAX_OPEN_VOL); av = max(0, min(av, MAX_OPEN_VOL - bv))
                elif cross_a > cross_b or pos > 0:
                    av = min(av, MAX_OPEN_VOL); bv = max(0, min(av, MAX_OPEN_VOL - av))
                else:
                    bv = min(bv, 100); av = min(av, 100)

            sh_exp, sh_d = self.shield_until.get(s, (0.0, 0))
            active_sh = sh_d if now < sh_exp else 0
            urg = max(cross_b * max(0.01, fv - ba), cross_a * max(0.01, bb - fv))
            fol_plan.append((urg, s, fv, bids, asks, (bp, bv) if bv > 0 else None, (ap, av) if av > 0 else None, "limit", "limit", active_sh))

        fol_plan.sort(key=lambda x: x[0], reverse=True)
        for _, s, fv, bids, asks, wb, wa, ot_b, ot_a, sh_d in fol_plan:
            self._queue_locked_pair(s, fv, bids, asks, wb, wa, ot_b, ot_a, reserve=0, shield_dir=sh_d)

        for lead, (fol, _) in list(self.LEAD_TO_FOL.items()):
            if fol in live_betas:
                self.LEAD_TO_FOL[lead] = (fol, live_betas[fol])

        # Leaders: Wide-Corridor Penny-Jump + Tight-Book Thin-Queue Wall-Backstop Maker!
        positions = self.ex.get_positions()
        for s in ("AVGO", "NVDA", "VRT", "MU"):
            if self.budget(reserve=2) <= 0:
                break
            bids, asks = books.get(s, ([], []))
            if not bids or not asks:
                continue
            bb, bv0 = bids[0]
            ba, av0 = asks[0]
            spread = ba - bb
            is_tight_book = spread <= 0.15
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
                sharp_imp_l = 0.03 * math.tanh(self.sharp_flow[s] / 50.0)
                fv = hm + (0.15 if is_tight_book else 0.22) * micro[s] + 0.03 * sobi[s] + sharp_imp_l

            res = fv - self._lead_reservation_skew(s, pos, positions) * endgame_skew_mult
            # Require wider crossing edge in tight multi-team books so we never sweep thin noise!
            eff_shsp = max(shsp, 0.095) if is_tight_book else shsp
            sb_px = min(r1(wa - TICK), floor_tick(res - eff_shsp))
            sa_px = max(r1(wb + TICK), ceil_tick(res + eff_shsp))
            cross_b = sum(v for p, v in asks if p <= sb_px + EPS and p < wa - EPS) if s in intact_hm else 0
            cross_a = sum(v for p, v in bids if p >= sa_px - EPS and p > wb + EPS) if s in intact_hm else 0

            want_b = want_a = None
            ot_b = ot_a = "limit"
            sh_exp, sh_d = self.shield_until.get(s, (0.0, 0))
            active_sh = sh_d if now < sh_exp else 0

            if cross_b > 0 and pos < cap:
                if pure_ioc:
                    want_b = (sb_px, min(cap - pos, cross_b))
                    ot_b = "ioc"
                else:
                    want_b = (sb_px, min(cap - pos, cross_b + mclip))
            elif not pure_ioc and s in intact_hm and pos < cap:
                mb_px = min(r1(wa - TICK), floor_tick(res - mhsp), r1(bb + TICK))
                if mb_px > wb + EPS and mb_px > bb + EPS:
                    # Wide spread: penny-jump to queue=0!
                    want_b = (mb_px, min(mclip, cap - pos))
                elif (
                    is_tight_book
                    and s in ("MU", "VRT")
                    and active_sh >= 0
                    and bv0 <= self.MAX_JOIN_QUEUE_LEAD
                    and bb > wb - EPS
                    and bb <= res - 0.045
                    and (av0 >= 1500 or (wa - bb) <= 0.30)
                ):
                    # Tight 0.10 spread: join thin student bid queue (<=90 lots) when backed by fair value / wall!
                    want_b = (bb, min(mclip, cap - pos))

            if cross_a > 0 and pos > -cap:
                if pure_ioc:
                    want_a = (sa_px, min(cap + pos, cross_a))
                    ot_a = "ioc"
                else:
                    want_a = (sa_px, min(cap + pos, cross_a + mclip))
            elif not pure_ioc and s in intact_hm and pos > -cap:
                ma_px = max(r1(wb + TICK), ceil_tick(res + mhsp), r1(ba - TICK))
                if ma_px < wa - EPS and ma_px < ba - EPS:
                    want_a = (ma_px, min(mclip, cap + pos))
                elif (
                    is_tight_book
                    and s in ("MU", "VRT")
                    and active_sh <= 0
                    and av0 <= self.MAX_JOIN_QUEUE_LEAD
                    and ba < wa + EPS
                    and ba >= res + 0.045
                    and (bv0 >= 1500 or (ba - wb) <= 0.30)
                ):
                    # Tight 0.10 spread (e.g. MU 3071@72.5 / 21@72.6): join thin ask queue backed by 3000-lot bid wall!
                    want_a = (ba, min(mclip, cap + pos))

            # Passive-only unwinds in tight books (never pay taker spread to unwind normal inventory!)
            if pos > 0 and ot_a != "ioc":
                raw_xa = max(r1(wb + TICK), ceil_tick(res + xhsp))
                if is_tight_book and raw_xa <= bb + EPS:
                    exit_a = r1(bb + TICK)
                else:
                    exit_a = raw_xa if raw_xa <= bb + EPS else max(raw_xa, r1(ba - TICK))
                want_a = (exit_a, pos) if want_a is None else (min(want_a[0], exit_a), max(pos, want_a[1]))
            elif pos < 0 and ot_b != "ioc":
                raw_xb = min(r1(wa - TICK), floor_tick(res - xhsp))
                if is_tight_book and raw_xb >= ba - EPS:
                    exit_b = r1(ba - TICK)
                else:
                    exit_b = raw_xb if raw_xb >= ba - EPS else min(raw_xb, r1(bb + TICK))
                want_b = (exit_b, -pos) if want_b is None else (max(want_b[0], exit_b), max(-pos, want_b[1]))

            self._queue_locked_pair(s, fv, bids, asks, want_b, want_a, ot_b, ot_a, reserve=2, shield_dir=active_sh)
