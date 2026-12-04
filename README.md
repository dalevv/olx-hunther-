# OLX Deal Hunter 🎮

Checks olx.bg every ~10 minutes for consoles (Nintendo, PlayStation, Xbox, PSP…),
phones, action cameras, drones and VR, and sends good deals to your Telegram.
Runs for free on GitHub, even when your PC is off.

## Setup (about 15 minutes)

### 1. Make your Telegram bot
1. In Telegram, search for **@BotFather** and open it.
2. Send `/newbot`, pick a name (e.g. *My OLX Hunter*) and a username ending in `bot`.
3. BotFather gives you a **token** like `123456:ABC-xyz...`. Copy it. **Keep it secret!**
4. Open your new bot and press **Start** (send it `/start`). This links the bot to you.

### 2. Put the code on GitHub
1. Make a free account at github.com.
2. Click **+** (top right) → **New repository**. Name: `olx-deal-hunter`.
   Choose **Public**, because public repos get unlimited free running time. Your token stays secret either way.
3. Click **uploading an existing file** and drag in **all files and folders** from this zip
   (including the `.github` folder, which has the timer). Click **Commit changes**.
   - If the `.github` folder doesn't upload (it's hidden on some computers): click **Add file → Create new file**,
     type the name `.github/workflows/tracker.yml`, and paste in the content of that file.

### 3. Give it your bot token
1. In your repo: **Settings → Secrets and variables → Actions → New repository secret**.
2. Name: `TELEGRAM_BOT_TOKEN`, Value: your token from BotFather. Save.

### 4. Turn it on
1. Go to the **Actions** tab → click the green button to enable workflows if asked.
2. Click **OLX deal tracker** → **Run workflow**.
3. After 1–2 minutes you should get **"✅ Started!"** in Telegram.
   The first run only learns prices. Deals start from the next run.

## How to teach it
- **👍 / 👎** under every deal. It learns which categories and words you like.
- **Reply** to a deal message with a reason ("no games", "too far", "I don't want phones").
  Simple reasons are understood right away, and all reasons are saved.
  Send `/status` to see them, and paste them to Claude to make the rules smarter.
- `/ignore word` never sends listings with that word, e.g. `/ignore xbox`
- `/boost word` likes listings with that word more, e.g. `/boost psp go`
- `/pause`, `/resume`, `/status`, `/help`

## Profit tracker (in Telegram)
- Every deal shows **💵 possible profit** (normal price minus what you'd pay after haggling and ~5 € prep).
  Flips under 20 € profit are not sent. 30 €+ flips get a boost.
- `/bought psp go 120`, or **reply to a deal** with `/bought 120`
- `/sold psp 170` shows the profit for that flip
- `/profit` shows total profit, this month, money tied up, budget left (500 €, set `budget_eur` in config.json),
  and items you've held 3+ weeks
- `/fast` shows what sells fastest. The bot checks a few older listings each run, and a listing that disappears usually means it sold.
  (Sometimes people just delete them, so treat it as a rough guide.)

## How it decides
Every listing gets a score:
- how much cheaper it is than the **normal price** (it learns this from all listings it sees, per model, e.g. Switch Lite vs OLED)
- **+ big bonus in Burgas**, small bonus in the Burgas region
- **+ games / controllers included**
- **+ easy to resell** (PS5, Switch…) or **collection item** (PS1, PS2, Wii, GameCube…)
- **+/- what you taught it**
- **skipped:** broken, "for parts", iCloud locked, box only, "купувам/търся" (buying ads), single games/accessories

About 12 deals a day max. After that, only 🔥🔥 ones.

## Change settings
Edit `config.json` on GitHub (click it → pencil icon):
`max_notifications_per_day`, `min_score` (higher = fewer, better deals), categories, search words.

## If OLX blocks GitHub
OLX doesn't officially allow bots, and it may block GitHub's servers. The bot will message you if it can't reach OLX for an hour.
Then run it at home on an old laptop/PC (or an old Android phone with the **Termux** app):
```
set TELEGRAM_BOT_TOKEN=your-token        (Windows)   |   export TELEGRAM_BOT_TOKEN=your-token  (Mac/Linux/Termux)
python tracker.py --loop
```
Only needs Python 3.9+, no extra installs.
