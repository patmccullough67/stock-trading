# Metals research run

Period 2024-12-01 to 2026-11-30, SIP minute data, symbols GLD, SLV, GDX, GDXJ. Costs 0.03% each way.

## Primary test (v2 rules: green first candle, RVOL >= 2, long only)
- trades: 60
- avg_R: 0.291
- range_95: -0.133 to +0.714
- win_rate: 0.5
- half1: 0.704
- half2: -0.123
- avg_cost_R: 0.103
- PASSES: False

## By fund (primary)
- GLD: {'trades': 15, 'avg_R': -0.146, 'range_95': '-1.030 to +0.738', 'win_rate': 0.333, 'half1': -0.022, 'half2': -0.255, 'avg_cost_R': 0.236}
- SLV: {'trades': 16, 'avg_R': 0.838, 'range_95': '-0.327 to +2.003', 'win_rate': 0.438, 'half1': 2.065, 'half2': -0.388, 'avg_cost_R': 0.088}
- GDX: {'trades': 14, 'avg_R': 0.237, 'range_95': '-0.295 to +0.770', 'win_rate': 0.714, 'half1': 0.561, 'half2': -0.086, 'avg_cost_R': 0.04}
- GDXJ: {'trades': 15, 'avg_R': 0.193, 'range_95': '-0.353 to +0.740', 'win_rate': 0.533, 'half1': 0.387, 'half2': 0.024, 'avg_cost_R': 0.045}

## Reported, not judged
- Long, no volume filter: {'trades': 848, 'avg_R': -0.116, 'range_95': '-0.236 to +0.004', 'win_rate': 0.325, 'half1': 0.02, 'half2': -0.251, 'avg_cost_R': 0.152}
- Short on red first candle, RVOL >= 2: {'trades': 60, 'avg_R': 0.539, 'range_95': '+0.062 to +1.015', 'win_rate': 0.55, 'half1': 0.882, 'half2': 0.195, 'avg_cost_R': 0.108}
- Short, no volume filter: {'trades': 848, 'avg_R': -0.146, 'range_95': '-0.258 to -0.035', 'win_rate': 0.333, 'half1': -0.09, 'half2': -0.203, 'avg_cost_R': 0.148}

## Data
- GLD: 528 daily bars, 500 days of minute bars, 436 breakout trades
- SLV: 528 daily bars, 500 days of minute bars, 428 breakout trades
- GDX: 528 daily bars, 500 days of minute bars, 411 breakout trades
- GDXJ: 528 daily bars, 500 days of minute bars, 421 breakout trades
