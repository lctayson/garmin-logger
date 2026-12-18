"""Garmin Connect login with automatic recovery from rejected saved tokens."""
import os
import shutil
import sys

from garminconnect import Garmin, GarminConnectAuthenticationError


def login_with_token_fallback(tokenstore):
    """Resume the saved session; try fresh login once if Garmin rejects it.

    Fresh authentication uses GARMIN_EMAIL and GARMIN_PASSWORD. Garmin MFA
    challenges require an interactive callback, which this unattended runner
    does not provide. In that case, fail with actionable instructions rather
    than dumping a long authentication traceback.
    """
    tokenstore = os.path.abspath(os.path.expanduser(tokenstore))
    api = Garmin()
    try:
        api.login(tokenstore=tokenstore)
        return api
    except GarminConnectAuthenticationError as saved_error:
        email = os.getenv("GARMIN_EMAIL")
        password = os.getenv("GARMIN_PASSWORD")
        if not email or not password:
            raise RuntimeError(
                "Garmin rejected the saved session (HTTP 401). Automatic "
                "reauthentication requires GARMIN_EMAIL and GARMIN_PASSWORD "
                "repository secrets. Refresh Garmin tokens locally and update "
                "GARMIN_TOKENS_JSON in GitHub Actions Secrets."
            ) from None

        print(
            "Garmin rejected the saved session; attempting a fresh login.",
            file=sys.stderr,
        )
        if os.path.isdir(tokenstore):
            shutil.rmtree(tokenstore)
        elif os.path.exists(tokenstore):
            os.remove(tokenstore)
        os.makedirs(tokenstore, mode=0o700, exist_ok=True)

        fresh_api = Garmin(email=email, password=password)
        try:
            fresh_api.login(tokenstore=tokenstore)
        except Exception as fresh_error:
            error_type = type(fresh_error).__name__
            error_text = str(fresh_error).lower()
            if error_type == "_MFARequired" or "mfa required" in error_text:
                raise RuntimeError(
                    "Garmin rejected the saved session and fresh login requires "
                    "MFA. GitHub Actions cannot complete this interactive "
                    "challenge. Sign in locally to refresh Garmin tokens, then "
                    "replace GARMIN_TOKENS_JSON in GitHub Actions Secrets and "
                    "rerun the workflow. Do not commit token files to the repo."
                ) from None
            raise RuntimeError(
                "Garmin rejected the saved session and fresh login failed. "
                "Check GARMIN_EMAIL/GARMIN_PASSWORD, Garmin service status, "
                "and whether the account is temporarily blocking logins. "
                "If MFA is enabled, refresh the token store interactively "
                "on your local computer and update GARMIN_TOKENS_JSON."
            ) from None
        finally:
            password = None

        print("Fresh Garmin login succeeded; replacement session saved.", file=sys.stderr)
        return fresh_api
