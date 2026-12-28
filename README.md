# Gold Wick Sniper v2 (1-Minute Gold Alert Bot)

A small Python web service that checks **spot Gold (Twelve Data `XAU/USD` or OANDA `XAU_USD`)** — or, as a fallback,
**Binance PAXGUSDT** (a gold-backed token that tracks gold) — every minute and sends a **phone alert via ntfy.sh** when the **Gold Wick Sniper v2** setup appears.
It also tracks the open trade (trailing stop, 24h max hold) and your paper balance.

It only sends alerts. It never places trades.

---

## 1. The v2 strategy in plain words

1. **Big-picture direction (Daily chart).** Daily EMA 20 vs Daily EMA 50, using only closed
   Monday-Friday daily candles **before today** (weekend PAXG candles are ignored, no lookahead).
   - EMA 20 above EMA 50 = **UP** -> LONG (BUY) only.
   - EMA 20 below EMA 50 = **DOWN** -> SHORT (SELL) only.
2. **4-hour trend and previous 1-hour candle must agree** (same as before): 4H EMA20/EMA50 in the
   trade direction; previous closed 1H candle the right colour with a rejection wick of at least 25%.
3. **A fresh 1-hour level.** Last 24 closed 1H candles before the current hour; a 1H high (SHORT) or
   low (LONG) that no 1-minute candle has closed beyond since that hour ended. Closest level wins.
4. **Touch zone scales with price:** c1 may reach **0.12% of the level** on the near side and
   **0.18%** on the far side (instead of the old fixed $3 / $5).
5. **Two 1-minute confirmation candles:** c1 touches the zone and closes back through the level,
   c2 continues and closes beyond c1's low (SHORT) or high (LONG).
6. **Trade plan**
   - Entry reference = c2 close.
   - Initial Stop Loss = level +/- **0.18% of the level**. Risk = distance from entry to SL.
   - Skip if risk < max($1.00, 0.05% of entry), or if risk **> $20 per oz** (the $200 cap at 0.10 lot).
   - **No fixed take profit.** Once price reaches **+3R**, the trailing stop turns on: SL moves to
     1R behind the best price (locking at least +2R) and keeps ratcheting forward, never backward.
   - **24-hour max hold** (1,440 one-minute candles): if no stop is hit, the trade closes at the close.
   - On each minute: the current SL is checked first, then the best price / trail is updated.
7. **Lot size (1% rule):** before every trade,
   `oz = floor(balance x 1% / risk)`, minimum 1 oz; `lots = oz / 100` (0.01 lot = 1 oz = $1 per $1 move).
   The balance updates after every closed trade by `(points - $0.32 spread) x oz`.
8. **House rules**
   - Monday to Friday only (UTC). Dates in `SKIP_DATES` are skipped (empty by default).
   - **Asia session skipped:** UTC hours 0-6 = **5:30 AM - 12:30 PM IST**. Active 12:30 PM - 5:30 AM IST.
   - 30-minute cooldown per (level hour, direction). The same minute is never alerted twice.
   - **One open trade at a time.**

### 5-year backtest (XAUUSD, Dec 2021 - Dec 2026, $5,000 start, 1% compounding)
About **971 trades**, **$5,000 -> ~$31,094**, 5/5 green years, lowest balance ~$4,806.
Re-run it with the bot's own code: `python tools/parity_replay_v2.py <XAUUSD_1m_5y.csv>`.

> v2 worked on Gold only in cross-market tests. Paper trade it first.

**Price note:** with the OANDA feed, alert prices are spot `XAU_USD` BID prices, normally within
about $0.50-$1.00 of Vantage `XAUUSD`. With the Binance feed, prices are PAXGUSDT, which can be
$5-$25+ away from spot XAUUSD, so then use the same distances rather than the absolute prices.

---

## 2. Phone alerts (3 types)

```
🟢 Gold Wick Sniper v2 · BUY
📍 Entry: $4,120.50
🛡️ Stop Loss: $4,108.00 ($12.50 stop)
⚖️ Lot Size: 0.04 lots ($50.00 risk · 1.0% of $5,000.00)
🚀 Trail starts: $4,158.00 (+3R)
⏱️ Max hold: 24h · 📈 Daily trend: UP
```

```
🔄 Gold Wick Sniper v2 · MOVE SL
🎯 Price hit: $4,158.00 (+3.0R)
🛡️ Move SL to: $4,145.50 (+2.0R locked)
⚖️ Lot Size: 0.04 lots
```
Sent when the trail first turns on, then only when the SL improves by at least 0.5R (no minute spam).

```
✅ Gold Wick Sniper v2 · CLOSED (+2.8R)
📊 BUY closed by Trailing SL at $4,155.50
💰 P&L: +$138.72 (+2.8R)
🏦 New Balance: $5,138.72
```
Losses use ❌. "closed by" is Trailing SL, Stop Loss or 24h max hold. R and P&L are after the $0.32 spread.

