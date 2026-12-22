"""Admin-only, single-season profile merge with chronological ELO replay.

No global player or account is deleted or reassigned. No self-match or duplicate
open match is silently discarded. All mutations and the audit record commit
together, or none do.
"""
from collections import Counter
import json
from aiohttp import web
from .api import SCHEMA, actor, body, pool, uid, as_json, response, apply_elo


def validate_matches(matches, source, target):
    """Provide deterministic blockers and counts before the operator confirms."""
    renamed, finished, open_pairs, errors = 0, 0, Counter(), []
    for m in matches:
        a, b = m['player1_id'], m['player2_id']
        if m['status'] == 'running':
            errors.append('Es läuft noch mindestens ein Ladder-Spiel. Bitte erst beenden oder absagen.')
        if m['status'] == 'cancelled':
            continue
        if source in (a, b):
            renamed += 1
        a = target if a == source else a
        b = target if b == source else b
        if a == b:
            errors.append('Die Profile haben eine Begegnung gegeneinander. Offene Begegnung zuerst absagen; gewertete Selbstduelle müssen gesondert bereinigt werden.')
        if m['status'] == 'open':
            open_pairs[frozenset((a,b))] += 1
        if m['status'] == 'finished':
            finished += 1
            if m['source'] != 'scorer' or m['legs1'] is None or m['legs2'] is None:
                errors.append('Ein abgeschlossenes Spiel hat keine gültige Scorer-Wertung. Bitte vor der ELO-Neuberechnung prüfen.')
    if any(n > 1 for n in open_pairs.values()):
        errors.append('Durch die Zusammenführung entstehen doppelte offene Paarungen. Bitte die überzähligen Begegnungen zunächst absagen.')
    return {'affected_matches': renamed, 'replayed_matches': finished,
            'blockers': list(dict.fromkeys(errors))}


