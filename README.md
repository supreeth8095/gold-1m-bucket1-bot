# Gold Wick Sniper v3 (1-Minute Gold Alert Bot)

**Version 3.1.0** adds the **Got it alarm** (section 3b): important Telegram alerts repeat until you tap **✅ Got it**.

An upgraded copy of your live **Gold Wick Sniper v2** bot. It checks **spot Gold (Twelve Data `XAU/USD`)** every minute
(through cron-job.org calling `/scan`) and sends alerts to **Telegram** (main channel) and **ntfy** (backup).
It uses the **Final Champion** rules found in the 12-year / 22-year overnight research.
It only sends alerts. It never places trades.

Your live v2 bot is not changed. Run v3 as a **separate Render service** so you can paper-test both side by side.

---

## 1. The v3 rules in plain words

**Entries (same setup as v2, with extra filters)**
1. **Same v2 setup:** a 1-hour level, then two 1-minute candles that touch it and reverse. Same 4H trend,
   previous-1H colour and 25% wick checks, same price-scaled zone (0.12%) and stop (level ± 0.18%),
   same risk limits (min max($1, 0.05% of price), max $20), Monday-Friday only, 30-minute cooldown,
   one open trade at a time.
2. **Fresh levels only:** the 1H level must be **3 hours old or less**.
3. **Skip the quiet hours:** no new trades when the signal closes in **UTC hours 0-6** (Asia, as before)
   or **UTC hours 10-11** (3:30 PM - 5:29 PM IST).
4. **Clean daily trend:** BUY only if the last closed daily candle has **Close > EMA20 > EMA50**.
   SELL only if **Close < EMA20 < EMA50**.
5. **Daily EMA50 must be sloping the right way:** BUY needs EMA50 today higher than EMA50 five trading days ago;
   SELL needs it lower.
6. **Sells are pickier (Gold mostly rises):** SELL only if the daily Close is also **below the daily EMA200**
   and daily **ADX(14) is 25 or more**.
7. **Daily loss limits:** no new trades for the rest of the UTC day after **2 losing trades**, or when the day's
   closed trades add up to **-2R or worse**.
8. **Weekly loss limit:** no new trades until Monday 00:00 UTC when the week's closed trades add up to **-5R or worse**
   (week starts Monday 00:00 UTC).

**Managing the open trade**
9. **No fixed take profit.** When price reaches **+4.5R**, the trailing stop turns on and follows
   **2.0 × the 4-hour ATR(14)** behind the best price. It only moves in your favour, never back.
