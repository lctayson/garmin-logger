"""Garmin Connect authentication with resilient saved-token recovery.

Recent python-garminconnect releases distinguish rejected tokens from transient
network/server errors and can recover from stale cached tokens when credentials
are supplied. Avoid deleting the token-store directory or retrying login for
temporary service failures.
"""
import os
import sys

from garminconnect import Garmin, GarminConnectAuthenticationError


def login_with_token_fallback(tokenstore):
    """Load saved tokens and let garminconnect self-heal when possible.

    GitHub Actions is non-interactive, so a fresh login that triggers MFA
    cannot be completed here. Local token refresh remains the fallback.
    """
    tokenstore = os.path.abspath(os.path.expanduser(tokenstore))
    email = os.getenv("GARMIN_EMAIL")
    password = os.getenv("GARMIN_PASSWORD")

    # Supplying credentials lets current garminconnect versions attempt a
    # fresh login if the cached token is rejected, without our own destructive
    # token-store deletion or repeated authentication attempts.
    api = Garmin(email=email, password=password)
    try:
        api.login(tokenstore=tokenstore)
        return api
    except GarminConnectAuthenticationError:
        if not email or not password:
            raise RuntimeError(
                "Garmin rejected the saved session. Automatic recovery needs "
                "GARMIN_EMAIL and GARMIN_PASSWORD secrets. If Garmin requires "
                "MFA, refresh tokens locally and update GARMIN_TOKENS_JSON."
            ) from None

        raise RuntimeError(
            "Garmin rejected the saved session and the library's automatic "
            "credential recovery did not complete. Garmin may require MFA or "
            "be temporarily blocking automated login. Avoid repeated retries; "
            "sign in locally to refresh Garmin tokens, update "
            "GARMIN_TOKENS_JSON in GitHub Actions Secrets, then rerun."
        ) from None
    except Exception as error:
        # Current garminconnect versions surface rate limits and connection
        # errors separately. Do not treat these as invalid tokens or force
        # another login; fail with the original type/message for diagnosis.
        print(
            f"Garmin login stopped with {type(error).__name__}; "
            "not attempting another authentication flow.",
            file=sys.stderr,
        )
        raise
