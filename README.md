# GPU stock watchdog (unofficial)

A personal watchdog that messages me on Telegram when H100 or H200 GPUs come into stock on the
public Price Calculator of the [IndiaAI Compute Portal](https://compute.indiaai.gov.in/indiaaipricecalculator).
It isn't affiliated with IndiaAI or MeitY.

- **When it runs:** GitHub Actions runs `python gpu_watchdog.py cloud` about every 5 minutes (`.github/workflows/watchdog.yml`).
- **What it reads:** the same capacity figures the portal's **Capacity** popup shows. It doesn't log in.
- **What you get:**
  - A Telegram message when a config goes from 0 to available.
  - A pinned message in the chat that always shows the latest counts.
- **Memory:** `state.json` records what was in stock last time, so you're alerted only about new stock.

## Change what it watches

Edit `config.json`. You can do this on github.com, even from your phone: open the file, tap the pencil, then **Commit changes**.

## Check right now

Go to **Actions → GPU watchdog → Run workflow**.

## Pause or stop

Go to **Actions → GPU watchdog → ⋯ → Disable workflow**.

The Telegram bot token and chat ID are stored as encrypted repository secrets (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`), never in the code.
