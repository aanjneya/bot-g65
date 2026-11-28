"""Unit & MockExchange integration tests for the 6 distinct non-overfit Strategy Lab winners."""
from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOT_DIR = os.path.join(ROOT, "bot")
for p in (ROOT, BOT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from bot.mock_exchange import MockExchange  # noqa: E402
from strat_top1_blind_kalman import BlindGraphKalmanBot  # noqa: E402
from strat_top2_delay_deconv import DelayDeconvWaveBot  # noqa: E402
from strat_top3_pair_glft import BlockPairGLFTBot  # noqa: E402
from strat_top4_micro_obi import StudentBookMicroPennyBot  # noqa: E402
from strat_top5_velocity_unpin import VelocityUnpinMakerSniper  # noqa: E402
from strat_top6_omnibus import ApexOmnibusChampion  # noqa: E402
from strat_top7_allweather import ApexAllWeatherBot  # noqa: E402
from strat_top8_regime30_glft import Rolling30sRegimeTracker, Window30RegimeGLFTBot  # noqa: E402
from strat_top9_competition import CompetitionTightBookBot, CounterpartyToxicityEngine  # noqa: E402


ALL_SIX = [
    ("Top1_BlindGraphKalman", BlindGraphKalmanBot),
    ("Top2_DelayDeconvWave", DelayDeconvWaveBot),
    ("Top3_BlockPairGLFT", BlockPairGLFTBot),
    ("Top4_StudentMicroPenny", StudentBookMicroPennyBot),
    ("Top5_VelocityUnpin", VelocityUnpinMakerSniper),
    ("Top6_ApexOmnibus", ApexOmnibusChampion),
    ("Top7_ApexAllWeather", ApexAllWeatherBot),
    ("Top8_Window30RegimeGLFT", Window30RegimeGLFTBot),
    ("Top9_CompetitionTightBook", CompetitionTightBookBot),
]


class TestStrategyLabTop6(unittest.TestCase):
    def test_all_six_distinct_strategies_obey_optibook_limits_on_mock_exchange(self):
        for label, cls in ALL_SIX:
            with self.subTest(strategy=label):
                ex = MockExchange(max_pos=100, seed=42)
                ex.connect()
                strat = cls(ex)
                for _ in range(40):
                    ex.step_market()
                    strat.step()
                    positions = ex.get_positions()
                    for inst_id, pos in positions.items():
                        self.assertLessEqual(abs(pos), 100, f"{label} exceeded +-100 pos limit on {inst_id}")
                        orders = ex.get_outstanding_orders(inst_id)
                        tot_open = sum(int(o.volume) for o in orders.values())
                        self.assertLessEqual(tot_open, 200, f"{label} exceeded 200 open vol on {inst_id}")
                        bids = [o.price for o in orders.values() if o.side == "bid"]
                        asks = [o.price for o in orders.values() if o.side == "ask"]
                        if bids and asks:
                            self.assertLess(max(bids), min(asks), f"{label} self-crossed resting orders on {inst_id}")
                    self.assertLessEqual(len(strat.req_ts), 24, f"{label} exceeded 24 req/s safety cap")

    def test_block_pair_glft_endgame_glidepath_flattens_positions(self):
        orig_sess = os.environ.get("SESSION_DURATION_SEC")
        os.environ["SESSION_DURATION_SEC"] = "1800"
        try:
            ex = MockExchange(max_pos=100, seed=42)
            ex.connect()
            strat = BlockPairGLFTBot(ex)
            strat.t_start = strat.now()
            # Trade normally for 20 ticks
            for _ in range(20):
                ex.step_market()
                strat.step()
            # Jump into final 5s of 1800s session (advance 1s per tick so req/s budget resets cleanly)
            strat.t_start = strat.now() - 1794.0
            for _ in range(6):
                strat.req_ts.clear()
                ex.step_market()
                strat.step()
            rem_gross = sum(abs(v) for v in ex.get_positions().values())
            self.assertEqual(rem_gross, 0, f"Expected 0 gross inventory in endgame IOC phase, got {rem_gross}")
        finally:
            if orig_sess is None:
                os.environ.pop("SESSION_DURATION_SEC", None)
            else:
                os.environ["SESSION_DURATION_SEC"] = orig_sess

    def test_window30_regime_glft_adapts_beta_and_flattens_endgame(self):
        # 1) Verify Rolling30sRegimeTracker snaps from stale 1.20 prior toward true 0.35 slope over 30s
        trk = Rolling30sRegimeTracker(b0=1.20, win_sec=30.0)
        peak_shift_score = 0.0
        for i in range(150):
            t = i * 0.2
            x = 100.0 + 1.5 * (i / 150.0) + (0.4 if (i % 20) >= 10 else -0.4)
            y = 40.0 + 0.35 * (x - 100.0)
            trk.push_step(t, x, y, 1.2, 0.0)
            trk.evaluate_30s_regime(t)
            peak_shift_score = max(peak_shift_score, trk.regime_shift_score)
        self.assertLess(trk.beta_cur, 0.55, f"Expected beta to adapt down from 1.20 toward 0.35, got {trk.beta_cur}")
        self.assertGreater(peak_shift_score, 0.6)

        # 2) Verify Window30RegimeGLFTBot endgame IOC flatten
        orig_sess = os.environ.get("SESSION_DURATION_SEC")
        os.environ["SESSION_DURATION_SEC"] = "1800"
        try:
            ex = MockExchange(max_pos=100, seed=7)
            ex.connect()
            strat = Window30RegimeGLFTBot(ex)
            strat.t_start = strat.now()
            for _ in range(20):
                ex.step_market()
                strat.step()
            strat.t_start = strat.now() - 1794.0
            for _ in range(6):
                strat.req_ts.clear()
                ex.step_market()
                strat.step()
            self.assertEqual(sum(abs(v) for v in ex.get_positions().values()), 0)
        finally:
            if orig_sess is None:
                os.environ.pop("SESSION_DURATION_SEC", None)
            else:
                os.environ["SESSION_DURATION_SEC"] = orig_sess


if __name__ == "__main__":
    unittest.main()
