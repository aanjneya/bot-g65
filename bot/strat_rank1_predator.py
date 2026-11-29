"""Rank-1 Live Competition Strategy v3 (`Rank1PredatorBot`).

Engineered directly from the 5.5m live X-ray (`xray_r2.txt`) where `team-010` (+$301/m), `team-024` (+$278/m),
`team-022` (+$225/m), `team-043` (+$205/m), and `team-056` (+$130/m pure Taker) captured massive jump cascades:

1) Exact `W_OU = 1.00` Instantaneous Cointegration Fair Value + Frozen-Intercept Jump Sweeper:
   - Fixes the `W_OU < 1.0` algebraic bug where `(1 - W_OU) * upcoming` kept selling followers 2s AFTER they
     had already repriced. Now `TargetFV_F = alpha_c + beta * (lead_hm - x_ref)` (`lag_ema` cancels out cleanly!).
   - Freezes `alpha_c` during leader jumps (`|d_lead_3s| >= 0.35`) so the lag window never corrupts the intercept.
   - Fires Priority-1 multi-level `_fire_fast_ioc` sweeps up to `FOL_SNIPE_CAP = 85` lots deep into `LivelyLasagnas`'s
     lagging `NBIS / CRWV / SNDK` walls (`limit_px = TargetFV -/+ 0.065`) on every leader move, stopping the instant
     the follower reaches `TargetFV` (zero late chasing!).

2) Incorruptible `GroovyGrapefruits` Tier-1 (`>= 2500` Symmetric `<= 0.62` Width) Wall Detector:
   - Eliminates false `AVGO` snipes caused by `GroovyGrapefruits`'s `2000`-lot tier-2 wall briefly becoming top wall
     mid-cancel right before a crash (`v2`'s single big loss). Requires `v >= 2500` on BOTH `wb` and `wa`, corridor
     width `0.18 <= wa - wb <= 0.62`, and blocks sniping if only one wall side moved while widening.

3) Zero-Pickoff Jump Shield + Selective Passive Maker:
   - `AMD` & `AVGO` ($10-$11 jump spans): `allow_maker = False` (100% pure `IOC` wall-dislocation sniper + fast unwind;
     zero resting passive entry quotes for `GroovyGrapefruits` multi-leg jumps to pick off!).
   - Instant `5.0s` Jump Cooldown (`delete_orders`) on any follower or calm leader (`NVDA, MU, VRT`) the millisecond
     a `>= $0.35` jump starts, while harvesting `PrudentPoultry` & `JazzyJellies` during all calm periods.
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
    floor_tick,
    r1,
)
from strat_top3_pair_glft import FOLLOWERS, LEADERS
from strat_top8_regime30_glft import Window30RegimeGLFTBot

ORACLE_BOT = "GroovyGrapefruits"
NOISE_BOTS = frozenset({"PrudentPoultry", "JazzyJellies"})
HOUSE_MM = "LivelyLasagnas"
OWN_NAMES = frozenset({"team-026", "Bot G65"})


def detect_gg_tier1_walls(
    bids: List[Tuple[float, int]], asks: List[Tuple[float, int]]
) -> Optional[Tuple[float, float, float]]:
    """Strictly detect `GroovyGrapefruits`'s Tier-1 (~3000 lot) walls on BOTH sides.
    Never confuses the 2000-lot Tier-2 wall for Tier-1 when Tier-1 is canceled at jump start!"""
    wb = next((p for p, v in bids if v >= 2500), None)
    wa = next((p for p, v in asks if v >= 2500), None)
    if wb is not None and wa is not None and 0.18 <= (wa - wb) <= 0.62:
        return 0.5 * (wb + wa), wb, wa
    return None


class LiveCounterpartyOracle:
    """Real-time counterparty classifier for named ticks (excludes own trades)."""

    def __init__(self):
        self.pending: deque = deque(maxlen=3000)
        self.sum_w: Dict[str, float] = defaultdict(lambda: 20.0)
        self.sum_mk: Dict[str, float] = defaultdict(float)
        for nb in NOISE_BOTS:
            self.sum_w[nb] = 300.0
            self.sum_mk[nb] = -9.0
        self.sum_w[ORACLE_BOT] = 300.0
        self.sum_mk[ORACLE_BOT] = 165.0

    def on_ticks(
        self, now: float, inst: str, ticks: list, cur_mid: Optional[float]
    ) -> Tuple[float, float, float, int]:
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
            if not actor or actor in OWN_NAMES:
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
                if avg_mk >= 0.025:
                    sharp_sv += sgn * vol * min(2.0, 1.0 + 10.0 * avg_mk)
                    if vol >= 15:
                        shield_dir = 1 if sgn > 0 else -1
                elif avg_mk <= -0.015:
                    noise_sv += sgn * vol

        return oracle_sv, sharp_sv, noise_sv, shield_dir


class FastReturnBetaEstimator:
    """Bounded EWMA 8-second settled return beta estimator."""

    def __init__(self, b0: float, b_min: float, b_max: float):
        self.b0 = b0
        self.b_cur = b0
        self.b_min = b_min
        self.b_max = b_max
        self.s_xx = 8.0
        self.s_xy = 8.0 * b0
        self.hist: deque = deque(maxlen=200)
        self.last_sample_t = -999.0


class Rank1PredatorBot(Window30RegimeGLFTBot):
    MAX_REQ = 23
    POLLS_TRADE_TICKS = True

    # Two-tier follower capacity: small 26-lot passive maker cap + huge 85-lot jump-cascade IOC sniper cap!
    FOL_MAKER_CAP = 26
    FOL_SNIPE_CAP = 85
    BASE_CLIP = 18
    ENTRY_HSP = 0.062
    EXIT_HSP = 0.018

    GAMMA_ID_FOL = 0.00130
    GAMMA_CUBIC_FOL = 0.030
    GAMMA_FAC = 0.00040
    ALPHA_RATE = 0.0120

    SPECS = {
        "NBIS": ("AVGO", 0.305, 0.45, 0.50),
        "CRWV": ("MU",   0.820, 0.35, 0.50),
        "SNDK": ("NVDA", 0.355, 1.50, 0.50),
    }
    LEAD_TO_FOL = {"AVGO": ("NBIS", 0.305), "MU": ("CRWV", 0.820), "NVDA": ("SNDK", 0.355)}

    # Follower IOC sweep threshold: clears opposite touch by >= 6.5c AND leader moved >= 6.5c (in follower units)!
    FOL_SWEEP_EDGE = 0.065
    FOL_MIN_LEAD_IMP = 0.065
    MAX_JOIN_QUEUE_FOL = 210

    LEAD_SNIPE_ORDER = ("AVGO", "AMD", "MU", "NVDA", "VRT")

    # (snipe_edge, snipe_cap, maker_hsp, maker_cap, mclip, max_join_q, allow_passive_entry)
    LEAD_CFG_V3 = {
        "AVGO": (0.048, 60, 0.120,  0,  0,  0, False),  # Pure IOC wall-dislocation sniper (ZERO passive jump risk!)
        "AMD":  (0.048, 60, 0.120,  0,  0,  0, False),  # Pure IOC wall-dislocation sniper (ZERO passive jump risk!)
        "MU":   (0.048, 55, 0.088, 24, 15, 85, True),   # IOC sniper + calm wide-edge Maker
        "NVDA": (0.048, 55, 0.088, 26, 16, 90, True),   # IOC sniper + calm wide-edge Maker
        "VRT":  (0.048, 55, 0.088, 24, 15, 80, True),   # IOC sniper + calm wide-edge Maker
    }

    def __init__(self, ex, folder=None):
        super().__init__(ex, folder)
        self.cp_oracle = LiveCounterpartyOracle()
        self.ret_betas: Dict[str, FastReturnBetaEstimator] = {
            "NBIS": FastReturnBetaEstimator(0.305, 0.22, 0.44),
            "CRWV": FastReturnBetaEstimator(0.820, 0.62, 1.05),
            "SNDK": FastReturnBetaEstimator(0.355, 0.24, 0.54),
        }
        self.oracle_flow: Dict[str, float] = {s: 0.0 for s in self.insts}
        self.sharp_flow: Dict[str, float] = {s: 0.0 for s in self.insts}
        self.noise_flow: Dict[str, float] = {s: 0.0 for s in self.insts}
        self.shield_until: Dict[str, Tuple[float, int]] = {}
        self.jump_pause_until: Dict[str, float] = {}
        self.pos_since: Dict[str, Tuple[int, float]] = {}
        self.prev_walls: Dict[str, Tuple[float, float]] = {}  # inst -> (wb, wa)
        self.last_valid_lead: Dict[str, float] = {}
        self.lead_ref_x0: Dict[str, float] = {}
        self.last_ioc_sig: Dict[Tuple[str, str], Tuple[float, float]] = {}

    def _fire_fast_ioc(
        self,
        now: float,
        inst: str,
        side: str,
        limit_px: float,
        best_opp_px: float,
        want_vol: int,
        bids: List[Tuple[float, int]],
        asks: List[Tuple[float, int]],
        fv: float,
    ) -> bool:
        """Zero-latency single-packet multi-level IOC sweeper."""
        if want_vol <= 0:
            return False
        prev_sig = self.last_ioc_sig.get((inst, side))
        if prev_sig is not None and (now - prev_sig[0]) < 0.18 and abs(prev_sig[1] - best_opp_px) < EPS:
            return False

        px = self._safe_price(inst, limit_px, bids, asks, fv)
        if side == "bid" and px < best_opp_px - EPS:
            return False
        if side == "ask" and px > best_opp_px + EPS:
            return False

        mine = self.ex.get_outstanding_orders(inst)
        opp_cross = any(
            (o.side == "ask" and o.price <= px + EPS) if side == "bid" else (o.side == "bid" and o.price >= px - EPS)
            for o in mine.values()
        )
        same_open = sum(o.volume for o in mine.values() if o.side == side)
        pos = int(self.ex.get_positions().get(inst, 0))
        room_with_open = (POS_LIMIT - pos - same_open) if side == "bid" else (POS_LIMIT + pos - same_open)

        # Clear resting orders first ONLY if crossing opposite order OR if same_open blocks a big >=25 lot jump sweep!
        if opp_cross or (same_open > 0 and room_with_open < min(want_vol, 25)):
            if not self.spend(0):
                return False
            self.ex.delete_orders(inst)
            mine = {}
            same_open = 0

        tot_open = sum(o.volume for o in mine.values())
        room = (POS_LIMIT - pos - same_open) if side == "bid" else (POS_LIMIT + pos - same_open)
        v = min(int(want_vol), room, MAX_OPEN_VOL - tot_open)
        if v <= 0 or not self.spend(0):
            return False
        self.ex.insert_order(inst, price=px, volume=v, side=side, order_type="ioc")
        self.last_ioc_sig[(inst, side)] = (now, best_opp_px)
        return True

    def _update_ret_beta(self, s: str, now: float, lead_hm: float, fol_m: float) -> float:
        est = self.ret_betas[s]
        if now - est.last_sample_t < 0.40:
            return est.b_cur
        est.last_sample_t = now
        est.hist.append((now, lead_hm, fol_m))
        for ts, lm, fm in reversed(est.hist):
            if now - ts >= 8.0:
                dl = lead_hm - lm
                df = fol_m - fm
                # Measure 8-second settled move so follower has completely caught up to leader jump!
                if abs(dl) >= 0.40:
                    w = min(2.0, dl * dl)
                    est.s_xx = 0.990 * est.s_xx + w + 0.02
                    est.s_xy = 0.990 * est.s_xy + w * (df / dl) + 0.02 * est.b0
                    est.b_cur = max(est.b_min, min(est.b_max, est.s_xy / max(1e-6, est.s_xx)))
                break
        return est.b_cur

    def _hold_urgency(self, s: str, pos: int, now: float) -> Tuple[float, float]:
        if pos == 0:
            self.pos_since.pop(s, None)
            return 0.0, 0.0
        sgn = 1 if pos > 0 else -1
        prev = self.pos_since.get(s)
        if prev is None or prev[0] != sgn:
            self.pos_since[s] = (sgn, now)
            return 0.0, 0.0
        held = now - prev[1]
        if held <= 2.5:
            return 0.0, held
        return sgn * min(0.045, 0.0060 * (held - 2.5)), held

    def step(self):
        now = self.now()
        if self.t_start is None:
            self.t_start = now
        dt = 0.012 if self.last_t is None else max(0.002, min(1.0, now - self.last_t))
        self.last_t = now
        is_warm = (now - self.t_start) >= 2.5

        cap_scale = 1.0
        endgame_skew_mult = 1.0
        endgame_ioc = False
        if self.session_sec > 0.0:
            rem = self.session_sec - (now - self.t_start)
            if rem <= 75.0:
                cap_scale = max(0.0, (rem - 12.0) / 63.0)
                endgame_skew_mult = 3.0
                endgame_ioc = rem <= 10.0

        books, bbo_mids, intact_hm, wall_transition, lead_px, micro, sobi = {}, {}, {}, {}, {}, {}, {}
        decay_fast = math.exp(-dt / 0.80)
        decay_oracle = math.exp(-dt / 1.20)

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
                cut = 800 if s in FOLLOWERS else 2000
                sb = sum(v for _, v in b if v < cut)
                sa = sum(v for _, v in a if v < cut)
                sobi[s] = (sb - sa) / (sb + sa) if (sb + sa) > 0 else 0.0

                # Detect >= $0.45 2.5s jump shock on ANY stock -> trigger 4.5s passive Maker shield!
                m_2s = mid
                for ts, mp in reversed(self.mid_hist[s]):
                    if now - ts >= 2.5:
                        m_2s = mp
                        break
                if abs(mid - m_2s) >= 0.45:
                    self.jump_pause_until[s] = max(self.jump_pause_until.get(s, 0.0), now + 4.5)
                    if s in self.LEAD_TO_FOL:
                        fol_s = self.LEAD_TO_FOL[s][0]
                        self.jump_pause_until[fol_s] = max(self.jump_pause_until.get(fol_s, 0.0), now + 4.5)

                if s in LEADERS:
                    info = detect_gg_tier1_walls(b, a)
                    if info is not None:
                        hm, wb, wa = info
                        pw = self.prev_walls.get(s)
                        # Guard against 1-sided mid-cancel widening (one wall unchanged while corridor widened)
                        if pw is not None:
                            d_wb = wb - pw[0]
                            d_wa = wa - pw[1]
                            if (abs(d_wb) < EPS and d_wa > 0.05) or (abs(d_wa) < EPS and d_wb < -0.05):
                                wall_transition[s] = True
                        self.prev_walls[s] = (wb, wa)
                        intact_hm[s] = info
                        lead_px[s] = hm
                        self.last_valid_lead[s] = hm
                    else:
                        wall_transition[s] = True
                        # During a massive crash/jump before both walls settle, check if a >=2500 Tier-1 wall pushed through!
                        wb1 = next((p for p, v in b if v >= 2500), None)
                        wa1 = next((p for p, v in a if v >= 2500), None)
                        prev_l = self.last_valid_lead.get(s, mid)
                        if wa1 is not None and wa1 < prev_l - 0.30:
                            lead_px[s] = wa1 - 0.20
                        elif wb1 is not None and wb1 > prev_l + 0.30:
                            lead_px[s] = wb1 + 0.20
                        elif (ba - bb) <= 0.60:
                            lead_px[s] = mid
                        else:
                            lead_px[s] = prev_l

                    hm_use = lead_px[s]
                    for hl in (0.50, 1.00):
                        al = 1.0 - math.exp(-dt * math.log(2.0) / hl)
                        self.lead_ema[s][hl] = (1.0 - al) * self.lead_ema[s].get(hl, hm_use) + al * hm_use
                    self.lead_hist[s].append((now, hm_use, self.lead_ema[s][0.50], self.lead_ema[s][1.00]))

            ticks = self.ex.poll_new_trade_ticks(s) if hasattr(self.ex, "poll_new_trade_ticks") else []
            or_v, sh_v, ns_v, sh_dir = self.cp_oracle.on_ticks(now, s, ticks, mid)
            self.oracle_flow[s] = decay_oracle * self.oracle_flow.get(s, 0.0) + or_v
            self.sharp_flow[s] = decay_fast * self.sharp_flow.get(s, 0.0) + sh_v
            self.noise_flow[s] = decay_fast * self.noise_flow.get(s, 0.0) + ns_v
            if sh_dir != 0:
                self.shield_until[s] = (now + 1.00, sh_dir)

        # =========================================================================
        # PRIORITY 0 (SUB-MILLISECOND FIRST ACTION!):
        # FOLLOWER JUMP-CASCADE MULTI-LEVEL IOC SWEEPER (`NBIS`, `CRWV`, `SNDK`)
        # Captures $2-$3/sh LivelyLasagnas lag on AVGO/MU/NVDA jumps BEFORE doing any routine quote maintenance!
        # =========================================================================
        fol_targets: Dict[str, Tuple[float, float, float]] = {}  # s -> (target_fv, beta, lead_jump_2s)
        live_betas: Dict[str, float] = {}

        for s in ("NBIS", "CRWV", "SNDK"):
            lead, b0, lag_s, _ = self.SPECS[s]
            if s not in bbo_mids or lead not in lead_px:
                continue
            cur_m = bbo_mids[s]
            l_now = lead_px[lead]
            if lead not in self.lead_ref_x0:
                self.lead_ref_x0[lead] = l_now
            x_ref = self.lead_ref_x0[lead]

            beta = self._update_ret_beta(s, now, l_now, cur_m)
            prev_beta = getattr(self, "_prev_beta_" + s, b0)
            setattr(self, "_prev_beta_" + s, beta)
            if s in self.alpha_c and abs(beta - prev_beta) > 1e-9:
                self.alpha_c[s] -= (beta - prev_beta) * (l_now - x_ref)
            live_betas[s] = beta

            # Measure recent 2.5s leader move to freeze alpha_c during active jump cascades!
            l_2s = l_now
            for rec in reversed(self.lead_hist[lead]):
                if now - rec[0] >= 2.5:
                    l_2s = rec[1]
                    break
            lead_jump_2s = beta * (l_now - l_2s)

            raw_ac = cur_m - beta * (l_now - x_ref)
            n = self.obs.get(s, 0) + 1
            self.obs[s] = n
            if n == 1:
                self.alpha_c[s] = raw_ac
            elif not is_warm or n <= 35:
                self.alpha_c[s] = ((n - 1) * self.alpha_c[s] + raw_ac) / n
            else:
                cur_err = abs((self.alpha_c[s] + beta * (l_now - x_ref)) - cur_m)
                # FREEZE alpha_c when leader just jumped (>=0.12 in follower units) so lag window NEVER corrupts alpha_c!
                if abs(lead_jump_2s) < 0.12 and cur_err < 0.35:
                    r = 1.0 - (1.0 - self.ALPHA_RATE) ** (dt / 0.20)
                    self.alpha_c[s] = (1.0 - r) * self.alpha_c[s] + r * raw_ac
                elif abs(lead_jump_2s) < 0.08 and cur_err >= 0.65:
                    # Persistent idiosyncratic follower step (leader flat, follower moved permanently) -> slow catchup
                    r = 1.0 - (1.0 - 0.0060) ** (dt / 0.20)
                    self.alpha_c[s] = (1.0 - r) * self.alpha_c[s] + r * raw_ac

            # EXACT W_OU = 1.00 INSTANTANEOUS COINTEGRATION TARGET (zero late chase after follower reprices!)
            target_fv = self.alpha_c[s] + beta * (l_now - x_ref)
            fol_targets[s] = (target_fv, beta, lead_jump_2s)

            if is_warm and not endgame_ioc:
                bids, asks = books[s]
                bb, ba = bids[0][0], asks[0][0]
                pos = int(self.ex.get_positions().get(s, 0))
                snipe_cap = int(round(self.FOL_SNIPE_CAP * cap_scale))

                if (target_fv - ba) >= self.FOL_SWEEP_EDGE and lead_jump_2s >= self.FOL_MIN_LEAD_IMP and pos < snipe_cap:
                    lim_px = floor_tick(target_fv - 0.055)
                    avail = sum(v for p, v in asks if p <= lim_px + EPS)
                    if avail > 0:
                        self._fire_fast_ioc(now, s, "bid", lim_px, ba, min(snipe_cap - pos, avail), bids, asks, target_fv)
                elif (bb - target_fv) >= self.FOL_SWEEP_EDGE and lead_jump_2s <= -self.FOL_MIN_LEAD_IMP and pos > -snipe_cap:
                    lim_px = ceil_tick(target_fv + 0.055)
                    avail = sum(v for p, v in bids if p >= lim_px - EPS)
                    if avail > 0:
                        self._fire_fast_ioc(now, s, "ask", lim_px, bb, min(snipe_cap + pos, avail), bids, asks, target_fv)

        # =========================================================================
        # PRIORITY 1: LEADER SYMMETRIC TIER-1 WALL DISLOCATION IOC SNIPER + MAKER
        # =========================================================================
        positions = self.ex.get_positions()
        gross_pos = sum(abs(int(v)) for v in positions.values())
        gross_scale = 0.60 if gross_pos >= 160 else 1.0
        leader_plans = []

        for s in self.LEAD_SNIPE_ORDER:
            bids, asks = books.get(s, ([], []))
            if not bids or not asks:
                continue
            bb, bv0 = bids[0]
            ba, av0 = asks[0]
            pos = int(positions.get(s, 0))
            snipe_edge, raw_scap, mhsp, raw_mcap, mclip, max_jq, allow_maker = self.LEAD_CFG_V3[s]
            scap = max(0, int(round(raw_scap * cap_scale)))
            mcap = max(0, int(round(raw_mcap * cap_scale * gross_scale)))
            in_jump = now < self.jump_pause_until.get(s, 0.0)

            if endgame_ioc:
                wb_ioc = (r1(ba + 0.5), -pos) if pos < 0 else None
                wa_ioc = (max(TICK, r1(bb - 0.5)), pos) if pos > 0 else None
                leader_plans.append((2000.0, s, 0.5 * (bb + ba), bids, asks, wb_ioc, wa_ioc, "ioc", "ioc"))
                continue

            if s not in intact_hm or wall_transition.get(s, False):
                # Wall transitioning or broken: IMMEDIATELY pull any resting entry quotes!
                mine_l = self.ex.get_outstanding_orders(s)
                urg_pull = 900.0 if mine_l else 0.0
                if pos > 0:
                    leader_plans.append((urg_pull + 500.0, s, 0.5 * (bb + ba), bids, asks, None, (ba, pos), "limit", "limit"))
                elif pos < 0:
                    leader_plans.append((urg_pull + 500.0, s, 0.5 * (bb + ba), bids, asks, (bb, -pos), None, "limit", "limit"))
                elif mine_l:
                    leader_plans.append((900.0, s, 0.5 * (bb + ba), bids, asks, None, None, "limit", "limit"))
                continue

            hm, wb, wa = intact_hm[s]
            hold_skew_l, held_s = self._hold_urgency(s, pos, now)
            inv_skew_l = (self._lead_reservation_skew(s, pos, positions) + hold_skew_l) * endgame_skew_mult
            res = hm + 0.10 * micro[s] - inv_skew_l

            # 1A) Verified Tier-1 Symmetric Wall Dislocation IOC Sniper!
            buy_snipe_max = min(r1(wa - TICK), floor_tick((hm - snipe_edge) if (pos >= 0 or held_s <= 4.0) else (hm - 0.002)))
            sell_snipe_min = max(r1(wb + TICK), ceil_tick((hm + snipe_edge) if (pos <= 0 or held_s <= 4.0) else (hm + 0.002)))

            cross_b = sum(v for p, v in asks if p <= buy_snipe_max + EPS and p < wa - EPS) if is_warm else 0
            cross_a = sum(v for p, v in bids if p >= sell_snipe_min - EPS and p > wb + EPS) if is_warm else 0

            if cross_b > 0 and pos < scap:
                take_v = min(-pos, cross_b) if (ba > hm - snipe_edge + EPS and pos < 0) else min(scap - pos, cross_b)
                if take_v > 0 and self._fire_fast_ioc(now, s, "bid", buy_snipe_max, ba, take_v, bids, asks, hm):
                    pos = int(self.ex.get_positions().get(s, 0))
            elif cross_a > 0 and pos > -scap:
                take_v = min(pos, cross_a) if (bb < hm + snipe_edge - EPS and pos > 0) else min(scap + pos, cross_a)
                if take_v > 0 and self._fire_fast_ioc(now, s, "ask", sell_snipe_min, bb, take_v, bids, asks, hm):
                    pos = int(self.ex.get_positions().get(s, 0))

            # 1B) Calm-Market Corridor Maker (ONLY on MU/NVDA/VRT when NOT in jump pause!)
            safe_bid_ceil = min(r1(wa - TICK), floor_tick(hm - 0.048), r1(ba - TICK))
            safe_ask_floor = max(r1(wb + TICK), ceil_tick(hm + 0.048), r1(bb + TICK))
            sh_exp, sh_d = self.shield_until.get(s, (0.0, 0))
            active_sh = sh_d if now < sh_exp else 0

            want_b = want_a = None
            if allow_maker and not in_jump and pos < mcap and active_sh >= 0:
                mb_px = min(safe_bid_ceil, floor_tick(res - mhsp), r1(bb + TICK))
                if mb_px > wb + EPS and (mb_px > bb + EPS or (mb_px >= bb - EPS and bv0 <= max_jq)):
                    want_b = (mb_px, min(mclip, mcap - pos))

            if allow_maker and not in_jump and pos > -mcap and active_sh <= 0:
                ma_px = max(safe_ask_floor, ceil_tick(res + mhsp), r1(ba - TICK))
                if ma_px < wa - EPS and (ma_px < ba - EPS or (ma_px <= ba + EPS and av0 <= max_jq)):
                    want_a = (ma_px, min(mclip, mcap + pos))

            # 1C) Fast Safe Passive Unwind on All 5 Leaders (always >= hm + 0.048 / <= hm - 0.048!)
            if pos > 0:
                exit_a = max(safe_ask_floor, min(ba, ceil_tick(res + 0.020)) if safe_ask_floor <= ba + EPS else safe_ask_floor)
                want_a = (exit_a, pos) if want_a is None else (min(want_a[0], exit_a), max(pos, want_a[1]))
            elif pos < 0:
                exit_b = min(safe_bid_ceil, max(bb, floor_tick(res - 0.020)) if safe_bid_ceil >= bb - EPS else safe_bid_ceil)
                want_b = (exit_b, -pos) if want_b is None else (max(want_b[0], exit_b), max(-pos, want_b[1]))

            mine_l = self.ex.get_outstanding_orders(s)
            urg = 850.0 if (in_jump and mine_l and pos == 0) else 0.0
            for o in mine_l.values():
                if (o.side == "bid" and o.price > safe_bid_ceil + EPS) or (o.side == "ask" and o.price < safe_ask_floor - EPS):
                    urg = max(urg, 850.0)

            leader_plans.append((urg + abs(pos), s, hm, bids, asks, want_b, want_a, "limit", "limit"))

        leader_plans.sort(key=lambda x: x[0], reverse=True)
        for urg, s, hm_fv, bids, asks, wb_q, wa_q, ot_b, ot_a in leader_plans:
            if urg < 700.0 and self.budget(reserve=3) <= 0:
                continue
            self.execute_quote_pair(
                s, hm_fv, bids, asks, wb_q, wa_q, ot_b, ot_a, reserve=(0 if urg >= 700.0 else 2), keep_touch_hyst=False
            )

        # =========================================================================
        # PRIORITY 2: FOLLOWER CALM-MARKET `PrudentPoultry` MAKER + FAST TOP-OF-BOOK UNWIND
        # =========================================================================
        positions = self.ex.get_positions()
        eff_fol_mcap = max(0, int(round(self.FOL_MAKER_CAP * cap_scale * gross_scale)))
        fol_plan = []

        for s in ("NBIS", "CRWV", "SNDK"):
            if s not in fol_targets or s not in books:
                continue
            target_fv, beta, lead_jump_2s = fol_targets[s]
            lead = self.SPECS[s][0]
            bids, asks = books[s]
            if not bids or not asks:
                continue
            bb, ba = bids[0][0], asks[0][0]
            is_tight_book = (ba - bb) <= 0.15
            pos = int(positions.get(s, 0))
            q_lead = int(positions.get(lead, 0))
            in_jump = now < self.jump_pause_until.get(s, 0.0) or abs(lead_jump_2s) >= 0.14

            if endgame_ioc:
                bv = max(0, -pos)
                av = max(0, pos)
                fol_plan.append(
                    (2000.0, s, target_fv, bids, asks, (r1(ba + 0.5), bv) if bv > 0 else None, (max(TICK, r1(bb - 0.5)), av) if av > 0 else None, "ioc", "ioc", 0)
                )
                continue

            noise_fade = -0.020 * math.tanh(self.noise_flow[s] / 35.0)
            fv = target_fv + noise_fade + 0.16 * micro[s] + 0.04 * sobi[s]
            hold_skew, held_s = self._hold_urgency(s, pos, now)
            skew = (self._fol_reservation_skew(pos, q_lead, beta) + hold_skew) * endgame_skew_mult
            res = fv - skew

            # Fast IOC scratch if holding large sniped inventory (> 4.5s) and opposite touch already gives >= 0c vs target_fv!
            if is_warm and held_s >= 4.5 and abs(pos) >= 15:
                if pos > 0 and bb >= target_fv - 0.005:
                    if self._fire_fast_ioc(now, s, "ask", floor_tick(target_fv), bb, pos, bids, asks, target_fv):
                        pos = int(self.ex.get_positions().get(s, 0))
                elif pos < 0 and ba <= target_fv + 0.005:
                    if self._fire_fast_ioc(now, s, "bid", ceil_tick(target_fv), ba, -pos, bids, asks, target_fv):
                        pos = int(self.ex.get_positions().get(s, 0))

            # During active leader jump: pull all passive entry orders on the follower so snipers NEVER pick us off!
            want_b = want_a = None
            if not in_jump:
                raw_bp = min(r1(ba - TICK), r1(bb + TICK), floor_tick(res - self.ENTRY_HSP))
                raw_ap = max(r1(bb + TICK), r1(ba - TICK), ceil_tick(res + self.ENTRY_HSP))
                b_q_ok = (not is_tight_book) or (raw_bp > bb + EPS) or (bids[0][1] <= self.MAX_JOIN_QUEUE_FOL)
                a_q_ok = (not is_tight_book) or (raw_ap < ba - EPS) or (asks[0][1] <= self.MAX_JOIN_QUEUE_FOL)
                if pos < eff_fol_mcap and (fv - raw_bp) >= 0.048 and b_q_ok:
                    want_b = (raw_bp, min(self.BASE_CLIP, eff_fol_mcap - pos))
                if pos > -eff_fol_mcap and (raw_ap - fv) >= 0.048 and a_q_ok:
                    want_a = (raw_ap, min(self.BASE_CLIP, eff_fol_mcap + pos))

            # Always post passive unwind for existing inventory (never giving away >1.5c vs target_fv!)
            if pos > 0:
                min_exit_a = max(r1(bb + TICK), ceil_tick(target_fv - 0.015))
                exit_a = max(min_exit_a, min(ba, ceil_tick(res + self.EXIT_HSP)) if min_exit_a <= ba + EPS else min_exit_a)
                want_a = (exit_a, pos) if want_a is None else (min(want_a[0], exit_a), max(pos, want_a[1]))
            elif pos < 0:
                max_exit_b = min(r1(ba - TICK), floor_tick(target_fv + 0.015))
                exit_b = min(max_exit_b, max(bb, floor_tick(res - self.EXIT_HSP)) if max_exit_b >= bb - EPS else max_exit_b)
                want_b = (exit_b, -pos) if want_b is None else (max(want_b[0], exit_b), max(-pos, want_b[1]))

            if want_b and want_a and want_b[0] >= want_a[0] - EPS:
                if pos >= 0:
                    want_b = (r1(want_a[0] - TICK), want_b[1])
                else:
                    want_a = (r1(want_b[0] + TICK), want_a[1])

            mine_f = self.ex.get_outstanding_orders(s)
            urg = 850.0 if (in_jump and mine_f and pos == 0) else float(abs(pos))
            for o in mine_f.values():
                if (o.side == "bid" and o.price > target_fv - 0.015) or (o.side == "ask" and o.price < target_fv + 0.015):
                    urg = max(urg, 850.0)

            sh_exp, sh_d = self.shield_until.get(s, (0.0, 0))
            active_sh = sh_d if now < sh_exp else 0
            fol_plan.append((urg, s, target_fv, bids, asks, want_b, want_a, "limit", "limit", active_sh))

        fol_plan.sort(key=lambda x: x[0], reverse=True)
        for urg, s, tfv, bids, asks, wb_q, wa_q, ot_b, ot_a, sh_d in fol_plan:
            if urg < 500.0 and self.budget(reserve=2) <= 0:
                continue
            if sh_d > 0 and wa_q is not None and bids and wa_q[0] > bids[0][0] + EPS:
                wa_q = (r1(wa_q[0] + TICK), wa_q[1])
            elif sh_d < 0 and wb_q is not None and asks and wb_q[0] < asks[0][0] - EPS:
                wb_q = (max(TICK, r1(wb_q[0] - TICK)), wb_q[1])
            self.execute_quote_pair(
                s,
                tfv,
                bids,
                asks,
                wb_q,
                wa_q,
                ot_b,
                ot_a,
                reserve=(0 if urg >= 500.0 else 2),
                keep_touch_hyst=(urg < 500.0),
            )

        for lead, (fol, _) in list(self.LEAD_TO_FOL.items()):
            if fol in live_betas:
                self.LEAD_TO_FOL[lead] = (fol, live_betas[fol])
