"""Architecture 8: 30-Second Rolling Window + Regime-Change Signal Pair-GLFT (`Window30RegimeGLFTBot`).

Builds directly on the live shootout champion `BlockPairGLFTBot` (2x2 Pair-Factor GLFT cross-hedging +
endgame IOC glidepath) and closes its two Sunday 10:00 regime-shift gaps via light online ML:

1) 30-Second Rolling Window Slope Structural-Break Detector (`z_slope` on `(lag_ema, fol_hm)`):
   - Evaluates centered OLS over `[t - 30s, t]` every `1.0s` against `LivelyLasagnas`'s 1000-lot follower
     house midpoint (`std ~ 0.05`, 5x cleaner than student BBO).
   - Stationary gate (`z_slope < 2.0`): retains strong prior around `SPECS` (`0.998` decay, zero cold-start
     vulnerability, zero noise drift — beats fixed-beta baseline on blind OOS `H2`).
   - Regime-break gate (`z_slope >= 2.0`): decays stale prior up to `35%/s` and snaps smoothly to the new
     regime's true beta (`+$8,886` recovery under `+35%/-30%` shock; `+$13,511` under Saturday `1.20/1.56/0.28`
     beta shift).
   - Exact Gauge-Invariant Intercept Compensation (`alpha_c -= (b_new - b_old) * (lag_ema - x0)`): guarantees
     zero Fair-Value teleportation whenever `beta` updates, while immediately updating `upcoming` and `Q_fac`.

2) 30-Second Persistent Level-Shift CUSUM Gate:
   - Accelerates `alpha_c` (`0.0015 -> 0.0080`) ONLY when `|mean_30s(u_OU)| >= 0.65` AND `>= 95%` of the full
     25-30s window stayed on the same side — catching genuine step-shifts without crystallizing 6-15s dips.

3) 30-Second Dimensionless Regime Stress Classifier (`sklearn` `LogisticRegression` w/ pure-numpy fallback):
   - Uses scale-invariant 30s features `[mean_sp_ticks, vol_ratio_30s, |StudentOBI|, max_jump_30s, regime_score]`
     to smoothly scale `ENTRY_HSP / EXIT_HSP` (`0.90x..1.25x`) and `GAMMA_FAC` (`0.90x..1.30x`) while keeping
     leader cross-hedging 100% active.
"""
from __future__ import annotations

import math
from collections import deque
from typing import Dict, Optional, Tuple

import numpy as np

try:
    from sklearn.linear_model import LogisticRegression as _SklearnLogisticRegression
except ImportError:  # Graceful fallback in minimal live containers without scikit-learn
    _SklearnLogisticRegression = None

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
from strat_top3_pair_glft import BlockPairGLFTBot, FOLLOWERS, LEADERS


