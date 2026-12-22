"""December V2 regressions: no production database access required."""
import json
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from aiohttp import web
from stingrays_v2 import api, free_training
from stingrays_v2 import ladder_merge


class MockPool:
    def __init__(self, db):
        self.db=db
    @asynccontextmanager
    async def acquire(self):
        yield self.db


class DB:
    def __init__(self, member, other, kind='ladder', status='open'):
        self.cid=uuid4(); self.mid=uuid4(); self.account=uuid4()
        self.member=member; self.other=other
        self.kind=kind; self.status=status
        self.writes=[]
    @asynccontextmanager
    async def transaction(self):
        yield
    async def execute(self, query, *args):
        self.writes.append((query,args))
    async def fetchrow(self, query, *args):
        if '.competitions' in query:return {'kind':self.kind,'title':'Ladder'}
        return {'id':self.mid,'competition_id':self.cid,'player1_id':self.member,'player2_id':self.other,
                'status':self.status,'state':{}}
    async def fetchval(self, query, *args):
        return self.kind
    async def fetch(self, query, *args):
        if '.entries' in query:return [{'id':self.member,'display_name':'Korsar'},{'id':self.other,'display_name':'Gegner'}]
        one={'player1_id':self.member,'player2_id':self.other,'legs1':3,'legs2':0,
             'sets1':0,'sets2':0,'source':'scorer','state':{'visits':[
                 {'player':0,'score':180,'darts':3,'leg_index':0},
                 {'player':1,'score':60,'darts':3,'leg_index':0},
                 {'player':0,'score':100,'darts':3,'leg_index':0,'checkout':True}]}}
        return [one for _ in range(44)]


