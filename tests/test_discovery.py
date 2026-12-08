import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock

from pandora.discovery import Discovery, clean_title, identity
from pandora.import_channel import import_history
from pandora.media import Candidate
from pandora.store import Store


class ChannelLibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=Store(Path(self.tmp.name)/'db.sqlite')

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_import_uses_only_audio_from_the_configured_channel_and_is_idempotent(self):
        data={'id':12345,'messages':[{'id':1,'media_type':'audio_file','performer':'Artist','title':'Song','duration_seconds':60},
                                    {'id':2,'type':'message','text':'Private non-music text'}]}
        self.assertEqual(import_history(self.store,data,-10012345),1)
        import_history(self.store,data,-10012345)
        self.assertEqual(self.store.count(),1)
        self.assertEqual(self.store.all_tracks()[0]['channel_message_id'],1)
        with self.assertRaises(ValueError):
            import_history(self.store,data,-10099999)

    def test_mix_works_without_mood_tags_and_deduplicates_song_versions_with_site_labels(self):
        for index in range(15):
            self.store.record(str(index),'file','Song '+str(index),'Artist',60,index)
        self.store.record('duplicate','file','Song 1 (Sefon.Pro)','Artist',60,99)
        rows=self.store.mix()
        self.assertEqual(len(rows),10)
        self.assertEqual(len({identity(r['artist'],r['title']) for r in rows}),10)

    def test_website_and_video_labels_are_not_part_of_song_identity(self):
        self.assertEqual(clean_title('NF - CLOUDS (Sefon.Pro)','NF'),'CLOUDS')
        self.assertEqual(identity('No Doubt',"No Doubt - Don't Speak (Official 4K Music Video)"),
                         identity('No Doubt',"Don't Speak"))


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=Store(Path(self.tmp.name)/'db.sqlite')
        self.store.record('seed','file','Seed','Artist',60,1)

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    async def test_recommendations_exclude_existing_tracks_and_limit_artist_repetition(self):
        discovery=Discovery(self.store)
        songs=[Candidate('youtube',str(i),'Song '+str(i),'New Artist',60,'') for i in range(6)]
        songs.insert(0,Candidate('youtube','seed','Seed','Artist',60,''))
        discovery.related=AsyncMock(return_value=songs)
        result=await discovery.suggestions(self.store.all_tracks()[0])
        self.assertEqual(len(result),2)
        self.assertTrue(all(song.title!='Seed' for song in result))

    async def test_vibe_mix_uses_radio_affinity_without_manual_tags(self):
        self.store.record('near','file','Near','Related Artist',90,2)
        self.store.record('far','file','Far','Unrelated',90,3)
        discovery=Discovery(self.store)
        discovery.related=AsyncMock(return_value=[Candidate('youtube','x','Another','Related Artist',60,'')])
        seed=next(r for r in self.store.all_tracks() if r['key']=='seed')
        result=await discovery.vibe_mix(seed)
        self.assertIn('near',{r['key'] for r in result})
        self.assertNotIn('far',{r['key'] for r in result})

    async def test_delivered_recommendations_stay_excluded_after_restart_and_different_video_id(self):
        songs=[Candidate('youtube',str(i),'Song '+str(i),'Artist '+str(i),60,'') for i in range(15)]
        seed={'artist':'Artist','title':'Seed'}
        first=Discovery(self.store);first.related=AsyncMock(return_value=songs)
        shown=await first.suggestions(seed,limit=5)
        for track in shown:
            self.store.remember_recommendation(track,SimpleNamespace(file_id='tg-'+track.id,title=track.title,performer=track.artist))
        path=Path(self.tmp.name)/'db.sqlite'
        self.store.close();self.store=Store(path)
        next_discovery=Discovery(self.store)
        alternate=Candidate('youtube','another-id','Song 0 (Official Video)','Artist 0',60,'')
        next_discovery.related=AsyncMock(return_value=[alternate]+songs)
        following=await next_discovery.suggestions(seed,limit=5)
        self.assertEqual([t.id for t in following],[str(i) for i in range(5,10)])
        self.assertEqual(len(self.store.db.execute('SELECT * FROM recommendation_history').fetchall()),10)

    async def test_exhausted_radio_expands_through_related_songs_without_repeating_seen(self):
        seen=Candidate('youtube','seen','Old Song','Neighbor',60,'')
        self.store.remember_recommendation(seen,SimpleNamespace(file_id='old-tg',title=seen.title,performer=seen.artist))
        fresh=[Candidate('youtube',str(i),'Fresh '+str(i),'New '+str(i),60,'') for i in range(5)]
        discovery=Discovery(self.store)
        discovery.related=AsyncMock(side_effect=[[seen],fresh])
        result=await discovery.suggestions({'artist':'Artist','title':'Seed'},limit=5)
        self.assertEqual(result,fresh)
        self.assertEqual(discovery.related.call_args_list[1].args[0],{'artist':'Neighbor','title':'Old Song'})

    async def test_previous_release_previews_are_excluded_without_history_backfill(self):
        old=Candidate('youtube','cached','Already Heard','Other Artist',60,'')
        self.store.cache_media('youtube:cached','file-old',old.title,old.artist,60)
        discovery=Discovery(self.store);discovery.related=AsyncMock(return_value=[old])
        self.assertEqual(await discovery.suggestions({'artist':'Artist','title':'Seed'}),[])

    async def test_feedback_is_replaceable_and_changes_artist_order_without_repeating_votes(self):
        message=SimpleNamespace(message_id=1,audio=SimpleNamespace(title='Feedback Song',performer='Liked'))
        batch=self.store.save_batch({'artist':'Artist','title':'Seed'},[message])
        self.store.rate_batch(batch,1);self.store.rate_batch(batch,1)
        self.assertEqual(self.store.taste()['liked'],1)
        songs=[Candidate('youtube','a','New A','Other',60,''),Candidate('youtube','b','New B','Liked',60,'')]
        d=Discovery(self.store);d.related=AsyncMock(return_value=songs)
        self.assertEqual((await d.suggestions({'artist':'Artist','title':'Seed'},limit=1))[0].artist,'Liked')
        self.store.rate_batch(batch,-1)
        self.assertEqual((await d.suggestions({'artist':'Artist','title':'Seed'},limit=1))[0].artist,'Other')

    async def test_blended_neighborhood_uses_all_seeds_and_prefers_shared_songs(self):
        shared=Candidate('youtube','shared','Shared','Both',60,'')
        a=Candidate('youtube','a','One','A',60,'');b=Candidate('youtube','b','Two','B',60,'')
        d=Discovery(self.store)
        self.store.cache('radio-v2:'+identity('A','Base'),{'tracks':[{'videoId':'abcdefghijk','title':'Shared','artists':[{'name':'Both'}],'length':60}]},21600)
        self.store.cache('radio-v2:'+identity('B','Base'),{'tracks':[{'videoId':'abcdefghijk','title':'Shared','artists':[{'name':'Both'}],'length':60}]},21600)
        rows=await d.related({'artist':'Combined','title':'Both','seeds':[{'artist':'A','title':'Base'},{'artist':'B','title':'Base'}]})
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0].title,'Shared')

    async def test_seed_basket_deduplicates_and_has_a_five_song_limit(self):
        self.assertEqual(self.store.add_seed({'artist':'A','title':'Base'}),'added')
        self.assertEqual(self.store.add_seed({'artist':'a','title':'Base (Official Video)'}),'duplicate')
        for i in range(4): self.store.add_seed({'artist':'A','title':str(i)})
        self.assertEqual(self.store.add_seed({'artist':'B','title':'Sixth'}),'full')

    async def test_forgotten_rotates_after_delivery_and_does_not_pretend_to_track_listening(self):
        for i in range(15): self.store.record('old-'+str(i),'file','Old '+str(i),'Artist',60,100+i)
        first=self.store.forgotten(5)
        self.store.note_delivery([r['key'] for r in first])
        following=self.store.forgotten(5)
        self.assertFalse({r['key'] for r in first}&{r['key'] for r in following})
