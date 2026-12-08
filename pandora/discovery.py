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
        seeds=dict(seed).get('seeds')
        if seeds:
            groups=await asyncio.gather(*(self.related(s) for s in seeds[:5]),return_exceptions=True)
            scores, tracks, artist_coverage=Counter(),{},Counter()
            for group in groups:
                if isinstance(group,BaseException):
                    continue
                artist_coverage.update({t.artist.casefold() for t in group})
                for index,track in enumerate(group):
                    key=identity(track.artist,track.title)
                    tracks.setdefault(key,track)
                    scores[key]+=1+1/(index+1)
            return sorted(tracks.values(),key=lambda t:-(scores[identity(t.artist,t.title)]+artist_coverage[t.artist.casefold()]))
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
        history = self.store.db.execute('SELECT * FROM recommendation_history').fetchall()
        known.update(r['song_key'] for r in history)
        known_titles.update(r['title_key'] for r in history)
        seen_sources = {r['source_key'] for r in history}
        # Earlier releases already cached delivered previews; do not show them again.
        previous = self.store.db.execute("""SELECT source_key,title,artist FROM media_files
            UNION ALL SELECT '',title,artist FROM drafts WHERE state IN ('queued','sending','uncertain')""").fetchall()
        for row in previous:
            seen_sources.add(row['source_key'])
            known.add(identity(row['artist'],row['title']))
            known_titles.add(identity('',clean_title(row['title'],row['artist'])))
        used, artists, picks = set(), Counter(), []
        known.add(identity(seed['artist'], seed['title']))
        known_titles.add(identity('', clean_title(seed['title'], seed['artist'])))
        for base in dict(seed).get('seeds',[]):
            known.add(identity(base['artist'],base['title']))
            known_titles.add(identity('',clean_title(base['title'],base['artist'])))
        taste=self.store.taste()
        def collect(tracks):
            # Keep the provider's ordering within the same preference level.
            for track in sorted(tracks,key=lambda t:-max(-3,min(3,taste[t.artist.casefold()]))):
                key = identity(track.artist, track.title)
                if (track.source+':'+track.id in seen_sources or key in known or key in used
                        or identity('',clean_title(track.title,track.artist)) in known_titles
                        or artists[track.artist.casefold()] >= 2):
                    continue
                picks.append(track)
                used.add(key)
                artists[track.artist.casefold()] += 1
                if len(picks) >= limit:
                    break
        neighborhood = await self.related(seed)
        collect(neighborhood)
        if len(picks) < min(limit,5):
            anchors = list({identity(t.artist,t.title):t for t in neighborhood
                if identity(t.artist,t.title)!=identity(seed['artist'],seed['title'])}.values())
            cursor_key = 'discovery-cursor:' + identity(seed['artist'],seed['title'])
            offset = self.store.cached(cursor_key) or 0
            hops = min(2,len(anchors))
            self.store.cache(cursor_key,offset+hops,seconds=31536000)
            for index in range(hops):
                anchor = anchors[(offset+index)%len(anchors)]
                try:
                    collect(await self.related({'artist':anchor.artist,'title':anchor.title}))
                except Exception:
                    continue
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
