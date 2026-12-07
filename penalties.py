"""Season-specific, append-only TFL league penalty ledger and shared standings."""
from __future__ import annotations

import os
import re
import threading
import unicodedata
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

SHEET = 'Minuspunkte'
HEADER = ['ID', 'Saison', 'Division', 'Spieler', 'Aktion', 'Punkte', 'Begruendung',
          'Admin-ID', 'Admin', 'Zeitpunkt', 'Referenz-ID']
_LOCK = threading.RLock()


def season():
    return os.getenv('TFL_SEASON_LABEL', 'Saison #6').strip() or 'Saison #6'


def name_key(name):
    return re.sub(r'[^a-z0-9äöüß]', '', unicodedata.normalize('NFKC', str(name or '')).lower().strip())


def cell(row, index):
    return str(row[index] or '').strip() if index < len(row) else ''


def roster(rows):
    names = {}
    for row in rows:
        name = cell(row, 11)
        key = name_key(name)
        if key and key not in {'racer', 'spieler', 'teilnehmer'}:
            if key in names and names[key] != name:
                raise ValueError(f'Mehrdeutige Spielernamen: {names[key]} / {name}')
            names[key] = name
    return sorted(names.values(), key=str.casefold)


def active_entries(rows, season_label):
    if not rows:
        return []
    if list(rows[0][:len(HEADER)]) != HEADER:
        raise ValueError('Das Tabellenblatt Minuspunkte hat unerwartete Spaltenüberschriften.')
    entries, seen, reversed_ids = {}, set(), set()
    for row in rows[1:]:
        if not any(row):
            continue
        if cell(row, 1) != season_label:
            continue
        event_id, action = cell(row, 0), cell(row, 4)
        if not event_id:
            raise ValueError('Strafpunkt-Eintrag ohne ID.')
        if event_id in seen:
            continue  # identical retry must never double-count
        seen.add(event_id)
        div, amount = int(cell(row, 2)), int(cell(row, 5))
        name = cell(row, 3)
        if div not in range(1, 7) or not name_key(name) or not 1 <= amount <= 999:
            raise ValueError(f'Ungültiger Strafpunkt-Eintrag: {event_id}')
        if action == 'ABZUG':
            entries[event_id] = dict(id=event_id, division=div, player=name, points=amount,
                                     reason=cell(row, 6), admin=cell(row, 8), date=cell(row, 9))
        elif action == 'RUECKNAHME':
            ref = cell(row, 10)
            original = entries.get(ref)
            if (not original or original['division'] != div or name_key(original['player']) != name_key(name)
                    or original['points'] != amount):
                raise ValueError(f'Ungültige Rücknahme: {event_id}')
            reversed_ids.add(ref)
        else:
            raise ValueError(f'Unbekannte Strafpunkt-Aktion: {action}')
    return [entry for key, entry in entries.items() if key not in reversed_ids]


def totals(entries, division):
    result = {}
    for entry in entries:
        if entry['division'] == int(division):
            key = name_key(entry['player'])
            result[key] = result.get(key, 0) + entry['points']
    return result


def standings(rows, deductions=None):
    """One calculation for public tables and /player. Only valid league scores count."""
    deductions = deductions or {}
    players = {}
    def get(name):
        return players.setdefault(name_key(name), dict(name=name, sp=0, s=0, u=0, n=0,
                                                         won=0, lost=0, pts=0))
    for name in roster(rows):
        get(name)
    for row in rows[1:]:
        home, score, away = cell(row, 3), cell(row, 4), cell(row, 5)
        if not name_key(home) or not name_key(away) or name_key(home) == name_key(away):
            continue
        p, q = get(home), get(away)
        match = re.fullmatch(r'\s*([012])\s*[:\-]\s*([012])\s*', score)
        if not match:
            continue
        a, b = map(int, match.groups())
        if a + b != 2:
            continue
        for record, scored, conceded in ((p, a, b), (q, b, a)):
            record['sp'] += 1
            record['won'] += scored
            record['lost'] += conceded
            record['pts'] += scored
            record['s' if scored > conceded else 'u' if scored == conceded else 'n'] += 1
    for key, record in players.items():
        record['gross_points'] = record['pts']
        record['penalty_points'] = deductions.get(key, 0)
        record['pts'] -= record['penalty_points']
    return sorted(players.values(), key=lambda p: (-p['pts'], -(p['won']-p['lost']), -p['won'], name_key(p['name'])))


def _workbook():
    from sheets_connection import get_season_spreadsheet
    return get_season_spreadsheet()


