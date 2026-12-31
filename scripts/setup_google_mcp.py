"""Connects Local Cortex to your own Gmail, Google Calendar and Google Drive, once.

Usage: ~/.venvs/cortex-engine/bin/python scripts/setup_google_mcp.py [--client-file FILE | --install | --check | --forget]
It opens Google's sign-in page in your browser. The sign-in is kept in the macOS Keychain only, never in a file. Then switch on Google Workspace under
Connectors in Local Cortex. It costs nothing.
--client-file: the JSON file that Google offers for download, instead of typing the two values. --install: only installs the packages of the connectors.
--check: only says whether Google is connected. --forget: removes the sign-in from this Mac.
"""
import argparse
import getpass
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cortex_engine.core import google_account  # noqa: E402
from cortex_engine.core.vault import VaultError  # noqa: E402

STEPS = """Google needs to know your own copy of Cortex Engine. This is free and takes about five minutes, once:

1. Open https://console.cloud.google.com/projectcreate and create a project, for example "Cortex Engine".
2. Open https://console.cloud.google.com/apis/library and switch on these three: Gmail API, Google Calendar API, Google Drive API.
3. Open https://console.cloud.google.com/auth/overview and choose Get started. App name: Cortex Engine. Audience: External. Enter your own address where it asks for one.
4. Under Audience, choose Publish app. Otherwise Google ends the sign-in after 7 days. It stays your own app, and you don't have to have it verified.
5. Under Clients, choose Create client, type Desktop app. Google then shows a client ID and a client secret.

When you sign in, Google warns that the app is not verified. It is your own: choose Advanced, then Go to Cortex Engine.
"""


def install() -> None:
    uv = shutil.which("uv") or shutil.which("uv", path=str(Path.home() / ".local/bin"))
    command = [uv, "pip", "install", "--python", sys.executable] if uv else [sys.executable, "-m", "pip", "install"]
    subprocess.run([*command, "-r", str(ROOT / "requirements-local.txt")], check=True)


def read_client(path: str | None) -> tuple[str, str]:
    if path:
        try:
            found = json.loads(Path(path).expanduser().read_text())["installed"]
            return found["client_id"], found["client_secret"]
        except (OSError, ValueError, KeyError, TypeError):
            sys.exit("This is not the file of a client of the type Desktop app. Make one as in step 5.")
    print(STEPS)
    return input("Client ID: ").strip(), getpass.getpass("Client secret (it is not shown): ").strip()


def sign_in(client_id: str, client_secret: str) -> str:
    """The refresh token, after the user signed in on Google's own page. The answer comes back to a port of this Mac that only this program listens on."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    client = {"installed": {"client_id": client_id, "client_secret": client_secret, "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": ["http://localhost"]}}
    flow = InstalledAppFlow.from_client_config(client, google_account.SCOPES, autogenerate_code_verifier=True)
    found = flow.run_local_server(host="127.0.0.1", port=0, open_browser=True, access_type="offline", prompt="consent", timeout_seconds=600, success_message="Cortex Engine is connected. You can close this page.")
    missing = set(google_account.SCOPES) - set(getattr(found, "granted_scopes", None) or google_account.SCOPES)
    if missing or not found.refresh_token:
        sys.exit("Google did not allow everything that is needed. Run this again and tick all the boxes on Google's page. Nothing was saved.")
    return found.refresh_token


def main() -> None:
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    choice = options.add_mutually_exclusive_group()
    choice.add_argument("--client-file")
    for name in ("--install", "--check", "--forget"):
        choice.add_argument(name, action="store_true")
    chosen = options.parse_args()
    try:
        if chosen.check:
            connected = google_account.load() is not None
            print("Google is connected." if connected else google_account.NOT_CONNECTED.format(python=sys.executable))
            sys.exit(0 if connected else 1)
        if chosen.forget:
            google_account.forget()
            print("The sign-in was removed from this Mac. To end it at Google too, open https://myaccount.google.com/connections")
            return
        google_account.open_keychain()  # says at once if there is none
        install()
        if chosen.install:
            print("The packages are installed. Restart Cortex Engine.")
            return
        client_id, client_secret = read_client(chosen.client_file)
        if not client_id.endswith(".apps.googleusercontent.com") or not client_secret:
            sys.exit("A client ID ends with .apps.googleusercontent.com, and the secret can't be empty. Nothing was saved.")
        google_account.save({"client_id": client_id, "client_secret": client_secret, "refresh_token": sign_in(client_id, client_secret)})
    except VaultError as exc:
        sys.exit(str(exc))
    print("Google is connected. Now open Connectors in Local Cortex and switch on Google Workspace.")
    if chosen.client_file:
        print(f"You can delete {chosen.client_file} now. Cortex Engine does not need it any more.")


if __name__ == "__main__":
    main()
