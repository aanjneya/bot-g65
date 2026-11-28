# Backtest: strat_top3_pair_glft:BlockPairGLFTBot auf data/round_robin_top7_round2/r04_BlockPairGLFTBot

Dauer: 3.0 min. PnL bewertet zur Mitte des Buchs.

| Kennzahl | Wert |
|---|---|
| PnL gesamt | +9.3 |
| 1. Haelfte / 2. Haelfte | -14.5 / +23.9 |
| Groesster Rueckgang | -33.3 |
| Fills (passiv / aggressiv) | 35 / 18 |
| Max. Summe aller Positionen | 199 |
| Max. Anfragen pro Sekunde | 13 |

## Pro Aktie

| Aktie | PnL | Fills | Endposition | Markout 1s | Markout 5s |
|---|---|---|---|---|---|
| AMD | +0.0 | 0 | 0 | - | - |
| AVGO | +0.0 | 0 | 0 | - | - |
| CRWV | +5.3 | 26 | 44 | -0.033 | -0.027 |
| MU | +0.0 | 0 | 0 | - | - |
| NBIS | -9.0 | 2 | 60 | +0.050 | +0.050 |
| NVDA | +16.2 | 7 | 0 | -0.007 | -0.064 |
| SNDK | -3.2 | 18 | 60 | -0.031 | -0.017 |
| VRT | +0.0 | 0 | 0 | - | - |

Markout = Preisbewegung nach unserem Fill zu unseren Gunsten (positiv = gut).
Negativer Markout = Adverse Selection: wir werden vor allem dann gefuellt, wenn der
Preis danach gegen uns laeuft.
Grenzen: unsere Orders bewegen den abgespielten Markt nicht; IOCs treffen das Buch
ohne Verzoegerung. Fuer kleine Mengen ist das brauchbar, fuer grosse zu optimistisch.
