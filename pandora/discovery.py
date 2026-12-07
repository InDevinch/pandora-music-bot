"""Recommendations from channel seeds; no listening-history access or manual tagging."""
import asyncio
import json
import random
import re
import unicodedata
from collections import Counter

import requests
from ytmusicapi import YTMusic

from .media import Candidate


def clean_title(title, artist=""):
    title = re.sub(r"\([^)]*\.[a-z]{2,8}[^)]*\)", "", title, flags=re.I)
    title = re.sub(r"\([^)]*(?:official|lyrics|4k|video|audio)[^)]*\)|\[[^]]*(?:official|lyrics|video|audio)[^]]*\]", "", title, flags=re.I)
    if artist and title.casefold().startswith(artist.casefold()):
        title = title[len(artist):].lstrip(" -–—:")
    return title.strip()


def identity(artist, title):
    value = unicodedata.normalize("NFKC", artist + " " + clean_title(title, artist)).casefold()
    return re.sub(r"[^\w]+", " ", value).strip()


def duration(value):
    if isinstance(value, (int, float)):
        return int(value)
    try:
        total = 0
        for part in str(value).split(":"):
            total = total * 60 + int(part)
        return total
    except (TypeError, ValueError):
        return 0


def radio_tracks(data):
    result = []
    for item in data.get("tracks", []):
        ident = item.get("videoId", "")
        title = item.get("title", "")
        artists = item.get("artists", [])
        artist = ", ".join(a.get("name", "") for a in artists if a.get("name"))
        seconds = duration(item.get("length") or item.get("duration_seconds"))
        if (re.fullmatch(r"[A-Za-z0-9_-]{11}", ident) and title and artist and 30 <= seconds <= 900
                and item.get("isExplicit") is not True):
            result.append(Candidate("youtube", ident, title[:200], artist[:200], seconds,
                                    "https://www.youtube.com/watch?v=" + ident))
    return result


class BoundedSession(requests.Session):
    def __init__(self):
        super().__init__()
        self.trust_env = False

    def request(self, method, url, **kwargs):
        kwargs["timeout"] = (5, 15)
        return super().request(method, url, **kwargs)


class Discovery:
    def __init__(self, store):
        self.store = store
        self.lock = asyncio.Lock()

    @staticmethod
    def _radio(artist, title):
        with BoundedSession() as session:
            music = YTMusic(requests_session=session)
            results = music.search(artist + " " + clean_title(title, artist), filter="songs", limit=3)
            seed = next((r.get("videoId") for r in results if r.get("videoId")), None)
            if not seed:
                return []
            return music.get_watch_playlist(videoId=seed, radio=True, limit=60).get("tracks", [])

    async def related(self, seed):
        key = "radio-v2:" + identity(seed["artist"], seed["title"])
        cached = self.store.cached(key)
        if cached is None:
            async with self.lock:
                cached = self.store.cached(key)
                if cached is None:
                    cached = await asyncio.to_thread(self._radio, seed["artist"], seed["title"])
                    cached = {"tracks": [{"videoId":t.id,"title":t.title,"artists":[{"name":t.artist}],"length":t.duration}
                                          for t in radio_tracks({"tracks":cached})]}
                    self.store.cache(key, cached, seconds=21600)
        return radio_tracks(cached)

    async def suggestions(self, seed, limit=10):
        library = self.store.all_tracks()
        known = {identity(r["artist"], r["title"]) for r in library}
        known_titles = {identity("", clean_title(r["title"], r["artist"])) for r in library}
        used, artists, picks = set(), Counter(), []
        known.add(identity(seed['artist'], seed['title']))
        known_titles.add(identity('', clean_title(seed['title'], seed['artist'])))
        for track in await self.related(seed):
            key = identity(track.artist, track.title)
            if (key in known or key in used or identity("", track.title) in known_titles
                    or artists[track.artist.casefold()] >= 2):
                continue
            picks.append(track)
            used.add(key)
            artists[track.artist.casefold()] += 1
            if len(picks) >= limit:
                break
        return picks

    async def vibe_mix(self, seed, limit=10):
        library = self.store.all_tracks()
        related = await self.related(seed)
        artists = Counter(t.artist.casefold() for t in related)
        titles = {identity(t.artist, t.title) for t in related}
        # Affinity is from the radio neighborhood, not guessed mood labels.
        scored = []
        for row in library:
            score = (5 if identity(row['artist'], row['title']) in titles else 0)
            score += min(3, artists[row['artist'].casefold()])
            score += 2 if row['artist'].casefold() == seed['artist'].casefold() else 0
            if score:
                scored.append((score, random.random(), row))
        scored.sort(key=lambda value: (value[0], value[1]), reverse=True)
        result, per_artist = [], Counter()
        for _, _, row in scored:
            artist = row['artist'].casefold()
            if per_artist[artist] >= 2:
                continue
            result.append(row)
            per_artist[artist] += 1
            if len(result) >= limit:
                break
        return result
