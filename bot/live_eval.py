"""Live-Auswertung mit Verlust-Stopp (Zusatz zu bot/round_robin.py, ohne dessen Datei zu aendern).

Was es macht
  * laeuft jede Strategie NACHEINANDER auf EINER Verbindung (wie round_robin), aber
    abwechselnd und mehrfach:  A B C A B C  (weniger Zufall durch die Tageszeit)
  * Verlust-Stopp pro Runde: faellt der Gewinn seit Rundenstart unter -LOSS_STOP oder
    vom bisherigen Hoechststand um mehr als DD_STOP, wird die Runde abgebrochen und
    alles glattgestellt (Flatten macht round_robin selbst)
  * Sicherheitscheck: startet NICHT, wenn schon ein anderer Bot auf derselben Maschine laeuft
    (eine Verbindung pro Team!)
  * Bericht: pro Strategie alle Runden nebeneinander, Durchschnitt, schlechteste Runde, Stopps

Nutzung im Dev Environment (nichts startet von selbst):
    python -m bot.live_eval --minutes 15 --repeats 2
    python -m bot.live_eval --mock --seconds 6 --repeats 2      # Trockentest ohne Boerse
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
BOT = os.path.join(ROOT, "bot")
if BOT not in sys.path:
    sys.path.insert(0, BOT)

import bot.round_robin as rr  # noqa: E402

DEFAULT = [
    "strat_top3_pair_glft:BlockPairGLFTBot",
    "strat_top1_blind_kalman:BlindGraphKalmanBot",
    "strat_top4_micro_obi:StudentBookMicroPennyBot",
]

LOSS_STOP = 250.0     # Punkte seit Rundenstart
DD_STOP = 250.0       # Rueckgang vom Hoechststand der Runde
CHECK_EVERY = 1.0     # Sekunden zwischen zwei PnL-Pruefungen (spart Anfragen)

STOPPED = {}          # Rundenlabel -> Grund


class LossStop(Exception):
    pass


def _wrap(cls, label):
    """Huellt eine Strategie-Klasse: gleiche Schnittstelle, plus Verlust-Stopp."""
    class Guarded:
        def __init__(self, ex):
            self.ex = ex
            self.inner = cls(ex)
            self.insts = list(getattr(self.inner, "insts", []))
            self.t_check = 0.0
            self.start = None
            self.peak = 0.0

        def step(self):
            self.inner.step()
            now = time.monotonic()
            if now - self.t_check < CHECK_EVERY:
                return
            self.t_check = now
            insts = self.insts or sorted(self.ex.get_tradable_instruments().keys())
            vals = rr._mid_valuations(self.ex, insts)
            pnl = float(self.ex.get_pnl(valuations=vals) if vals else self.ex.get_pnl())
            if self.start is None:
                self.start = pnl
            cur = pnl - self.start
            self.peak = max(self.peak, cur)
            if cur <= -LOSS_STOP:
                STOPPED[label] = f"Verlust {cur:+.0f} <= -{LOSS_STOP:.0f}"
                raise LossStop(STOPPED[label])
            if self.peak - cur >= DD_STOP:
                STOPPED[label] = f"Rueckgang {self.peak - cur:.0f} >= {DD_STOP:.0f}"
                raise LossStop(STOPPED[label])

    Guarded.__name__ = cls.__name__
    return Guarded


def _other_bots_running():
    try:
        out = subprocess.run(["ps", "aux"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    me = str(os.getpid())
    bad = []
    for line in out.splitlines():
        if any(k in line for k in ("bot.runner", "bot.autoloop", "round_robin", "live_eval", "collector.py", "nacht.py")):
            if "grep" in line or " ps aux" in line:
                continue
            parts = line.split()
            if len(parts) > 1 and parts[1] != me:
                bad.append(line[:150])
    return bad


def main():
    global LOSS_STOP, DD_STOP
    ap = argparse.ArgumentParser(description="Live-Auswertung mit Verlust-Stopp")
    ap.add_argument("--strategies", nargs="*", default=DEFAULT)
    ap.add_argument("--minutes", type=float, default=15.0)
    ap.add_argument("--seconds", type=float, default=None)
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--loss-stop", type=float, default=LOSS_STOP)
    ap.add_argument("--dd-stop", type=float, default=DD_STOP)
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--force", action="store_true", help="Sicherheitscheck fuer laufende Bots ueberspringen")
    ap.add_argument("--out-dir", default=None)
    a = ap.parse_args()
    LOSS_STOP, DD_STOP = a.loss_stop, a.dd_stop

    if not a.mock and not a.force:
        bad = _other_bots_running()
        if bad:
            print("ABBRUCH: Es laeuft schon ein anderer Bot (eine Verbindung pro Team!):")
            for b in bad:
                print("  ", b)
            print("Erst beenden (Ctrl+C im jeweiligen Terminal), dann neu starten.")
            sys.exit(2)

    dur = a.seconds if a.seconds is not None else a.minutes * 60.0
    out = a.out_dir or os.path.join(ROOT, "data", f"live_eval_{datetime.now():%d_%H%M%S}")
    os.makedirs(out, exist_ok=True)

    orig_loader = rr._load_strategy_cls

    def loader(spec):
        base, _, label = spec.partition("#")
        return _wrap(orig_loader(base), spec)

    rr._load_strategy_cls = loader

    plan = [(s, r) for r in range(1, a.repeats + 1) for s in a.strategies]   # A B C A B C
    print(f"Plan: {len(plan)} Runden a {dur / 60:.1f} min, Stopp bei {LOSS_STOP:.0f} Verlust / {DD_STOP:.0f} Rueckgang")
    rounds = []
    for i, (s, r) in enumerate(plan, 1):
        label = f"{s}#{r}"
        sub = os.path.join(out, f"r{i:02d}_{s.split(':')[-1]}_{r}")
        res = rr.run_one_round(label, dur, sub, mock_mode=a.mock, poll_sec=0.05)
        res["strategy_base"] = s
        res["wiederholung"] = r
        res["stop_grund"] = STOPPED.get(label, "")
        rounds.append(res)
        json.dump(rounds, open(os.path.join(out, "live_eval_rounds.json"), "w"), indent=1)
        if i < len(plan):
            time.sleep(0.5 if a.mock else 3.0)

    lines = [f"# Live-Auswertung ({datetime.now():%Y-%m-%d %H:%M})", "",
             f"{len(plan)} Runden a {dur / 60:.1f} min, Verlust-Stopp {LOSS_STOP:.0f} / Rueckgang {DD_STOP:.0f}", "",
             "| Strategie | Runde | PnL | PnL/min | Max DD | Sharpe | Stopp |", "|---|---|---|---|---|---|---|"]
    for x in rounds:
        lines.append(f"| {x['strategy_base'].split(':')[-1]} | {x['wiederholung']} | {x['pnl']:+.1f} | "
                     f"{x['pnl_per_min']:+.2f} | {x['max_dd']:.1f} | {x['sharpe']:+.2f} | {x['stop_grund'] or '-'} |")
    lines += ["", "## Zusammenfassung pro Strategie", "",
              "| Strategie | Runden | Summe PnL | schlechteste Runde | Stopps | Urteil |", "|---|---|---|---|---|---|"]
    for s in a.strategies:
        rs = [x for x in rounds if x["strategy_base"] == s]
        if not rs:
            continue
        tot = sum(x["pnl"] for x in rs)
        worst = min(x["pnl"] for x in rs)
        stops = sum(1 for x in rs if x["stop_grund"])
        ok = all(x["pnl"] > 0 for x in rs) and not stops
        lines.append(f"| {s.split(':')[-1]} | {len(rs)} | {tot:+.1f} | {worst:+.1f} | {stops} | "
                     f"{'in ALLEN Runden im Plus' if ok else 'nicht stabil'} |")
    lines += ["", "Regel: nur eine Strategie nehmen, die in allen Runden im Plus war und nie gestoppt wurde."]
    path = os.path.join(out, "live_eval_report.md")
    open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print("\n" + "\n".join(lines))


if __name__ == "__main__":
    main()
