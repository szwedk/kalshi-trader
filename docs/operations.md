# Running Kalshi Trader

## Order handling

Continuous mode joins the best bids on both sides of one market. It looks for whole-cent prices between 5¢ and 95¢, a 2–5¢ spread, sufficient depth and a standard zero-maker-fee schedule. When both series qualify, it alternates between them.

The [incentive rules](https://kalshi-public-docs.s3.amazonaws.com/regulatory/notices/Liquidity%20Incentive%20Program%20Amendment.pdf) give full weight to at least one fifth of the target size on each side. With a 1,000-contract target, one contract per side can earn at most 1/200 of the pool over the entire period. A $100 pool caps that share at 50¢, below the $1 payout minimum. Continuous mode skips such programs even when the spread qualifies. It can sit idle indefinitely. A qualifying pool can still pay zero. One-ticket mode keeps these markets available for manual review.

Orders are post-only and expire within 30 seconds on BTC 15m and 60 seconds on the incentive markets. The worker checks the active book about once per second, subject to network latency. A price change can trigger a cancellation. An order can fill before Kalshi processes that request. After an unmatched fill the worker skips that contract for the rest of the run.

The account view refreshes separately and includes trades made outside the app. Avoid trading the same contracts elsewhere during a run.

## Reading the budget

Before sending orders, the worker records both premiums and a 2¢ reserve per side. For example, a 47¢ YES bid and a 51¢ NO bid reserve $1.02. After the worker verifies final order states and fills, it releases unused funds.

By default, every filled premium and fee counts toward the limit. **Reuse matched principal** releases the cost of equal quantities of YES and NO filled on the same contract in the same cycle. Fees and unmatched premiums still count. With reuse enabled, total trading volume can exceed the limit.

The budget tracks spending. Use the Kalshi statement for profit and loss. The dashboard's paired spread excludes fees, one-sided losses, settlements and incentive payments. The downside scenario subtracts fees and all unmatched premiums from the paired spread. It is hidden while orders are pending. Starting a new run grants a new limit even if earlier positions remain open.

## Login and restart

Open `Start.command` again to reopen the dashboard. Keep the Mac powered, online and logged in. Ethernet works. The app asks macOS to prevent idle sleep during a run. A forced sleep, logout or outage can interrupt monitoring.

**Resume after Mac login** saves the Kalshi key ID and signing key in your login Keychain. The worker checks the saved identity, journal, stop marker and remaining limit before resuming. A pending reservation or unresolved order prevents automatic restart. Without this option, a process restart requires a fresh connection.

The app stores the journal and its installed copy in `~/Library/Application Support/Kalshi-Trader/`. The saved Keychain item is `Kalshi-Trader.local.login.v1`. Stopping a run with login enabled attempts to remove that item. You can verify its removal in Keychain Access.

## Unresolved orders

1. Check [Kalshi](https://kalshi.com/portfolio) directly. Cancel any remaining bot quotes if necessary. Review fills and positions.
2. Reconnect with the same key ID and signing key. Select **Check & cancel previous quotes**. If the key is unavailable, contact Kalshi support to verify the order.
3. If an expired submission has no exchange order ID, a manual check becomes available after expiry plus one minute and a recovery attempt. Mark it reviewed only after verifying it produced no order, fill or position.

Keep the journal. Deleting it removes the record used to match prior submissions.

## Updating or removing the login service

Stop trading, resolve any outstanding orders and wait for the dashboard to show idle. In Terminal, from the old project directory, run

```sh
/bin/zsh -f Stop.command --unload
```

This removes the login service and preserves the journal and stop marker. For an update, open the new copy of `Open Dashboard and VS Code.command` and type `INSTALL`. An existing service otherwise reopens the previously installed copy.

## GitHub updates

Open the cloned project in VS Code and run `Watch GitHub.command` to check for updates once a minute. Leave its Terminal window open. Press Control-C to stop. The watcher only fast-forwards a clean `main` branch from the configured project on GitHub. It skips changes while the checkout has edits or another branch is active. Save your work before syncing.

The installed trading service runs from a separate copy. Source updates do not restart it or change the trading rules in a live run. Follow the upgrade steps above after reviewing a change. The combined launcher rejects a stale installed copy.

## Optional market review

Only **One ticket** can use the optional OpenAI market check. It sends public quote statistics for review and can veto a ticket. API calls are billed separately, including those made before order approval. Continuous mode uses only Kalshi.
