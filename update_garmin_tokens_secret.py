"""Update the GARMIN_TOKENS_JSON repository secret with the token store refreshed by Garmin."""
import base64
import json
import os
from pathlib import Path

import requests
from nacl.public import PublicKey, SealedBox


def main():
    repository = os.environ.get("GITHUB_REPOSITORY")
    token = os.environ.get("GARMIN_SECRET_UPDATE_TOKEN")
    tokenstore = Path(os.path.expanduser(os.environ.get("GARMIN_TOKENSTORE", "~/.garminconnect")))
    token_file = tokenstore / "garmin_tokens.json"

    if not repository or not token:
        raise SystemExit("Missing GITHUB_REPOSITORY or GARMIN_SECRET_UPDATE_TOKEN. Add a fine-grained PAT with repository Secrets: write permission as a GitHub Actions secret.")
    if not token_file.is_file():
        raise SystemExit(f"Garmin token file not found at {token_file}; refusing to update repository secret.")

    raw = token_file.read_text(encoding="utf-8")
    # Validate the JSON before changing the remote secret; never print its contents.
    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or not any(k in parsed for k in ("di_token", "oauth1_token", "oauth2_token")):
        raise SystemExit("Token file does not look like a Garmin Connect token store; secret was not changed.")

    base_url = "https://api.github.com"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    key_response = requests.get(f"{base_url}/repos/{repository}/actions/secrets/public-key", headers=headers, timeout=30)
    key_response.raise_for_status()
    key_data = key_response.json()
    public_key = PublicKey(base64.b64decode(key_data["key"]))
    encrypted = SealedBox(public_key).encrypt(raw.encode("utf-8"))
    payload = {
        "encrypted_value": base64.b64encode(encrypted).decode("ascii"),
        "key_id": key_data["key_id"],
    }
    response = requests.put(
        f"{base_url}/repos/{repository}/actions/secrets/GARMIN_TOKENS_JSON",
        headers=headers,
        json=payload,
        timeout=30,
    )
    response.raise_for_status()
    print("Updated GARMIN_TOKENS_JSON with the latest Garmin token store (encrypted via GitHub's public key).")


if __name__ == "__main__":
    main()
