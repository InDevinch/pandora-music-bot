"""Interactive local setup and run without changing Windows execution policy."""
from . import setup
from .config import Config
from .paths import config_path


def main():
    print("Pandora: локальний тест, без хостингу й автозапуску.", flush=True)
    print("Токен вводиться приховано. У чат його надсилати не потрібно.\n", flush=True)
    if not config_path().is_file():
        setup.main()
    try:
        Config.load()
    except ValueError as error:
        print(str(error), flush=True)
        print("Налаштування не завершено. Закрий і відкрий це вікно ще раз.", flush=True)
        return
    print("Запускаю бота. Залиш це вікно відкритим; Ctrl+C зупиняє роботу.\n", flush=True)
    from .__main__ import main as run_bot
    run_bot()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, SystemExit):
        pass
    except Exception:
        print("Локальний запуск не завершено. Приватні дані не виводитиму.", flush=True)
    try:
        input("\nEnter — закрити вікно. ")
    except (EOFError, KeyboardInterrupt):
        pass
