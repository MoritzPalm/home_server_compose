"""Pull FinTS transactions (and Hanseatic card transactions) into Actual Budget through actual-http-api.

    python sync.py          loop forever (the container's default)
    python sync.py setup [name ...]   interactive first login per bank: TAN method + first TAN

Config lives in /data/banks.json (rendered by ansible, contains PINs):
    {"banks": [{"name": "sparkasse", "blz": "...", "user": "...", "pin": "...",
                "server": "https://...", "accounts": {"DE..IBAN": "<actual account id>"}},
               {"name": "hanseatic", "type": "hanseatic", "user": "<login id>", "pin": "<password>",
                "accounts": {"<card account number>": "<actual account id>"}}]}
"""
import base64
import datetime
import hashlib
import json
import logging
import os
import re
import sys
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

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


def hanseatic_rows(txs):
    """Map Hanseatic card transactions (JSON from its customer portal) to Actual import rows."""
    rows = []
    for t in txs:
        if not t.get("booked", True):
            continue  # reservations change id and amount once booked
        amount = Decimal(str(t["amount"]))  # signed, debits negative
        date = datetime.datetime.strptime(t.get("transactionDate") or t["date"], "%d.%m.%Y").date()
        description = text(t.get("description"))
        tid = t.get("transactionId") or hashlib.sha256(
            f"{t['date']}|{t.get('transactionTime')}|{amount}|{description}".encode()).hexdigest()[:24]
        payee = text(t.get("recipientName")) or description or "Unknown"
        rows.append({
            "date": date.isoformat(),
            "amount": int((amount * 100).to_integral_value()),
            "payee_name": payee,
            "imported_payee": payee,
            "notes": description,
            # the amount is part of the id because Hanseatic reuses ids across partial bookings
            "imported_id": f"hanseatic:{tid}:{amount}",
            "cleared": True,
        })
    return rows


def sync_hanseatic(bank, interactive):
    """Ported from the SyncusGnampfus Hibiscus plugin (github.com/gnampf1/SyncusGnampfus): the JSON API
    behind meine.hanseaticbank.de. A device token from the first app approval skips 2FA afterwards."""
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
                      "Accept-Language": "de-DE,de;q=0.9"})
    page = s.get("https://meine.hanseaticbank.de/de/register/sign-in", timeout=30)
    page.raise_for_status()
    cfg = {k: re.search(k + r':"([^"]+)"', page.text)
           for k in ("BASIC_AUTH", "NORTHLAYER_BASE_URL", "NORTHLAYER_CLIENT_KEY", "NORTHLAYER_CLIENT_SECRET")}
    if not all(cfg.values()):
        raise RuntimeError(f"{bank['name']}: sign-in page no longer carries the API config; compare with the plugin")
    cfg = {k: m.group(1) for k, m in cfg.items()}
    base = cfg["NORTHLAYER_BASE_URL"]

    def post_token(data, headers):
        r = s.post(f"{base}/token", data=data, headers=headers, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"{bank['name']}: login rejected (HTTP {r.status_code}): {r.text[:300]}")
        return r.json()

    generic = post_token({"grant_type": "client_credentials", "client_id": cfg["NORTHLAYER_CLIENT_KEY"],
                          "client_secret": cfg["NORTHLAYER_CLIENT_SECRET"]},
                         {"authorization": "Bearer undefined"})["access_token"]
    state = DATA / f"state-{bank['name']}.json"
    device = json.loads(state.read_text()).get("device_token") if state.exists() else None

    def basic():
        h = {"authorization": f"Basic {cfg['BASIC_AUTH']}"}
        if device:
            h["DEVICETOKEN"] = device
        return h

    login = {"grant_type": "hbSCACustomPassword", "password": bank["pin"], "loginId": bank["user"]}
    tok = post_token(login, basic())
    if not tok.get("access_token"):
        # No trusted device yet: Hanseatic asks for approval in its app (or an SMS TAN).
        claims = tok["id_token"].split(".")[1]
        sca_id = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["sca_id"]
        status_url = f"{base}/openScaBroker/1.0/customer/{quote(bank['user'])}/status/{sca_id}"
        otp, deadline = None, None
        while True:
            st = s.get(status_url, headers={"authorization": f"Bearer {generic}"}, timeout=30).json()
            if st.get("status") == "complete":
                device = (st.get("resultData") or {}).get("DEVICETOKEN") or device
                state.write_text(json.dumps({"device_token": device}))
                break
            if st.get("status") not in ("open", "accepted"):
                raise RuntimeError(f"{bank['name']}: approval refused (status {st.get('status')})")
            if st.get("scaType") == "SMS":
                if not interactive:
                    raise TanNeeded(f"{bank['name']} wants an SMS TAN; run setup")
                otp = input("SMS TAN: ")
                break
            if deadline is None:
                notify(f"{bank['name']}: approve the login in the Hanseatic app")
                deadline = time.monotonic() + TAN_WAIT_SECONDS
            elif time.monotonic() > deadline:
                raise TanNeeded(f"{bank['name']}: app approval not given within {TAN_WAIT_SECONDS // 60} min")
            time.sleep(5)
        if otp:
            login = {"grant_type": "hbSCACustomPassword", "loginId": bank["user"], "otp": otp, "scaId": sca_id}
        tok = post_token(login, basic())
        if not tok.get("access_token"):
            raise RuntimeError(f"{bank['name']}: no access token after approval")

    auth = {"authorization": f"{tok.get('token_type') or 'Bearer'} {tok['access_token']}"}
    s.put(f"{base}/pairingSecureApp/1.0/activateCreditCards", headers=auth, timeout=30).raise_for_status()
    r = s.get(f"{base}/customerportal/1.0/accounts?skipCache=false", headers=auth, timeout=30)
    r.raise_for_status()
    numbers = {a.get("accountNumber") for a in r.json()}
    start = datetime.date.today() - datetime.timedelta(days=LOOKBACK_DAYS)
    imported = 0
    for number, account_id in bank["accounts"].items():
        if number not in numbers:
            raise RuntimeError(f"{bank['name']}: account {number} not found; the bank has {sorted(numbers)}")
        txs, page_no = [], 1
        while True:
            r = s.get(f"{base}/transaction/1.0/transactionsEnriched/{number}", headers=auth, timeout=30,
                      params={"page": page_no, "withReservations": "true", "withEnrichments": "true"})
            r.raise_for_status()
            d = r.json()
            batch = d.get("transactions") or []
            txs += batch
            # shortcut: stops where Hanseatic wants a fresh approval for older history (moreWithSCA);
            # enough for the rolling window, a long first import may come up short.
            oldest = min((datetime.datetime.strptime(t["date"], "%d.%m.%Y").date() for t in batch), default=start)
            if not d.get("more") or oldest < start:
                break
            page_no += 1
        rows = [row for row in hanseatic_rows(txs) if row["date"] >= start.isoformat()]
        result = actual("POST", f"/accounts/{account_id}/transactions/import", json={"transactions": rows})
        imported += len(result.get("data", {}).get("added", []))
    return imported


def sync_bank(bank, interactive=False):
    if bank.get("type") == "hanseatic":
        return sync_hanseatic(bank, interactive)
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
    if sys.argv[1:2] == ["setup"]:
        only = sys.argv[2:]  # `setup hanseatic` sets up just that bank
        for bank in json.loads((DATA / "banks.json").read_text())["banks"]:
            if only and bank["name"] not in only:
                continue
            print(f"== {bank['name']}")
            print(f"{sync_bank(bank, interactive=True)} new transactions")
            paused(bank).unlink(missing_ok=True)
        return
    while True:
        run_once()
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
