import asyncio
import logging

from .bot import run


def main():
    # Library loggers may include request URLs or exception payloads. Disable their output.
    logging.basicConfig(level=logging.CRITICAL, format="%(message)s")
    try:
        asyncio.run(run())
    except (KeyboardInterrupt, SystemExit):
        pass
    except ValueError as error:
        # Only locally authored config messages are safe to display.
        from .config import Config
        try:
            Config.load()
        except ValueError as config_error:
            print(str(config_error))
        else:
            print("Не вдалося запустити бота. Перевір канал, права й відсутність іншого запуску.")
        raise SystemExit(1) from None
    except Exception:
        print("Не вдалося підключитися. Перевір налаштування й мережу. Секрети виводити не буду.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
