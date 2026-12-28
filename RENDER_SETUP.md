# Render setup - Gold Wick Sniper v2 with Twelve Data spot XAU/USD

Beginner steps. Everything here is free.

## 1. Get a free Twelve Data API key
1. Open https://twelvedata.com/register and sign up with your email (no card, works in India).
2. After logging in, copy your **API key** from the dashboard. Keep it private.

## 2. Put the new code on GitHub
1. Unzip `gold-wick-sniper-v2-twelvedata.zip`.
2. Replace the files in your local `gold-1m-bucket1-bot` folder with the unzipped files.
3. Commit and push to GitHub yourself, the same way you deployed v2. Render redeploys automatically.

## 3. Set the environment variables on Render
Open your service (`gold-1m-bucket1-bot`) -> **Environment** -> add or edit:

| Variable | Value |
|---|---|
| `DATA_FEED` | `twelvedata` |
| `TWELVEDATA_API_KEY` | your free Twelve Data key |
| `TWELVEDATA_SYMBOL` | `XAU/USD` (optional) |
| `MIN_SCAN_INTERVAL_SECONDS` | leave empty (defaults to 110) |

Save changes. Render redeploys.

## 4. Check it
1. Open `https://gold-1m-bucket1-bot.onrender.com/health`. You should see
   `"data_provider": "twelvedata"`, `"symbol": "XAU/USD"`, `"twelvedata_api_key_set": true`,
   `"api_calls_today"` and `"api_daily_limit": 800`.
2. If an old PAXG trade is still open from the Binance feed, open `/reset-trade` once.
3. Open `/scan`. During London/New York hours you should see `"status": "ok"` and a `"price"`
   close to your Vantage XAUUSD chart. On weekends or during Asia (5:30 AM - 12:29 PM IST) with no
   open trade you will see `"status": "skipped"`, which is normal and uses no credits.
   If you call `/scan` twice within about 2 minutes you will see `"status": "throttled"`; that is
   normal too. Add `?force=1` to scan right away.

## 5. cron-job.org
Leave it as it is (every minute is fine) or set it to every 2 minutes. The bot throttles Twelve Data
scans to about once every 2 minutes by itself, and still checks every closed 1-minute candle.

## Notes
- Free plan limit: 800 credits/day. The bot uses about 530 on a weekday and shows the count in `/health`.
- Render's free disk is wiped on redeploy, so the saved trade, balance and daily credit count restart.
- To go back to Binance set `DATA_FEED=binance`; for OANDA set `DATA_FEED=oanda`.