def _worksheet(workbook, create=False):
    from gspread.exceptions import WorksheetNotFound
    try:
        return workbook.worksheet(SHEET)
    except WorksheetNotFound:
        if not create:
            return None
    ws = workbook.add_worksheet(title=SHEET, rows=1000, cols=len(HEADER))
    ws.update(range_name='A1:K1', values=[HEADER], value_input_option='RAW')
    return ws


def _cache_key(workbook):
    return f'values:tfl-penalties:{workbook.id}'


def _read(workbook, *, fresh=False):
    from sheet_guard import get_cache_value, set_cache_value, run_sheet_call
    key = _cache_key(workbook)
    if not fresh:
        cached = get_cache_value(key, 60)
        if cached is not None:
            return cached
    def read():
        ws = _worksheet(workbook)
        return ws.get_all_values() if ws else []
    rows = run_sheet_call(read)
    set_cache_value(key, rows)
    return rows


def load_entries(workbook=None, *, fresh=False):
    with _LOCK:
        wb = workbook if workbook is not None else _workbook()
        return active_entries(_read(wb, fresh=fresh), season())


def load_roster(division):
    from sheet_guard import run_sheet_call
    division = int(division)
    if division not in range(1, 7):
        raise ValueError('Ungültige Division.')
    wb = _workbook()
    return roster(run_sheet_call(lambda: wb.worksheet(f'{division}.DIV').get_all_values()))


def _append(wb, row):
    from sheet_guard import invalidate_cache, run_sheet_call, set_cache_value
    key = _cache_key(wb)
    ws = _worksheet(wb, create=True)
    existing = run_sheet_call(ws.get_all_values)
    if not existing:
        # Recover an empty worksheet if initialization was interrupted.
        ws.update(range_name='A1:K1', values=[HEADER], value_input_option='RAW')
        existing = [HEADER]
    if existing[0][:len(HEADER)] != HEADER:
        raise ValueError('Das Tabellenblatt Minuspunkte hat unerwartete Spaltenüberschriften.')
    if any(cell(r, 0) == row[0] for r in existing[1:]):
        set_cache_value(key, existing)
        return
    invalidate_cache(key)
    try:
        # No blind append retries: network errors can occur after a successful write.
        ws.append_row(row, value_input_option='RAW', table_range='A1:K1')
    except Exception as exc:
        try:
            checked = run_sheet_call(ws.get_all_values)
            if any(cell(r, 0) == row[0] for r in checked[1:]):
                set_cache_value(key, checked)
                return
        except Exception:
            pass
        raise RuntimeError(f'Speicherstatus unklar (Vorgang {row[0]}). Erst Minuspunkte im Sheet prüfen, nicht erneut blind vergeben.') from exc
    set_cache_value(key, existing + [row])


def change(*, division, player, amount, reason, admin_id, admin_name, event_id, reverse_id=None, season_label):
    with _LOCK:
        if season_label != season():
            raise ValueError('Die Saison wurde gewechselt. Bitte das Menü neu öffnen.')
        wb = _workbook()
        division = int(division)
        if division not in range(1, 7):
            raise ValueError('Ungültige Division.')
        reason = reason.strip()
        if not reason or len(reason) > 400:
            raise ValueError('Bitte eine Begründung mit 1–400 Zeichen angeben.')
        uuid.UUID(event_id)
        rows = _read(wb, fresh=True)
        if any(cell(r, 0) == event_id for r in rows[1:]):
            return
        entries = active_entries(rows, season_label)
        if reverse_id:
            original = next((e for e in entries if e['id'] == reverse_id), None)
            if not original or original['division'] != division or name_key(original['player']) != name_key(player):
                raise ValueError('Dieser Punktabzug ist nicht mehr aktiv.')
            amount, player = original['points'], original['player']
        else:
            if not isinstance(amount, int) or not 1 <= amount <= 999:
                raise ValueError('Bitte eine ganze Zahl von 1 bis 999 eingeben.')
            found = [n for n in load_roster(division) if name_key(n) == name_key(player)]
            if len(found) != 1:
                raise ValueError('Spieler nicht mehr eindeutig im Divisionskader vorhanden.')
            player = found[0]
        row = [event_id, season_label, str(division), player, 'RUECKNAHME' if reverse_id else 'ABZUG',
               str(amount), reason, str(admin_id), str(admin_name),
               datetime.now(ZoneInfo('Europe/Berlin')).isoformat(timespec='seconds'), reverse_id or '']
        _append(wb, row)
