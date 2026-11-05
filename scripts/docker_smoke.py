#!/usr/bin/env python3
"""Read-only acceptance of a new Docker console; never starts a production job."""
import argparse
import json
from urllib.request import urlopen


def check(base_url):
    def get(path):
        with urlopen(base_url.rstrip("/") + path, timeout=30) as response:
            return json.load(response)
    health = get("/factory-api/api/health")
    expected = {"status": "healthy", "app_mode": "integration", "integration_dry_run": True,
                "production_execution_enabled": False, "external_recovery_enabled": False}
    for key, value in expected.items():
        if health.get(key) != value:
            raise RuntimeError("UNEXPECTED_CONSOLE_SAFETY_SETTING: " + key)
    state = get("/factory-api/api/state?scope=raw")
    # Deliberately for a fresh CI volume only, not an existing user's database.
    for key in ("tasks", "assets", "runs", "reviews", "batches", "accounts", "products", "publishing"):
        if state.get(key) != []:
            raise RuntimeError("FRESH_VOLUME_NOT_EMPTY: " + key)
    with urlopen(base_url.rstrip("/") + "/dashboard", timeout=30) as response:
        if response.status != 200:
            raise RuntimeError("DASHBOARD_UNAVAILABLE")
    print("PASS: console, same-origin API, empty database, dry-run and recovery-disabled settings")
    print("NOT TESTED: RPA, VidBee, ComfyUI inference, account login, paid requests or publishing")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:3000")
    check(parser.parse_args().base_url)