async def merge_ladder_profiles(req):
    admin = await actor(req, 'admin')
    data = await body(req)
    cid = uid(req.match_info['cid'])
    source, target = uid(data.get('source')), uid(data.get('target'))
    if source == target:
        raise web.HTTPBadRequest(text='Zwei unterschiedliche Profile auswählen')
    execute = data.get('confirm') == 'LADDER ZUSAMMENFÜHREN'
    async with pool(req).acquire() as db:
      async with db.transaction():
        # A competition-row lock also serializes match creation with this operation.
        comp = await db.fetchrow(f"""SELECT id,kind,status,rules FROM {SCHEMA}.competitions
            WHERE id=$1 AND deleted_at IS NULL FOR UPDATE""", cid)
        if not comp or comp['kind'] != 'ladder':
            raise web.HTTPNotFound(text='Ladder fehlt')
        if comp['status'] != 'active' or as_json(comp['rules']).get('final_competition_id'):
            raise web.HTTPConflict(text='Nur aktive Ladder ohne erzeugtes Finale zusammenführen')
        # Match creation holds a shared lock on this competition. Lock this
        # ladder's existing rows before replay, never unrelated board matches.
        entries = await db.fetch(f"""SELECT e.id AS entry_id,e.player_id,e.status,p.display_name,p.is_active,
               EXISTS(SELECT 1 FROM {SCHEMA}.accounts a WHERE a.player_id=p.id AND a.is_enabled) AS has_login
            FROM {SCHEMA}.entries e JOIN {SCHEMA}.players p ON p.id=e.player_id
            WHERE e.competition_id=$1""", cid)
        by_id = {r['player_id']:r for r in entries}
        if source not in by_id or target not in by_id or by_id[source]['status']!='active':
            raise web.HTTPConflict(text='Beide Spieler müssen aktive Teilnehmer dieser Ladder sein')
        if not by_id[target]['is_active'] or by_id[target]['status']!='active':
            raise web.HTTPConflict(text='Das verbleibende Profil muss aktiv sein')
        matches = await db.fetch(f"""SELECT id,competition_id,player1_id,player2_id,status,source,
            legs1,legs2,sets1,sets2,state,created_at,finished_at,winner_id
            FROM {SCHEMA}.matches WHERE competition_id=$1
            ORDER BY COALESCE(finished_at,created_at),created_at,id"""+(" FOR UPDATE" if execute else ""),cid)
        result = validate_matches(matches,source,target)
        result.update(source=by_id[source]['display_name'], target=by_id[target]['display_name'],
                      source_login=by_id[source]['has_login'],target_login=by_id[target]['has_login'])
        if by_id[source]['has_login'] and not by_id[target]['has_login']:
            result['blockers'].append('Das Quellprofil hat ein Login, das Zielprofil nicht. Bitte das Profil mit dem verwendeten Login als Ziel wählen.')
        # Ladder entries normally have no group memberships; do not silently
        # alter memberships if the live schema was manually extended.
        if await db.fetchval(f'SELECT EXISTS(SELECT 1 FROM {SCHEMA}.group_members WHERE entry_id=$1)',by_id[source]['entry_id']):
            result['blockers'].append('Das Quellprofil hat Gruppenmitgliedschaften. Bitte zunächst prüfen.')
        if not execute:
            return response(result)
        if result['blockers']:
            raise web.HTTPConflict(text=' / '.join(result['blockers']))
        old_ratings = await db.fetch(f'SELECT * FROM {SCHEMA}.ladder_ratings WHERE competition_id=$1',cid)
        old_events = await db.fetch(f'SELECT * FROM {SCHEMA}.ladder_events WHERE competition_id=$1',cid)
        # Snapshot before replay; original scorer revisions are intentionally retained.
        # Exclude cancelled self-matches from remapping so their audit history stays intact.
        affected = [m for m in matches if source in (m['player1_id'],m['player2_id'])
                    and not (m['status']=='cancelled' and target in (m['player1_id'],m['player2_id']))]
        for m in affected:
            mid=m['id']; raw=as_json(m['state']) or {}; names=raw.get('names')
            if isinstance(names,list) and len(names)==2:
                for i,pid in enumerate((m['player1_id'],m['player2_id'])):
                    if pid==source:names[i]=by_id[target]['display_name']
            await db.execute(f"""UPDATE {SCHEMA}.matches SET
                player1_id=CASE WHEN player1_id=$2 THEN $3 ELSE player1_id END,
                player2_id=CASE WHEN player2_id=$2 THEN $3 ELSE player2_id END,
                winner_id=CASE WHEN winner_id=$2 THEN $3 ELSE winner_id END,
                state=$4::jsonb,state_version=state_version+1 WHERE id=$1""",
                mid,source,target,json.dumps(raw))
            await db.execute(f'UPDATE {SCHEMA}.throws SET player_id=$3 WHERE match_id=$1 AND player_id=$2',mid,source,target)
            await db.execute(f"""UPDATE {SCHEMA}.match_legs SET
                starter_id=CASE WHEN starter_id=$2 THEN $3 ELSE starter_id END,
                winner_id=CASE WHEN winner_id=$2 THEN $3 ELSE winner_id END WHERE match_id=$1""",mid,source,target)
        # Match-set tables have existed in multiple schema revisions; remap
        # only known player references that actually exist in this deployment.
        columns=await db.fetch(f"""SELECT column_name FROM information_schema.columns
            WHERE table_schema=$1 AND table_name='match_sets'
              AND column_name IN ('starter_id','winner_id','player1_id','player2_id','player_id')""",SCHEMA)
        mids=[m['id'] for m in affected]
        if mids:
            for column in columns:
                col=column['column_name']
                if col in ('starter_id','winner_id','player1_id','player2_id','player_id'):
                    await db.execute(f'UPDATE {SCHEMA}.match_sets SET {col}=$3 WHERE match_id=ANY($1::uuid[]) AND {col}=$2',mids,source,target)
        # Remove derived ELO rows first, then rebuild from real results (K=64).
        await db.execute(f'DELETE FROM {SCHEMA}.ladder_events WHERE competition_id=$1',cid)
        await db.execute(f'DELETE FROM {SCHEMA}.ladder_ratings WHERE competition_id=$1',cid)
        # Leave the old entry as a withdrawn audit/FK anchor. The season's
        # merged-profile map hides it from lists and prevents re-registering it
        # through the ordinary ON CONFLICT DO NOTHING registration endpoint.
        rules=as_json(comp['rules'])
        merged=dict(rules.get('merged_ladder_profiles') or {})
        for old,keep in list(merged.items()):
            if keep==str(source):merged[old]=str(target)
        merged[str(source)]=str(target)
        rules['merged_ladder_profiles']=merged
        await db.execute(f"UPDATE {SCHEMA}.entries SET status='withdrawn' WHERE id=$1",by_id[source]['entry_id'])
        await db.execute(f'UPDATE {SCHEMA}.competitions SET rules=$2::jsonb WHERE id=$1',cid,json.dumps(rules))
        for r in entries:
            if str(r['player_id']) not in merged:
                await db.execute(f'INSERT INTO {SCHEMA}.ladder_ratings(competition_id,player_id) VALUES($1,$2) ON CONFLICT DO NOTHING',cid,r['player_id'])
        for m in matches:
            if m['status']!='finished':continue
            updated=dict(m)
            for key in ('player1_id','player2_id'):
                if updated[key]==source:updated[key]=target
            await apply_elo(db,updated,[int(m['legs1']),int(m['legs2'])],[int(m['sets1'] or 0),int(m['sets2'] or 0)],m['finished_at'] or m['created_at'])
        await db.execute(f"""INSERT INTO {SCHEMA}.audit_log(actor_id,action,target_type,target_id,details)
            VALUES($1,'merge_ladder_profiles','competition',$2,$3::jsonb)""",
            admin['id'],str(cid),json.dumps({'source_id':str(source),'target_id':str(target),
             'affected_matches':[str(m['id']) for m in affected],
             'replayed_matches':result['replayed_matches'],'previous_ratings':[dict(r) for r in old_ratings],'previous_events':[dict(r) for r in old_events]},default=str))
    result['merged']=True
    return response(result)
