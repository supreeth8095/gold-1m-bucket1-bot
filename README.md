# Gold Wick Sniper (1-Minute Gold Alert Bot)

A small Python web service that checks **Binance PAXGUSDT** (a gold-backed token that tracks gold)
every minute and sends a **phone alert via ntfy.sh** when the **Gold Wick Sniper** setup appears.

It only sends alerts. It never places trades.

---

## 1. The strategy in plain words (Gold Wick Sniper)

Think of it as: *"price comes back to an old 1-hour high/low that nobody has broken yet, and the
1-minute candles confirm it is turning away."*

1. **Big-picture direction (4-hour chart).** Compare the 4H EMA 20 with the 4H EMA 50, using only
   closed 4H candles.
   - EMA 20 above EMA 50 = uptrend, so **LONG only**.
   - EMA 20 below EMA 50 = downtrend, so **SHORT only**.
2. **The previous closed 1-hour candle must agree.**
   - For a SHORT it must be **red** (closed below its open) with an **upper wick of at least 25%** of its range.
   - For a LONG it must be **green** with a **lower wick of at least 25%** of its range.
3. **A fresh 1-hour level.** Look at the last 24 closed 1-hour candles before the current hour.
   - SHORT: a 1H **high** that no 1-minute candle has **closed above** since that hour ended.
   - LONG: a 1H **low** that no 1-minute candle has **closed below** since that hour ended.
   - If several levels qualify, the one closest to the touch is used.
4. **Two 1-minute confirmation candles** (c1 = the candle before, c2 = the latest closed candle):
   - SHORT: c1 is red, its high comes within $3 below to $5 above the level, and c1 closes back at or
     below the level. Then c2 is red and closes **below c1's low**.
   - LONG: c1 is green, its low comes within $5 below to $3 above the level, and c1 closes back at or
     above the level. Then c2 is green and closes **above c1's high**.
5. **Trade plan** (the alert fires right after c2 closes):
   - Entry reference = c2 close.
   - Stop Loss = level + $5 (SHORT) or level − $5 (LONG).
   - Take Profit = **3 × risk** (1:3).
   - Skip if the risk is below $1.50. With a $5 stop this practically never happens.
6. **House rules**
   - Monday to Friday only (UTC). No new signals on Saturdays/Sundays or on dates in `SKIP_DATES`.
   - The same minute is never alerted twice, even if `/scan` is called several times.
   - 30-minute cooldown per (level hour, direction).
   - **One open trade at a time.** The bot tracks the open trade and frees the slot when SL, TP or the
     24-hour maximum hold (1,440 one-minute candles, same as the backtest) is reached. If SL and TP are
     both touched in the same minute, it counts as SL (conservative). With `NOTIFY_ON_CLOSE=true`
     you also get a "Trade closed" push.

These rules were checked against the 2-year research backtest (Dukascopy XAUUSD, Dec 2024 – Dec 2026).
Replaying that data through this bot's logic reproduced **all 732 Bucket 1 trades exactly**
(+102.4R net). See `tools/parity_replay.py`.

> Backtest reminder: win rate is about **30%**. It makes money because winners pay 3R, but losing
> streaks of 10–15 trades happened. Risk 0.5% (about $25 on $5,000) or test on demo first.

**Price note:** alerts use Binance **PAXGUSDT** prices. Your broker's XAUUSD price can differ by a few
dollars, so treat Entry/SL/TP as references and use the same **distances**.

---

## 2. What each web address does

| Address | What it does |
|---|---|
| `GET /` or `GET /health` | Status, UTC + IST time, open trade, last scan summary |
| `GET /scan` or `POST /scan` | Runs one scan (cron-job.org calls this every minute) |
| `GET /test-alert` or `POST /test-alert` | Sends a test push to your ntfy topic |
| `POST /reset-trade` (or `GET`) | Clears the open-trade slot if you closed the trade yourself |

Settings (environment variables):

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8081` | Local port (8080 is busy on your laptop). Render sets this itself. |
| `NTFY_TOPIC` | `supreeth-gold-alerts-8492` | Your ntfy topic |
| `NTFY_BASE_URL` | `https://ntfy.sh` | ntfy server |
| `SCAN_SECRET` | empty | If set, `/scan`, `/test-alert`, `/reset-trade` need `?secret=...` or header `X-Scan-Secret` |
| `NOTIFY_ON_CLOSE` | `true` | Send "Trade closed" pushes |
| `SKIP_DATES` | `2026-12-25,2027-01-01` | UTC dates with no new signals |
| `DRY_RUN` | `false` | `true` = never send anything to ntfy (safe testing) |
| `STATE_FILE` | `state.json` | Saved bot memory |

---

## 3. Run and test on your Windows laptop (PowerShell)

1. Unzip the project, then open PowerShell in the folder:
   ```powershell
   cd C:\SupreethWork\gold-1m-bucket1-bot
   ```
2. Create a virtual environment and install:
   ```powershell
   py -3.12 -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements-dev.txt
   ```
   (If PowerShell blocks activation, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.)
3. Run the tests:
   ```powershell
   pytest -v
   ```
   All tests should pass. Tests never contact ntfy or Binance.