Emoji titles are sent through ntfy's JSON publish API (UTF-8), so HTTP headers never hit a latin-1 error.

---

## 3. Web addresses

| Address | What it does |
|---|---|
| `GET /` or `GET /health` | Status, time, Daily trend (EMA20/EMA50), balance, open trade, last scan |
| `GET /scan` or `POST /scan` | Runs one scan (cron-job.org calls this every minute). `?force=1` skips the Twelve Data throttle |
| `GET /test-alert` or `POST /test-alert` | Sends a test push |
| `GET/POST /reset-trade` | Clears the open-trade slot if you closed the trade yourself (balance unchanged) |
| `GET/POST /set-balance?amount=5000` | Sets your current balance (used for the next lot size) |
| `GET/POST /reset-balance` | Sets the balance back to `ACCOUNT_BALANCE` |

Settings (environment variables):

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8081` | Local port (8080 is busy on your laptop). Render sets this itself. |
| `NTFY_TOPIC` | `supreeth-gold-alerts-8492` | Your ntfy topic |
| `NTFY_BASE_URL` | `https://ntfy.sh` | ntfy server |
| `SCAN_SECRET` | empty | If set, action endpoints need `?secret=...` or header `X-Scan-Secret` |
| `NOTIFY_ON_TRAIL` / `NOTIFY_ON_CLOSE` | `true` | SL-moved pushes / trade-closed pushes |
| `SKIP_DATES` | empty | UTC dates with no new signals |
| `SKIP_UTC_HOURS` | `0,1,2,3,4,5,6` | Asia skip (5:30 AM - 12:30 PM IST) |
| `TOUCH_ZONE_PCT` / `SL_BUFFER_PCT` | `0.0012` / `0.0018` | Price-scaled zone and stop buffer |
| `MAX_RISK_USD` | `20` | Skip signals with risk above $20 per oz |
| `TRAIL_TRIGGER_R` / `TRAIL_DIST_R` | `3.0` / `1.0` | Trail starts at +3R, stays 1R behind best price |
| `TRAIL_NOTIFY_STEP_R` | `0.5` | Minimum SL improvement before another SL-moved push |
| `SPREAD_USD` | `0.32` | Spread deducted per oz when a trade closes |
| `ACCOUNT_BALANCE` | `5000` | Starting balance when no saved state exists |
| `RISK_PCT` | `0.01` | Risk per trade (1%) |
| `MIN_LOT_SIZE` / `LOT_STEP` | `0.01` / `0.01` | Lot rounding |
| `DRY_RUN` | `false` | `true` = never send to ntfy (`NTFY_ENABLED=false` does the same) |
| `STATE_FILE` | `state.json` | Saved bot memory (trade, balance, peak, closed count, total P&L) |
| `DATA_FEED` | auto | `twelvedata`, `oanda` or `binance` (newer name for `DATA_PROVIDER`; wins if both are set). Empty = `oanda` if `OANDA_API_TOKEN` is set, else `binance` |
| `DATA_PROVIDER` | auto | Older name for `DATA_FEED`, still works |
| `TWELVEDATA_API_KEY` | empty | Free key from https://twelvedata.com/register (needed for `DATA_FEED=twelvedata`) |
| `TWELVEDATA_SYMBOL` | `XAU/USD` | Twelve Data symbol |
| `TWELVEDATA_BASE_URL` | `https://api.twelvedata.com` | Twelve Data API address |
| `MIN_SCAN_INTERVAL_SECONDS` | `110` for Twelve Data, `0` otherwise | Minimum seconds between real scans; earlier `/scan` calls answer `throttled` |
| `OANDA_API_TOKEN` | empty | Free token from OANDA **Manage API Access** |
| `OANDA_ENV` | `practice` | `practice` (api-fxpractice.oanda.com) or `live` (api-fxtrade.oanda.com) |
| `OANDA_INSTRUMENT` | `XAU_USD` | OANDA instrument |
| `OANDA_PRICE` | `B` | `B` bid (backtest / Vantage charts), `M` mid, `A` ask |
| `SYMBOL` | `PAXGUSDT` | Binance symbol (only used with the Binance feed) |

---

## 4. Run and test on your Windows laptop (PowerShell)

```powershell
cd C:\SupreethWork\gold-wick-sniper-v2
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pytest -v
```
All tests should pass. Tests never contact ntfy, Binance, OANDA or Twelve Data.

Dry-run locally (no phone alerts):
```powershell
$env:DRY_RUN = "true"
uvicorn app.main:app --host 0.0.0.0 --port 8081
```
Then in a second window:
```powershell
curl.exe http://localhost:8081/health
curl.exe http://localhost:8081/scan
curl.exe http://localhost:8081/test-alert
curl.exe "http://localhost:8081/set-balance?amount=5000"
```

---

## 5. GitHub and Render (free)