class UpdateTests(unittest.IsolatedAsyncioTestCase):
    async def test_ladder_statistics_44_matches(self):
        db=DB(uuid4(),uuid4())
        request=SimpleNamespace(match_info={'cid':str(db.cid)})
        with patch.object(api,'actor',new=AsyncMock(return_value={})),patch.object(api,'pool',return_value=MockPool(db)):
            response=await api.tournament_statistics(request)
        rows=json.loads(response.text)['players']
        self.assertEqual(rows[0]['games'],44)
        self.assertEqual(rows[0]['180'],44)
        self.assertEqual(rows[0]['highfinish_details'],[100]*44)
        self.assertEqual(rows[0]['scored_games'],44)
        self.assertEqual(rows[0]['average'],140)
        self.assertEqual(rows[1]['average'],60)

    async def _abort(self, db, player, role='member'):
        req=SimpleNamespace(match_info={'mid':str(db.mid)})
        with patch.object(api,'actor',new=AsyncMock(return_value={'id':db.account,'role':role,'player_id':player})),\
             patch.object(api,'body',new=AsyncMock(return_value={'mode':'cancel','confirm':'ABBRECHEN'})),\
             patch.object(api,'pool',return_value=MockPool(db)):
            return await api.abort_match(req)

    async def test_member_can_cancel_own_open_ladder(self):
        db=DB(uuid4(),uuid4())
        result=await self._abort(db,db.member)
        self.assertEqual(json.loads(result.text)['status'],'cancelled')
        self.assertTrue(any("UPDATE stingrays_app.matches" in q and a[1]=='cancelled' for q,a in db.writes))
        self.assertFalse(any('ladder_ratings' in q or 'ladder_events' in q for q,_ in db.writes))

    async def test_cannot_cancel_other_players_or_finished_or_league(self):
        db=DB(uuid4(),uuid4())
        with self.assertRaises(web.HTTPForbidden):await self._abort(db,uuid4())
        self.assertFalse(db.writes)
        db.kind='league'
        with self.assertRaises(web.HTTPForbidden):await self._abort(db,db.member)
        self.assertFalse(db.writes)
        db.kind='ladder';db.status='finished'
        with self.assertRaises(web.HTTPConflict):await self._abort(db,db.member)
        self.assertFalse(db.writes)

    async def test_free_completed_opponent_can_read_report(self):
        db=DB(uuid4(),uuid4())
        db.status='finished'
        rules={'start_score':501,'double_out':True,'mode':'legs','max_legs':5,'allow_draw':False,'best_of_sets':3,'best_of_legs_per_set':3}
        row={'id':db.mid,'created_by':db.account,'player1_id':db.member,'player2_id':db.other,
             'state':{},'rules':rules,'status':'finished','player1':'Jens','player2':'Gegner'}
        with patch.object(free_training,'actor',new=AsyncMock(return_value={'id':uuid4(),'player_id':db.other,'role':'member'})),\
             patch.object(free_training,'pool',return_value=MockPool(db)),\
             patch.object(free_training,'get_row',new=AsyncMock(return_value=row)):
            result=await free_training.detail(SimpleNamespace(match_info={'mid':str(db.mid)}))
        self.assertFalse(json.loads(result.text)['can_score'])

    async def test_free_resume_listing_and_pagination(self):
        db=DB(uuid4(),uuid4())
        game={'id':db.mid,'status':'running','remaining':'[301, 241]','legs':'[1, 0]','sets':'[0, 0]',
              'player1_id':db.member,'player2_id':db.other,'player1':'Jens','player2':'Gegner'}
        db.fetch=AsyncMock(return_value=[game]+[{**game,'status':'finished','id':uuid4()} for _ in range(51)])
        with patch.object(free_training,'actor',new=AsyncMock(return_value={'id':db.account,'player_id':db.member})),\
             patch.object(free_training,'pool',return_value=MockPool(db)):
            result=json.loads((await free_training.list_matches(SimpleNamespace(query={}))).text)
        self.assertEqual(result['open'][0]['remaining'],[301,241])
        self.assertEqual(len(result['finished']),50);self.assertTrue(result['more'])
        self.assertEqual(result['next_offset'],50)

    def test_merge_blocks_self_duel_duplicate_open_and_running(self):
        a,b,c=uuid4(),uuid4(),uuid4()
        def match(x,y,status='finished'):
            return {'player1_id':x,'player2_id':y,'status':status,'source':'scorer','legs1':3,'legs2':1}
        good=ladder_merge.validate_matches([match(a,c),match(b,c)],a,b)
        self.assertEqual(good,{'affected_matches':1,'replayed_matches':2,'blockers':[]})
        blocked=ladder_merge.validate_matches([match(a,b),match(a,c,'open'),match(b,c,'open'),match(c,b,'running')],a,b)
        self.assertEqual(len(blocked['blockers']),3)
        ignored=ladder_merge.validate_matches([match(a,b,'cancelled')],a,b)
        self.assertEqual(ignored['blockers'],[])

    async def test_merge_preview_and_replay_order(self):
        a,b,c=uuid4(),uuid4(),uuid4()
        db=DB(a,c); now=datetime.now(timezone.utc)
        entries=[{'player_id':pid,'entry_id':uuid4(),'status':'active','display_name':name,'has_login':pid==b,'is_active':True}
                 for pid,name in [(a,'Korsar'),(b,'Jens Wilkens'),(c,'Gegner')]]
        def match(x,y):
            return {'id':uuid4(),'competition_id':db.cid,'player1_id':x,'player2_id':y,
                    'status':'finished','source':'scorer','legs1':3,'legs2':1,'sets1':0,'sets2':0,
                    'state':{'names':['Korsar','Gegner']},'finished_at':now,'created_at':now,'winner_id':x}
        matches=[match(a,c),match(b,c)]
        async def fetch(query,*args):
            if 'e.id AS entry_id' in query:return entries
            if 'ORDER BY COALESCE(finished_at' in query:return matches
            return []
        db.fetch=fetch
        db.fetchval=AsyncMock(return_value=False)
        db.fetchrow=AsyncMock(return_value={'kind':'ladder','status':'active','rules':{}})
        req=SimpleNamespace(match_info={'cid':str(db.cid)})
        payload={'source':str(a),'target':str(b)}
        with patch.object(ladder_merge,'actor',new=AsyncMock(return_value={'id':db.account})),\
             patch.object(ladder_merge,'pool',return_value=MockPool(db)),\
             patch.object(ladder_merge,'body',new=AsyncMock(return_value=payload)),\
             patch.object(ladder_merge,'apply_elo',new=AsyncMock()) as replay:
            preview=json.loads((await ladder_merge.merge_ladder_profiles(req)).text)
            self.assertEqual(preview['replayed_matches'],2);self.assertEqual(db.writes,[])
            self.assertEqual(preview['blockers'],[])
            payload['confirm']='LADDER ZUSAMMENFÜHREN'
            result=json.loads((await ladder_merge.merge_ladder_profiles(req)).text)
            self.assertTrue(result['merged'])
            self.assertEqual([x.args[1]['id'] for x in replay.await_args_list],[m['id'] for m in matches])
            self.assertTrue(all(x.args[1]['player1_id']==b for x in replay.await_args_list))
            self.assertTrue(any("UPDATE stingrays_app.entries SET status='withdrawn'" in q for q,_ in db.writes))
            self.assertFalse(any('DELETE FROM stingrays_app.players' in q or 'UPDATE stingrays_app.accounts' in q for q,_ in db.writes))


if __name__=='__main__':unittest.main()
