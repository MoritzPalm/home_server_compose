"""Pull FinTS transactions into Actual Budget through actual-http-api.

    python sync.py          loop forever (the container's default)
    python sync.py setup    interactive first login per bank: TAN method + first TAN

Config lives in /data/banks.json (rendered by ansible, contains PINs):
    {"banks": [{"name": "sparkasse", "blz": "...", "user": "...", "pin": "...",
                "server": "https://...", "accounts": {"DE..IBAN": "<actual account id>"}}]}
"""
import datetime
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path

import requests

DATA = Path(os.environ.get("DATA_DIR", "/data"))
API = os.environ.get("ACTUAL_API_URL", "http://actual-http-api:5007/v1")
SYNC_ID = os.environ.get("ACTUAL_SYNC_ID", "")
API_KEY = os.environ.get("ACTUAL_API_KEY", "")
PRODUCT_ID = os.environ.get("FINTS_PRODUCT_ID", "")
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
INTERVAL = int(os.environ.get("SYNC_INTERVAL_HOURS", "4")) * 3600
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "30"))
# How long to wait for an app approval (pushTAN, SecurePlus, BestSign) before giving up this run.
TAN_WAIT_SECONDS = 600


class TanNeeded(Exception):
    pass


def notify(msg):
    print(msg, flush=True)
    if WEBHOOK:
        try:
            requests.post(WEBHOOK, json={"content": f"fints-sync: {msg}"}, timeout=10)
        except requests.RequestException as e:
            print(f"discord notify failed: {e}", flush=True)


def text(value):
    # camt purpose can arrive as a list of lines, mt940 as one string
    if isinstance(value, (list, tuple)):
        return " ".join(str(v) for v in value if v)
    return str(value or "").strip()


def to_actual(txs):
    """Map fints/mt940 transactions to Actual import rows with stable imported_ids.

    FinTS has no transaction id, so the id is a hash of the booking. Identical bookings on
    the same day (two equal card payments) get an occurrence suffix; both always fall in or
    out of the lookback window together, so the suffix is stable between runs.
    """
    seen = {}
    rows = []
    for tx in txs:
        d = tx.data
        amount = d["amount"].amount  # Decimal, already signed (debits negative)
        date = d["date"].isoformat()
        payee = text(d.get("applicant_name")) or text(d.get("posting_text")) or "Unknown"
        purpose = text(d.get("purpose"))
        key = "|".join([date, str(amount), payee, purpose, text(d.get("applicant_iban"))])
        n = seen.get(key, 0)
        seen[key] = n + 1
        rows.append({
            "date": date,
            "amount": int((amount * 100).to_integral_value()),
            "payee_name": payee,
            "imported_payee": payee,
            "notes": purpose,
            "imported_id": hashlib.sha256(f"{key}#{n}".encode()).hexdigest()[:32],
            "cleared": True,
        })
    return rows


def actual(method, path, **kw):
    r = requests.request(method, f"{API}/budgets/{SYNC_ID}{path}",
                         headers={"x-api-key": API_KEY}, timeout=300, **kw)
    r.raise_for_status()
    return r.json()


def client_for(bank):
    from fints.client import FinTS3PinTanClient
    state = DATA / f"state-{bank['name']}.bin"
    return FinTS3PinTanClient(bank["blz"], bank["user"], bank["pin"], bank["server"],
                              product_id=PRODUCT_ID,
                              from_data=state.read_bytes() if state.exists() else None)


def save_state(bank, client):
    path = DATA / f"state-{bank['name']}.bin"
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(client.deconstruct(including_private=True))
    tmp.replace(path)


