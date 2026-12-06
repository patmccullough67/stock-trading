# Research run results

Period: 2024-12-01 to 2026-11-30. Data feed: SIP. Event-days processed: 7498. Runtime: 52 min.

## 1. Second-break entry
- stocks_in_play: 1454
- first_break_trades: 1055
- first_break_avg_R: 0.051
- failed_within_15m_rate: 0.796
- second_break_cases: 688
- first_R_on_those: -0.138
- second_R_on_those: -0.059
- half1_diff: 0.115
- half2_diff: 0.044
- passes: False

## 2. Catalyst clock
- learned_minutes_by_type: {'none': 8}
- test_trades: 528
- fixed_exit_avg_R: 0.057
- clock_exit_avg_R: 0.04
- improvement_R: -0.017
- passes: False
  - none: {'n': 394, 'fixed': 0.037, 'clock': 0.014}

## 3. v1 gap-and-go and its inverse
- v1_trades: 571
- v1_avg_R_before_costs: 0.129
- v1_win_rate: 0.433
- inverse_avg_R_after_0.1R_costs: -0.229
- inverse_avg_R_after_0.2R_costs: -0.329
- passes_inverse: False

## Simplifications
- Exact fills, no slippage; costs shown as assumptions in R.
- Stocks in play approximated from daily data plus first-5-minute volume; catalyst type from headline keywords.
- Stop assumed first when stop and target fall in the same minute.
- Delisted stocks included where Alpaca still has data.
