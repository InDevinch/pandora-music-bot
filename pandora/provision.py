"""Agent-assisted local pairing; secrets enter via hidden stdin, never argv."""
import argparse
import json
import os
import re
import secrets
import time
import urllib.parse
import urllib.request

from dotenv import dotenv_values, set_key

from .paths import config_path
from .setup import read_secret


def api(token, method, **params):
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=urllib.parse.urlencode(params).encode(),
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=20) as response:
        data = json.load(response)
    if not data.get("ok"):
        raise ValueError("Telegram rejected request")
    return data["result"]


def save(path, key, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    set_key(path, key, str(value), quote_mode="always")


def owner_from_updates(updates, code):
    for update in updates:
        message = update.get("message", {})
        sender = message.get("from", {})
        chat = message.get("chat", {})
        if (message.get("text", "").strip() == f"/start {code}" and chat.get("type") == "private"
                and sender.get("id") == chat.get("id") and not sender.get("is_bot")):
            return sender["id"]
    return None


def pair(path, token):
    values = dotenv_values(path)
    owner = values.get("OWNER_ID")
    pairing_path = path.parent / "pairing.json"
    pairing = {}
    if not owner:
        if pairing_path.is_file():
            pairing = json.loads(pairing_path.read_text(encoding="utf-8"))
        if pairing.get("expires", 0) <= time.time():
            pairing = {"code": secrets.token_hex(16), "expires": int(time.time()) + 1800}
            with pairing_path.open("w", encoding="utf-8") as output:
                json.dump(pairing, output)
    updates = api(token, "getUpdates", timeout=0,
                  allowed_updates=json.dumps(["message", "channel_post", "my_chat_member"]))
    if not owner:
        owner = owner_from_updates(updates, pairing["code"])
        if not owner:
            print("TOKEN_SAVED_AND_VERIFIED", flush=True)
            print("PAIR_COMMAND: /start " + pairing["code"], flush=True)
            print("Send this one-time command privately to your bot. It contains no API token.", flush=True)
            return
        save(path, "OWNER_ID", owner)
        pairing_path.write_text('{"paired":true}', encoding="utf-8")
    owner = int(owner)
    candidates = {}
    for update in updates:
        event = update.get("channel_post") or update.get("my_chat_member") or {}
        chat = event.get("chat", {})
        if chat.get("type") == "channel":
            candidates[chat["id"]] = chat.get("title", "")
    if values.get("CHANNEL_ID"):
        print("OWNER_AND_CHANNEL_CONFIGURED", flush=True)
        return
    verified = []
    me = api(token, "getMe")
    for channel, title in candidates.items():
        try:
            member = api(token, "getChatMember", chat_id=channel, user_id=me["id"])
            admin = api(token, "getChatMember", chat_id=channel, user_id=owner)
            if (member.get("status") == "administrator" and member.get("can_post_messages")
                    and admin.get("status") in {"creator", "administrator"}):
                verified.append((channel, title))
        except Exception:
            continue
    # The requested channel was named Pandora in the user's screenshot.
    pandora = [(channel, title) for channel, title in verified if "pandora" in title.casefold()]
    if len(pandora) == 1:
        save(path, "CHANNEL_ID", pandora[0][0])
        print("OWNER_AND_CHANNEL_CONFIGURED", flush=True)
        print("Channel linked; posting permission verified.", flush=True)
    else:
        print("OWNER_VERIFIED_CHANNEL_PENDING", flush=True)
        print("Add the bot as a posting admin to Pandora and publish SETUP there.", flush=True)
        for channel, title in verified:
            print("Available channel:", channel, repr(title), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--token", action="store_true")
    parser.add_argument("--expected-username", default="PandoraaMusiicbot")
    args = parser.parse_args()
    path = config_path()
    try:
        if args.token:
            token = read_secret("Bot token (hidden input): ")
            if not token or not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token):
                print("TOKEN_NOT_SAVED", flush=True)
                return
            me = api(token, "getMe")
            if me.get("username", "").casefold() != args.expected_username.casefold():
                print("UNEXPECTED_BOT_NOT_SAVED", flush=True)
                return
            save(path, "BOT_TOKEN", token)
            print("Verified bot: @" + me["username"], flush=True)
        else:
            token = dotenv_values(path).get("BOT_TOKEN", "")
        if not token:
            print("TOKEN_REQUIRED", flush=True)
            return
        pair(path, token)
    except Exception:
        # Never print URLs, HTTP exceptions, token-bearing objects or tracebacks.
        print("SETUP_NOT_COMPLETED: check token and connectivity; private details suppressed.", flush=True)


if __name__ == "__main__":
    main()