4. Start the bot in **dry-run** mode (no phone alerts):
   ```powershell
   $env:DRY_RUN = "true"
   $env:PORT = "8081"
   uvicorn app.main:app --host 0.0.0.0 --port 8081
   ```
5. In a **second** PowerShell window:
   ```powershell
   curl.exe http://localhost:8081/health
   curl.exe http://localhost:8081/scan
   curl.exe http://localhost:8081/test-alert
   ```
   Or just open those addresses in your browser. `/scan` returns JSON with `trend_4h`,
   `latest_evaluation`, `signal_fired`, `active_trade`, etc.
6. To allow real alerts locally, stop the bot (Ctrl+C), set `$env:DRY_RUN = "false"` and start it again.
   Your laptop must stay on and call `/scan` every minute, so for 24/5 use Render (below).

---

## 4. Put the code on GitHub

1. Sign in at https://github.com and click **New repository**. Name it e.g. `gold-1m-bucket1-bot`,
   choose Public or Private, and **do not** add a README. Click **Create repository**.
2. In PowerShell, inside the project folder:
   ```powershell
   git init
   git add .
   git commit -m "Bucket 1 1-minute Gold alert bot"
   git branch -M main
   git remote add origin https://github.com/<your-username>/gold-1m-bucket1-bot.git
   git push -u origin main
   ```
   `.gitignore` already keeps `.venv`, `state.json` and caches out of the repo.

---

## 5. Deploy on Render (free)

1. Go to https://render.com and sign in with GitHub.
2. Click **New +** → **Web Service** → connect your `gold-1m-bucket1-bot` repository.
3. Fill in:
   - **Language / Runtime:** Python 3
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
   - **Instance type:** **Free**
4. Under **Environment Variables** add:
   - `NTFY_TOPIC` = `supreeth-gold-alerts-8492`
   - `NOTIFY_ON_CLOSE` = `true`
   - `DRY_RUN` = `false`
   - `SKIP_DATES` = `2026-12-25,2027-01-01`
   - Optional `SCAN_SECRET` = any password you choose
   (Do **not** set `PORT`; Render does that.)
5. Click **Create Web Service** and wait for "Live". Your URL looks like
   `https://gold-1m-bucket1-bot.onrender.com`.
6. Check it in the browser:
   - `https://<your-app>.onrender.com/health`
   - `https://<your-app>.onrender.com/test-alert` → a test push should arrive on your phone
     (add `?secret=...` if you set a secret).

The repo also contains `render.yaml`, so you can alternatively use **New + → Blueprint**.

**Note about memory:** Render's free disk is wiped on redeploy/restart. If that happens while a trade is
open, the bot forgets that trade and may alert a new one. If you closed or are still in a trade, use
`/reset-trade` or just ignore the extra alert.

---

## 6. Call it every minute from cron-job.org

1. Sign in at https://cron-job.org → **Create cronjob**.
2. **Title:** `Gold Wick Sniper scan`
3. **URL:** `https://<your-app>.onrender.com/scan`
   (with a secret: `https://<your-app>.onrender.com/scan?secret=YOUR_SECRET`)
4. **Schedule:** choose **Custom**, then set
   - Minutes: every minute
   - Hours: every hour
   - Days of month: every day
   - Months: every month
   - Weekdays: **Monday–Friday**
   This equals `* * * * 1-5`. The timezone does not matter for "every minute"; the bot itself uses UTC
   to decide weekends.
5. Optional: in **Advanced**, set the request timeout to 30 seconds and enable failure notifications.
6. Save, then use **Test run** once. You should see HTTP 200.

Because it is called every minute on weekdays, the free Render service stays awake. The first call after
a long idle period can take up to a minute while Render wakes up; the bot catches up on missed minutes
(it still alerts a missed signal if it is less than 3 minutes old).

Your old hourly job (`32 12-22 * * 1-5`) is separate; leave it or pause it as you like.

---

## 7. Example phone alert

```
Gold Wick Sniper · SHORT (1:3)
Direction: SHORT
Entry (ref): 2003.50
Stop Loss: 2015.00
Take Profit (3R): 1969.00
Risk: $11.50 per oz
1H Level touched: 2010.00 (1H high, level hour 2026-12-07 20:00:00 UTC)
4H Trend: DOWN (EMA20 ... / EMA50 ...)
Prev 1H: RED, rejection wick 44.4%
Time: 08 Dec 2026, 11:32 AM IST

Lot size (1 lot = 100 oz):
  $25 risk (0.5% of $5,000): 0.02 lots
  $50 risk (1% of $5,000): 0.04 lots
```

## 8. Project files

```
app/main.py         FastAPI endpoints
app/scanner.py      one scan cycle: open-trade tracking, catch-up, alerts
app/strategy.py     Bucket 1 rules (pure Python, mirrors the backtest)
app/market_data.py  Binance PAXGUSDT klines, closed candles only
app/notifier.py     ntfy.sh messages
app/state.py        state.json persistence
app/config.py       environment variables
tests/              pytest suite
tools/parity_replay.py  offline check against the research backtest
render.yaml, requirements.txt, requirements-dev.txt, .env.example, .gitignore
```
