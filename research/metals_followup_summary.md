# Metals research run

Period 2024-12-01 to 2026-11-30, SIP minute data, symbols SIL, SILJ, PPLT, PALL. Costs 0.03% each way.

## Primary test (v2 rules: green first candle, RVOL >= 2, long only)
- trades: 85
- avg_R: -0.167
- range_95: -0.460 to +0.127
- win_rate: 0.329
- half1: 0.115
- half2: -0.441
- avg_cost_R: 0.074
- PASSES: False

## By fund (primary)
- SIL: {'trades': 19, 'avg_R': -0.156, 'range_95': '-0.630 to +0.318', 'win_rate': 0.368, 'half1': 0.197, 'half2': -0.474, 'avg_cost_R': 0.05}
- SILJ: {'trades': 18, 'avg_R': -0.151, 'range_95': '-0.668 to +0.367', 'win_rate': 0.389, 'half1': 0.245, 'half2': -0.546, 'avg_cost_R': 0.044}
- PPLT: {'trades': 23, 'avg_R': -0.407, 'range_95': '-0.962 to +0.148', 'win_rate': 0.217, 'half1': -0.045, 'half2': -0.739, 'avg_cost_R': 0.097}
- PALL: {'trades': 25, 'avg_R': 0.035, 'range_95': '-0.662 to +0.732', 'win_rate': 0.36, 'half1': -0.131, 'half2': 0.188, 'avg_cost_R': 0.092}

## Reported, not judged
- Long, no volume filter: {'trades': 715, 'avg_R': -0.094, 'range_95': '-0.207 to +0.018', 'win_rate': 0.351, 'half1': 0.003, 'half2': -0.191, 'avg_cost_R': 0.084}
- Short on red first candle, RVOL >= 2: {'trades': 93, 'avg_R': -0.293, 'range_95': '-0.527 to -0.058', 'win_rate': 0.333, 'half1': -0.188, 'half2': -0.395, 'avg_cost_R': 0.071}
- Short, no volume filter: {'trades': 794, 'avg_R': -0.088, 'range_95': '-0.201 to +0.025', 'win_rate': 0.355, 'half1': -0.109, 'half2': -0.066, 'avg_cost_R': 0.085}

## Follow-up pass line (set Dec 8, 2026 before this run): short on red first candle, RVOL >= 2
- {'trades': 93, 'avg_R': -0.293, 'range_95': '-0.527 to -0.058', 'win_rate': 0.333, 'half1': -0.188, 'half2': -0.395, 'avg_cost_R': 0.071}
- PASSES (>= +0.2R after costs over 40+ trades, >= +0.1R in each half): False

## Data
- SIL: 528 daily bars, 500 days of minute bars, 414 breakout trades
- SILJ: 528 daily bars, 500 days of minute bars, 404 breakout trades
- PPLT: 528 daily bars, 500 days of minute bars, 350 breakout trades
- PALL: 528 daily bars, 500 days of minute bars, 341 breakout trades
