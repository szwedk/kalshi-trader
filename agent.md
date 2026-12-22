# Working on Kalshi Trader

## Tests

Run from the repository root on macOS or Linux. Use an isolated Python environment with `cryptography` and `certifi`. The installer pins macOS wheels and hashes in `Start.command`.

```sh
python3 -B -m unittest discover
node --check app.js
for script in ./*.command; do zsh -fn "$script" || exit 1; done
```

Use temporary directories and the offline transports in `test_trader.py` and `test_continuous.py`. Never run the launchers, access Keychain, use real account credentials, submit orders or call paid APIs as a test. The HTTP tests use loopback. Report which tests ran and which macOS behaviors still need native verification.

## Code map

- `dashboard.py` owns the worker queue and connection state. `local_http.py` serves `index.html`, `app.js` and `style.css` on loopback.
- `markets.py` validates contracts, books and fee schedules. `scan_feed.py` tracks eligible quotes. `account_feed.py` supplies the account view.
- `continuous.py` selects tickets and handles restarts. `engine.py` runs each cycle. `trade.py` defines tickets, the journal and recovery. `kalshi_api.py` handles signed requests.
- `budget.py` records reservations and charges. `fills.py` checks fills against terminal orders.
- `daemon.py` installs the login service. Update `daemon.FILES` when adding runtime modules or assets. `local_keys.py` handles key selection and `vault.py` handles opt-in Keychain storage.

## Trading invariants

- Keep one journal writer. Reserve the full pair and fee cushion before submission. Record the intent before the network call and check the stop gate again after the write.
- Never retry an ambiguous order submission. Reconcile the original client ID and order details first. Keep unresolved reservations blocked across restarts.
- Use decimal prices and integer millionths of a dollar for persisted budgets. Reuse only verified matched principal within one market and cycle. Preserve the limit across restarts.
- Keep continuous mode independent of model calls. Review in one-ticket mode can veto a ticket but cannot change its size, prices or authorization.
- Keep credentials, dashboard tokens, account responses and local journals out of logs, fixtures and Git. Preserve loopback, origin and token checks.
- Add a regression test for changes to order handling, recovery, credentials or accounting. Exercise interruptions and partial fills as well as successful runs.
