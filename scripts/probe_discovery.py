"""Read-only recommendation probe using public song metadata."""
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from pandora.discovery import Discovery
from pandora.store import Store


async def main():
    with tempfile.TemporaryDirectory() as folder:
        store=Store(Path(folder)/'test.db')
        try:
            store.record('seed','file','Don\'t Speak','No Doubt',260,1)
            seed=store.all_tracks()[0]
            started=time.monotonic()
            tracks=await Discovery(store).suggestions(seed)
            print(json.dumps({'seconds':round(time.monotonic()-started,2),'suggestions':[
                {'artist':t.artist,'title':t.title,'duration':t.duration} for t in tracks]},ensure_ascii=True))
        finally:
            store.close()


asyncio.run(main())
