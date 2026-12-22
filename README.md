# Kalshi Trader

A macOS app that posts limit orders on Kalshi’s 15-minute Bitcoin markets and BTC markets with liquidity incentives. The dashboard runs locally. A Python process manages orders while the browser is closed.

**This trades real money.** The two sides can fill separately. The app skips spreads below 2¢. A 47¢ YES fill and a 51¢ NO fill on the same contract lock in 2¢ before fees. A lone YES fill can lose 47¢. Continuous mode skips incentive programs where one contract per side cannot reach the $1 payout minimum. Rewards can still be zero.

## Setup

1. Install [Python 3.13 or 3.14 for macOS](https://www.python.org/downloads/macos/).
2. Open `Open Dashboard and VS Code.command` with [VS Code](https://code.visualstudio.com/) installed. Type `INSTALL` on first launch. This installs a local login service, blocks automatic resumption and checks that the dashboard is idle or offline.
3. Create an [Ed25519 key on Kalshi](https://kalshi.com/account/profile). Enable **Read all data** and **Trade** only. Leave **Full access** and **Transfers** off.
4. Enter the key ID in the local dashboard and select the private key file in Finder. Keep the key file and dashboard URL private.

Connecting loads your account. It doesn't place an order.

## Trading

**Continuous** quotes one YES and one NO contract at a time. Choose a market or **Both**, set a total limit of $1.03–$50 within your available cash, then click **Start live trading**. That click authorizes repeated orders until you stop, the remaining budget can't cover another pair, or a safety check fails. The limit doesn't reset at midnight.

**One ticket** lets you review a single batch before submitting it.

## Stop and recover

Click **Stop trading** or open `Stop.command`. The app requests cancellation of its open quotes. Filled positions stay in your account. Check [orders and positions on Kalshi](https://kalshi.com/portfolio) to confirm the result.

If an order is unresolved, reconnect with the original key and select **Check & cancel previous quotes**. Keep the local journal intact.

[Budget, login, recovery and upgrades](docs/operations.md) · [Sync a Git checkout](docs/operations.md#github-updates)
