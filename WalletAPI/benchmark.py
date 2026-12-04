import argparse
import json
import math
import os
import ssl
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from threading import Event
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener
from uuid import uuid4

import psycopg


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@lru_cache(maxsize=4)
def client_opener(cafile):
    return build_opener(RejectRedirects(), HTTPSHandler(context=ssl.create_default_context(cafile=cafile)))


def request(base_url, method, path, body=None, *, key=None):
    headers = {"Content-Type": "application/json"} if body is not None else {}
    headers["Authorization"] = f"Bearer {os.environ['WALLET_BENCH_TOKEN']}"
    if key is not None:
        headers["Idempotency-Key"] = key
    data = json.dumps(body).encode() if body is not None else None
    opener = client_opener(os.environ.get("WALLET_CA_CERT"))
    with opener.open(Request(base_url + path, data, headers, method=method), timeout=10) as reply:
        return reply.status, json.load(reply)


def sample_locks(stop):
    samples = blocked_samples = peak_blocked = 0
    with psycopg.connect(autocommit=True, connect_timeout=5) as conn:
        while not stop.is_set():
            blocked = conn.execute("""
                SELECT count(*) FROM pg_stat_activity
                WHERE datname = current_database() AND application_name = 'wallet-api'
                  AND wait_event_type = 'Lock'
            """).fetchone()[0]
            samples += 1
            blocked_samples += int(blocked > 0)
            peak_blocked = max(peak_blocked, blocked)
            stop.wait(0.01)
    return samples, blocked_samples, peak_blocked


def run_profile(base_url, target, seconds, shared_source, *, server_issued_keys=False):
    transfers = target * seconds

    def issue_key(operation):
        return request(base_url, "POST", "/idempotency-keys", {"operation": operation})[1]["idempotency_key"]

    def create_account():
        key = issue_key("create_account") if server_issued_keys else None
        return request(base_url, "POST", "/accounts", key=key)[1]["account_id"]

    sources = [create_account() for _ in range(1 if shared_source else 32)]
    destinations = [create_account() for _ in range(32)]
    funds_per_source = (transfers + len(sources) - 1) // len(sources)
    for source in sources:
        request(base_url, "POST", "/transactions", {
            "type": "deposit", "account_id": source, "amount_paise": funds_per_source,
        }, key=issue_key("deposit") if server_issued_keys else None)

    if server_issued_keys:
        # Provision the keys before the measurement window so timing covers the transfer endpoint.
        keys = [issue_key("transfer") for _ in range(transfers)]
    else:
        run_key = uuid4().hex
        keys = [f"{run_key}-{index}" for index in range(transfers)]

    def send_transfer(index, scheduled):
        try:
            status, _ = request(base_url, "POST", "/transactions", {
                "type": "transfer", "from_account_id": sources[index % len(sources)],
                "to_account_id": destinations[index % len(destinations)], "amount_paise": 1,
            }, key=keys[index])
        except HTTPError as error:
            status = error.code
            error.close()
        except (URLError, TimeoutError):
            status = "transport_error"
        return status, time.perf_counter() - scheduled

    stop = Event()
    with ThreadPoolExecutor(max_workers=9) as workers:
        monitor = workers.submit(sample_locks, stop)
        started = time.perf_counter()
        pending = []
        try:
            for index in range(transfers):
                scheduled = started + index / target
                time.sleep(max(0, scheduled - time.perf_counter()))
                pending.append(workers.submit(send_transfer, index, scheduled))
            results = [task.result() for task in pending]
            time.sleep(max(0, started + seconds - time.perf_counter()))
        finally:
            stop.set()
        samples, blocked_samples, peak_blocked = monitor.result()

    counts = Counter(status for status, _ in results)
    committed = counts.pop(200, 0)
    window_commits = sum(
        status == 200 and index / target + latency <= seconds
        for index, (status, latency) in enumerate(results)
    )
    latencies = sorted(latency for _, latency in results)
    p95 = latencies[math.ceil(len(latencies) * 0.95) - 1]

    def total(accounts):
        return sum(request(base_url, "GET", f"/accounts/{account}/balance")[1]["balance_paise"]
                   for account in accounts)

    funds_conserved = (total(sources) == funds_per_source * len(sources) - committed
                       and total(destinations) == committed)
    return {
        "profile": "shared_source" if shared_source else "distributed",
        "offered_tps": target,
        "seconds": seconds,
        "requests": transfers,
        "committed": committed,
        "committed_tps": round(window_commits / seconds, 2),
        "p95_ms": round(p95 * 1000, 2),
        "failures": {str(status): count for status, count in counts.items()},
        "lock_samples": samples,
        "samples_with_lock_wait": blocked_samples,
        "peak_blocked_sessions": peak_blocked,
        "funds_conserved": funds_conserved,
    }


def main():
    parser = argparse.ArgumentParser(description="Measure keyed wallet transfers on a disposable database.")
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--seconds", type=int, default=30, help="measurement window for each profile")
    parser.add_argument("--server-issued-keys", action="store_true", help="use signed keys for every write")
    args = parser.parse_args()
    if args.seconds < 1:
        parser.error("--seconds must be positive")
    url = urlsplit(args.url)
    if url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"}):
        parser.error("Supply an HTTPS URL or an HTTP loopback URL.")
    if not os.environ.get("WALLET_BENCH_TOKEN"):
        parser.error("Set WALLET_BENCH_TOKEN to a test funding credential.")

    results = [run_profile(args.url.rstrip("/"), target, args.seconds, shared_source,
                           server_issued_keys=args.server_issued_keys)
               for target, shared_source in ((100, False), (10, True))]
    print(json.dumps(results, indent=2))
    return int(any(result["failures"] or not result["funds_conserved"] for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
