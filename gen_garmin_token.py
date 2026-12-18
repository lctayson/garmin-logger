"""Generate Garmin Connect tokens locally and optionally sync them to GitHub Actions.

Never commit the generated token file. The optional GitHub sync uses the
GitHub CLI (gh) to write it as an encrypted Actions secret.
"""
import os
import shutil
import subprocess
from pathlib import Path

from garminconnect import Garmin

REPO = "lctayson/garmin-logger"
SECRET_NAME = "GARMIN_TOKENS_JSON"
TOKEN_DIR = Path("~/.garminconnect").expanduser()
TOKEN_FILE = TOKEN_DIR / "garmin_tokens.json"


def main():
    email = input("Enter your Garmin email: ").strip()
    password = input("Enter your Garmin password: ")

    TOKEN_DIR.mkdir(parents=True, exist_ok=True)

    print("\nAuthenticating with Garmin Connect...")
    try:
        api = Garmin(
            email=email,
            password=password,
            prompt_mfa=lambda: input("Enter MFA verification code: ").strip(),
        )
        api.login()
        # Export the current garth session to the single-file format used by
        # the GitHub Actions workflow's GARMIN_TOKENS_JSON secret.
        api.garth.dump(str(TOKEN_FILE))
        TOKEN_FILE.chmod(0o600)
        print(f"\nLogin successful. Token file saved: {TOKEN_FILE}")

        answer = input(
            f"Update GitHub Actions secret {SECRET_NAME} for {REPO} now? [y/N]: "
        ).strip().lower()
        if answer not in {"y", "yes"}:
            print("Skipped GitHub secret update. You can update it later with:")
            print(f"  gh secret set {SECRET_NAME} < {TOKEN_FILE}")
            return

        if not shutil.which("gh"):
            raise RuntimeError(
                "GitHub CLI (gh) is not installed. Install it and run "
                f"'gh auth login', then update the secret with: "
                f"gh secret set {SECRET_NAME} < {TOKEN_FILE}"
            )

        subprocess.run(
            ["gh", "secret", "set", SECRET_NAME, "--repo", REPO],
            stdin=TOKEN_FILE.open("rb"),
            check=True,
        )
        print(f"GitHub Actions secret {SECRET_NAME} updated successfully.")
        print("You can now rerun the Garmin to JSON workflow.")

    except Exception as exc:
        print(f"\nAuthentication or token/secret update failed: {exc}")
        raise SystemExit(1)
    finally:
        password = None


if __name__ == "__main__":
    main()
