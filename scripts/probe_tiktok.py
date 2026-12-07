"""Probe the user's public clip; never reads Telegram credentials."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pandora.media import downloader_command, run_process
from pandora.media import MediaCatalog
from pandora.recognition import AutoRecognition
from pandora.store import Store
import tempfile
import time
import argparse


async def main(url):
    with tempfile.TemporaryDirectory() as folder:
        store = Store(Path(folder)/'test.db')
        try:
            started=time.monotonic()
            matches=await AutoRecognition('',store,catalog=MediaCatalog()).recognize(url)
            print(json.dumps({'seconds':round(time.monotonic()-started,2),'matches':[{'artist':m.artist,'title':m.title} for m in matches]},ensure_ascii=True))
        finally:
            store.close()


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('url')
    asyncio.run(main(parser.parse_args().url))