Push the folder to your repository yourself (you manage Git). On Render: **New + -> Web Service**,
runtime Python 3, build `pip install -r requirements.txt`,
start `uvicorn app.main:app --host 0.0.0.0 --port $PORT`, instance **Free**.
Environment variables: `NTFY_TOPIC=supreeth-gold-alerts-8492`, `ACCOUNT_BALANCE=5000`, `RISK_PCT=0.01`,
`DRY_RUN=false`, optional `SCAN_SECRET`. Do not set `PORT`. `render.yaml` supports **New + -> Blueprint**.

**Memory note:** Render's free disk is wiped on redeploy/restart. The bot then starts again from
`ACCOUNT_BALANCE` with no open trade. If your real/paper balance differs, call
`/set-balance?amount=...` after a redeploy.

## 5b. Switch the price feed to OANDA spot XAU_USD (free)

1. Create a free **OANDA Practice (demo)** account at oanda.com (no deposit needed).
2. Log in, open **Manage API Access** (under your profile / account tools) and click **Generate**
   to create a personal access token. Copy it. Keep it private; never put it in GitHub.
3. In Render open your service -> **Environment** -> **Add Environment Variable**:
   - `OANDA_API_TOKEN` = the token you copied
   - `OANDA_ENV` = `practice`
   - `OANDA_PRICE` = `B`
   - `OANDA_INSTRUMENT` = `XAU_USD`
   - `DATA_PROVIDER` can stay empty (OANDA turns on automatically once the token is set), or set it to `oanda`.
4. Save. Render redeploys. Open `https://<your-app>.onrender.com/health`: it should show
   `"data_provider": "oanda"`, `"symbol": "XAU_USD"`, `"oanda_env": "practice"`.
5. Open `/scan` once: `"status": "ok"` and `"price"` should be close to your Vantage XAUUSD chart.

Notes:
- A Practice token only works with `OANDA_ENV=practice`; a Live token only with `OANDA_ENV=live`.
  A mismatch gives `HTTP 401` in `/scan`.
- The bot asks OANDA for 4H and Daily candles aligned to **00:00 UTC**, the same buckets as the
  backtest and Binance (OANDA's own default is 17:00 New York).
- To go back to Binance, set `DATA_PROVIDER=binance` (the token can stay saved).
- Spot Gold is closed on weekends, so there are no new candles from Friday night to Sunday evening (UTC).


## 5c. Switch the price feed to Twelve Data spot XAU/USD (free, works in India)

Twelve Data gives real spot Gold (`XAU/USD`) prices, normally very close to your Vantage `XAUUSD`
chart, and does not need a broker account. The free plan allows **800 API credits per day**.

1. Sign up free at https://twelvedata.com/register (email only, no card).
2. Copy your API key from the Twelve Data dashboard.
3. In Render open your service -> **Environment** and set:
   - `DATA_FEED` = `twelvedata`
   - `TWELVEDATA_API_KEY` = the key you copied (keep it private, never put it in GitHub)
   - `TWELVEDATA_SYMBOL` = `XAU/USD` (optional, this is the default)
   - If `OANDA_API_TOKEN` is still saved, that is fine: `DATA_FEED=twelvedata` wins.
4. Save. Render redeploys. Open `https://<your-app>.onrender.com/health`: it should show
   `"data_provider": "twelvedata"`, `"symbol": "XAU/USD"`, `"twelvedata_api_key_set": true`,
   `"api_calls_today"` and `"api_daily_limit": 800`.
5. If an old trade from the Binance PAXG feed is still open, call `/reset-trade` once, because its
   prices were on the PAXG scale.

How the bot stays inside the free 800 credits/day:
- **Scans about every 2 minutes.** `MIN_SCAN_INTERVAL_SECONDS` defaults to 110 for Twelve Data.
  If cron-job.org calls `/scan` every minute, the in-between calls answer
  `"status": "throttled"` without contacting Twelve Data. cron-job.org can stay at every minute
  or be changed to every 2 minutes. Every new closed 1-minute candle is still checked on the next
  scan (catch-up), so no setup is missed. Add `?force=1` to `/scan` to scan immediately.
- **1-hour, 4-hour and Daily candles are cached.** Daily is fetched about once per UTC day,
  4-hour once per 4-hour block, 1-hour once per hour. Only the 1-minute candles are fetched on
  every active scan.
- **Weekends and the Asia session cost nothing when no trade is open.** On Saturday/Sunday (UTC)
  or 00:00-06:59 UTC (5:30 AM - 12:29 PM IST) `/scan` answers `"status": "skipped"` with no
  Twelve Data call. If a trade is still open overnight, the bot keeps checking it about every
  5 minutes so the stop, trailing stop and 24-hour close still fire.
- Typical weekday use is about **530 credits**, safely under 800. `/health` shows `api_calls_today`.

Only fully closed candles are used: a candle is kept only once its close time has passed.

## 6. cron-job.org

Create a cronjob with URL `https://<your-app>.onrender.com/scan` (add `?secret=...` if used),
schedule Custom: every minute, every hour, every day, every month, Monday-Friday (`* * * * 1-5`).
