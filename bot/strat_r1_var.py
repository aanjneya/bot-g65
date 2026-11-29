"""Scratch parameter variants of Rank1PredatorBot for recording backtests."""
from strat_rank1_predator import Rank1PredatorBot


class VEdge04(Rank1PredatorBot):
    FOL_SWEEP_EDGE = 0.040
    FOL_MIN_LEAD_IMP = 0.040


class VEntry045(Rank1PredatorBot):
    ENTRY_HSP = 0.045


class VCap80(Rank1PredatorBot):
    FOL_SNIPE_CAP = 80
    FOL_MAKER_CAP = 40


class VAll(Rank1PredatorBot):
    FOL_SWEEP_EDGE = 0.040
    FOL_MIN_LEAD_IMP = 0.040
    ENTRY_HSP = 0.045
    FOL_SNIPE_CAP = 80
    FOL_MAKER_CAP = 40
