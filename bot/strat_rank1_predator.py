"""Rank-1 Live Competition Strategy v2 (`Rank1PredatorBot`).

Engineered directly from live 47-team trade & orderbook forensics (`audit_r1_out.txt` + `diag_v2_out.txt`):
1) Exact `GroovyGrapefruits` 3-Tier Ladder Wall Detection (`3000 | 2000 | 1000` on Leaders):
   - Computes exact ground-truth House Mid `hm = 0.5 * (wb + wa)` on all 5 leaders (`AVGO, AMD, NVDA, VRT, MU`).
   - Fires Priority-1 zero-latency `IOC` dislocation snipes whenever any resting order on `AVGO, AMD, NVDA, VRT, MU`
     sits `>= 4.5c` through `hm` (`ask <= hm - 0.045` or `bid >= hm + 0.045`) — the exact engine driving
     `team-043` (`Money Talks`, +$67-85/min).

2) Hard Anti-Pickoff Guard + High-Edge Corridor Maker (`team-024` +$60/min Engine):
   - NEVER rests a leader Bid `> hm - 0.05` or leader Ask `< hm + 0.05` (`keep_touch_hyst=False` on leaders),
     canceling stale quotes within ~6ms when `GroovyGrapefruits` steps its walls.
   - Disables passive entry quoting on `AVGO` (pure `IOC` sniper + fast unwind), while quoting high-edge (`>=8.5c`)
     passive liquidity inside wide `AMD, NVDA, VRT, MU` wall corridors to harvest `JazzyJellies` (+$0.07-$0.14/sh).

3) Clean Follower Maker + High-Conviction-Only Lead-Lag Sniper (`SNDK, NBIS, CRWV`):
   - Eliminates noisy 1-tick `CRWV` taker churn by clamping follower betas to tight cointegration bands and
     requiring `>= 7.5c` clean edge + `>= 8.5c` leader wall innovation before firing follower `IOC` sweeps.
   - Harvests `PrudentPoultry` noise flow passively (`ENTRY_HSP = 0.062`) with rapid top-of-book inventory exits.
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


def detect_gg_ladder_walls(
    bids: List[Tuple[float, int]], asks: List[Tuple[float, int]]
) -> Optional[Tuple[float, float, float]]:
    """Detect `GroovyGrapefruits` 3000/2000/1000 wall corridor `(hm, wb, wa)` on leaders."""
    wb = None
    for i, (p, v) in enumerate(bids):
        if v >= 2100:
            wb = p
            break
        if i + 1 < len(bids) and v >= 1100 and bids[i + 1][1] >= 1600 and abs(p - bids[i + 1][0] - 0.10) < 0.02:
            wb = p
            break

    wa = None
    for i, (p, v) in enumerate(asks):
        if v >= 2100:
            wa = p
            break
        if i + 1 < len(asks) and v >= 1100 and asks[i + 1][1] >= 1600 and abs(asks[i + 1][0] - p - 0.10) < 0.02:
            wa = p
            break

    if wb is not None and wa is not None and (wa - wb) > 0.15 and (wa - wb) <= 1.50:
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
    """Bounded EWMA 6-second return beta estimator (prevents 1-tick noise blowups)."""

    def __init__(self, b0: float, b_min: float, b_max: float):
        self.b0 = b0
        self.b_cur = b0
        self.b_min = b_min
        self.b_max = b_max
        self.s_xx = 6.0
        self.s_xy = 6.0 * b0
        self.hist: deque = deque(maxlen=150)
        self.last_sample_t = -999.0


class Rank1PredatorBot(Window30RegimeGLFTBot):
    MAX_REQ = 23
    POLLS_TRADE_TICKS = True

    FOL_POS_LIMIT = 32
    BASE_CLIP = 20
    ENTRY_HSP = 0.060
    EXIT_HSP = 0.022

    GAMMA_ID_FOL = 0.00140
    GAMMA_CUBIC_FOL = 0.035
    GAMMA_FAC = 0.00045
    ALPHA_RATE = 0.0150

    W_OU = {"SNDK": 0.85, "NBIS": 0.80, "CRWV": 0.72}
    MOM_WT = {"SNDK": 0.00, "NBIS": 0.00, "CRWV": 0.00}

    SPECS = {
        "NBIS": ("AVGO", 0.285, 0.45, 0.50),
        "CRWV": ("MU",   0.780, 0.35, 0.50),
        "SNDK": ("NVDA", 0.355, 1.50, 0.50),
    }
    LEAD_TO_FOL = {"AVGO": ("NBIS", 0.285), "MU": ("CRWV", 0.780), "NVDA": ("SNDK", 0.355)}

    # High-conviction-only follower IOC sniper (zero 1-tick CRWV churn!)
    TIGHT_SWEEP_EDGE = 0.072
    TIGHT_MIN_UPCOMING = 0.080
    MAX_JOIN_QUEUE_FOL = 210

    # Priority order for leaders: highest dislocation & maker PnL first!
    LEAD_SNIPE_ORDER = ("AVGO", "AMD", "NVDA", "VRT", "MU")

    # (snipe_edge, maker_hsp, cap, mclip, max_join_q, allow_passive_entry)
    LEAD_CFG_V2 = {
        "AVGO": (0.045, 0.115, 40, 20,  0, False),  # Pure team-043 IOC wall-dislocation sniper + fast exit!
        "AMD":  (0.045, 0.085, 36, 20, 95, True),   # +#1 Maker cash cow (+$121.9 in 6.5m) + IOC sniper!
        "NVDA": (0.045, 0.085, 36, 20, 95, True),   # Corridor Maker + IOC wall-dislocation sniper!
        "VRT":  (0.045, 0.085, 36, 20, 80, True),   # >=8.5c edge Maker (team-024 style) + IOC sniper!
        "MU":   (0.045, 0.085, 36, 20, 90, True),   # >=8.5c edge Maker (team-024 style) + IOC sniper!
    }

    def __init__(self, ex, folder=None):
        super().__init__(ex, folder)
        self.cp_oracle = LiveCounterpartyOracle()
        self.ret_betas: Dict[str, FastReturnBetaEstimator] = {
            "NBIS": FastReturnBetaEstimator(0.285, 0.20, 0.42),
            "CRWV": FastReturnBetaEstimator(0.780, 0.55, 0.96),
            "SNDK": FastReturnBetaEstimator(0.355, 0.24, 0.52),
        }
        self.oracle_flow: Dict[str, float] = {s: 0.0 for s in self.insts}
        self.sharp_flow: Dict[str, float] = {s: 0.0 for s in self.insts}
        self.noise_flow: Dict[str, float] = {s: 0.0 for s in self.insts}
        self.shield_until: Dict[str, Tuple[float, int]] = {}
        self.pos_since: Dict[str, Tuple[int, float]] = {}
        self.last_hm: Dict[str, float] = {}
        self.last_ioc_sig: Dict[Tuple[str, str], Tuple[float, float]] = {}  # (inst, side) -> (ts, best_px)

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
        """Zero-latency single-packet IOC sniper: skips same-side order cancels to beat competitors to top-of-book."""
        if want_vol <= 0:
            return False
        prev_sig = self.last_ioc_sig.get((inst, side))
        if prev_sig is not None and (now - prev_sig[0]) < 0.22 and abs(prev_sig[1] - best_opp_px) < EPS:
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
        if opp_cross:
            if not self.spend(0):
                return False
            self.ex.delete_orders(inst)
            mine = {}

        pos = int(self.ex.get_positions().get(inst, 0))
        same_open = sum(o.volume for o in mine.values() if o.side == side)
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
        if now - est.last_sample_t < 0.30:
            return est.b_cur
        est.last_sample_t = now
        est.hist.append((now, lead_hm, fol_m))
        for ts, lm, fm in reversed(est.hist):
            if now - ts >= 6.0:
                dl = lead_hm - lm
                df = fol_m - fm
                # Only update on genuine multi-tick leader wall shifts (>= 0.25) so 1-tick noise never corrupts beta!
                if abs(dl) >= 0.25:
                    w = min(1.5, dl * dl)
                    est.s_xx = 0.990 * est.s_xx + w + 0.02
                    est.s_xy = 0.990 * est.s_xy + w * (df / dl) + 0.02 * est.b0
                    est.b_cur = max(est.b_min, min(est.b_max, est.s_xy / max(1e-6, est.s_xx)))
                break
        return est.b_cur

    def _hold_urgency(self, s: str, pos: int, now: float) -> Tuple[float, float]:
        """Returns `(extra_skew, held_seconds)`."""
        if pos == 0:
            self.pos_since.pop(s, None)
            return 0.0, 0.0
        sgn = 1 if pos > 0 else -1
        prev = self.pos_since.get(s)
        if prev is None or prev[0] != sgn:
            self.pos_since[s] = (sgn, now)
            return 0.0, 0.0
        held = now - prev[1]
        if held <= 3.0:
            return 0.0, held
        return sgn * min(0.045, 0.0055 * (held - 3.0)), held

    def step(self):
        now = self.now()
        if self.t_start is None:
            self.t_start = now
        dt = 0.015 if self.last_t is None else max(0.002, min(1.0, now - self.last_t))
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

        books, bbo_mids, intact_hm, fol_hm, lead_px, micro, sobi = {}, {}, {}, {}, {}, {}, {}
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

                if s in LEADERS:
                    info = detect_gg_ladder_walls(b, a)
                    if info is not None:
                        intact_hm[s] = info
                        lead_px[s] = info[0]  # Exact GroovyGrapefruits wall mid!
                        self.last_hm[s] = info[0]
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
                self.shield_until[s] = (now + 0.90, sh_dir)

        positions = self.ex.get_positions()
        gross_pos = sum(abs(int(v)) for v in positions.values())
        gross_scale = 0.55 if gross_pos >= 150 else (0.80 if gross_pos >= 110 else 1.0)

        # =========================================================================
        # PHASE 1 (HIGHEST PRIORITY, ZERO RESERVE):
        # LEADER WALL-DISLOCATION IOC SNIPER + ANTI-PICKOFF QUOTE GUARD (`team-043` + `team-024`)
        # =========================================================================
        leader_plans = []
        for s in self.LEAD_SNIPE_ORDER:
            bids, asks = books.get(s, ([], []))
            if not bids or not asks:
                continue
            bb, bv0 = bids[0]
            ba, av0 = asks[0]
            pos = int(positions.get(s, 0))
            snipe_edge, mhsp, raw_cap, mclip, max_jq, allow_maker = self.LEAD_CFG_V2[s]
            cap = max(0, int(round(raw_cap * cap_scale * gross_scale)))

            if endgame_ioc:
                wb_ioc = (r1(ba + 0.5), -pos) if pos < 0 else None
                wa_ioc = (max(TICK, r1(bb - 0.5)), pos) if pos > 0 else None
                leader_plans.append((2000.0, s, 0.5 * (bb + ba), bids, asks, wb_ioc, wa_ioc, "ioc", "ioc"))
                continue

            if s not in intact_hm:
                # Wall broken / mid-jump shock: IMMEDIATELY pull any passive entry quotes; only unwind pos passively!
                if pos > 0:
                    leader_plans.append((500.0, s, 0.5 * (bb + ba), bids, asks, None, (ba, pos), "limit", "limit"))
                elif pos < 0:
                    leader_plans.append((500.0, s, 0.5 * (bb + ba), bids, asks, (bb, -pos), None, "limit", "limit"))
                else:
                    leader_plans.append((400.0, s, 0.5 * (bb + ba), bids, asks, None, None, "limit", "limit"))
                continue

            hm, wb, wa = intact_hm[s]
            hold_skew_l, held_s = self._hold_urgency(s, pos, now)
            inv_skew_l = (self._lead_reservation_skew(s, pos, positions) + hold_skew_l) * endgame_skew_mult
            res = hm + 0.12 * micro[s] - inv_skew_l

            # 1A) Check for riskless >= 4.5c wall-mid dislocation on external orders strictly inside (wb, wa)!
            # Also allow flat IOC scratch (`hm` edge >= 0.0) if holding inventory > 4.5s!
            buy_snipe_max = floor_tick((hm - snipe_edge) if pos >= 0 or held_s <= 4.5 else (hm - 0.002))
            sell_snipe_min = ceil_tick((hm + snipe_edge) if pos <= 0 or held_s <= 4.5 else (hm + 0.002))
            buy_snipe_max = min(buy_snipe_max, r1(wa - TICK))
            sell_snipe_min = max(sell_snipe_min, r1(wb + TICK))

            cross_b = sum(v for p, v in asks if p <= buy_snipe_max + EPS and p < wa - EPS) if is_warm else 0
            cross_a = sum(v for p, v in bids if p >= sell_snipe_min - EPS and p > wb + EPS) if is_warm else 0

            # Cap new-entry IOC size when already holding same-side inventory; allow full size when flattening!
            max_buy_ioc = (cap - pos) if pos >= 0 else min(cap - pos, -pos + mclip)
            max_sell_ioc = (cap + pos) if pos <= 0 else min(cap + pos, pos + mclip)

            want_b = want_a = None
            ot_b = ot_a = "limit"
            urg = 0.0

            if cross_b > 0 and max_buy_ioc > 0:
                if ba > hm - snipe_edge + EPS and pos < 0:
                    take_v = min(-pos, cross_b)
                else:
                    take_v = min(max_buy_ioc, cross_b)
                if take_v > 0:
                    if self._fire_fast_ioc(now, s, "bid", buy_snipe_max, ba, take_v, bids, asks, hm):
                        pos = int(self.ex.get_positions().get(s, 0))

            elif cross_a > 0 and max_sell_ioc > 0:
                if bb < hm + snipe_edge - EPS and pos > 0:
                    take_v = min(pos, cross_a)
                else:
                    take_v = min(max_sell_ioc, cross_a)
                if take_v > 0:
                    if self._fire_fast_ioc(now, s, "ask", sell_snipe_min, bb, take_v, bids, asks, hm):
                        pos = int(self.ex.get_positions().get(s, 0))

            sh_exp, sh_d = self.shield_until.get(s, (0.0, 0))
            active_sh = sh_d if now < sh_exp else 0

            # 1B) High-Edge Corridor Passive Maker (`team-024`: >= 8.5c edge from hm, strictly inside wb..wa!)
            # HARD ANTI-PICKOFF CEILING/FLOOR: NEVER rest a Bid > hm - 0.045 or Ask < hm + 0.045!
            safe_bid_ceil = min(r1(wa - TICK), floor_tick(hm - 0.045), r1(ba - TICK))
            safe_ask_floor = max(r1(wb + TICK), ceil_tick(hm + 0.045), r1(bb + TICK))

            if ot_b != "ioc" and allow_maker and pos < cap and active_sh >= 0:
                mb_px = min(safe_bid_ceil, floor_tick(res - mhsp), r1(bb + TICK))
                if mb_px > wb + EPS and (mb_px > bb + EPS or (mb_px >= bb - EPS and bv0 <= max_jq)):
                    want_b = (mb_px, min(mclip, cap - pos))

            if ot_a != "ioc" and allow_maker and pos > -cap and active_sh <= 0:
                ma_px = max(safe_ask_floor, ceil_tick(res + mhsp), r1(ba - TICK))
                if ma_px < wa - EPS and (ma_px < ba - EPS or (ma_px <= ba + EPS and av0 <= max_jq)):
                    want_a = (ma_px, min(mclip, cap + pos))

            # 1C) Fast Passive Unwind on Leaders (ALWAYS >= hm + 0.045 for ask, <= hm - 0.045 for bid so team-043 CANNOT snipe us!)
            if pos > 0 and ot_a != "ioc":
                exit_a = max(safe_ask_floor, ceil_tick(res + 0.020))
                # Step to front of passive ask queue when safe_ask_floor allows it
                if safe_ask_floor <= ba + EPS:
                    exit_a = max(safe_ask_floor, min(exit_a, ba))
                want_a = (exit_a, pos) if want_a is None else (min(want_a[0], exit_a), max(pos, want_a[1]))
            elif pos < 0 and ot_b != "ioc":
                exit_b = min(safe_bid_ceil, floor_tick(res - 0.020))
                if safe_bid_ceil >= bb - EPS:
                    exit_b = min(safe_bid_ceil, max(exit_b, bb))
                want_b = (exit_b, -pos) if want_b is None else (max(want_b[0], exit_b), max(-pos, want_b[1]))

            if ot_b == "ioc" and want_a is not None and want_a[0] <= want_b[0] + EPS:
                want_a = None
            if ot_a == "ioc" and want_b is not None and want_b[0] >= want_a[0] - EPS:
                want_b = None

            # Check if we currently have a stale resting order violating safe_bid_ceil / safe_ask_floor -> high urgency!
            mine_l = self.ex.get_outstanding_orders(s)
            for o in mine_l.values():
                if (o.side == "bid" and o.price > safe_bid_ceil + EPS) or (o.side == "ask" and o.price < safe_ask_floor - EPS):
                    urg = max(urg, 800.0)

            leader_plans.append((urg, s, hm, bids, asks, want_b, want_a, ot_b, ot_a))

        leader_plans.sort(key=lambda x: x[0], reverse=True)
        for urg, s, hm_fv, bids, asks, wb_q, wa_q, ot_b, ot_a in leader_plans:
            if urg < 700.0 and self.budget(reserve=3) <= 0:
                continue
            # keep_touch_hyst=False on leaders so stale quotes cancel IMMEDIATELY when GroovyGrapefruits moves 1 tick!
            self.execute_quote_pair(
                s, hm_fv, bids, asks, wb_q, wa_q, ot_b, ot_a, reserve=(0 if urg >= 700.0 else 2), keep_touch_hyst=False
            )

        # =========================================================================
        # PHASE 2: FOLLOWERS (`NBIS, SNDK, CRWV`) — `PrudentPoultry` Maker + High-Conviction Wall-Step Sniper
        # =========================================================================
        positions = self.ex.get_positions()
        eff_pos_lim = max(0, int(round(self.FOL_POS_LIMIT * cap_scale * gross_scale)))
        fol_plan = []
        live_betas: Dict[str, float] = {}

        for s in ("SNDK", "NBIS", "CRWV"):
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
            beta = self._update_ret_beta(s, now, lead_px[lead], cur_m)
            prev_beta = getattr(self, "_prev_beta_" + s, b0)
            setattr(self, "_prev_beta_" + s, beta)
            if s in self.alpha_c and abs(beta - prev_beta) > 1e-9 and trk.x0 is not None:
                self.alpha_c[s] -= (beta - prev_beta) * (lag_ema - trk.x0)
            live_betas[s] = beta

            x_ref = trk.x0 if trk.x0 is not None else lag_ema
            raw_ac = cur_m - beta * (lag_ema - x_ref)
            n = self.obs.get(s, 0) + 1
            self.obs[s] = n
            if n == 1:
                self.alpha_c[s] = raw_ac
            elif not is_warm or n <= 30:
                self.alpha_c[s] = ((n - 1) * self.alpha_c[s] + raw_ac) / n
            else:
                r = 1.0 - (1.0 - self.ALPHA_RATE) ** (dt / 0.20)
                self.alpha_c[s] = (1.0 - r) * self.alpha_c[s] + r * raw_ac

            u_ou = (self.alpha_c[s] + beta * (lag_ema - x_ref)) - cur_m
            self.last_u_ou[s] = u_ou
            upcoming = beta * (lead_px[lead] - lag_ema)

            noise_fade = -0.020 * math.tanh(self.noise_flow[s] / 35.0)
            clean_fv = cur_m + self.W_OU[s] * u_ou + upcoming
            fv = clean_fv + noise_fade + 0.18 * micro[s] + 0.04 * sobi[s]

            pos = int(positions.get(s, 0))
            q_lead = int(positions.get(lead, 0))
            hold_skew, _ = self._hold_urgency(s, pos, now)
            skew = (self._fol_reservation_skew(pos, q_lead, beta) + hold_skew) * endgame_skew_mult
            res = fv - skew
            clean_res = clean_fv - skew

            if endgame_ioc:
                bv = max(0, -pos)
                av = max(0, pos)
                bp = r1(ba + 0.5) if bv > 0 else bb
                ap = max(TICK, r1(bb - 0.5)) if av > 0 else ba
                fol_plan.append((abs(pos), s, fv, bids, asks, (bp, bv) if bv > 0 else None, (ap, av) if av > 0 else None, "ioc", "ioc", 0))
                continue

            b_hsp = self.ENTRY_HSP if pos >= 0 else self.EXIT_HSP
            a_hsp = self.ENTRY_HSP if pos <= 0 else self.EXIT_HSP
            raw_bp = floor_tick(res - b_hsp)
            raw_ap = ceil_tick(res + a_hsp)

            # High-conviction-only IOC sweep on followers (requires >= 8c true leader wall jump!)
            allow_cross_b = is_warm and (clean_res - ba) >= self.TIGHT_SWEEP_EDGE and upcoming >= self.TIGHT_MIN_UPCOMING
            allow_cross_a = is_warm and (bb - clean_res) >= self.TIGHT_SWEEP_EDGE and upcoming <= -self.TIGHT_MIN_UPCOMING

            ot_b = "limit"
            ot_a = "limit"

            if raw_bp >= ba - EPS:
                if allow_cross_b:
                    bp = r1(ba)
                    ot_b = "ioc"
                else:
                    bp = r1(ba - TICK)
            else:
                bp = min(raw_bp, r1(bb + TICK))

            if raw_ap <= bb + EPS:
                if allow_cross_a:
                    ap = r1(bb)
                    ot_a = "ioc"
                else:
                    ap = r1(bb + TICK)
            else:
                ap = max(raw_ap, r1(ba - TICK))

            # Fast top-of-book passive unwind when holding follower inventory
            if pos > 0 and ot_a == "limit" and ap > ba + EPS and ba >= clean_fv - 0.020:
                ap = ba
            if pos < 0 and ot_b == "limit" and bp < bb - EPS and bb <= clean_fv + 0.020:
                bp = bb

            if bp >= ap - EPS and ot_b == "limit" and ot_a == "limit":
                if pos >= 0:
                    bp = r1(ap - TICK)
                else:
                    ap = r1(bp + TICK)

            cross_b = sum(v for p, v in asks if p <= bp + EPS) if ot_b == "ioc" else 0
            cross_a = sum(v for p, v in bids if p >= ap - EPS) if ot_a == "ioc" else 0

            b_q_ok = (not is_tight_book) or (bp > bb + EPS) or (bids[0][1] <= self.MAX_JOIN_QUEUE_FOL) or (pos < 0)
            a_q_ok = (not is_tight_book) or (ap < ba - EPS) or (asks[0][1] <= self.MAX_JOIN_QUEUE_FOL) or (pos > 0)

            if cross_b > 0 and pos < eff_pos_lim:
                bv = min(eff_pos_lim - pos, cross_b)
            elif ot_b == "limit" and (fv - bp >= 0.045 or pos < 0) and pos < eff_pos_lim and b_q_ok:
                bv = min(eff_pos_lim - pos, max(-pos, self.BASE_CLIP) if pos < 0 else self.BASE_CLIP)
            else:
                bv = max(0, -pos)
                ot_b = "limit"
                bp = min(bp, r1(ba - TICK))

            if cross_a > 0 and pos > -eff_pos_lim:
                av = min(eff_pos_lim + pos, cross_a)
            elif ot_a == "limit" and (ap - fv >= 0.045 or pos > 0) and pos > -eff_pos_lim and a_q_ok:
                av = min(eff_pos_lim + pos, max(pos, self.BASE_CLIP) if pos > 0 else self.BASE_CLIP)
            else:
                av = max(0, pos)
                ot_a = "limit"
                ap = max(ap, r1(bb + TICK))

            if ot_b == "ioc" and av > 0 and ap <= bp + EPS:
                av = 0
            if ot_a == "ioc" and bv > 0 and bp >= ap - EPS:
                bv = 0

            sh_exp, sh_d = self.shield_until.get(s, (0.0, 0))
            active_sh = sh_d if now < sh_exp else 0
            urg = (900.0 if (ot_b == "ioc" or ot_a == "ioc") else 0.0) + abs(pos)
            fol_plan.append(
                (urg, s, fv, bids, asks, (bp, bv) if bv > 0 else None, (ap, av) if av > 0 else None, ot_b, ot_a, active_sh)
            )

        fol_plan.sort(key=lambda x: x[0], reverse=True)
        for urg, s, fv, bids, asks, wb_q, wa_q, ot_b, ot_a, sh_d in fol_plan:
            if urg < 500.0 and self.budget(reserve=2) <= 0:
                continue
            if sh_d > 0 and wa_q is not None and ot_a == "limit" and bids and wa_q[0] > bids[0][0] + EPS:
                wa_q = (r1(wa_q[0] + TICK), wa_q[1])
            elif sh_d < 0 and wb_q is not None and ot_b == "limit" and asks and wb_q[0] < asks[0][0] - EPS:
                wb_q = (max(TICK, r1(wb_q[0] - TICK)), wb_q[1])
            self.execute_quote_pair(
                s,
                fv,
                bids,
                asks,
                wb_q,
                wa_q,
                ot_b,
                ot_a,
                reserve=(0 if urg >= 500.0 else 2),
                keep_touch_hyst=(ot_b == "limit" and ot_a == "limit"),
            )

        for lead, (fol, _) in list(self.LEAD_TO_FOL.items()):
            if fol in live_betas:
                self.LEAD_TO_FOL[lead] = (fol, live_betas[fol])
