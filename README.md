# actual-robinhood

Tracks the total value of a Robinhood portfolio in an Actual Budget **off-budget** account.

Each run adds up the value of **every** Robinhood account on your login: individual, IRAs, joint
and managed. Each account's value includes stocks, options and cash, net of any margin debt.
Crypto is added too, unless you turn it off. The script compares the total with the account
balance in Actual and posts one cleared "Market value adjustment" transaction for the difference.
The transaction note lists each account's value. To include only some accounts, set `RH_ACCOUNT_NUMBER`
to a comma-separated list. Over time, Actual's net worth report
builds up a history from these adjustments.

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # then fill it in
chmod 600 .env
```

**First run: do this by hand.** Robinhood may ask you to approve a new device in the app
or to enter an SMS code. After that, the session is cached in `.session/`.

```sh
.venv/bin/python sync.py --dry-run   # read both sides, write nothing
.venv/bin/python sync.py             # create the account / post the adjustment
```

The first real run creates the off-budget account `Robinhood` with its starting balance.
If an account with that name already exists, the script uses it instead.

### Running unattended

Set `RH_TOTP_SECRET` so the script can create its own 2FA codes when the cached session expires.
To get the secret, turn on 2FA in Robinhood with an *authenticator app* and copy the setup key
(the text code shown under the QR code). Without it, scheduled runs fail when the session
expires, and you have to log in by hand again.

## Schedule

cron (once a day at 5:30pm, after the market closes):

```cron
30 17 * * 1-5  cd /path/to/actual-robinhood && .venv/bin/python sync.py >> sync.log 2>&1
```

## Where your credentials go

`sync.py` checks the hostname of every network connection the script makes. A
connection to a host that isn't allowed fails before anything is sent. The run has two phases:

1. **Robinhood phase:** only `*.robinhood.com` can be reached. Your Robinhood username, password
   and 2FA codes are used only in this phase. They are sent in a single POST to
   `https://api.robinhood.com/oauth2/token/`.
2. **Actual phase:** the Robinhood credentials are removed from the environment and the
   Robinhood login header is cleared. Then only the host in `ACTUAL_URL` is allowed.

Before the first phase starts, no host is allowed. Proxy settings (`HTTP(S)_PROXY`) and `~/.netrc` are
ignored for Robinhood. A proxy set in the environment is blocked in both phases.
The cached `.session/` file holds only Robinhood's access token, refresh token and device token, never your
password. DNS lookups for allowed hosts still go to your system's DNS resolver.

## Notes

- Robinhood has no official API for stock accounts. This uses the unofficial API through
  [`robin_stocks`](https://github.com/jmfernandes/robin_stocks), which can break when
  Robinhood changes its API.
- The script only reads from Robinhood. It never places orders.
- Each run posts at most one transaction, and posts none when the balances already match.
  Running it more than once a day is safe.
- If you edit the account by hand in Actual, the next run fixes the difference.
