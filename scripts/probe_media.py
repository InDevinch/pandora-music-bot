"""Read public searches and optionally verify full audio preparation; no Telegram credentials."""
import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pandora.media import MediaCatalog


async def main(download, query="Kevin MacLeod Carefree", source="youtube", resolve_first=False):
    catalog = MediaCatalog()
    print("Checking public search sources...", flush=True)
    tracks, failed = await catalog.search(query)
    counts = {source: sum(t.source == source for t in tracks) for source in catalog.sources}
    print(json.dumps({"search_counts": counts, "failed": failed}), flush=True)
    if download:
        print("Checking public audio preparation...", flush=True)
        track = next((t for t in tracks if t.source == source), None)
        if track is None:
            print("No matching test recording available.", flush=True)
            return 1
        try:
            if resolve_first:
                track = await catalog.resolve(track.source, track.url)
            started = time.monotonic()
            async with catalog.prepare(track) as (path, current):
                print(json.dumps({"bytes": path.stat().st_size, "duration": current.duration,
                                  "format":path.suffix,"prepare_seconds":round(time.monotonic()-started,2)}), flush=True)
        except Exception as error:
            print(json.dumps({"download_error": type(error).__name__}), flush=True)
            return 1
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--query", default="Kevin MacLeod Carefree")
    parser.add_argument("--source", choices=["youtube", "soundcloud", "audius"], default="youtube")
    parser.add_argument("--resolve-first", action="store_true")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.download, args.query, args.source, args.resolve_first)))
