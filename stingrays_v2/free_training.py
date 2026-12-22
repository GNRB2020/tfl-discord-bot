"""Free X01 training matches. Not linked to any competition or its standings."""
from __future__ import annotations
import json
from datetime import datetime, timezone
from aiohttp import web
from dart_engine import Match, Rules, Visit, possible_checkout_darts, scoring_integer, scoring_boolean
from .rules import mode_rules
from .api import actor, body, pool, uid, as_json, response, pack_game


def unpack(row):
    state=as_json(row['state']);rules=as_json(row['rules'])
    g=Match(Rules(**{**rules,**state.get('rules',{})}), (row['player1'],row['player2']))
    for key in ('remaining','legs','sets','current','first_throw','leg_number','done'):
        if key in state:setattr(g,key,state[key])
    g.visits=[Visit(**v) for v in state.get('visits',[])]
    return g


async def create(req):
    a=await actor(req);d=await body(req)
    own=a['player_id']
    if own is None:raise web.HTTPForbidden(text='Bitte ein Spielerprofil mit deinem Konto verknüpfen')
    other=uid(d.get('other_id'))
    if own==other:raise web.HTTPBadRequest(text='Zwei verschiedene Spieler erforderlich')
    requested=d.get('rules') or {}
    if not isinstance(requested,dict):raise web.HTTPBadRequest(text='Ungültige Regeln')
    try:
        configured=mode_rules('training_tournament','groups',overrides=requested)
        Rules(**configured)
    except (ValueError,TypeError,KeyError) as exc:raise web.HTTPBadRequest(text=str(exc))
    async with pool(req).acquire() as db:
      async with db.transaction():
        for pid in sorted((own,other)):
            if not await db.fetchval('SELECT is_active FROM stingrays_app.players WHERE id=$1 FOR SHARE',pid):
                raise web.HTTPBadRequest(text='Spielerprofil nicht vorhanden oder inaktiv')
        record=await db.fetchrow('''INSERT INTO stingrays_app.free_x01_matches
            (created_by,player1_id,player2_id,rules) VALUES($1,$2,$3,$4::jsonb) RETURNING id''',a['id'],own,other,json.dumps(configured))
    return response({'id':record['id']},201)


async def get_row(db,mid,lock=False):
    row=await db.fetchrow('''SELECT m.*,p1.display_name AS player1,p2.display_name AS player2,
      EXISTS(SELECT 1 FROM stingrays_app.player_preferences a1 WHERE a1.player_id=m.player1_id AND a1.avatar IS NOT NULL) AS has_avatar1,
      EXISTS(SELECT 1 FROM stingrays_app.player_preferences a2 WHERE a2.player_id=m.player2_id AND a2.avatar IS NOT NULL) AS has_avatar2
      FROM stingrays_app.free_x01_matches m JOIN stingrays_app.players p1 ON p1.id=m.player1_id
      JOIN stingrays_app.players p2 ON p2.id=m.player2_id WHERE m.id=$1'''+(' FOR UPDATE OF m' if lock else ''),mid)
    if not row:raise web.HTTPNotFound(text='Training nicht gefunden')
    return row


def access(a,row):
    if a['role'] not in ('admin','tournament') and a['id']!=row['created_by']:
        raise web.HTTPForbidden(text='Nur das eigene freie Training bedienen')


async def detail(req):
    a=await actor(req);mid=uid(req.match_info['mid'])
    async with pool(req).acquire() as db:row=await get_row(db,mid)
    if row['status']!='finished' or a['player_id'] not in (row['player1_id'],row['player2_id']):access(a,row)
    r=dict(row)
    r['can_score']=row['status'] in ('open','running')
    if row['status']=='finished':r['summary']=unpack(row).summary()
    return response(r)


async def start(req):
    a=await actor(req);d=await body(req);mid=uid(req.match_info['mid'])
    async with pool(req).acquire() as db:
      async with db.transaction():
        r=await get_row(db,mid,True);access(a,r)
        if r['status'] not in ('open','running'):raise web.HTTPConflict(text='Training bereits beendet oder abgebrochen')
        g=unpack(r)
        if not as_json(r['state']):
            try:starter=scoring_integer(d.get('starter',0),'Startspieler')
            except (ValueError,TypeError,OverflowError) as exc:raise web.HTTPBadRequest(text=str(exc))
            if starter not in (0,1):raise web.HTTPBadRequest(text='Startspieler ungültig')
            g.current=g.first_throw=starter
        state=pack_game(g)
        await db.execute('''UPDATE stingrays_app.free_x01_matches SET status='running',state=$2::jsonb
           WHERE id=$1''',mid,json.dumps(state))
    return response({'state':state,'version':r['state_version']})


async def throw(req):
    a=await actor(req);d=await body(req);mid=uid(req.match_info['mid'])
    async with pool(req).acquire() as db:
      async with db.transaction():
        r=await get_row(db,mid,True);access(a,r)
        if r['status']!='running':raise web.HTTPConflict(text='Training nicht gestartet')
        try:version=scoring_integer(d.get('version',-1),'Spielstandversion')
        except (ValueError,TypeError,OverflowError) as exc:raise web.HTTPBadRequest(text=str(exc))
        if version!=r['state_version']:raise web.HTTPConflict(text='Spielstand verändert – bitte neu laden')
        g=unpack(r)
        try:g.submit(g.current,scoring_integer(d['points'],'Score'),
                     darts=scoring_integer(d.get('darts',3),'Darts'),
                     checkout=scoring_boolean(d.get('checkout',False),'Checkout'),
                     bullfinish=scoring_boolean(d.get('bullfinish',False),'Bullfinish'),
                     checkout_attempts=scoring_integer(d.get('checkout_attempts',0),'Doppelversuche'))
        except (KeyError,ValueError,TypeError,OverflowError) as exc:raise web.HTTPBadRequest(text=str(exc))
        state=pack_game(g)
        await db.execute('''UPDATE stingrays_app.free_x01_matches SET state=$2::jsonb,state_version=state_version+1,
           status=$3,finished_at=CASE WHEN $4 THEN now() ELSE finished_at END WHERE id=$1''',
           mid,json.dumps(state),'finished' if g.done else 'running',g.done)
    return response({'state':state,'version':r['state_version']+1,'summary':g.summary() if g.done else None})