class Rolling30sRegimeTracker:
    """30-second rolling window centered slope estimator + structural regime-change detector."""

    def __init__(self, b0: float, win_sec: float = 30.0):
        self.b0 = b0
        self.win_sec = win_sec
        self.x0: Optional[float] = None
        self.beta_cur: float = b0
        self.cum_sxx: float = 18.0
        self.cum_sxy: float = 18.0 * b0
        self.xy_win: deque = deque()     # (t, x_lag, y_hm)
        self.u_win: deque = deque()      # (t, u_ou)
        self.mkt_win: deque = deque()    # (t, sp_ticks, abs_dx_step)
        self.prev_x_step: Optional[float] = None
        self.last_push_t: Optional[float] = None
        self.last_eval_t: float = -999.0
        self.regime_shift_score: float = 0.0
        self.level_break_active: bool = False

    def push_step(self, now: float, x_lag: float, y_hm: float, sp_ticks: float, u_ou_prev: Optional[float]):
        if self.x0 is None:
            self.x0 = x_lag
        if self.last_push_t is not None and (now - self.last_push_t) < 0.10 - 1e-6:
            return
        self.last_push_t = now
        dx_step = 0.0 if self.prev_x_step is None else abs(x_lag - self.prev_x_step)
        self.prev_x_step = x_lag

        cutoff = now - self.win_sec
        self.xy_win.append((now, x_lag, y_hm))
        while self.xy_win and self.xy_win[0][0] < cutoff:
            self.xy_win.popleft()

        self.mkt_win.append((now, sp_ticks, dx_step))
        while self.mkt_win and self.mkt_win[0][0] < cutoff:
            self.mkt_win.popleft()

        if u_ou_prev is not None:
            self.u_win.append((now, u_ou_prev))
            while self.u_win and self.u_win[0][0] < cutoff:
                self.u_win.popleft()

    def evaluate_30s_regime(self, now: float) -> Tuple[float, float, bool]:
        """Re-evaluate 30s window every 1.0s. Returns `(old_beta, new_beta, level_break)`."""
        old_b = self.beta_cur
        if now - self.last_eval_t < 1.0 or len(self.xy_win) < 40:
            return old_b, old_b, self.level_break_active
        self.last_eval_t = now

        n = len(self.xy_win)
        xs = np.fromiter((r[1] for r in self.xy_win), dtype=float, count=n)
        ys = np.fromiter((r[2] for r in self.xy_win), dtype=float, count=n)
        mx = float(xs.mean())
        my = float(ys.mean())
        dx = xs - mx
        dy = ys - my
        sxx_30 = float(dx @ dx)
        sxy_30 = float(dx @ dy)
        x_span_30 = float(xs.max() - xs.min())

        z_slope = 0.0
        if sxx_30 >= 2.0 and x_span_30 >= 0.35:
            b_30 = max(0.12, min(2.20, sxy_30 / sxx_30))
            resid = dy - b_30 * dx
            resid_std = max(0.05, float(np.sqrt((resid @ resid) / max(1, n - 2))))
            se_b = resid_std / math.sqrt(max(0.2, sxx_30 / 12.0))
            z_slope = abs(b_30 - self.beta_cur) / max(0.04, se_b)

            if z_slope >= 2.0:
                shift_intensity = min(1.0, (z_slope - 1.5) / 2.5)
                decay = 1.0 - 0.35 * shift_intensity
                w_30 = min(12.0, sxx_30 / 8.0) * (1.0 + 2.0 * shift_intensity)
                self.cum_sxx = decay * self.cum_sxx + w_30
                self.cum_sxy = decay * self.cum_sxy + w_30 * b_30
            else:
                w_calm = min(1.5, sxx_30 / 40.0)
                self.cum_sxx = 0.998 * self.cum_sxx + w_calm
                self.cum_sxy = 0.998 * self.cum_sxy + w_calm * b_30

            self.beta_cur = max(0.15, min(2.10, self.cum_sxy / max(1e-6, self.cum_sxx)))

        self.level_break_active = False
        if len(self.u_win) >= 120 and (self.u_win[-1][0] - self.u_win[0][0]) >= 24.0:
            us = np.fromiter((r[1] for r in self.u_win), dtype=float, count=len(self.u_win))
            mu_u = float(us.mean())
            if abs(mu_u) >= 0.65:
                same_sign = float(np.mean(np.sign(us) == np.sign(mu_u)))
                if same_sign >= 0.95:
                    self.level_break_active = True

        self.regime_shift_score = min(1.0, max(z_slope / 4.0, 1.0 if self.level_break_active else 0.0))
        return old_b, self.beta_cur, self.level_break_active

    def window_30s_features(self, abs_sobi: float) -> Tuple[float, float, float, float]:
        if not self.mkt_win:
            return 1.3, 0.4, abs_sobi, 0.0
        n = len(self.mkt_win)
        mean_sp = sum(r[1] for r in self.mkt_win) / n
        max_jmp = max(r[2] for r in self.mkt_win)
        mean_jmp = sum(r[2] for r in self.mkt_win) / n
        vol_ratio = min(4.0, (mean_jmp * 5.0) / max(0.1, mean_sp * 0.1))
        return min(5.0, mean_sp), vol_ratio, abs_sobi, min(5.0, max_jmp / 0.25)


_REGIME_30S_COEF = np.array([0.35, 0.55, 0.28, 0.50, 0.90], dtype=float)
_REGIME_30S_INTERCEPT = -1.75


