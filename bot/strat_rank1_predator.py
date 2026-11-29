"""Rank-1 Live Competition Strategy (`Rank1PredatorBot`).

Engineered from live 47-team counterparty & orderbook forensics (`trades_named.csv` + `lab_28_210008`):
1) Exact Optiver House Bot Role Separation:
   - `GroovyGrapefruits` = INFORMED LEADER ORACLE (+$0.57/sh 1s Taker markout on AMD/AVGO/MU/NVDA/VRT).
     Follows its Taker sweeps immediately on both the leader and paired follower, and shields passive quotes.
   - `PrudentPoultry` (followers) & `JazzyJellies` (leaders) = 100% NOISE TAKERS.
     Harvests their 1,800 lots/min flow via BBO market making and fades their transient impact.
   - `LivelyLasagnas` = Lagging follower market maker on CRWV/NBIS/SNDK & 3000-lot wall anchor on leaders.
     Snipes its stale follower quotes via clean `IOC` orders on leader innovations.

2) Calibrated Multi-Team Betas + Fast Online 5s-Return & 30s-Window Beta Tracking:
   - Initialized to live multi-team empirical betas (`NBIS<-AVGO: 0.28`, `CRWV<-MU: 0.82`, `SNDK<-NVDA: 0.36`)
     with continuous gauge-invariant online adaptation (`sxx >= 0.40`, zero reliance on >=850 follower walls).

3) Fast `7-10s` Holding-Time Inventory Turnover (50-80 zero-crossings / 5m):
   - Strong inventory skew + holding-time urgency skew ensures fills immediately quote at top-of-book (`ba`
     when long, `bb` when short) to monetize spread + markout instead of sitting pinned at +-60 lots.

4) All 8 Instruments Active under Strict `<= 23 req/s` Sliding-Window Budget:
   - Followers (`NBIS`, `CRWV`, `SNDK`): Cross-asset `IOC` lead-lag sniper + BBO noise-taker harvester.
   - Leaders (`MU`, `VRT`, `AMD`, `NVDA`, `AVGO`): `0.20`-spread penny-jumper + wall-backed `0.10` thin-queue
     BBO maker + intact-wall / oracle `IOC` dislocation sniper.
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

ORACLE_BOT = "GroovyGrapefruits"
NOISE_BOTS = frozenset({"PrudentPoultry", "JazzyJellies"})
HOUSE_MM = "LivelyLasagnas"


class LiveCounterpartyOracle:
    """Real-time counterparty classifier for named ticks (graceful no-op when anonymous)."""

    def __init__(self):
        self.pending: deque = deque(maxlen=3000)  # (ts, inst, sgn, px, vol, actor)
        self.sum_w: Dict[str, float] = defaultdict(lambda: 16.0)
        self.sum_mk: Dict[str, float] = defaultdict(float)
        for nb in NOISE_BOTS:
            self.sum_w[nb] = 300.0
            self.sum_mk[nb] = -9.0  # -0.03/sh noise prior
        self.sum_w[ORACLE_BOT] = 300.0
        self.sum_mk[ORACLE_BOT] = 150.0  # +0.50/sh oracle prior

    def on_ticks(
        self, now: float, inst: str, ticks: list, cur_mid: Optional[float]
    ) -> Tuple[float, float, float, int]:
        """Returns `(oracle_sv, sharp_sv, noise_sv, shield_dir)`."""
        if cur_mid is not None:
            still = deque()
            while self.pending:
                ts, p_inst, sgn, px, vol, actor = self.pending[0]
                if now - ts < 3.0:
                    break
                self.pending.popleft()
                if p_inst == inst:
                    mk = sgn * (cur_mid - px)
                    w = min(50.0, float(vol))
                    self.sum_w[actor] = 0.995 * self.sum_w[actor] + w
                    self.sum_mk[actor] = 0.995 * self.sum_mk[actor] + w * mk
                elif now - ts < 10.0:
                    still.append((ts, p_inst, sgn, px, vol, actor))
            while still:
                self.pending.appendleft(still.pop())

        oracle_sv = 0.0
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
            if not actor:
                continue

            if actor == ORACLE_BOT:
                oracle_sv += sgn * vol
                shield_dir = 1 if sgn > 0 else -1
                continue

            if actor in NOISE_BOTS:
                noise_sv += sgn * vol
                continue

            if actor != HOUSE_MM:
                self.pending.append((now, inst, sgn, px, vol, actor))
                avg_mk = self.sum_mk[actor] / max(1.0, self.sum_w[actor])
                if avg_mk >= 0.022:
                    sharp_sv += sgn * vol * min(2.2, 1.0 + 12.0 * avg_mk)
                    if vol >= 15:
                        shield_dir = 1 if sgn > 0 else -1
                elif avg_mk <= -0.015:
                    noise_sv += sgn * vol
                else:
                    sharp_sv += 0.20 * sgn * vol

        return oracle_sv, sharp_sv, noise_sv, shield_dir


class FastReturnBetaEstimator:
    """Online EWMA 4-second return covariance estimator (`beta = Cov(dF, dL) / Var(dL)`)."""

    def __init__(self, b0: float, b_min: float = 0.16, b_max: float = 1.45):
        self.b_cur = b0
        self.b_min = b_min
        self.b_max = b_max
        self.s_xx = 1.50
        self.s_xy = 1.50 * b0
        self.hist: deque = deque(maxlen=120)  # (t, lead_m, fol_m)
        self.last_sample_t = -999.0

    def update(self, now: float, lead_m: float, fol_m: float) -> float:
        if now - self.last_sample_t < 0.25:
            return self.b_cur
        self.last_sample_t = now
        self.hist.append((now, lead_m, fol_m))
        ref_l = ref_f = None
        for ts, lm, fm in reversed(self.hist):
            if now - ts >= 4.0:
                ref_l, ref_f = lm, fm
                break
        if ref_l is not None and ref_f is not None:
            dl = lead_m - ref_l
            df = fol_m - ref_f
            if abs(dl) >= 0.08:
                decay = 0.985
                w = min(1.0, dl * dl)
                self.s_xx = decay * self.s_xx + w
                self.s_xy = decay * self.s_xy + w * (df / dl) * abs(dl) / max(0.08, abs(dl))
                # Exact weighted OLS update: s_xx = sum(dl^2), s_xy = sum(dl * df)
                self.b_cur = max(self.b_min, min(self.b_max, self.s_xy / max(1e-6, self.s_xx)))
        return self.b_cur


class Rank1PredatorBot(Window30RegimeGLFTBot):
    MAX_REQ = 23  # Leave 2 req/s safety buffer below Optibook's 25 req/s disconnect ceiling
    POLLS_TRADE_TICKS = True

    FOL_POS_LIMIT = 55
    BASE_CLIP = 26
    ENTRY_HSP = 0.044
    EXIT_HSP = 0.022  # Tight exit half-spread -> immediate top-of-book passive unwind!

    # Fast 7-10s inventory turnover skew (prevents sitting pinned at +-60 lots!)
    GAMMA_ID_FOL = 0.00105
    GAMMA_CUBIC_FOL = 0.028
    GAMMA_FAC = 0.00038
    ALPHA_RATE = 0.0120  # ~11.5s half-life at dt=0.20 so intercept never drifts stale

    W_OU = {"SNDK": 0.90, "NBIS": 0.85, "CRWV": 0.78}
    MOM_WT = {"SNDK": 0.00, "NBIS": 0.15, "CRWV": 0.15}

    # Calibrated to live multi-team empirical betas & optimal lags (`lab_28_210008` + `trades_named.csv`)
    SPECS = {
        "NBIS": ("AVGO", 0.285, 0.45, 0.50),
        "CRWV": ("MU",   0.820, 0.30, 0.50),
        "SNDK": ("NVDA", 0.355, 1.60, 0.50),
    }
    LEAD_TO_FOL = {"AVGO": ("NBIS", 0.285), "MU": ("CRWV", 0.820), "NVDA": ("SNDK", 0.355)}

    # Tight-book IOC sniper hurdles (captures LivelyLasagnas lag without 1-tick noise whipsaw)
    TIGHT_SWEEP_EDGE = 0.036       # Clean edge >= 3.6c past opposite touch (8.6c from mid in 0.10 spread)
    TIGHT_MIN_UPCOMING = 0.038     # Genuine recent leader innovation required
    MAX_JOIN_QUEUE_FOL = 250       # Join 0.10 BBO on followers up to 250 lots (harvests PrudentPoultry!)

    LEAD_LOOP = ("MU", "VRT", "AMD", "NVDA", "AVGO")

    # (sweep_hsp, maker_hsp, exit_hsp, cap, mclip, max_join_q)
    LEAD_CFG_R1 = {
        "MU":   (0.052, 0.044, 0.018, 55, 24, 230),
        "VRT":  (0.052, 0.044, 0.018, 55, 24, 230),
        "AMD":  (0.062, 0.054, 0.020, 45, 20, 95),
        "NVDA": (0.062, 0.054, 0.020, 45, 20, 105),
        "AVGO": (0.075, 0.062, 0.022, 45, 18, 95),
    }

    def __init__(self, ex, folder=None):
        super().__init__(ex, folder)
        self.cp_oracle = LiveCounterpartyOracle()
        self.ret_betas: Dict[str, FastReturnBetaEstimator] = {
            "NBIS": FastReturnBetaEstimator(0.285, 0.18, 0.65),
            "CRWV": FastReturnBetaEstimator(0.820, 0.40, 1.35),
            "SNDK": FastReturnBetaEstimator(0.355, 0.20, 0.95),
        }
        # Sync FastReturnBetaEstimator properly as weighted OLS: s_xx = sum(dl^2), s_xy = sum(dl*df)
        for s, est in self.ret_betas.items():
            b0 = self.SPECS[s][1]
            est.s_xx = 1.20
            est.s_xy = 1.20 * b0

        self.oracle_flow: Dict[str, float] = {s: 0.0 for s in self.insts}
        self.sharp_flow: Dict[str, float] = {s: 0.0 for s in self.insts}
        self.noise_flow: Dict[str, float] = {s: 0.0 for s in self.insts}
        self.shield_until: Dict[str, Tuple[float, int]] = {}
        self.pos_since: Dict[str, Tuple[int, float]] = {}  # inst -> (sign, timestamp)
        self.snipe_count: int = 0

    def _update_ret_beta(self, s: str, now: float, lead_m: float, fol_m: float) -> float:
        est = self.ret_betas[s]
        if now - est.last_sample_t < 0.25:
            return est.b_cur
        est.last_sample_t = now
        est.hist.append((now, lead_m, fol_m))
        for ts, lm, fm in reversed(est.hist):
            if now - ts >= 4.0:
                dl = lead_m - lm
                df = fol_m - fm
                if abs(dl) >= 0.10:
                    w = min(1.5, dl * dl)
                    est.s_xx = 0.988 * est.s_xx + w
                    est.s_xy = 0.988 * est.s_xy + (w / (dl * dl)) * (dl * df)
                    est.b_cur = max(est.b_min, min(est.b_max, est.s_xy / max(1e-6, est.s_xx)))
                break
        return est.b_cur

    def _hold_urgency_skew(self, s: str, pos: int, now: float) -> float:
        if pos == 0:
            self.pos_since.pop(s, None)
            return 0.0
        sgn = 1 if pos > 0 else -1
        prev = self.pos_since.get(s)
        if prev is None or prev[0] != sgn:
            self.pos_since[s] = (sgn, now)
            return 0.0
        held = now - prev[1]
        if held <= 4.0:
            return 0.0
        # Ramp up to +-3.6c extra unwind urgency between 4s and 13s so inventory turns over like team-043!
        return sgn * min(0.036, 0.0040 * (held - 4.0))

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
        if shield_dir > 0 and want_a is not None and ot_a == "limit" and bids and want_a[0] > bids[0][0] + EPS:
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
        dt = 0.025 if self.last_t is None else max(0.003, min(1.0, now - self.last_t))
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
        decay_fast = math.exp(-dt / 0.85)
        decay_oracle = math.exp(-dt / 1.40)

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
                bvc, avc = min(bv, 120), min(av, 120)
                micro[s] = (bb * avc + ba * bvc) / max(1, bvc + avc) - mid
                cut = 800 if s in FOLLOWERS else 2200
                sb = sum(v for _, v in b if v < cut)
                sa = sum(v for _, v in a if v < cut)
                sobi[s] = (sb - sa) / (sb + sa) if (sb + sa) > 0 else 0.0

                if s in LEADERS:
                    info = detect_intact_leader_walls(b, a)
                    if info is not None:
                        intact_hm[s] = info
                        # Blend wall mid with BBO mid when corridor is wide so fast leader impulses register immediately!
                        lead_px[s] = 0.35 * info[0] + 0.65 * mid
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
            or_v, sh_v, ns_v, sh_dir = self.cp_oracle.on_ticks(now, s, ticks, mid)
            self.oracle_flow[s] = decay_oracle * self.oracle_flow.get(s, 0.0) + or_v
            self.sharp_flow[s] = decay_fast * self.sharp_flow.get(s, 0.0) + sh_v
            self.noise_flow[s] = decay_fast * self.noise_flow.get(s, 0.0) + ns_v
            if sh_dir != 0:
                self.shield_until[s] = (now + 1.10, sh_dir)

        positions = self.ex.get_positions()
        gross_pos = sum(abs(int(v)) for v in positions.values())
        gross_scale = 0.65 if gross_pos >= 210 else (0.85 if gross_pos >= 165 else 1.0)
        eff_pos_lim = max(0, int(round(self.FOL_POS_LIMIT * cap_scale * gross_scale)))
        fol_plan = []
        live_betas: Dict[str, float] = {}

        # --- 1) FOLLOWERS: Cross-Asset Lead-Lag IOC Sniper + Fast-Turnover BBO Maker ---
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

            # Combine 30s level tracker with responsive 4s return beta estimator
            trk = self.trackers[s]
            trk.push_step(now, lag_ema, fol_hm.get(s, cur_m), spread / TICK, self.last_u_ou.get(s))
            b_old_trk, b_trk, lvl_break = trk.evaluate_30s_regime(now)
            b_ret = self._update_ret_beta(s, now, bbo_mids.get(lead, lead_px[lead]), cur_m)
            prev_beta = live_betas.get(s, getattr(self, "_prev_beta_" + s, b0))
            beta = 0.65 * b_ret + 0.35 * b_trk
            setattr(self, "_prev_beta_" + s, beta)
            if s in self.alpha_c and abs(beta - prev_beta) > 1e-9 and trk.x0 is not None:
                self.alpha_c[s] -= (beta - prev_beta) * (lag_ema - trk.x0)
            live_betas[s] = beta

            x_ref = trk.x0 if trk.x0 is not None else lag_ema
            raw_ac = cur_m - beta * (lag_ema - x_ref)
            n = self.obs.get(s, 0) + 1
            self.obs[s] = n
            is_warm = (now - self.t_start) >= 3.0 and n >= 30
            if n == 1:
                self.alpha_c[s] = raw_ac
            elif not is_warm:
                self.alpha_c[s] = ((n - 1) * self.alpha_c[s] + raw_ac) / n
            else:
                base_r = 0.0250 if lvl_break else self.ALPHA_RATE
                r = 1.0 - (1.0 - base_r) ** (dt / 0.20)
                self.alpha_c[s] = (1.0 - r) * self.alpha_c[s] + r * raw_ac

            u_ou = (self.alpha_c[s] + beta * (lag_ema - x_ref)) - cur_m
            self.last_u_ou[s] = u_ou

            # Instant leader jump over last 1.2s + lag_ema innovation + GroovyGrapefruits leader oracle!
            lead_m_now = bbo_mids.get(lead, lead_px[lead])
            lead_m_1s = lead_m_now
            for ts, mp in reversed(self.mid_hist[lead]):
                if now - ts >= 1.10:
                    lead_m_1s = mp
                    break
            fast_lead_imp = beta * (lead_m_now - lead_m_1s)
            lag_imp = beta * (lead_px[lead] - lag_ema)
            # Blend lag_imp and fast_lead_imp without double-counting
            upcoming = lag_imp if abs(lag_imp) >= abs(fast_lead_imp) else (0.55 * lag_imp + 0.45 * fast_lead_imp)

            oracle_lead_imp = beta * 0.30 * math.tanh(self.oracle_flow.get(lead, 0.0) / 10.0)
            sharp_imp = 0.045 * math.tanh(self.sharp_flow[s] / 35.0) + oracle_lead_imp
            noise_fade = -0.018 * math.tanh(self.noise_flow[s] / 35.0)

            mom_term = 0.0
            if self.MOM_WT[s] != 0.0 and abs(upcoming) >= 0.035:
                m_1s = cur_m
                for ts, mp in reversed(self.mid_hist[s]):
                    if now - ts >= 0.8:
                        m_1s = mp
                        break
                mom_term = self.MOM_WT[s] * (cur_m - m_1s)

            clean_fv = cur_m + self.W_OU[s] * u_ou + upcoming + sharp_imp
            fv = clean_fv + mom_term + noise_fade + (0.20 if is_tight_book else 0.30) * micro[s] + 0.05 * sobi[s]

            pos = int(positions.get(s, 0))
            q_lead = int(positions.get(lead, 0))
            p_stress = self._p_regime_stress(trk, abs(sobi[s]))
            hsp_mult = 0.90 + 0.25 * p_stress
            gam_mult = 0.95 + 0.30 * p_stress

            hold_skew = self._hold_urgency_skew(s, pos, now)
            skew = (self._fol_reservation_skew(pos, q_lead, beta) * gam_mult + hold_skew) * endgame_skew_mult
            res = fv - skew
            clean_res = clean_fv - skew

            if endgame_ioc:
                bv = max(0, -pos)
                av = max(0, pos)
                bp = r1(ba + 0.5) if bv > 0 else bb
                ap = max(TICK, r1(bb - 0.5)) if av > 0 else ba
                fol_plan.append((abs(pos), s, fv, bids, asks, (bp, bv) if bv > 0 else None, (ap, av) if av > 0 else None, "ioc", "ioc", 0))
                continue

            eff_entry_hsp = 0.048 if is_tight_book else self.ENTRY_HSP
            b_hsp = (eff_entry_hsp if pos >= 0 else self.EXIT_HSP) * hsp_mult
            a_hsp = (eff_entry_hsp if pos <= 0 else self.EXIT_HSP) * hsp_mult
            raw_bp = floor_tick(res - b_hsp)
            raw_ap = ceil_tick(res + a_hsp)

            has_pos_impulse = (
                upcoming >= self.TIGHT_MIN_UPCOMING
                or oracle_lead_imp >= 0.035
                or self.sharp_flow[s] >= 22.0
            )
            has_neg_impulse = (
                upcoming <= -self.TIGHT_MIN_UPCOMING
                or oracle_lead_imp <= -0.035
                or self.sharp_flow[s] <= -22.0
            )
            allow_cross_b = is_warm and (
                (not is_tight_book) or ((clean_res - ba) >= self.TIGHT_SWEEP_EDGE and has_pos_impulse)
            )
            allow_cross_a = is_warm and (
                (not is_tight_book) or ((bb - clean_res) >= self.TIGHT_SWEEP_EDGE and has_neg_impulse)
            )

            ot_b = "limit"
            ot_a = "limit"

            if raw_bp >= ba - EPS:
                if allow_cross_b:
                    # Cap crossing price to max +1 tick past ba in tight books so we never sweep deep air
                    bp = min(raw_bp, r1(ba + TICK)) if is_tight_book else raw_bp
                    if is_tight_book:
                        ot_b = "ioc"
                else:
                    bp = r1(ba - TICK)
            else:
                bp = min(raw_bp, r1(bb + TICK))

            if raw_ap <= bb + EPS:
                if allow_cross_a:
                    ap = max(raw_ap, r1(bb - TICK)) if is_tight_book else raw_ap
                    if is_tight_book:
                        ot_a = "ioc"
                else:
                    ap = r1(bb + TICK)
            else:
                ap = max(raw_ap, r1(ba - TICK))

            # Guarantee fast top-of-book passive exit when holding inventory (team-043 7s turnover!)
            if pos > 0 and ot_a == "limit" and ap > ba + EPS and ba >= clean_fv - 0.025:
                ap = ba
            if pos < 0 and ot_b == "limit" and bp < bb - EPS and bb <= clean_fv + 0.025:
                bp = bb

            if bp >= ap - EPS and ot_b == "limit" and ot_a == "limit":
                if pos >= 0:
                    bp = r1(ap - TICK)
                else:
                    ap = r1(bp + TICK)

            cross_b = sum(v for p, v in asks if p <= bp + EPS)
            cross_a = sum(v for p, v in bids if p >= ap - EPS)

            b_q_ok = (not is_tight_book) or (bp > bb + EPS) or (bids[0][1] <= self.MAX_JOIN_QUEUE_FOL) or (pos < 0)
            a_q_ok = (not is_tight_book) or (ap < ba - EPS) or (asks[0][1] <= self.MAX_JOIN_QUEUE_FOL) or (pos > 0)

            if cross_b > 0 and pos < eff_pos_lim:
                bv = min(eff_pos_lim - pos, cross_b if ot_b == "ioc" else (cross_b + self.BASE_CLIP))
                self.snipe_count += 1
            elif ot_b == "limit" and (fv - bp >= 0.024 or pos < 0) and pos < eff_pos_lim and b_q_ok:
                bv = min(eff_pos_lim - pos, max(-pos, self.BASE_CLIP) if pos < 0 else self.BASE_CLIP)
            else:
                bv = max(0, -pos)
                ot_b = "limit"
                bp = min(bp, r1(ba - TICK))

            if cross_a > 0 and pos > -eff_pos_lim:
                av = min(eff_pos_lim + pos, cross_a if ot_a == "ioc" else (cross_a + self.BASE_CLIP))
                self.snipe_count += 1
            elif ot_a == "limit" and (ap - fv >= 0.024 or pos > 0) and pos > -eff_pos_lim and a_q_ok:
                av = min(eff_pos_lim + pos, max(pos, self.BASE_CLIP) if pos > 0 else self.BASE_CLIP)
            else:
                av = max(0, pos)
                ot_a = "limit"
                ap = max(ap, r1(bb + TICK))

            # Never send a resting opposite limit that crosses an IOC sweep in the same pair step
            if ot_b == "ioc" and av > 0 and ap <= bp + EPS:
                av = 0
            if ot_a == "ioc" and bv > 0 and bp >= ap - EPS:
                bv = 0

            if bv + av > MAX_OPEN_VOL:
                if cross_b > cross_a or pos < 0:
                    bv = min(bv, MAX_OPEN_VOL)
                    av = max(0, min(av, MAX_OPEN_VOL - bv))
                elif cross_a > cross_b or pos > 0:
                    av = min(av, MAX_OPEN_VOL)
                    bv = max(0, min(bv, MAX_OPEN_VOL - av))
                else:
                    bv = min(bv, 100)
                    av = min(av, 100)

            sh_exp, sh_d = self.shield_until.get(s, (0.0, 0))
            if lead in self.shield_until and now < self.shield_until[lead][0] and sh_d == 0:
                sh_d = self.shield_until[lead][1]
                sh_exp = self.shield_until[lead][0]
            active_sh = sh_d if now < sh_exp else 0
            urg = (1000.0 if (ot_b == "ioc" or ot_a == "ioc") else 0.0) + max(
                cross_b * max(0.01, fv - ba), cross_a * max(0.01, bb - fv)
            )
            fol_plan.append(
                (urg, s, fv, bids, asks, (bp, bv) if bv > 0 else None, (ap, av) if av > 0 else None, ot_b, ot_a, active_sh)
            )

        fol_plan.sort(key=lambda x: x[0], reverse=True)
        for _, s, fv, bids, asks, wb, wa, ot_b, ot_a, sh_d in fol_plan:
            self._queue_locked_pair(s, fv, bids, asks, wb, wa, ot_b, ot_a, reserve=0, shield_dir=sh_d)

        for lead, (fol, _) in list(self.LEAD_TO_FOL.items()):
            if fol in live_betas:
                self.LEAD_TO_FOL[lead] = (fol, live_betas[fol])

        # --- 2) ALL 5 LEADERS: 0.20 Penny-Jumper + Wall-Backed JazzyJellies Harvester + Oracle IOC Sniper ---
        positions = self.ex.get_positions()
        for s in self.LEAD_LOOP:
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
            shsp, mhsp, xhsp, raw_cap, mclip, max_jq = self.LEAD_CFG_R1[s]
            cap = int(round(raw_cap * cap_scale * gross_scale))

            if endgame_ioc:
                wb_ioc = (r1(ba + 0.5), -pos) if pos < 0 else None
                wa_ioc = (max(TICK, r1(bb - 0.5)), pos) if pos > 0 else None
                self.execute_quote_pair(s, 0.5 * (bb + ba), bids, asks, wb_ioc, wa_ioc, "ioc", "ioc", reserve=2)
                continue

            oracle_imp_l = 0.28 * math.tanh(self.oracle_flow.get(s, 0.0) / 10.0)
            sharp_imp_l = 0.035 * math.tanh(self.sharp_flow.get(s, 0.0) / 40.0)
            noise_fade_l = -0.015 * math.tanh(self.noise_flow.get(s, 0.0) / 40.0)

            if s in intact_hm:
                hm, wb, wa = intact_hm[s]
                clean_fv = hm + oracle_imp_l + sharp_imp_l
                fv = clean_fv + (0.18 if is_tight_book else 0.25) * micro[s] + 0.03 * sobi[s] + noise_fade_l
            else:
                mid_l = 0.5 * (bb + ba)
                wb, wa = bb - 1.5, ba + 1.5
                clean_fv = mid_l + oracle_imp_l + sharp_imp_l
                fv = clean_fv + 0.20 * micro[s] + noise_fade_l

            hold_skew_l = self._hold_urgency_skew(s, pos, now)
            skew_l = (self._lead_reservation_skew(s, pos, positions) + hold_skew_l) * endgame_skew_mult
            res = fv - skew_l
            clean_res = clean_fv - skew_l

            eff_shsp = max(shsp, 0.060) if is_tight_book else shsp
            sb_px = min(r1(wa - TICK), floor_tick(clean_res - eff_shsp))
            sa_px = max(r1(wb + TICK), ceil_tick(clean_res + eff_shsp))

            can_snipe_l = (now - self.t_start) >= 3.0 and ((s in intact_hm) or (abs(oracle_imp_l) >= 0.06))
            cross_b = sum(v for p, v in asks if p <= sb_px + EPS and p < wa - EPS) if can_snipe_l else 0
            cross_a = sum(v for p, v in bids if p >= sa_px - EPS and p > wb + EPS) if can_snipe_l else 0

            want_b = want_a = None
            ot_b = ot_a = "limit"
            sh_exp, sh_d = self.shield_until.get(s, (0.0, 0))
            active_sh = sh_d if now < sh_exp else 0

            if cross_b > 0 and pos < cap:
                want_b = (min(sb_px, r1(ba + TICK)), min(cap - pos, cross_b))
                ot_b = "ioc"
            elif s in intact_hm and pos < cap:
                mb_px = min(r1(wa - TICK), floor_tick(res - mhsp), r1(bb + TICK))
                if mb_px > wb + EPS and mb_px > bb + EPS:
                    # Spread >= 0.20: penny-jump to queue=0 and harvest JazzyJellies full spread!
                    want_b = (mb_px, min(mclip, cap - pos))
                elif (
                    is_tight_book
                    and active_sh >= 0
                    and bv0 <= max_jq
                    and bb >= wb - EPS
                    and bb <= res - (0.038 if s in ("MU", "VRT") else 0.048)
                    and (s in ("MU", "VRT") or av0 >= 1200 or (wa - bb) <= 0.30)
                ):
                    want_b = (bb, min(mclip, cap - pos))

            if cross_a > 0 and pos > -cap:
                want_a = (max(sa_px, r1(bb - TICK)), min(cap + pos, cross_a))
                ot_a = "ioc"
            elif s in intact_hm and pos > -cap:
                ma_px = max(r1(wb + TICK), ceil_tick(res + mhsp), r1(ba - TICK))
                if ma_px < wa - EPS and ma_px < ba - EPS:
                    want_a = (ma_px, min(mclip, cap + pos))
                elif (
                    is_tight_book
                    and active_sh <= 0
                    and av0 <= max_jq
                    and ba <= wa + EPS
                    and ba >= res + (0.038 if s in ("MU", "VRT") else 0.048)
                    and (s in ("MU", "VRT") or bv0 >= 1200 or (ba - wb) <= 0.30)
                ):
                    want_a = (ba, min(mclip, cap + pos))

            # Fast passive top-of-book inventory unwind on all 5 leaders!
            if pos > 0 and ot_a != "ioc":
                raw_xa = max(r1(wb + TICK), ceil_tick(res + xhsp))
                exit_a = r1(bb + TICK) if (is_tight_book and raw_xa <= bb + EPS) else max(raw_xa, r1(ba - TICK))
                if exit_a > ba + EPS and ba >= clean_fv - 0.025:
                    exit_a = ba
                want_a = (exit_a, pos) if want_a is None else (min(want_a[0], exit_a), max(pos, want_a[1]))
            elif pos < 0 and ot_b != "ioc":
                raw_xb = min(r1(wa - TICK), floor_tick(res - xhsp))
                exit_b = r1(ba - TICK) if (is_tight_book and raw_xb >= ba - EPS) else min(raw_xb, r1(bb + TICK))
                if exit_b < bb - EPS and bb <= clean_fv + 0.025:
                    exit_b = bb
                want_b = (exit_b, -pos) if want_b is None else (max(want_b[0], exit_b), max(-pos, want_b[1]))

            if ot_b == "ioc" and want_a is not None and want_a[0] <= want_b[0] + EPS:
                want_a = None
            if ot_a == "ioc" and want_b is not None and want_b[0] >= want_a[0] - EPS:
                want_b = None

            self._queue_locked_pair(s, fv, bids, asks, want_b, want_a, ot_b, ot_a, reserve=2, shield_dir=active_sh)