10. **Dead-trade exit:** after **1,080 one-minute candles** (about 18 hours of market time; weekends don't count),
    if the trade never reached **+1R**, it is closed at market.
11. **72-hour max hold:** after **4,320 one-minute candles** the trade is closed at market. This replaces the old 24h close.
12. **Optional drawdown throttle (`DD_THROTTLE=true`, off by default):** while the balance is more than 15% below its peak,
    new trades use half the normal risk (0.5%).

Lot size is still **1% of the current balance**, rounded down to 0.01 lot (minimum 0.01). The paper balance changes by
(points − $0.32 spread) × oz when a trade closes.

Candles are counted as **market candles**, not clock hours, so the weekend gap does not count. If cron misses some
minutes, the next scan catches up on every closed 1-minute candle.

### Research results (Dukascopy 1m backtest, Final Champion)
- 2015-2026: **+363.4R**, 12/12 green years, $5,000 → $118,591 compounded, worst dip −29.8%.
- After overnight swap fees: +255.8R (9/12 green). Swap is the biggest real cost; a swap-free Gold account helps.
- Unseen 2009-2014: +13.4R (−29.3R after swap).

### Replay check of this bot's own code
`python tools/replay_v3.py 2025-01-01 2026-12-18` replays Dukascopy 1m data through the live v3 code and compares it
with the Round 4 backtest:
- 2025-01-01 → 2026-12-18: live code **170 trades, +150.6R**; backtest **170 trades, +150.6R**; all 170 signal times match.
- 2026-09-01 → 2026-12-18: 16 vs 16 trades, +2.2R both, all signal times match.

---

## 2. Alerts

With Twelve Data, a new-trade alert is still sent up to 5 minutes after the signal, because the bot
checks prices about every 2 minutes and the price feed can be slightly late. If the trade already
exited in the candles available at that check, no entry alert is sent for a signal older than 3 minutes.
Signals older than 5 minutes are recorded as paper trades without an entry alert.

Telegram is the main channel (bold numbers). ntfy gets the same text without bold and stays as a backup.
ntfy uses **urgent priority (5)** for new trade, move SL, 72h limit and dead trade alerts, and high (4) for normal closes.

Trades are numbered **Trade N of DD-MM-YY**: N starts at 1 for the first trade opened on each **IST** day. All times are IST.
The dashed line appears only at the top of the new-trade message and at the bottom of the closing message.

New trade:
```
————————————————
🔴 SELL — Trade 1 of 12-12-26
Entry: 4012.50
SL: 4022.50 (risk $50)
Target: 3967.50 (+4.5R)
Lot: 0.05 · Max hold: 15-12 14:05
```
(🟢 BUY for longs. Target = the +4.5R price where the trail starts. Max hold = estimated end of the 72 market hours, DD-MM HH:MM IST, weekend skipped.)

Move SL (first at +4.5R, then only when the SL moves 5 points or more, `TRAIL_ALERT_MIN_POINTS`):
```
🔄 MOVE SL — Trade 1 of 12-12-26
New SL: 3981.80 (locks +3.1R)
```

Closed by trailing SL or SL (❌ for a loss):
```
✅ CLOSED — Trade 1 of 12-12-26
Exit: 3958.40 · +5.4R · +$270
Balance: $5,270
————————————————
```

72-hour limit / dead trade:
```
⌛ 72H LIMIT — CLOSE Trade 1 of 12-12-26
Exit: 3990.10 · +2.2R · +$110
Balance: $5,110
————————————————
```
```
⏰ DEAD TRADE — CLOSE Trade 1 of 12-12-26
Exit: 4015.30 · −0.3R · −$14
Balance: $4,986
————————————————
```
If a close triggers a pause, one short line is added before the dashed line, e.g. `Paused till 00:00 UTC (2 losses)`.

The bot cannot close trades on Vantage for you. When you see **CLOSE**, close that trade yourself.

---

## 3. Telegram setup (step by step, about 5 minutes)

1. Install **Telegram** on your phone and sign in.
2. In Telegram search for **@BotFather** (it has a blue tick) and open it. Tap **Start**.
3. Send `/newbot`.
4. BotFather asks for a name. Type anything, e.g. `Gold Wick Sniper`.
5. It then asks for a username that must end in `bot`, e.g. `supreeth_gold_sniper_bot`.
6. BotFather replies with a **token** that looks like `123456789:AA...`. Copy it. Keep it private like a password.
7. Search for your new bot by its username, open it and tap **Start** (or send `/start`). This lets the bot message you.
8. On Render, add `TELEGRAM_BOT_TOKEN` = the token, and save (Render redeploys).
9. Find your chat id: open `https://<your-v3-app>.onrender.com/telegram-chat-id` in the browser
   (add `?secret=...` if you use `SCAN_SECRET`). It lists the chats that wrote to your bot, with `chat_id`.
   If the list is empty, send your bot another message and reload.
   (Manual way: open `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `"chat":{"id":...}`.)
10. On Render, add `TELEGRAM_CHAT_ID` = that number, and save.
11. Test: open `https://<your-v3-app>.onrender.com/telegram-test`. You should get a Telegram message
    "🔔 Gold Wick Sniper v3 · Telegram test". `/health` shows `alert_channels_active`.

Tip: in Telegram, open the bot chat → notifications **On**, and pin the chat so it is easy to find.
If Telegram is not configured, the bot simply skips it and keeps sending ntfy alerts.

---

## 3b. Got it alarm (repeat until you tap ✅ Got it)

**How it works**
- Alerts you must act on get a **✅ Got it** button under the Telegram message:
  new trade (BUY/SELL), **MOVE SL**, **72H LIMIT — CLOSE** and **DEAD TRADE — CLOSE**.
  Normal closes (SL / trailing SL hit) have no button, because there is nothing to do.
- Until you tap **✅ Got it**, the bot sends the same alert again as a reminder about **every 60 seconds**,
  for up to **30 minutes**. Each reminder starts with `🔔 Reminder 1`, `🔔 Reminder 2`, ... on the heading line.
  The new reminder deletes the previous reminder, so the chat does not fill up. The first message stays.
- When you tap **✅ Got it**, the reminders stop, the reminder copy is deleted, the button disappears from the
  first message, and a line `✅ Acknowledged 16:32 IST` is added to it.
- If a newer action alert for the trade arrives (for example MOVE SL while the new-trade alert is still waiting),
  the older one stops repeating and the newest one repeats instead. When the trade closes, its reminders stop.
  Only one alarm rings at a time.
- The bot notices your tap on the next cron-job.org `/scan` (every minute), so it can take **up to about 1 minute**
  after you tap before the reminders stop. One extra reminder can arrive in that minute.
- ntfy stays the backup and still sends each alert only once.
- Checking for your tap uses only Telegram, never Twelve Data, so it costs no price-data credits. It also works
  when a scan is throttled, skipped (weekend / Asia hours) or paused after losses.

Example reminder:
```
————————————————
🔔 Reminder 2 · 🔴 SELL — Trade 1 of 12-12-26
Entry: 4012.50
...
```

**Try it**
1. Open `https://<your-v3-app>.onrender.com/telegram-test-alarm`. You get a test SELL alert with the **✅ Got it** button
   (Telegram only, no ntfy). Do not tap yet.
2. Wait 1-2 minutes: reminders should arrive (cron-job.org must be calling `/scan` every minute).
3. Tap **✅ Got it**. Within about a minute the reminders stop and the first message shows `✅ Acknowledged ... IST`.
4. To stop an alarm by hand, open `/alarm-stop`.
5. `/health` shows `alarm`: whether one is active, `repeats_so_far`, and `acknowledged`.

**Make it loud on your Pixel 7 Pro**
- In Telegram open the bot chat → tap the bot name → **Notifications** → **Customize**: pick a loud sound,
  **Vibrate: Long**, **Importance: Urgent/High**.
- When an alert arrives, **long-press its notification** and choose **Priority**. It then shows at the top,
  pops up on screen and can get through Do Not Disturb.
- Settings → **Modes** (Do Not Disturb) → **People** → **Conversations** → allow **Priority conversations**.
- Settings → Apps → Telegram → **App battery usage** → **Unrestricted**, and keep Telegram notifications and
  **Pop on screen** on.
- Every reminder is a new notification with sound, so the alarm keeps ringing until you tap ✅ Got it.

**Settings**

| Variable | Default | Meaning |
|---|---|---|
| `ALARM_ENABLED` | `true` | `false` = no button, no repeats (alerts as before) |
| `ALARM_REPEAT_SECONDS` | `60` | Minimum seconds between reminders (minimum 10) |
| `ALARM_MAX_MINUTES` | `30` | Stop repeating after this many minutes |
| `TELEGRAM_WEBHOOK_SECRET` | empty | Only for the optional webhook (below) |
| `TELEGRAM_WEBHOOK_MODE` | `false` | `true` = a webhook is set, so scans do not poll Telegram for taps |

**Optional: instant tap with a webhook (not needed)**
By default the bot asks Telegram for taps on every `/scan` (getUpdates). If you want the tap noticed instantly,
you can set a Telegram webhook to `https://<your-v3-app>.onrender.com/telegram-webhook` with a `secret_token`,
put the same value in `TELEGRAM_WEBHOOK_SECRET`, and set `TELEGRAM_WEBHOOK_MODE=true`.
Telegram does not allow a webhook and getUpdates at the same time, so use one or the other.
On Render Free the service sleeps when idle, which can delay webhook delivery, so the default polling is recommended.

**Finding your chat id later:** `/telegram-chat-id` still works. It only reads messages and does not confirm or
remove any taps. If the list is empty, send your bot a new message and reload (older messages may already have
been cleared after a button tap was processed).

**Restart note:** the alarm is saved in the bot's state file. If Render restarts or redeploys and wipes the disk,
a ringing alarm is forgotten (no crash); the trade alerts themselves are not affected.

---

## 4. Environment variables (Render)

| Variable | Default | Meaning |
|---|---|---|
| `PORT` / `SERVER_PORT` | `8081` | Local port (8080 is busy on your laptop). Render sets `PORT` itself. |
| `DATA_FEED` | auto | Set `twelvedata` |
| `TWELVEDATA_API_KEY` | empty | Your free Twelve Data key |
| `TWELVEDATA_SYMBOL` | `XAU/USD` | Symbol |
| `MIN_SCAN_INTERVAL_SECONDS` | 110 for Twelve Data | Throttle between real scans |
| `TELEGRAM_BOT_TOKEN` | empty | Token from @BotFather |
| `TELEGRAM_CHAT_ID` | empty | Your chat id (see setup above) |
| `ALARM_ENABLED` | `true` | Got it alarm on/off (section 3b) |
| `ALARM_REPEAT_SECONDS` | `60` | Seconds between Got it reminders |
| `ALARM_MAX_MINUTES` | `30` | Stop reminders after this many minutes |
| `ALERT_CHANNELS` | `telegram,ntfy` | Which channels to use. A channel without its settings is skipped |
| `NTFY_TOPIC` | `supreeth-gold-alerts-8492` | ntfy backup topic (use a different topic if you want v3 alerts separate from v2) |
| `NTFY_BASE_URL` | `https://ntfy.sh` | ntfy server |
| `TRAIL_ALERT_MIN_POINTS` | `5.0` | Send MOVE SL again only when the SL moves this many points |
| `DD_THROTTLE` | `false` | `true` = half risk while balance is >15% below peak |
| `MAX_DAILY_LOSS_R` | `2.0` | Daily −R stop (0 = off) |
| `MAX_WEEKLY_LOSS_R` | `5.0` | Weekly −R stop (0 = off) |
| `MAX_DAILY_LOSSES` | `2` | Daily losing-trade cap (0 = off) |
| `TRAIL_TRIGGER_R` | `4.5` | Trail starts at +4.5R |
| `ATR_TRAIL_MULT` | `2.0` | Trail distance = this × 4H ATR(14) |
| `ACCOUNT_BALANCE` | `5000` | Starting paper balance |
| `RISK_PCT` | `0.01` | Risk per trade |
| `SCAN_SECRET` | empty | Optional secret for action endpoints |
| `DRY_RUN` | `false` | `true` = send nothing |
| `STATE_FILE` | `state.json` | Saved bot memory |

Other v2 variables (`SKIP_UTC_HOURS`, `SKIP_DATES`, `MAX_RISK_USD`, `SPREAD_USD`, lot settings, OANDA/Binance) still work.
UTC hours 10 and 11 are always skipped in v3, whatever `SKIP_UTC_HOURS` says.

### Twelve Data credits
Same caching as v2: 1-minute candles on every active scan, 1H once per hour, 4H once per 4 hours, Daily once per day.
v3 asks for more candles per call (4,999 one-minute candles, 450 daily candles), but each call still costs **1 credit**.
v3 also skips 10:00-11:59 UTC when no trade is open, which saves credits.
Estimate: about **15 active hours × ~30 scans ≈ 450** one-minute calls + ~15 hourly + ~6 four-hour + 1 daily ≈ **470-520 credits per weekday**,
under the free 800. With an open trade overnight, monitoring every ~5 minutes adds a little. Check `api_calls_today` in `/health`.

---

## 5. Web addresses

| Address | What it does |
|---|---|
| `GET /` or `GET /health` | Status, balance, open trade, caps, active alert channels. `/?format=html` = simple dashboard |
| `GET /scan` | One scan (cron-job.org). `?force=1` skips the throttle |
| `GET /test-alert` | Test push on all active channels |
| `GET /telegram-test` | Test message to Telegram only |
| `GET /telegram-chat-id` | Shows chat ids that wrote to your bot |
| `GET /telegram-test-alarm` | Sends a test alert with the ✅ Got it button that repeats like a real one |
| `GET /alarm-stop` | Stops the current Got it alarm by hand |
| `POST /telegram-webhook` | Optional: receives ✅ Got it taps instantly (needs `TELEGRAM_WEBHOOK_SECRET`) |
| `GET /reset-trade` | Clears the open-trade slot if you closed it yourself |
| `GET /set-balance?amount=5000` | Sets the balance |
| `GET /reset-balance` | Back to `ACCOUNT_BALANCE` |

When entries are paused and no trade is open, `/scan` returns `daily_loss_cap_reached`, `daily_r_cap_reached` or
`weekly_r_cap_reached` and uses no credits.

---

## 6. Run on Windows (PowerShell)

```powershell
cd C:\SupreethWork\gold-wick-sniper-v3
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pytest -v
$env:DRY_RUN = "true"
uvicorn app.main:app --host 0.0.0.0 --port 8081
```

## 7. Deploy on Render (separate service)

Create a **new** Web Service (do not replace the live v2 service): build `pip install -r requirements.txt`,
start `uvicorn app.main:app --host 0.0.0.0 --port $PORT`, Free plan. Set `DATA_FEED=twelvedata`, `TWELVEDATA_API_KEY`,
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`. Add a second cron-job.org job calling the new service's `/scan` every minute.
Note: the free Twelve Data key is shared, so running v2 and v3 together roughly doubles credit use (about 1,000/day, over 800).
Either pause v2's cron while testing v3, or use a second Twelve Data key.

Render's free disk is wiped on redeploy, so the saved trade, balance, numbering and loss counters restart.

## Notes
- Live entries use the c2 close as the entry reference; the backtest uses the next 1-minute open. Same as v2.
- The 72h max-hold time in the alert is an estimate that skips the weekend close (Fri 22:00 - Sun 22:00 UTC).
- Twelve Data daily candles can differ slightly from Dukascopy daily candles, so a borderline daily filter can differ.
