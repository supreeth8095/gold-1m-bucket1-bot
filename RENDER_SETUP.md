# Render setup - Gold Wick Sniper v3 with Twelve Data spot XAU/USD

Beginner steps. Run v3 as a separate Render service so your live v2 bot stays as it is.

## 1. Use your Twelve Data API key
Use the free Twelve Data API key you already have. If you want both bots running at the same time,
use a second free key for v3. Together, the two bots use more than the free limit of 800 calls a day
on one key. Otherwise, pause v2's cron-job.org job while testing v3. If v2 has an open trade, wait for
that trade to close before pausing it, or use a second key and leave v2 running.

## 2. Put the new code on GitHub
1. Unzip the v3 zip into a new folder on your laptop.
2. Create a new GitHub repository for v3 yourself.
3. Add the unzipped files to that repository and push them, the same way you deployed v2.

## 3. Create a new Render Web Service
1. On Render, create a new Web Service and choose the new v3 repository.
2. Set the name to `gold-wick-sniper-v3` and choose the Free plan.
3. Set Build Command to `pip install -r requirements.txt`.
4. Set Start Command to `uvicorn app.main:app --host 0.0.0.0 --port $PORT`.
5. Add these environment variables:

| Variable | Value |
|---|---|
| `DATA_FEED` | `twelvedata` |
| `TWELVEDATA_API_KEY` | your Twelve Data API key |
| `TWELVEDATA_SYMBOL` | `XAU/USD` |
| `TELEGRAM_BOT_TOKEN` | your Telegram bot token (see README section 3) |

6. Create the service. After it starts, follow README section 3 to find your Telegram chat id
   and add `TELEGRAM_CHAT_ID`.

You must set `DATA_FEED=twelvedata`. If you leave it empty, the bot uses a different price feed.
If you replace an existing service instead of creating a new one, check its existing environment
variables, because values saved on Render override the defaults in the code.

## 4. Check it
1. Open `/health` on your new v3 address. Check that it shows `"version": "3.1.0"` and
   `"data_provider": "twelvedata"`.
2. Open `/telegram-test` to check Telegram alerts.
3. Open `/telegram-test-alarm` to try the ✅ Got it alarm (README section 3b).
4. Open `/scan`. On weekends or during skipped hours with no open trade, `"status": "skipped"`
   is normal. If you call `/scan` twice within about 2 minutes, `"status": "throttled"` is normal.

## 5. cron-job.org
Create a new job that calls your v3 address followed by `/scan` every minute, every day.
Keep the v2 job separate. If you use `SCAN_SECRET`, add `?secret=...` to the job address.

## Notes
- v3 uses about 470-520 Twelve Data calls per weekday. Check `api_calls_today` in `/health`.
- v2 and v3 send backup alerts to the same ntfy topic by default. Set a different `NTFY_TOPIC`
  on v3 and subscribe to it if you want to keep them separate.
- Render's free disk is wiped on redeploy, so the saved trade, balance, numbering and loss counters restart.
- See `README.md` for all v3 rules and environment variables.