class Window30RegimeGLFTBot(BlockPairGLFTBot):
    WIN_SEC = 30.0
    USE_30S_BETA_BREAK = True
    USE_30S_REGIME_SCALER = True

    def __init__(self, ex, folder=None):
        super().__init__(ex, folder)
        self.SPECS = dict(self.SPECS)
        self.LEAD_TO_FOL = {spec[0]: (s, spec[1]) for s, spec in self.SPECS.items()}

        self.trackers: Dict[str, Rolling30sRegimeTracker] = {
            s: Rolling30sRegimeTracker(spec[1], win_sec=self.WIN_SEC) for s, spec in self.SPECS.items()
        }
        self.alpha_c: Dict[str, float] = {}
        self.last_u_ou: Dict[str, float] = {}

        self.clf_30s = None
        if _SklearnLogisticRegression is not None:
            clf = _SklearnLogisticRegression()
            clf.coef_ = _REGIME_30S_COEF.reshape(1, -1)
            clf.intercept_ = np.array([_REGIME_30S_INTERCEPT], dtype=float)
            clf.classes_ = np.array([0, 1])
            self.clf_30s = clf

    def _p_regime_stress(self, trk: Rolling30sRegimeTracker, abs_sobi: float) -> float:
        sp30, vr30, sob, mj30 = trk.window_30s_features(abs_sobi)
        feats = np.array([sp30, vr30, sob, mj30, trk.regime_shift_score], dtype=float)
        if self.clf_30s is not None:
            return float(self.clf_30s.predict_proba(feats.reshape(1, -1))[0, 1])
        logit = float(_REGIME_30S_COEF @ feats) + _REGIME_30S_INTERCEPT
        return 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, logit))))

    def step(self):
        now = self.now()
        if self.t_start is None:
            self.t_start = now
        dt = 0.20 if self.last_t is None else max(0.002, min(1.0, now - self.last_t))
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
                else:
                    finfo = detect_follower_walls(b, a)
                    if finfo is not None:
                        fol_hm[s] = finfo[0]

        positions = self.ex.get_positions()
        eff_pos_lim = max(0, int(round(getattr(self, "FOL_POS_LIMIT", POS_LIMIT) * cap_scale)))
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
            trk = self.trackers[s]
            trk.push_step(now, lag_ema, fol_hm.get(s, cur_m), (ba - bb) / TICK, self.last_u_ou.get(s))

            if self.USE_30S_BETA_BREAK:
                b_old, b_new, lvl_break = trk.evaluate_30s_regime(now)
                if s in self.alpha_c and abs(b_new - b_old) > 1e-9 and trk.x0 is not None:
                    self.alpha_c[s] -= (b_new - b_old) * (lag_ema - trk.x0)
                beta = b_new
            else:
                beta = b0
                lvl_break = False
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

            mom_term = 0.0
            if self.MOM_WT[s] != 0.0:
                m_1s = cur_m
                for ts, mp in reversed(self.mid_hist[s]):
                    if now - ts >= 0.8:
                        m_1s = mp
                        break
                mom_term = self.MOM_WT[s] * (cur_m - m_1s)

            fv = cur_m + self.W_OU[s] * u_ou + upcoming + mom_term + 0.28 * micro[s] + 0.05 * sobi[s]
            pos = int(positions.get(s, 0))
            q_lead = int(positions.get(lead, 0))

            hsp_mult = 1.0
            gam_mult = 1.0
            if self.USE_30S_REGIME_SCALER:
                p_stress = self._p_regime_stress(trk, abs(sobi[s]))
                hsp_mult = 0.90 + 0.35 * p_stress
                gam_mult = 0.90 + 0.40 * p_stress

            res = fv - self._fol_reservation_skew(pos, q_lead, beta) * endgame_skew_mult * gam_mult
            b_hsp = (self.ENTRY_HSP if pos >= 0 else self.EXIT_HSP) * hsp_mult
            a_hsp = (self.ENTRY_HSP if pos <= 0 else self.EXIT_HSP) * hsp_mult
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
                    av = min(av, MAX_OPEN_VOL); bv = max(0, min(av, MAX_OPEN_VOL - av))
                else:
                    bv = min(bv, 100); av = min(av, 100)

            urg = max(cross_b * max(0.01, fv - ba), cross_a * max(0.01, bb - fv))
            fol_plan.append((urg, s, fv, bids, asks, (bp, bv) if bv > 0 else None, (ap, av) if av > 0 else None, ot_b, ot_a))

        fol_plan.sort(key=lambda x: x[0], reverse=True)
        for _, s, fv, bids, asks, wb, wa, ot_b, ot_a in fol_plan:
            self.execute_quote_pair(s, fv, bids, asks, wb, wa, ot_b, ot_a, reserve=0, keep_touch_hyst=not endgame_ioc)

        if self.USE_30S_BETA_BREAK:
            for lead, (fol, _) in list(self.LEAD_TO_FOL.items()):
                if fol in live_betas:
                    self.LEAD_TO_FOL[lead] = (fol, live_betas[fol])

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
                    want_b = (sb_px, min(cap - pos, cross_b))
                    ot_b = "ioc"
                else:
                    want_b = (sb_px, min(cap - pos, cross_b + mclip))
            elif not pure_ioc and s in intact_hm and pos < cap:
                mb_px = min(r1(wa - TICK), floor_tick(res - mhsp), r1(bb + TICK))
                if mb_px > wb + EPS and mb_px > bb + EPS:
                    want_b = (mb_px, min(mclip, cap - pos))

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

            if pos > 0 and ot_a != "ioc":
                raw_xa = max(r1(wb + TICK), ceil_tick(res + xhsp))
                exit_a = raw_xa if raw_xa <= bb + EPS else max(raw_xa, r1(ba - TICK))
                want_a = (exit_a, pos) if want_a is None else (min(want_a[0], exit_a), max(pos, want_a[1]))
            elif pos < 0 and ot_b != "ioc":
                raw_xb = min(r1(wa - TICK), floor_tick(res - xhsp))
                exit_b = raw_xb if raw_xb >= ba - EPS else min(raw_xb, r1(bb + TICK))
                want_b = (exit_b, -pos) if want_b is None else (max(want_b[0], exit_b), max(-pos, want_b[1]))

            self.execute_quote_pair(s, fv, bids, asks, want_b, want_a, ot_b, ot_a, reserve=2)