def resolve(client, resp, bank, interactive):
    """Drive a response through any TAN challenge and return the final result."""
    from fints.client import NeedTANResponse
    deadline = None
    while isinstance(resp, NeedTANResponse):
        if interactive:
            print(resp.challenge)
            tan = input("Confirm in your app, then press enter: " if resp.decoupled else "TAN: ")
            resp = client.send_tan(resp, tan)
            continue
        if not resp.decoupled:
            raise TanNeeded(f"{bank['name']} wants a manual TAN; run `docker compose run --rm fints-sync python sync.py setup`")
        if deadline is None:
            notify(f"{bank['name']}: approve the login in your banking app ({resp.challenge})")
            deadline = time.monotonic() + TAN_WAIT_SECONDS
        elif time.monotonic() > deadline:
            raise TanNeeded(f"{bank['name']}: app approval not given within {TAN_WAIT_SECONDS // 60} min")
        time.sleep(5)
        resp = client.send_tan(resp, "")
    return resp


def sync_bank(bank, interactive=False):
    client = client_for(bank)
    if interactive:
        from fints.utils import minimal_interactive_cli_bootstrap
        minimal_interactive_cli_bootstrap(client)
    start = datetime.date.today() - datetime.timedelta(days=LOOKBACK_DAYS)
    imported = 0
    with client:
        if client.init_tan_response:
            client.init_tan_response = resolve(client, client.init_tan_response, bank, interactive)
        accounts = resolve(client, client.get_sepa_accounts(), bank, interactive)
        known = {a.iban: a for a in accounts}
        for iban, account_id in bank["accounts"].items():
            if iban not in known:
                raise RuntimeError(f"{bank['name']}: {iban} not among the accounts the bank returned")
            txs = resolve(client, client.get_transactions(known[iban], start), bank, interactive)
            result = actual("POST", f"/accounts/{account_id}/transactions/import",
                            json={"transactions": to_actual(txs)})
            imported += len(result.get("data", {}).get("added", []))
    save_state(bank, client)
    return imported


def paused(bank):
    return DATA / f"paused-{bank['name']}"


def run_once():
    from fints.exceptions import FinTSConnectionError
    banks = json.loads((DATA / "banks.json").read_text())["banks"]
    ok = True
    for bank in banks:
        if paused(bank).exists():
            ok = False
            print(f"{bank['name']}: paused after a failed login, run setup", flush=True)
            continue
        try:
            print(f"{bank['name']}: {sync_bank(bank)} new transactions", flush=True)
        except Exception as e:  # one broken bank must not stop the others
            ok = False
            if isinstance(e, (FinTSConnectionError, requests.RequestException)):
                notify(f"{bank['name']} failed, retrying next run: {e}")
            else:
                # Retrying a rejected login every few hours locks the bank access (3 wrong PINs).
                paused(bank).write_text(str(e))
                notify(f"{bank['name']} failed and is paused until `sync.py setup` succeeds: {e}")
    try:
        # Accounts linked in Actual's own bank sync (Hanseatic through Enable Banking).
        actual("POST", "/accounts/banksync")
    except requests.RequestException as e:
        ok = False
        notify(f"Actual bank sync failed: {e}")
    if ok:
        # The container healthcheck reads this; ContainerUnhealthy fires when it goes stale.
        (DATA / "last_success").touch()


def main():
    # python-fints logs the bank's own response codes and texts; its exceptions often hide them.
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    # FINTS_PRODUCT_ID is not required here: until it arrives, FinTS banks fail one by one
    # (and say so) while Actual's own bank sync still runs.
    if not (SYNC_ID and API_KEY):
        print("ACTUAL_SYNC_ID and ACTUAL_API_KEY must be set", flush=True)
        # Wait instead of crash-looping during first setup; the healthcheck reports it meanwhile.
        time.sleep(INTERVAL)
        sys.exit(1)
    if sys.argv[1:] == ["setup"]:
        for bank in json.loads((DATA / "banks.json").read_text())["banks"]:
            print(f"== {bank['name']}")
            print(f"{sync_bank(bank, interactive=True)} new transactions")
            paused(bank).unlink(missing_ok=True)
        return
    while True:
        run_once()
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
