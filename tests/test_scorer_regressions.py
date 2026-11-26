"""Scorer regression checks; no production database access."""
import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from dart_engine import Match, Rules, Visit, possible_checkout_darts, possible_bullfinish_darts, scoring_integer
from stingrays_v2 import api


class ScoringRegression(unittest.TestCase):
    def test_valid_and_invalid_scores(self):
        for value in (179, 178, 176, 175, 173, 169, True, 60.5):
            g=Match(Rules(), ('A','B'))
            with self.assertRaises(ValueError):g.submit(0,value)
        for value in (0, 60, 100, 133, 171, 180):
            g=Match(Rules(), ('A','B'));g.submit(0,value)
        for value in (True, 1.5, None, '1.5'):
            with self.assertRaises(ValueError):scoring_integer(value)

    def test_bull_routes_and_last_score(self):
        self.assertIn(3,possible_bullfinish_darts(170))
        self.assertEqual(possible_bullfinish_darts(50),[1,2,3])
        self.assertEqual(possible_checkout_darts(40),[1,2,3])
        self.assertEqual(possible_checkout_darts(159),[])
        g=Match(Rules(start_score=170,max_legs=1),('A','B'))
        v=g.submit(0,170,darts=3,checkout=True,bullfinish=True)
        self.assertTrue(v.bullfinish);self.assertEqual(g.remaining[0],0)
        g=Match(Rules(start_score=50,max_legs=1),('A','B'))
        self.assertTrue(g.submit(0,50,darts=1,checkout=True).bullfinish)
        g=Match(Rules(start_score=100,max_legs=1),('A','B'))
        with self.assertRaises(ValueError):g.submit(0,100,darts=1,checkout=True)
        g=Match(Rules(start_score=61,max_legs=1,double_out=False),('A','B'))
        with self.assertRaises(ValueError):g.submit(0,61,darts=1,checkout=True)

    def test_all_checkout_routes(self):
        # Independent brute force enumeration with explicit missed darts.
        values={0,25,50}|{i*k for i in range(1,21) for k in (1,2,3)}
        doubles={50}|{2*i for i in range(1,21)}
        expected=[doubles,{a+b for a in values for b in doubles},
                  {a+b+c for a in values for b in values for c in doubles}]
        for rest in range(1,181):
            self.assertEqual(possible_checkout_darts(rest),[i+1 for i,s in enumerate(expected) if rest in s])

    def test_replay_set_boundary_and_second_starter(self):
        rules=Rules(start_score=40,mode='sets',best_of_sets=3,best_of_legs_per_set=3)
        g=Match(rules,('A','B'));g.current=g.first_throw=1
        g.submit(1,40,darts=1,checkout=True)
        g.submit(0,0);g.submit(1,40,darts=1,checkout=True)
        self.assertEqual(g.sets,[0,1]);self.assertEqual(g.first_throw,1)
        g.submit(1,20);g.submit(0,20)
        for n in range(len(g.visits)+1):
            previous=Match.replay(rules,g.names,g.visits[:n],1)
            if n==0:self.assertEqual(previous.current,1)
            if n==2:self.assertEqual(previous.sets,[0,0])
            if n==3:self.assertEqual(previous.sets,[0,1])
        self.assertEqual(api.pack_game(Match.replay(rules,g.names,g.visits,1)),api.pack_game(g))

    def test_exclusive_bands_and_bust(self):
        g=Match(Rules(start_score=501),('A','B'))
        for score in (100,133,180,180):
            g.submit(0,score);g.submit(1,0)
        s=g.summary()['players'][0]
        self.assertEqual(s['scoring_bands']['100'],2)
        self.assertEqual(s['scoring_bands']['60'],0)
        self.assertEqual(s['scoring_bands']['171'],1)
        self.assertEqual(s['scoring_bands']['180'],1)
        self.assertEqual(s['visits_133_plus'],1)
        self.assertEqual(s['average'],103.25)


