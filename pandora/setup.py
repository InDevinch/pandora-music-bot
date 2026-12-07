"""Local setup: hidden token input, no credential output or shell arguments."""
import getpass
import json
import os
import re
import urllib.parse
import urllib.request
import warnings
import argparse

from dotenv import set_key

from .paths import config_path


def read_secret(prompt):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(prompt).strip()
    except getpass.GetPassWarning:
        print("Цей термінал не підтримує приховане введення. Відкрий звичайний PowerShell.")
        return None


def main():
    parser = argparse.ArgumentParser(description="Приватні налаштування Pandora")
    parser.add_argument("--recognition", action="store_true", help="додати або замінити ключ AudD")
    args = parser.parse_args()
    target = config_path()
    if args.recognition:
        if not target.is_file():
            print("Спочатку виконай основне налаштування: python -m pandora.setup")
            return
        key = read_secret("Ключ AudD (введення приховане): ")
        if key is None:
            return
        if not re.fullmatch(r"[A-Za-z0-9_-]{6,256}", key):
            print("Формат ключа не підходить. Нічого не змінено.")
            return
        try:
            set_key(target, "AUDD_API_TOKEN", key, quote_mode="always")
        except Exception:
            print("Не вдалося оновити приватний файл. Ключ не виводитиму.")
            return
        print("Ключ AudD збережено приватно. Перезапусти бота.")
        return
    if target.exists():
        print("Приватний файл налаштувань уже є. Автоматично не перезаписую.")
        return
    token = read_secret("Токен від BotFather (введення приховане): ")
    if token is None:
        return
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
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            output.write(f"BOT_TOKEN={token}\nOWNER_ID={owner}\nCHANNEL_ID={channel}\n"
                         f"JAMENDO_CLIENT_ID={jamendo}\n")
        print(f"Збережено локально: {target}")
        print("Токен не виводився. Запуск: python -m pandora")
        print("У Windows права файла успадковуються від папки: зберігай його лише у своєму профілі.")
    except Exception:
        print("Налаштування не завершено. Перевір мережу, токен і відсутність іншого запуску бота.")


if __name__ == "__main__":
    main()
