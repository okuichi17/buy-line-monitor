#!/usr/bin/env python3
"""
FastAPI backend for the Daily Buy-Line Monitor + Resilience Ranking app.
- Built-in background daily auto-updater (Mon-Sat 17:30 JST by default, plus startup catch-up).
- Live Yahoo Finance confirmed-close refresh via POST /api/refresh.
- Snapshot history for automatic 新規/継続判定 and persistent user memos/proposals.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

import daily_update

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / 'data'
MASTER_PATH = DATA_DIR / 'master.json'
LATEST_PATH = DATA_DIR / 'latest_snapshot.json'
SNAPSHOT_DIR = DATA_DIR / 'snapshots'
USER_STATE_PATH = DATA_DIR / 'user_state.json'
FRONTEND_HTML = BASE_DIR / 'static' / 'index.html'

JST = dt.timezone(dt.timedelta(hours=9))
AUTO_UPDATE_ENABLED = os.environ.get('AUTO_UPDATE_ENABLED', '1') != '0'
AUTO_UPDATE_HOUR = int(os.environ.get('AUTO_UPDATE_HOUR', '17'))
AUTO_UPDATE_MINUTE = int(os.environ.get('AUTO_UPDATE_MINUTE', '30'))
# Mon(0) .. Sat(5); Sun(6) skipped since US/JP/HK/EU markets are all closed
AUTO_UPDATE_WEEKDAYS = {0, 1, 2, 3, 4, 5}

_refresh_lock = threading.Lock()
_stop_event = threading.Event()
_scheduler_status: dict[str, Any] = {
    'enabled': AUTO_UPDATE_ENABLED,
    'scheduleLabel': f'月〜土 {AUTO_UPDATE_HOUR:02d}:{AUTO_UPDATE_MINUTE:02d} JST',
    'nextRunJst': None,
    'lastAutoRunJst': None,
    'lastResult': None,
    'lastError': None,
}


def compute_next_run_jst(now_jst: dt.datetime | None = None) -> dt.datetime:
    now = now_jst or dt.datetime.now(JST)
    cand = now.replace(hour=AUTO_UPDATE_HOUR, minute=AUTO_UPDATE_MINUTE, second=0, microsecond=0)
    if cand <= now:
        cand += dt.timedelta(days=1)
    while cand.weekday() not in AUTO_UPDATE_WEEKDAYS:
        cand += dt.timedelta(days=1)
    return cand


def run_locked_update(trigger_label: str = 'manual') -> dict[str, Any]:
    with _refresh_lock:
        try:
            digest = daily_update.run_daily_update(skip_fetch=False)
            if trigger_label != 'manual':
                _scheduler_status['lastAutoRunJst'] = dt.datetime.now(JST).strftime('%Y-%m-%d %H:%M JST')
                _scheduler_status['lastResult'] = f"OK ({digest['summary']['fetchedRows']}/{digest['summary']['totalRows']})"
                _scheduler_status['lastError'] = None
            return digest
        except Exception as exc:
            if trigger_label != 'manual':
                _scheduler_status['lastAutoRunJst'] = dt.datetime.now(JST).strftime('%Y-%m-%d %H:%M JST')
                _scheduler_status['lastResult'] = 'ERROR'
                _scheduler_status['lastError'] = str(exc)
            raise


def _scheduler_loop() -> None:
    # Startup catch-up: if today is Mon-Sat and past scheduled time and today's snapshot is missing, run once
    now = dt.datetime.now(JST)
    today_str = now.strftime('%Y-%m-%d')
    if (
        now.weekday() in AUTO_UPDATE_WEEKDAYS
        and (now.hour, now.minute) >= (AUTO_UPDATE_HOUR, AUTO_UPDATE_MINUTE)
        and not (SNAPSHOT_DIR / f'{today_str}.json').exists()
    ):
        try:
            run_locked_update('startup-catchup')
        except Exception:
            pass

    while not _stop_event.is_set():
        nxt = compute_next_run_jst()
        _scheduler_status['nextRunJst'] = nxt.strftime('%Y-%m-%d %H:%M JST')
        wait_secs = max(1.0, (nxt - dt.datetime.now(JST)).total_seconds())
        if _stop_event.wait(timeout=min(wait_secs, 60.0)):
            break
        if dt.datetime.now(JST) >= nxt:
            try:
                run_locked_update('scheduled')
            except Exception:
                pass
            time.sleep(2.0)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if AUTO_UPDATE_ENABLED:
        _scheduler_status['nextRunJst'] = compute_next_run_jst().strftime('%Y-%m-%d %H:%M JST')
        t = threading.Thread(target=_scheduler_loop, daemon=True, name='daily-auto-updater')
        t.start()
    yield
    _stop_event.set()


app = FastAPI(title='買いライン監視＋回復力アプリ (Buy-Line Monitor)', version='2.0.0', lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=['*'],
    allow_methods=['*'],
    allow_headers=['*'],
)


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding='utf-8'))


def list_snapshot_names() -> list[str]:
    if not SNAPSHOT_DIR.exists():
        return []
    return sorted([p.stem for p in SNAPSHOT_DIR.glob('*.json')], reverse=True)


@app.get('/')
def serve_index():
    if not FRONTEND_HTML.exists():
        raise HTTPException(status_code=404, detail='Frontend index.html not built yet')
    return FileResponse(FRONTEND_HTML)


@app.get('/api/schedule')
def get_schedule():
    if AUTO_UPDATE_ENABLED and not _scheduler_status['nextRunJst']:
        _scheduler_status['nextRunJst'] = compute_next_run_jst().strftime('%Y-%m-%d %H:%M JST')
    return JSONResponse(_scheduler_status)


@app.get('/api/bootstrap')
def get_bootstrap():
    master = load_json(MASTER_PATH)
    latest = load_json(LATEST_PATH)
    snaps = list_snapshot_names()
    prev = None
    if latest and len(snaps) >= 2:
        for name in snaps:
            if name != latest.get('snapshotDate'):
                prev = load_json(SNAPSHOT_DIR / f'{name}.json')
                break
    user_state = load_json(USER_STATE_PATH, default={})
    return JSONResponse({
        'mode': 'server',
        'master': master,
        'latestSnapshot': latest,
        'previousSnapshot': prev,
        'snapshotList': snaps,
        'userState': user_state,
        'schedule': _scheduler_status,
    })


@app.post('/api/refresh')
def refresh_market_data():
    run_locked_update('manual')
    snap = load_json(LATEST_PATH)
    snaps = list_snapshot_names()
    prev = None
    for name in snaps:
        if name != snap.get('snapshotDate'):
            prev = load_json(SNAPSHOT_DIR / f'{name}.json')
            break
    return JSONResponse({
        'latestSnapshot': snap,
        'previousSnapshot': prev,
        'snapshotList': snaps,
        'schedule': _scheduler_status,
    })


@app.get('/api/snapshots')
def get_snapshots():
    return JSONResponse({'snapshots': list_snapshot_names()})


@app.get('/api/snapshots/{name}')
def get_snapshot(name: str):
    if '/' in name or '..' in name:
        raise HTTPException(status_code=400, detail='Invalid snapshot name')
    path = SNAPSHOT_DIR / f'{name}.json'
    if not path.exists():
        raise HTTPException(status_code=404, detail='Snapshot not found')
    return JSONResponse(load_json(path))


class UserStatePayload(BaseModel):
    state: dict[str, Any]


@app.post('/api/state')
def save_user_state(payload: UserStatePayload):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    USER_STATE_PATH.write_text(
        json.dumps(payload.state, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    return JSONResponse({'ok': True})


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='0.0.0.0', port=8000)
