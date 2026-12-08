"""SQLite state machine: confirmation is one-use and uncertain sends never retry."""
import secrets
import sqlite3
import time
from pathlib import Path

MOODS = {"night": "Ніч", "calm": "Спокій", "sad": "Меланхолія", "energy": "Енергія"}


class Store:
    def __init__(self, path: Path, recover=True):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          CREATE TABLE IF NOT EXISTS favorites (channel_message_id INTEGER PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS preferences (key TEXT PRIMARY KEY, payload TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS feedback (
            song_key TEXT PRIMARY KEY, artist TEXT NOT NULL, title TEXT NOT NULL,
            score INTEGER NOT NULL, updated INTEGER NOT NULL
          );
          CREATE TABLE IF NOT EXISTS discovery_batches (
            id TEXT PRIMARY KEY, seed TEXT NOT NULL, tracks TEXT NOT NULL, created INTEGER NOT NULL
          );
          CREATE TABLE IF NOT EXISTS recommendation_history (
            source_key TEXT PRIMARY KEY, song_key TEXT NOT NULL, title_key TEXT NOT NULL,
            shown INTEGER NOT NULL
          );
          CREATE TABLE IF NOT EXISTS outbox (
            draft_id TEXT PRIMARY KEY, owner INTEGER NOT NULL, added INTEGER NOT NULL
          );
          CREATE TABLE IF NOT EXISTS queue_selection (draft_id TEXT PRIMARY KEY, owner INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS library_delivery (track_key TEXT PRIMARY KEY, last_sent INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS tracks (
            key TEXT PRIMARY KEY, file_id TEXT NOT NULL,
            title TEXT NOT NULL, artist TEXT NOT NULL, duration INTEGER NOT NULL,
            mood TEXT NOT NULL DEFAULT '', channel_message_id INTEGER,
            attribution TEXT NOT NULL DEFAULT '', added INTEGER NOT NULL
          );
          CREATE TABLE IF NOT EXISTS media_files (
            source_key TEXT PRIMARY KEY, file_id TEXT NOT NULL, title TEXT NOT NULL,
            artist TEXT NOT NULL, duration INTEGER NOT NULL, added INTEGER NOT NULL
          );
          CREATE TABLE IF NOT EXISTS music_cache (
            key TEXT PRIMARY KEY, payload TEXT NOT NULL, expires INTEGER NOT NULL
          );
          CREATE TABLE IF NOT EXISTS drafts (
            id TEXT PRIMARY KEY, owner INTEGER NOT NULL, key TEXT NOT NULL,
            file_id TEXT NOT NULL, title TEXT NOT NULL, artist TEXT NOT NULL,
            duration INTEGER NOT NULL, attribution TEXT NOT NULL DEFAULT '',
            mood TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'pending',
            expires INTEGER NOT NULL
          );
        """)
        # The process may have died after Telegram accepted the audio. Never resend blindly.
        if recover:
            self.db.execute("UPDATE drafts SET state='uncertain' WHERE state='sending'")
        self.cleanup()

    def cleanup(self):
        self.db.execute("DELETE FROM drafts WHERE expires < ? AND state NOT IN ('uncertain','queued','sending')", (int(time.time()),))
        self.db.execute('DELETE FROM outbox WHERE draft_id NOT IN (SELECT id FROM drafts)')
        self.db.execute('DELETE FROM queue_selection WHERE draft_id NOT IN (SELECT draft_id FROM outbox)')
        self.db.commit()

    def close(self):
        self.db.close()

    def setting(self, key, default=None):
        import json
        row=self.db.execute('SELECT payload FROM preferences WHERE key=?',(key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self,key,value):
        import json
        self.db.execute('INSERT OR REPLACE INTO preferences VALUES (?,?)',(key,json.dumps(value)))
        self.db.commit()

    def save_batch(self,seed,messages):
        import json
        ident=secrets.token_urlsafe(9)
        tracks=[{'title':m.audio.title or '', 'artist':m.audio.performer or '',
                 'message_id':m.message_id} for m in messages]
        self.db.execute('INSERT INTO discovery_batches VALUES (?,?,?,?)',
            (ident,json.dumps(dict(seed)),json.dumps(tracks),int(time.time())))
        self.set_setting('last_discovery_seed',dict(seed))
        self.set_setting('last_audio_seed',dict(seed))
        self.set_setting('last_discovery_batch',ident)
        return ident

    def batch(self,ident):
        import json
        row=self.db.execute('SELECT seed,tracks FROM discovery_batches WHERE id=?',(ident,)).fetchone()
        return {'seed':json.loads(row[0]),'tracks':json.loads(row[1])} if row else None

    def rate_batch(self,ident,score):
        from .discovery import identity
        batch=self.batch(ident)
        if not batch or score not in (-1,1):
            return False
        for track in batch['tracks']:
            self.db.execute('INSERT OR REPLACE INTO feedback VALUES (?,?,?,?,?)',
                (identity(track['artist'],track['title']),track['artist'],track['title'],score,int(time.time())))
        self.db.commit()
        return True

    def rate_track(self,artist,title,score):
        from .discovery import identity
        if score not in (-1,1): return False
        self.db.execute('INSERT OR REPLACE INTO feedback VALUES (?,?,?,?,?)',
            (identity(artist,title),artist,title,score,int(time.time())))
        self.db.commit()
        return True

    def taste(self):
        from collections import Counter
        artists=Counter()
        for row in self.db.execute('SELECT artist,score FROM feedback'):
            artists[row['artist'].casefold()]+=row['score']
        return artists

    def add_seed(self,seed):
        from .discovery import identity
        seeds=self.setting('seed_basket',[])
        if any(identity(s['artist'],s['title'])==identity(seed['artist'],seed['title']) for s in seeds):
            return 'duplicate'
        if len(seeds)>=5:
            return 'full'
        seeds.append({'artist':seed['artist'],'title':seed['title']})
        self.set_setting('seed_basket',seeds)
        return 'added'

    def add_draft(self, owner, key, file_id, title, artist, duration, attribution=""):
        self.cleanup()
        ident = secrets.token_urlsafe(12)
        self.db.execute("""INSERT INTO drafts
          (id,owner,key,file_id,title,artist,duration,attribution,expires)
          VALUES (?,?,?,?,?,?,?,?,?)""", (ident, owner, key, file_id, title[:200],
                                          artist[:200], duration, attribution, int(time.time()) + 86400))
        self.db.commit()
        return ident

    def draft(self, ident, owner):
        return self.db.execute("SELECT * FROM drafts WHERE id=? AND owner=? AND (expires>=? OR state='queued')",
                               (ident, owner, int(time.time()))).fetchone()

    def set_mood(self, ident, owner, mood):
        if mood not in MOODS:
            return False
        cur = self.db.execute("UPDATE drafts SET mood=? WHERE id=? AND owner=? AND state='pending' AND expires>=?",
                              (mood, ident, owner, int(time.time())))
        self.db.commit()
        return cur.rowcount == 1

    def cancel(self, ident, owner):
        self.db.execute("UPDATE drafts SET state='cancelled' WHERE id=? AND owner=? AND state='pending'", (ident, owner))
        self.db.commit()

    def claim(self, ident, owner):
        cur = self.db.execute("""UPDATE drafts SET state='sending' WHERE id=? AND owner=?
          AND state IN ('pending','queued') AND (expires>=? OR state='queued')
          AND NOT EXISTS (SELECT 1 FROM tracks WHERE tracks.key=drafts.key)
          AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.key=drafts.key AND d.state IN ('sending','uncertain'))""",
                              (ident, owner, int(time.time())))
        self.db.commit()
        return cur.rowcount == 1

    def state(self, ident, state):
        self.db.execute("UPDATE drafts SET state=? WHERE id=?", (state, ident))
        self.db.commit()

    def enqueue(self, ident, owner):
        changed = self.db.execute("""UPDATE drafts SET state='queued' WHERE id=? AND owner=?
          AND state='pending' AND expires>=?
          AND NOT EXISTS (SELECT 1 FROM tracks WHERE tracks.key=drafts.key)
          AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.key=drafts.key
            AND d.state IN ('queued','sending','uncertain'))""", (ident,owner,int(time.time()))).rowcount
        if changed:
            previous=self.db.execute('SELECT COALESCE(MAX(added),0) FROM outbox').fetchone()[0]
            self.db.execute('INSERT INTO outbox VALUES (?,?,?)', (ident,owner,max(time.time_ns(),previous+1)))
        self.db.commit()
        return bool(changed)

    def queued(self, owner):
        return self.db.execute("""SELECT d.* FROM outbox q JOIN drafts d ON d.id=q.draft_id
          WHERE q.owner=? AND d.owner=? AND d.state IN ('queued','uncertain','sending')
          ORDER BY q.added, q.draft_id""", (owner,owner)).fetchall()

    def dequeue(self, ident, owner):
        changed=self.db.execute("UPDATE drafts SET state='cancelled' WHERE id=? AND owner=? AND state='queued'", (ident,owner)).rowcount
        if changed:
            self.db.execute('DELETE FROM outbox WHERE draft_id=? AND owner=?',(ident,owner))
            self.db.execute('DELETE FROM queue_selection WHERE draft_id=? AND owner=?',(ident,owner))
        self.db.commit()
        return bool(changed)

    def finish_queue_item(self, ident, owner):
        self.db.execute('DELETE FROM outbox WHERE draft_id=? AND owner=?',(ident,owner))
        self.db.execute('DELETE FROM queue_selection WHERE draft_id=? AND owner=?',(ident,owner))
        self.db.commit()

    def select_queued(self,ident,owner):
        row=self.db.execute("SELECT id FROM drafts WHERE id=? AND owner=? AND state='queued'",(ident,owner)).fetchone()
        if not row:
            return False
        selected=self.db.execute('SELECT 1 FROM queue_selection WHERE draft_id=? AND owner=?',(ident,owner)).fetchone()
        if selected:
            self.db.execute('DELETE FROM queue_selection WHERE draft_id=? AND owner=?',(ident,owner))
        else:
            self.db.execute('INSERT INTO queue_selection VALUES (?,?)',(ident,owner))
        self.db.commit()
        return True

    def selected_queue(self,owner):
        return {r[0] for r in self.db.execute('SELECT draft_id FROM queue_selection WHERE owner=?',(owner,))}

    def move_queued(self,ident,owner,direction):
        if direction not in (-1,1): return False
        rows=self.db.execute("""SELECT q.draft_id,q.added FROM outbox q JOIN drafts d ON d.id=q.draft_id
            WHERE q.owner=? AND d.owner=? AND d.state='queued' ORDER BY q.added,q.draft_id""",(owner,owner)).fetchall()
        index=next((i for i,r in enumerate(rows) if r['draft_id']==ident),-1)
        other=index+direction
        if index<0 or not 0<=other<len(rows): return False
        # Rewrite ranks rather than swapping possible legacy equal timestamps.
        ordered=[r['draft_id'] for r in rows]
        ordered[index],ordered[other]=ordered[other],ordered[index]
        for rank,draft_id in enumerate(ordered):
            self.db.execute('UPDATE outbox SET added=? WHERE draft_id=? AND owner=?',(rank,draft_id,owner))
        self.db.commit()
        return True

    def requeue_rejected(self, ident, owner):
        self.db.execute("""UPDATE drafts SET state='queued' WHERE id=? AND owner=? AND state='pending'
          AND EXISTS (SELECT 1 FROM outbox WHERE draft_id=drafts.id AND owner=?)""",(ident,owner,owner))
        self.db.commit()

    def contains(self, key):
        return self.db.execute("SELECT 1 FROM tracks WHERE key=?", (key,)).fetchone() is not None

    def record(self, key, file_id, title, artist, duration, message_id, mood="", attribution=""):
        if message_id:
            existing = self.db.execute('SELECT key FROM tracks WHERE channel_message_id=?', (message_id,)).fetchone()
            if existing:
                key = existing['key']
        self.db.execute("""INSERT INTO tracks
          (key,file_id,title,artist,duration,mood,channel_message_id,attribution,added)
          VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
          file_id=excluded.file_id, channel_message_id=excluded.channel_message_id,
          title=excluded.title, artist=excluded.artist,
          mood=CASE WHEN excluded.mood!='' THEN excluded.mood ELSE tracks.mood END,
          attribution=CASE WHEN excluded.attribution!='' THEN excluded.attribution ELSE tracks.attribution END""",
                        (key, file_id, title[:200], artist[:200], duration, mood,
                         message_id, attribution, int(time.time())))
        self.db.commit()

    def search(self, query, limit=8):
        # instr is literal: user input is never a SQL expression or LIKE wildcard.
        rows = self.db.execute("SELECT * FROM tracks ORDER BY added DESC").fetchall()
        needle = query.casefold()
        return [r for r in rows if needle in (r['artist'] + ' ' + r['title']).casefold()][:limit]

    def mix(self, mood="all"):
        if mood == "all":
            from .discovery import identity
            rows = self.db.execute("SELECT * FROM tracks ORDER BY RANDOM()").fetchall()
            seen, result = set(), []
            for row in rows:
                key = identity(row['artist'], row['title'])
                if key not in seen:
                    seen.add(key)
                    result.append(row)
                if len(result) >= 10:
                    break
            return result
        return self.db.execute("SELECT * FROM tracks WHERE mood=? ORDER BY RANDOM() LIMIT 10", (mood,)).fetchall()

    def all_tracks(self):
        return self.db.execute("SELECT * FROM tracks ORDER BY added DESC").fetchall()

    def forgotten(self,limit=10):
        from .discovery import identity
        rows=self.db.execute('''SELECT t.* FROM tracks t LEFT JOIN library_delivery h ON h.track_key=t.key
            ORDER BY COALESCE(h.last_sent,0),t.added,t.key''').fetchall()
        used,result=set(),[]
        for row in rows:
            key=identity(row['artist'],row['title'])
            if key not in used:
                used.add(key);result.append(row)
            if len(result)>=limit: break
        return result

    def note_delivery(self,keys):
        for key in keys:
            self.db.execute('INSERT OR REPLACE INTO library_delivery VALUES (?,?)',(key,time.time_ns()))
        self.db.commit()

    def favorite(self, message_id, enabled=True):
        if enabled:
            self.db.execute('INSERT OR IGNORE INTO favorites VALUES (?)', (message_id,))
        else:
            self.db.execute('DELETE FROM favorites WHERE channel_message_id=?', (message_id,))
        self.db.commit()

    def favorites(self):
        return self.db.execute('SELECT t.* FROM tracks t JOIN favorites f USING(channel_message_id) GROUP BY t.channel_message_id ORDER BY t.added DESC').fetchall()

    def cache_media(self, source_key, file_id, title, artist, duration):
        self.db.execute("INSERT OR REPLACE INTO media_files VALUES (?,?,?,?,?,?)",
                        (source_key, file_id, title, artist, duration, int(time.time())))
        self.db.commit()

    def media_file(self, source_key):
        return self.db.execute("SELECT * FROM media_files WHERE source_key=?", (source_key,)).fetchone()

    def remember_recommendation(self, candidate, audio):
        from .discovery import identity, clean_title
        self.db.execute('INSERT OR REPLACE INTO recommendation_history VALUES (?,?,?,?)', (
            candidate.source+':'+candidate.id, identity(candidate.artist,candidate.title),
            identity('',clean_title(candidate.title,candidate.artist)),int(time.time())))
        # Also retain the delivered metadata if the provider uses a different label.
        self.db.execute('INSERT OR REPLACE INTO recommendation_history VALUES (?,?,?,?)', (
            'telegram:'+audio.file_id, identity(audio.performer or candidate.artist,audio.title or candidate.title),
            identity('',clean_title(audio.title or candidate.title,audio.performer or candidate.artist)),int(time.time())))
        self.db.commit()

    def cached(self, key):
        import json
        row = self.db.execute("SELECT payload FROM music_cache WHERE key=? AND expires>?", (key, int(time.time()))).fetchone()
        return json.loads(row[0]) if row else None

    def cache(self, key, payload, seconds=86400):
        import json
        self.db.execute("INSERT OR REPLACE INTO music_cache VALUES (?,?,?)",
                        (key, json.dumps(payload), int(time.time()) + seconds))
        self.db.commit()

    def count(self):
        return self.db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]

    def tag(self, key, mood):
        if mood not in MOODS:
            return False
        cur = self.db.execute("UPDATE tracks SET mood=? WHERE key=?", (mood, key))
        self.db.commit()
        return cur.rowcount == 1

    def uncertain(self, owner):
        return self.db.execute("SELECT * FROM drafts WHERE owner=? AND state='uncertain' LIMIT 10", (owner,)).fetchall()

    def resolve(self, ident, owner, posted):
        row = self.db.execute("SELECT * FROM drafts WHERE id=? AND owner=? AND state='uncertain'",
                              (ident, owner)).fetchone()
        if not row:
            return False
        if posted:
            self.record(row['key'], row['file_id'], row['title'], row['artist'],
                        row['duration'], None, row['mood'], row['attribution'])
        self.db.execute("UPDATE drafts SET state=?, expires=? WHERE id=?",
                        ('published' if posted else 'pending', int(time.time()) + 86400, ident))
        if posted:
            self.db.execute('DELETE FROM outbox WHERE draft_id=? AND owner=?',(ident,owner))
        self.db.commit()
        if not posted:
            self.requeue_rejected(ident, owner)
        return True