class UndoDB:
    """Protocol double for undo handler: tracks stored throws and revision snapshots."""
    def __init__(self):
        self.mid=uuid4();self.account={'id':uuid4(),'role':'admin','player_id':None}
        self.lock=asyncio.Lock();self.revisions=[];self.throws=[];self.cleared=[]
        self.rules=Rules(start_score=40,mode='sets',best_of_sets=3,best_of_legs_per_set=3)
        self.g=Match(self.rules,('A','B'));self.g.current=self.g.first_throw=1
        self.m={'id':self.mid,'status':'running','player1_id':uuid4(),'player2_id':uuid4(),
                'state':api.pack_game(self.g),'state_version':0}
    def acquire(self):return self
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass
    @asynccontextmanager
    async def transaction(self):
        async with self.lock:yield
    def add_throw(self,points,**kwargs):
        previous=api.pack_game(self.g);v=self.g.submit(self.g.current,points,**kwargs)
        current=api.pack_game(self.g);self.revisions.append(('throw',previous,current))
        self.throws.append((uuid4(),v.leg_index+1,self.m['player1_id'] if v.player==0 else self.m['player2_id'],sum(1 for old in self.g.visits if old.leg_index==v.leg_index and old.player==v.player)))
        self.m.update(state=current,state_version=self.m['state_version']+1)
    async def fetchrow(self,sql,*args):
        if 'FROM stingrays_app.matches ' in sql:return dict(self.m)
        if 'FROM stingrays_app.match_claims' in sql:return {'account_id':self.account['id'],'token_hash':api.token_digest(''),'lease_until':datetime.now(timezone.utc)+timedelta(minutes=45)}
        if 'FROM stingrays_app.match_revisions' in sql:
            assert 'new_state=$2::jsonb' in sql
            for action,previous,current in reversed(self.revisions):
                if action=='throw' and current==json.loads(args[1]):return {'previous_state':previous,'new_state':current}
            return None
        raise AssertionError(sql)
    async def fetchval(self,sql,*args):
        return next((tid for tid,leg,pid,no in reversed(self.throws) if leg==args[1] and pid==args[2] and no==args[3]),None)
    async def execute(self,sql,*args):
        if 'DELETE FROM stingrays_app.throws' in sql:self.throws=[v for v in self.throws if v[0]!=args[0]]
        elif 'UPDATE stingrays_app.match_legs' in sql:self.cleared.append(args[1])
        elif 'UPDATE stingrays_app.matches SET state=' in sql:
            self.m['state']=json.loads(args[1]);self.m['state_version']+=1
            state=self.m['state'];self.g=Match.replay(self.rules,('A','B'),[Visit(**v) for v in state['visits']],1)
        elif 'INSERT INTO stingrays_app.match_revisions' in sql:self.revisions.append(('undo',json.loads(args[2]),json.loads(args[3])))
        elif 'UPDATE stingrays_app.match_claims' in sql:pass
        else:raise AssertionError(sql)


class UndoRegression(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db=UndoDB();self.p=patch.object(api,'actor',return_value=self.db.account);self.p.start()
        app=web.Application();app['stingrays_pool']=self.db
        app.router.add_post('/matches/{mid}/undo',api.undo_visit)
        self.client=TestClient(TestServer(app));await self.client.start_server()
    async def asyncTearDown(self):
        await self.client.close();self.p.stop()
    async def undo(self,version=None):
        return await self.client.post(f'/matches/{self.db.mid}/undo',json={'version':self.db.m['state_version'] if version is None else version})
    async def test_five_undos_and_replacement(self):
        d=self.db;d.add_throw(40,darts=1,checkout=True);d.add_throw(0);d.add_throw(40,darts=1,checkout=True);d.add_throw(20);d.add_throw(20)
        states=[r[1] for r in d.revisions]
        for expected in reversed(states):
            r=await self.undo();self.assertEqual(r.status,200,await r.text());self.assertEqual((await r.json())['state'],expected)
        self.assertEqual(len(d.throws),0);self.assertEqual(d.cleared,[2,1]);self.assertEqual((await self.undo()).status,409)
        d.add_throw(10);d.add_throw(20);self.assertEqual((await self.undo()).status,200)
        d.add_throw(30);self.assertEqual((await self.undo()).status,200);self.assertEqual((await self.undo()).status,200)
        self.assertEqual(len(d.throws),0)
    async def test_parallel_undo_and_final_guard(self):
        self.db.add_throw(20);version=self.db.m['state_version']
        responses=await asyncio.gather(self.undo(version),self.undo(version))
        self.assertEqual(sorted(r.status for r in responses),[200,409])
        self.db.m['status']='finished';self.assertEqual((await self.undo()).status,409)


if __name__=='__main__':unittest.main()
