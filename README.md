# Options levels monitor

Computes options-derived support and resistance for any ticker from Alpaca data:
put wall, call wall, gamma flip, max pain per expiry, high open-interest strikes,
expected move. It also alerts when price nears a level or a wall moves.

## Run
```
pip install requests
export APCA_API_KEY_ID=...  APCA_API_SECRET_KEY=...    # your paper keys work
python options_levels.py MU NVDA AMD
```
Options: `--days 45` (expiry window), `--alert-pct 1.5`, `--dir levels`.
Output: one summary per ticker, `ALERT` lines, and `levels/<TICKER>.json`.
Exit code 2 means an alert fired.

## Daily schedule examples
Open interest updates once a day, so run it once before the US open
(about 6:00 PM Dubai) and optionally again mid-session for price alerts.

cron (on your computer, times are local):
```
0 18 * * 1-5  cd ~/options-levels && python3 options_levels.py MU >> run.log 2>&1
```

GitHub Actions (`.github/workflows/levels.yml`, keys stored as repo secrets):
```yaml
on:
  schedule: [{cron: "0 14 * * 1-5"}]   # 14:00 UTC = 18:00 Dubai
  workflow_dispatch:
jobs:
  levels:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pip install requests
      - run: python options_levels.py MU
        env:
          APCA_API_KEY_ID: ${{ secrets.APCA_API_KEY_ID }}
          APCA_API_SECRET_KEY: ${{ secrets.APCA_API_SECRET_KEY }}
```

## Limits
- Gamma flip assumes dealers are long calls and short puts. That is the usual
  public convention, not a fact about who holds what.
- On the free `indicative` feed, IV and quotes are delayed/approximate.
  Contracts with no IV are left out of the gamma math (count in `missing_iv_contracts`).
- Not yet run against live Alpaca. Field names follow Alpaca's documented API.
