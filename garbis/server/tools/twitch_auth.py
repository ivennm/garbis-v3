"""
One-time Twitch login for Garbis. Saves tokens (with refresh tokens) to data/twitch_tokens.json;
the server renews them on its own after that.

  .venv/bin/python tools/twitch_auth.py bot           log in as Garbis's bot account
  .venv/bin/python tools/twitch_auth.py broadcaster   log in as the streamer
  .venv/bin/python tools/twitch_auth.py check         show both tokens' account/scopes, renew if needed

Needs TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in server/.env, and http://localhost:3000 listed as
an OAuth Redirect URL on the app at dev.twitch.tv/console.

The browser is sent to http://localhost:3000 after you approve. If the browser is on another machine
(so nothing catches that), copy the whole address from the browser's address bar and paste it here.
"""
import argparse
import queue
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from garbis_server import config, twitch_tokens as tt  # noqa: E402

AUTHORIZE_URL = "https://id.twitch.tv/oauth2/authorize"


def _params_from(url_or_query: str) -> dict:
    query = urlparse(url_or_query.strip()).query or url_or_query.strip().lstrip("?")
    return {k: v[0] for k, v in parse_qs(query).items()}


def _wait_for_redirect(state: str) -> dict:
    """Return the redirect's query params, from the local callback or a pasted URL."""
    got: queue.Queue = queue.Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            params = _params_from(self.path)
            if "code" not in params and "error" not in params:
                self.send_response(404)
                self.end_headers()
                return
            got.put(params)
            ok = "code" in params
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = "Garbis got it. You can close this tab." if ok else "Twitch said no: " + params.get(
                "error_description", params.get("error", "?"))
            self.wfile.write(f"<h2 style='font-family:sans-serif'>{msg}</h2>".encode())

        def log_message(self, *a):
            pass

    port = urlparse(config.TWITCH_REDIRECT_URI).port or 80
    server = None
    try:
        server = HTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    except OSError as e:
        print(f"(couldn't listen on port {port}: {e} -- paste the redirected URL instead)")

    def read_paste():
        for line in sys.stdin:
            if line.strip():
                got.put(_params_from(line))

    threading.Thread(target=read_paste, daemon=True).start()
    try:
        while True:
            params = got.get()
            if "code" not in params and "error" not in params:
                print("That's not the redirect yet (no ?code= in it). Click Authorize first, then paste the\n"
                      "address the browser lands on (starts with http://localhost:3000/?code=). Still waiting...")
                continue
            if params.get("state") != state:
                print("Ignoring a redirect with the wrong state (stale tab?). Still waiting...")
                continue
            return params
    finally:
        if server:
            server.shutdown()


def login(role: str):
    if not (config.TWITCH_CLIENT_ID and config.TWITCH_CLIENT_SECRET):
        sys.exit("TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET must be set in server/.env")

    state = secrets.token_urlsafe(16)
    url = AUTHORIZE_URL + "?" + urlencode({
        "response_type": "code",
        "client_id": config.TWITCH_CLIENT_ID,
        "redirect_uri": config.TWITCH_REDIRECT_URI,
        "scope": " ".join(tt.scopes_for(role)),
        "state": state,
        "force_verify": "true",        # always show the screen, so you can see which account it is
    })
    who = "Garbis's BOT account" if role == "bot" else "YOUR streamer account"
    print(f"\nLog in to Twitch as {who} and approve.")
    if role == "bot":
        print("Tip: open the link in a private/incognito window so you're not signed in as yourself.")
    print(f"\n{url}\n")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    print("Waiting for Twitch... (or paste the redirected http://localhost:3000/?code=... URL here)")

    params = _wait_for_redirect(state)
    if "error" in params:
        sys.exit(f"Twitch refused: {params.get('error_description', params['error'])}")

    entry = tt.new_entry(tt.exchange_code(params["code"]))
    missing = set(tt.scopes_for(role)) - set(entry["scopes"])
    if missing:
        sys.exit(f"Token is missing scopes {sorted(missing)} -- not saved. Try again.")

    # catch the classic mistake: logging in with the wrong account
    other = "broadcaster" if role == "bot" else "bot"
    if entry["user_id"] == tt.get_user_id(other):
        sys.exit(f"That's the same account as the saved {other} token ({entry['login']}) -- not saved. "
                 f"Log in as {who} (private window helps).")
    if role == "broadcaster" and config.TWITCH_BROADCASTER_ID and entry["user_id"] != config.TWITCH_BROADCASTER_ID:
        sys.exit(f"Logged in as {entry['login']} (id {entry['user_id']}), but TWITCH_BROADCASTER_ID in .env "
                 f"is {config.TWITCH_BROADCASTER_ID} -- not saved.")
    if role == "bot" and entry["user_id"] == config.TWITCH_BROADCASTER_ID:
        sys.exit(f"{entry['login']} is the streamer account, not the bot -- not saved. Use a private window.")

    tokens = tt.load()
    tokens[role] = entry
    tt.save(tokens)
    print(f"\nSaved {role} token for {entry['login']} (id {entry['user_id']}) "
          f"with {len(entry['scopes'])} scopes -> {config.TWITCH_TOKENS_FILE}")


def check():
    tokens = tt.load()
    for role in tt.ROLES:
        if role not in tokens:
            print(f"{role:12} missing -- run: .venv/bin/python tools/twitch_auth.py {role}")
            continue
        try:
            access = tt.get_access_token(role)
        except tt.TwitchAuthError as e:
            print(f"{role:12} BROKEN: {e}")
            continue
        info = tt.validate(access)
        if not info:   # expired early / revoked access token: try one forced refresh
            try:
                info = tt.validate(tt.get_access_token(role, force_refresh=True))
            except tt.TwitchAuthError as e:
                print(f"{role:12} BROKEN: {e}")
                continue
        missing = set(tt.scopes_for(role)) - set(info.get("scopes", []))
        hours = round(info.get("expires_in", 0) / 3600, 1)
        print(f"{role:12} {info['login']} (id {info['user_id']}), {len(info['scopes'])} scopes, "
              f"valid {hours}h (auto-renews)" + (f", MISSING {sorted(missing)}" if missing else ""))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=["bot", "broadcaster", "check"])
    args = p.parse_args()
    check() if args.what == "check" else login(args.what)


if __name__ == "__main__":
    main()
