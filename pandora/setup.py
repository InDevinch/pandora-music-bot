"""Local setup: hidden token input, no credential output or shell arguments."""
import getpass
import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path


def main():
    target = Path(".env")
    if target.exists():
        print(".env уже є. Відредагуй його локально; автоматично не перезаписую.")
        return
    token = getpass.getpass("Токен від BotFather (введення приховане): ").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token):
        print("Формат токена не підходить.")
        return
    print("Відкрий свого бота, натисни Start. Додай бота адміністратором каналу")
    print("з правом публікації й опублікуй у каналі тимчасовий текст SETUP.")
    input("Коли готово — Enter. ")
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def call(method):
            request = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                             data=urllib.parse.urlencode({"timeout": 0}).encode())
            with opener.open(request, timeout=20) as response:
                return json.load(response)
        data = call("getUpdates")
        if not data.get("ok"):
            raise ValueError()
        users, channels = {}, {}
        for update in data["result"]:
            message = update.get("message", {})
            user = message.get("from", {})
            if message.get("chat", {}).get("type") == "private" and user:
                users[user["id"]] = user.get("first_name", "")
            post = update.get("channel_post", {})
            chat = post.get("chat", {})
            if chat.get("type") == "channel":
                channels[chat["id"]] = chat.get("title", "")
        print("Кандидати користувачів (перевір, що вибираєш себе):")
        for ident, name in users.items():
            print(f"  {ident}: {name!r}")
        print("Кандидати каналів:")
        for ident, name in channels.items():
            print(f"  {ident}: {name!r}")
        owner = input("Твій числовий ID: ").strip()
        channel = input("ID твого каналу (-100…): ").strip()
        if not owner.isdecimal() or int(owner) <= 0 or not re.fullmatch(r"-100\d+", channel):
            print("Неправильний формат ID. Нічого не записано.")
            return
        jamendo = input("Jamendo client_id (можна Enter і підключити пізніше): ").strip()
        if jamendo and not re.fullmatch(r"[A-Za-z0-9_-]+", jamendo):
            print("Неправильний client_id. Нічого не записано.")
            return
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            output.write(f"BOT_TOKEN={token}\nOWNER_ID={owner}\nCHANNEL_ID={channel}\n"
                         f"JAMENDO_CLIENT_ID={jamendo}\nDATABASE_PATH=data/pandora.db\n")
        print("Збережено локально в .env. Токен не виводився. Запуск: python -m pandora")
        print("У Windows права файла успадковуються від папки: зберігай його лише у своєму профілі.")
    except Exception:
        print("Налаштування не завершено. Перевір мережу, токен і відсутність іншого запуску бота.")


if __name__ == "__main__":
    main()
