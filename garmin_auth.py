"""Garmin Connect login with automatic recovery from rejected saved tokens."""
import os
import shutil
import sys

from garminconnect import Garmin, GarminConnectAuthenticationError


def login_with_token_fallback(tokenstore):
    """Resume the saved Garmin session; re-authenticate once if Garmin rejects it.

    Fresh authentication requires GARMIN_EMAIL and GARMIN_PASSWORD environment
    variables. The token store is replaced only after Garmin rejects the saved
    session. Other exceptions are allowed to propagate unchanged.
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
                "repository secrets. Add both secrets, then rerun the workflow."
            ) from saved_error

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
            raise RuntimeError(
                "Garmin rejected the saved session and fresh login failed. "
                "Check GARMIN_EMAIL/GARMIN_PASSWORD, account MFA requirements, "
                "and whether Garmin is temporarily blocking logins."
            ) from fresh_error
        finally:
            password = None

        print("Fresh Garmin login succeeded; replacement session saved.", file=sys.stderr)
        return fresh_api
