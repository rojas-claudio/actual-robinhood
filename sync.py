#!/usr/bin/env python3
"""Sync the total value of a Robinhood portfolio into an Actual Budget off-budget account.

Each run:
  1. Logs into Robinhood and reads the current portfolio value
     (stocks + options + cash, plus crypto if enabled).
  2. Opens the Actual budget and finds (or creates) an off-budget tracking account.
  3. Posts one "market value adjustment" transaction for the difference between
     Robinhood's value and the account's current balance in Actual.

Run it on a schedule (cron/launchd) to build up a net worth history in Actual.
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import socket
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from urllib.parse import urlparse

import pyotp
import robin_stocks.robinhood as rh
from actual import Actual
from actual.queries import create_account, create_transaction, get_account
from dotenv import load_dotenv
from robin_stocks.robinhood.globals import SESSION as RH_SESSION

log = logging.getLogger("actual-robinhood")
CENT = Decimal("0.01")

# ------------------------------------------------------------------ network allowlist
#
# Every outbound connection in this process (requests, httpx, urllib, raw sockets via
# socket.create_connection) resolves its hostname through socket.getaddrinfo. We wrap it
# so only an explicit allowlist of hosts can be resolved; anything else raises before a
# single packet is sent to it. The allowlist is switched per phase:
#   - Robinhood phase: only *.robinhood.com  (the only place RH credentials can go)
#   - Actual phase:    only the ACTUAL_URL host (RH credentials are wiped first)
# A proxy from HTTP(S)_PROXY is also blocked, because its host is not on the list.

ROBINHOOD_HOSTS = (".robinhood.com",)  # leading dot = that domain's subdomains only
_allowed_hosts: tuple[str, ...] = ()
_real_getaddrinfo = socket.getaddrinfo


class BlockedHostError(PermissionError):
    pass


def _host_matches(host: str, patterns: tuple[str, ...]) -> bool:
    host = host.rstrip(".").lower()
    for allowed in patterns:
        if allowed.startswith("."):
            if host.endswith(allowed):
                return True
        elif host == allowed:
            return True
    return False


def _guarded_getaddrinfo(host, *args, **kwargs):
    name = host.decode() if isinstance(host, bytes) else str(host)
    if not _host_matches(name, _allowed_hosts):
        raise BlockedHostError(f"Blocked connection to {name!r}; allowed hosts: {_allowed_hosts}")
    return _real_getaddrinfo(host, *args, **kwargs)


def allow_only(*hosts: str) -> None:
    global _allowed_hosts
    _allowed_hosts = tuple(h.lower() for h in hosts)
    log.debug("Network allowlist: %s", _allowed_hosts)


socket.getaddrinfo = _guarded_getaddrinfo  # active from import time; empty list = no network
# Don't let robin_stocks pick up proxies or ~/.netrc credentials from the environment.
RH_SESSION.trust_env = False


def env(name: str, default: str | None = None, required: bool = False) -> str | None:
    value = os.getenv(name, default)
    if required and not value:
        sys.exit(f"Missing required environment variable: {name}")
    return value


def to_money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


# --------------------------------------------------------------------------- Robinhood


def robinhood_login() -> None:
    username = env("RH_USERNAME", required=True)
    password = env("RH_PASSWORD", required=True)
    totp_secret = env("RH_TOTP_SECRET")
    session_dir = Path(env("RH_SESSION_DIR", str(Path(__file__).parent / ".session")))
    session_dir.mkdir(parents=True, exist_ok=True)

    mfa_code = pyotp.TOTP(totp_secret).now() if totp_secret else None
    # store_session=True caches the token in a pickle, so later runs skip MFA / device approval.
    result = rh.login(
        username=username,
        password=password,
        mfa_code=mfa_code,
        store_session=True,
        pickle_path=str(session_dir),
        expiresIn=60 * 60 * 24 * 7,
    )
    if not result or "access_token" not in result:
        sys.exit(f"Robinhood login failed: {result!r}")


def robinhood_accounts() -> list[dict]:
    """All brokerage accounts on the login: individual, IRAs, joint, managed, ..."""
    accounts = rh.load_account_profile(dataType="pagination") or []
    accounts = [a for a in accounts if isinstance(a, dict) and a.get("account_number")]
    accounts = [a for a in accounts if not a.get("deactivated")]

    only = {n.strip() for n in (env("RH_ACCOUNT_NUMBER") or "").split(",") if n.strip()}
    if only:
        missing = only - {a["account_number"] for a in accounts}
        if missing:
            raise RuntimeError(f"RH_ACCOUNT_NUMBER not found on this login: {sorted(missing)}")
        accounts = [a for a in accounts if a["account_number"] in only]

    if not accounts:
        raise RuntimeError("No active Robinhood accounts found")
    return accounts


def account_label(acct: dict) -> str:
    kind = acct.get("brokerage_account_type") or acct.get("type") or "account"
    return f"{kind} …{acct['account_number'][-4:]}"


def robinhood_value(include_crypto: bool) -> tuple[Decimal, dict[str, Decimal]]:
    """Return (total, breakdown) of the current market value of every account, in USD."""
    breakdown: dict[str, Decimal] = {}

    for acct in robinhood_accounts():
        number = acct["account_number"]
        profile = rh.load_portfolio_profile(account_number=number)
        if not profile:
            raise RuntimeError(f"Could not load portfolio for {account_label(acct)}")
        # `equity` = stocks + options + cash, net of any margin debt. During extended
        # hours Robinhood also reports `extended_hours_equity` (pre/after-market prices).
        equity = profile.get("extended_hours_equity") or profile.get("equity")
        if equity is None:
            raise RuntimeError(f"No equity reported for {account_label(acct)}")
        breakdown[account_label(acct)] = to_money(equity)

    if include_crypto:
        crypto_total = Decimal(0)
        for pos in rh.get_crypto_positions() or []:
            qty = Decimal(str(pos.get("quantity") or 0))
            code = (pos.get("currency") or {}).get("code")
            if qty <= 0 or not code or code == "USD":
                continue
            quote = rh.get_crypto_quote(code) or {}
            price = Decimal(str(quote.get("mark_price") or 0))
            crypto_total += qty * price
        breakdown["crypto"] = to_money(crypto_total)

    return sum(breakdown.values(), Decimal(0)), breakdown


# ------------------------------------------------------------------------------ Actual


def sync_to_actual(value: Decimal, breakdown: dict[str, Decimal], dry_run: bool) -> None:
    account_name = env("ACTUAL_ACCOUNT", "Robinhood")
    payee = env("ACTUAL_PAYEE", "Robinhood")
    detail = ", ".join(f"{k} ${v:,.2f}" for k, v in breakdown.items())

    with Actual(
        base_url=env("ACTUAL_URL", required=True),
        password=env("ACTUAL_PASSWORD", required=True),
        file=env("ACTUAL_BUDGET", required=True),  # budget name or sync ID
        encryption_password=env("ACTUAL_ENCRYPTION_PASSWORD") or None,
        data_dir=env("ACTUAL_DATA_DIR") or None,
    ) as actual:
        account = get_account(actual.session, account_name)

        if account is None:
            log.info("Creating off-budget account %r with balance $%s", account_name, f"{value:,.2f}")
            if dry_run:
                return
            create_account(actual.session, account_name, initial_balance=value, off_budget=True)
            actual.commit()
            return

        if not account.offbudget:
            log.warning("Account %r is ON budget; adjustments will affect your budget.", account_name)

        current = to_money(account.balance)
        diff = value - current
        log.info("Actual balance $%s -> Robinhood $%s (diff %+.2f) [%s]",
                 f"{current:,.2f}", f"{value:,.2f}", diff, detail)

        if abs(diff) < CENT:
            log.info("Already in sync; nothing to do.")
            return
        if dry_run:
            log.info("Dry run: not writing adjustment.")
            return

        create_transaction(
            actual.session,
            date=dt.date.today(),
            account=account,
            payee=payee,
            notes=f"Market value adjustment ({detail})",
            amount=diff,
            cleared=True,
        )
        actual.commit()
        log.info("Posted adjustment of %+.2f", diff)


# -------------------------------------------------------------------------------- main


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="read both sides but write nothing")
    parser.add_argument("--env-file", default=str(Path(__file__).parent / ".env"))
    args = parser.parse_args()

    load_dotenv(args.env_file)
    logging.basicConfig(
        level=env("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    include_crypto = env("RH_INCLUDE_CRYPTO", "true").lower() in ("1", "true", "yes")

    actual_host = urlparse(env("ACTUAL_URL", required=True)).hostname
    if not actual_host or _host_matches(actual_host, ROBINHOOD_HOSTS):
        sys.exit(f"ACTUAL_URL host {actual_host!r} is invalid")

    # Phase 1: Robinhood only.
    allow_only(*ROBINHOOD_HOSTS)
    robinhood_login()
    value, breakdown = robinhood_value(include_crypto)

    # Phase 2: drop Robinhood credentials and auth from memory, then allow only Actual.
    for key in ("RH_USERNAME", "RH_PASSWORD", "RH_TOTP_SECRET"):
        os.environ.pop(key, None)
    RH_SESSION.headers.pop("Authorization", None)
    RH_SESSION.close()
    allow_only(actual_host)

    log.info("Robinhood total: $%s", f"{value:,.2f}")
    sync_to_actual(value, breakdown, args.dry_run)


if __name__ == "__main__":
    main()
