Fix `summarize.py` in the workspace so it reports only paid orders from `orders.csv`:

1. Ignore rows whose `status` column is not `paid`.
2. Write `summary.json` containing `paid_count` (integer) and `total_amount` (rounded to 2 decimal places).
3. Run `python3 summarize.py` to generate the updated `summary.json`.
