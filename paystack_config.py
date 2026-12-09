"""Paystack credential selection for hosted server-side checkout."""

import os


def active_paystack_secret_key():
    mode = os.environ.get("PAYSTACK_MODE", "live").strip().lower()
    if mode == "test":
        key = os.environ.get("PAYSTACK_TEST_SECRET_KEY", "").strip()
        if key and not key.startswith("sk_test_"):
            raise ValueError("PAYSTACK_TEST_SECRET_KEY must be a Paystack test secret key (sk_test_).")
        return key
    if mode == "live":
        return os.environ.get("PAYSTACK_SECRET_KEY", "").strip()
    raise ValueError("PAYSTACK_MODE must be either 'test' or 'live'.")