async def undo(req):
    a=await actor(req);d=await body(req);mid=uid(req.match_info['mid'])
    async with pool(req).acquire() as db:
      async with db.transaction():
        r=await get_row(db,mid,True);access(a,r)
        if r['status']!='running':raise web.HTTPConflict(text='Nur laufende Trainings korrigieren')
        try:version=scoring_integer(d.get('version',-1),'Spielstandversion')
        except (ValueError,TypeError,OverflowError) as exc:raise web.HTTPBadRequest(text=str(exc))
        if version!=r['state_version']:raise web.HTTPConflict(text='Spielstand verändert')
        state=as_json(r['state'])
        if not state.get('visits'):raise web.HTTPConflict(text='Keine Aufnahme vorhanden')
        # Replay all visits except the last to restore legs, sets, starter, and darts accurately.
        original_starter=int(state['visits'][0]['player'])
        all_visits=[Visit(**v) for v in state['visits'][:-1]]
        try:
            g=Match.replay(Rules(**{**as_json(r['rules']),**state.get('rules',{})}),
                           tuple(state.get('names') or (r['player1'],r['player2'])),
                           all_visits,original_starter)
        except (ValueError,TypeError,KeyError) as exc:raise web.HTTPConflict(text=str(exc))
        new_state=pack_game(g)
        await db.execute('UPDATE stingrays_app.free_x01_matches SET state=$2::jsonb,state_version=state_version+1 WHERE id=$1',mid,json.dumps(new_state))
    return response({'state':new_state,'version':r['state_version']+1})



async def abort(req):
    """Stop a free training match without turning partial legs into statistics."""
    a=await actor(req);d=await body(req);mid=uid(req.match_info['mid'])
    if d.get('confirm')!='ABBRECHEN':raise web.HTTPBadRequest(text='Abbruch bestätigen')
    async with pool(req).acquire() as db:
      async with db.transaction():
        match=await get_row(db,mid,True);access(a,match)
        if match['status'] not in ('running','open'):
            raise web.HTTPConflict(text='Nur offene oder laufende Trainings können abgebrochen werden')
        await db.execute("UPDATE stingrays_app.free_x01_matches SET status='cancelled', state_version=state_version+1,finished_at=NULL WHERE id=$1",mid)
    return response({'ok':True,'status':'cancelled'})


async def list_matches(req):
    """Own unfinished games and pageable completed games involving the caller."""
    a=await actor(req)
    try:offset=int(req.query.get('offset','0'))
    except (ValueError,TypeError):raise web.HTTPBadRequest(text='Ungültige Seite')
    if not 0<=offset<=100000:raise web.HTTPBadRequest(text='Ungültige Seite')
    async with pool(req).acquire() as db:
        rows=await db.fetch("""WITH chosen AS (
           SELECT id FROM stingrays_app.free_x01_matches
            WHERE created_by=$1 AND status IN ('open','running')
           UNION ALL
           (SELECT id FROM stingrays_app.free_x01_matches
            WHERE status='finished' AND (created_by=$1 OR player1_id=$2 OR player2_id=$2)
            ORDER BY COALESCE(finished_at,created_at) DESC,id DESC LIMIT 51 OFFSET $3))
            SELECT m.id,m.status,m.created_at,m.finished_at,m.player1_id,m.player2_id,
            m.state->'remaining' AS remaining,m.state->'legs' AS legs,m.state->'sets' AS sets,
            p1.display_name AS player1,p2.display_name AS player2
            FROM chosen x JOIN stingrays_app.free_x01_matches m ON m.id=x.id
            JOIN stingrays_app.players p1 ON p1.id=m.player1_id
            JOIN stingrays_app.players p2 ON p2.id=m.player2_id
            ORDER BY CASE WHEN m.status IN ('running','open') THEN 0 ELSE 1 END,
                     COALESCE(m.finished_at,m.created_at) DESC,m.id DESC""",a['id'],a['player_id'],offset)
    opened=[];finished=[]
    for m in rows:
        row=dict(m)
        for key in ('remaining','legs','sets'):
            value=row[key];row[key]=json.loads(value) if isinstance(value,str) else value
        (finished if row['status']=='finished' else opened).append(row)
    return response({'open':opened,'finished':finished[:50],'more':len(finished)>50,'next_offset':offset+50})


def register(app):
    app.router.add_get('/dart/v2/api/free-x01',list_matches)
    app.router.add_post('/dart/v2/api/free-x01',create)
    app.router.add_get('/dart/v2/api/free-x01/{mid}',detail)
    app.router.add_post('/dart/v2/api/free-x01/{mid}/start',start)
    app.router.add_post('/dart/v2/api/free-x01/{mid}/throw',throw)
    app.router.add_post('/dart/v2/api/free-x01/{mid}/undo',undo)
    app.router.add_post('/dart/v2/api/free-x01/{mid}/abort',abort)
