"""
Timone Manager — Redazione
App separata per la redazione: inserimento timoni senza archivio foto.
Porta: 5010
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import re
import unicodedata
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import threading
import time as _time
from datetime import timedelta, date as date_

import requests
from dotenv import load_dotenv
from flask import Flask, Response, render_template, request, jsonify, session, redirect, url_for, send_file
from PIL import Image

load_dotenv(pathlib.Path(__file__).parent / '.env')

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'dev-local-secret-key')
app.permanent_session_lifetime = timedelta(days=1)
app.config['TEMPLATES_AUTO_RELOAD'] = True

# Executor per operazioni I/O su volumi SMB: impone un timeout così un hang
# sulla rete non blocca il thread Flask a tempo indeterminato.
_io_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix='smb-io')

def _smb_call(fn, timeout=8):
    return _io_pool.submit(fn).result(timeout=timeout)

EDITOR_USERNAME       = os.environ.get('EDITOR_USERNAME', '')
EDITOR_PASSWORD       = os.environ.get('EDITOR_PASSWORD', '')
REDAZIONE_USERNAME    = os.environ.get('REDAZIONE_USERNAME', '')
REDAZIONE_PASSWORD    = os.environ.get('REDAZIONE_PASSWORD', '')
ADMIN_USERNAME        = os.environ.get('ADMIN_USERNAME', '')
ADMIN_PASSWORD        = os.environ.get('ADMIN_PASSWORD', '')
PALINSESTI_USERNAME   = os.environ.get('PALINSESTI_USERNAME', 'palinsesti')
PALINSESTI_PASSWORD   = os.environ.get('PALINSESTI_PASSWORD', 'palinsesti')

_attivi_raw = os.environ.get('TIMONI_ATTIVI', '')
TIMONI_ATTIVI = [t.strip() for t in _attivi_raw.split(',') if t.strip()] if _attivi_raw else []
# TIMONI_ATTIVI=nessuno → servizio sospeso per tutti tranne l'admin (pagina sospeso.html, API bloccate)
SERVIZIO_SOSPESO = TIMONI_ATTIVI == ['nessuno']

DATA_DIR        = pathlib.Path(__file__).parent / 'data'
DATA_DIR.mkdir(exist_ok=True)
WEEKS_DIR       = DATA_DIR / '_weeks'
WEEKS_DIR.mkdir(exist_ok=True)
WEEKS_CHIUSA_DIR = WEEKS_DIR / 'chiuse'
WEEKS_CHIUSA_DIR.mkdir(exist_ok=True)
EDITORIALE_BASE = os.environ.get('EDITORIALE_BASE', '/Volumes/EDITORIALE')
EDITORIALE_SMB  = os.environ.get('EDITORIALE_SMB', '')

VALID_KEY    = re.compile(r'^[a-z0-9_]{1,60}$')
KNOWN_TIMONI = {'nuovotv', 'dipiutv', 'tvmia', 'nuovo', 'dipiu', 'divadonna'}

TLP_SCONTORNI    = pathlib.Path(os.environ.get('TLP_SCONTORNI', '/Volumes/TLPserver/ARCHIVIO_FOTO/__SCONTORNI'))
TLP_DIPIU_FOTINE = TLP_SCONTORNI / 'DIPIU_fotine_sfondino'

CATEGORIE_TLP: dict[str, str] = {
    'film':        '__FILM',
    'serie':       '__SERIE',
    'cartoni':     '__CARTONI',
    'soap':        '__SOAP',
    'documentari': '__DOCUMENTARIO-DOCUFILM',
    'tv':          '__TV',
    'sport':       '__SPORT',
    'teatro':      '__TEATRO',
    'monumenti':   '__MONUMENTI - OGGETTI',
}

def _psd_preview(path: str, size: int, out_dir: str) -> None:
    """Scrive in out_dir/<nome>.png l'anteprima del PSD.
    macOS: qlmanage. Linux (NAS/Docker): psd-tools, perché Pillow legge male i PSD CMYK."""
    if sys.platform == 'darwin':
        subprocess.run(
            ['qlmanage', '-t', '-s', str(size), '-o', out_dir, path],
            capture_output=True, timeout=15,
        )
        return
    from psd_tools import PSDImage
    img = PSDImage.open(path).topil()
    if img is None:
        return
    img.thumbnail((size, size))
    if 'A' in img.mode:
        rgba = img.convert('RGBA')
        img = Image.new('RGB', rgba.size, 'white')
        img.paste(rgba, mask=rgba.split()[-1])
    else:
        img = img.convert('RGB')   # es. faccette TvMia: CMYK senza trasparenza
    img.save(os.path.join(out_dir, os.path.basename(path) + '.png'))

# Miniature PSD: sul NAS (2 GB di RAM) psd-tools arriva a ~300 MB per un PSD grande;
# 8 in parallelo mandavano il NAS in swap (26/10/2026). Quindi: una sola alla volta,
# in una coda separata da _io_pool, e ogni miniatura resta in cache finché il file
# non cambia (chiave: percorso + mtime + dimensione). Richieste uguali in attesa
# condividono lo stesso lavoro.
_psd_pool    = ThreadPoolExecutor(max_workers=1, thread_name_prefix='psd-thumb')
_psd_pending: dict = {}
_psd_lock    = threading.Lock()
THUMB_CACHE_DIR = pathlib.Path(tempfile.gettempdir()) / 'timone_thumbs'
THUMB_CACHE_DIR.mkdir(exist_ok=True)

def _psd_thumb_jpeg(path: str, size: int, box: tuple[int, int], quality: int) -> bytes | None:
    tmp_dir = tempfile.mkdtemp(prefix='psd_thumb_')
    try:
        _psd_preview(path, size, tmp_dir)
        thumb_png = os.path.join(tmp_dir, os.path.basename(path) + '.png')
        if not os.path.isfile(thumb_png):
            return None
        with Image.open(thumb_png) as img:
            img.thumbnail(box)
            buf = io.BytesIO()
            img.convert('RGB').save(buf, format='JPEG', quality=quality)
            return buf.getvalue()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

def _psd_thumb_cached(path: str, size: int, box: tuple[int, int], quality: int,
                      timeout: float = 30) -> bytes | None:
    """Miniatura JPEG del PSD dalla cache o dalla coda dedicata.
    Se non è pronta entro timeout solleva FuturesTimeoutError: il lavoro prosegue
    e riempie la cache, così la richiesta successiva è immediata."""
    st = os.stat(path)
    key = hashlib.sha1(
        f'{path}|{st.st_mtime_ns}|{st.st_size}|{size}|{box}|{quality}'.encode()
    ).hexdigest()
    cache_file = THUMB_CACHE_DIR / (key + '.jpg')
    if cache_file.is_file():
        return cache_file.read_bytes()

    def _job() -> bytes | None:
        try:
            if cache_file.is_file():
                return cache_file.read_bytes()
            data = _psd_thumb_jpeg(path, size, box, quality)
            if data:
                tmp = cache_file.with_suffix('.tmp')
                tmp.write_bytes(data)
                os.replace(tmp, cache_file)
            return data
        finally:
            with _psd_lock:
                _psd_pending.pop(key, None)

    with _psd_lock:
        fut = _psd_pending.get(key)
        if fut is None:
            fut = _psd_pool.submit(_job)
            _psd_pending[key] = fut
    return fut.result(timeout=timeout)

def strip_parens(name: str) -> str:
    return re.sub(r'\s*\([^)]*\)', '', name).strip()

_ARTICOLI = re.compile(
    r"^(?:il|lo|la|i|gli|le|un|una|uno|the|a|an)\s+|^l'",
    re.IGNORECASE,
)

def strip_articolo(titolo: str) -> str:
    return _ARTICOLI.sub('', titolo).strip()


def timone_from_key(key: str) -> str | None:
    for t in KNOWN_TIMONI:
        if key == t or key.startswith(t + '_'):
            return t
    return None


def _chiusa_flag_path(timone: str, week_id: str) -> pathlib.Path:
    return WEEKS_CHIUSA_DIR / f'{timone}_{week_id}'

def is_week_chiusa(timone: str, week_id: str) -> bool:
    return bool(week_id) and _chiusa_flag_path(timone, week_id).exists()

def set_week_chiusa_flag(timone: str, week_id: str, chiusa: bool) -> None:
    p = _chiusa_flag_path(timone, week_id)
    if chiusa:
        p.touch()
    else:
        p.unlink(missing_ok=True)


def get_week_meta(timone: str) -> dict:
    path = WEEKS_DIR / f'{timone}.json'
    if path.exists():
        try:
            meta = json.loads(path.read_text('utf-8'))
            week_id = meta.get('week_id', '')
            meta['chiusa'] = is_week_chiusa(timone, week_id)
            return meta
        except Exception:
            pass
    return {'dal': '', 'al': '', 'week_id': '', 'chiusa': False}


def set_week_meta(timone: str, meta: dict) -> None:
    (WEEKS_DIR / f'{timone}.json').write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8'
    )


def week_data_dir(timone: str) -> pathlib.Path:
    wid = (get_week_meta(timone).get('week_id') or '').strip()
    if not wid:
        return DATA_DIR   # compatibilità con file esistenti nella root
    d = DATA_DIR / wid
    d.mkdir(exist_ok=True)
    return d


def resolve_week_dir(timone: str) -> pathlib.Path:
    """Risolve la directory settimana da ?week= nella query string (per-utente),
    con fallback alla settimana globale corrente."""
    wid = request.args.get('week', '').strip()
    if wid and re.match(r'^\d{4}-\d{2}-\d{2}$', wid):
        d = DATA_DIR / wid
        d.mkdir(exist_ok=True)
        return d
    return week_data_dir(timone)

TIMONI_META = {
    'nuovotv':   {'label': 'NuovoTV',     'percorso': 'NUOVOTV',   'tipo': 'tv'},
    'dipiutv':   {'label': 'DipiùTV',     'percorso': 'DIPIUTV',   'tipo': 'tv'},
    'tvmia':     {'label': 'TvMia',       'percorso': 'TVMIA',     'tipo': 'tv'},
    'nuovo':     {'label': 'Nuovo',       'percorso': 'NUOVO',     'tipo': 'rivista'},
    'dipiu':     {'label': 'Dipiu',       'percorso': 'DIPIU',     'tipo': 'rivista'},
    'divadonna': {'label': 'Diva e Donna','percorso': 'DIVADONNA', 'tipo': 'rivista'},
}

_RIVISTE = {t for t, m in TIMONI_META.items() if m['tipo'] == 'rivista'}
_GIORNO_LABEL = {
    'sabato': 'Sabato', 'domenica': 'Domenica', 'lunedi': 'Lunedì',
    'martedi': 'Martedì', 'mercoledi': 'Mercoledì', 'giovedi': 'Giovedì',
    'venerdi': 'Venerdì',
}

# ── Sessione et50 (autocomplete titoli) ───────────────────────────────────────
BASE_URL  = 'https://www.infotv.it'
ET50_BASE = 'https://www.infotv.it/et50-server/api'
USERNAME  = 'hubcom'
PASSWORD  = 'hubcom.infotv'

_et50 = requests.Session()
_et50.headers.update({
    'User-Agent': (
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/124.0.0.0 Safari/537.36'
    ),
    'Accept': 'application/json, text/plain, */*',
    'Content-Type': 'application/json',
    'Origin': BASE_URL,
    'Referer': 'https://www.infotv.it/et50-server/palinsesti',
})
_et50_ok = False


def et50_login() -> bool:
    global _et50_ok
    try:
        r = _et50.post(f'{ET50_BASE}/login',
                       json={'username': USERNAME, 'password': PASSWORD},
                       timeout=15)
        token = r.headers.get('Authorization', '')
        if token:
            _et50.headers['Authorization'] = token
            _et50_ok = True
        else:
            _et50_ok = False
    except Exception as e:
        print(f'[ET50] Login fallito: {e}')
        _et50_ok = False
    return _et50_ok


def _invert_nome(s: str) -> str:
    """Converte 'COGNOME NOME' → 'Nome Cognome' (formato DB infotv)."""
    parts = s.strip().split()
    if len(parts) < 2:
        return s.title()
    nome, cognome = parts[-1], ' '.join(parts[:-1])
    return f"{nome.title()} {cognome.title()}"


# ── Sessione PRJDIA (autocomplete personaggi) ─────────────────────────────────
PRJDIA_LOGIN_API  = 'https://www.infotv.it/infotv-portal/rs/auth/login'
PRJDIA_SEARCH_API = 'https://www.infotv.it/afo/rs/ricerca'

_prjdia = requests.Session()
_prjdia.headers.update({
    'User-Agent': (
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/124.0.0.0 Safari/537.36'
    ),
    'Accept':       'application/json, text/plain, */*',
    'Content-Type': 'application/json',
    'Origin':  BASE_URL,
    'Referer': 'https://www.infotv.it/prjdia/ricerca',
})
_prjdia_ok = False


def prjdia_login() -> bool:
    global _prjdia_ok
    try:
        r = _prjdia.post(PRJDIA_LOGIN_API,
                         json={'username': USERNAME, 'password': PASSWORD},
                         timeout=15)
        token = r.headers.get('Authorization', '')
        if token:
            _prjdia.headers['Authorization'] = token
            _prjdia_ok = True
        else:
            _prjdia_ok = False
    except Exception as e:
        print(f'[PRJDIA] Login fallito: {e}')
        _prjdia_ok = False
    return _prjdia_ok


def _sola_lettura():
    return session.get('ruolo') == 'palinsesti'


@app.before_request
def require_login():
    if request.endpoint in ('login', 'logout', 'static'):
        return
    if not session.get('ruolo'):
        if request.is_json or not request.accept_mimetypes.accept_html:
            return jsonify({'error': 'non autenticato'}), 401
        return redirect(url_for('login'))
    if SERVIZIO_SOSPESO and session.get('ruolo') != 'admin':
        if request.is_json or not request.accept_mimetypes.accept_html or request.path.startswith('/api/'):
            return jsonify({'error': 'servizio sospeso'}), 503
        return render_template('sospeso.html'), 503


@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'POST':
        u = request.form.get('username', '')
        pw = request.form.get('password', '')
        if u and pw and ADMIN_USERNAME and u == ADMIN_USERNAME and pw == ADMIN_PASSWORD:
            session.permanent = True
            session['ruolo'] = 'admin'
            return redirect(url_for('index'))
        elif u and pw and u == EDITOR_USERNAME and pw == EDITOR_PASSWORD:
            session.permanent = True
            session['ruolo'] = 'editor'
            return redirect(url_for('index'))
        elif u and pw and u == REDAZIONE_USERNAME and pw == REDAZIONE_PASSWORD:
            session.permanent = True
            session['ruolo'] = 'redazione'
            return redirect(url_for('index'))
        elif u and pw and u == PALINSESTI_USERNAME and pw == PALINSESTI_PASSWORD:
            session.permanent = True
            session['ruolo'] = 'palinsesti'
            return redirect(url_for('index'))
        else:
            error = 'Credenziali non valide'
    return render_template('login.html', error=error)


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.route('/api/config')
def get_config():
    ruolo = session.get('ruolo', '')
    timoni = list(KNOWN_TIMONI) if ruolo == 'admin' else TIMONI_ATTIVI
    return jsonify({
        'ruolo':           ruolo,
        'timoni_attivi':   timoni,
        'editoriale_base': EDITORIALE_BASE,
        'editoriale_smb':  EDITORIALE_SMB,
    })


def _safe_path(cartella: str, codice: str) -> str | None:
    """Restituisce il path assoluto solo se non contiene traversal."""
    if '..' in cartella or '..' in codice or not cartella or not codice:
        return None
    return os.path.join(cartella, codice + '.tif')


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return render_template('index.html')


_write_locks: dict[str, threading.Lock] = {}
_write_locks_lock = threading.Lock()

def _get_file_lock(path: pathlib.Path) -> threading.Lock:
    key = str(path)
    with _write_locks_lock:
        if key not in _write_locks:
            _write_locks[key] = threading.Lock()
        return _write_locks[key]

_BAK_RECENTE_RE = re.compile(r'^(?P<stem>[a-z0-9_]+)_(\d{8}-\d{6})\.json$')
_BAK_GIORNO_RE  = re.compile(r'^(?P<stem>[a-z0-9_]+)_(\d{4}-\d{2}-\d{2})\.json$')

def _atomic_write(path: pathlib.Path, text: str) -> None:
    with _get_file_lock(path):
        tmp = path.with_suffix('.tmp')
        try:
            tmp.write_text(text, encoding='utf-8')
            if path.exists():
                bak_dir = path.parent / '_backup'
                bak_dir.mkdir(exist_ok=True)
                ts = _time.strftime('%Y%m%d-%H%M%S')
                shutil.copy2(path, bak_dir / f'{path.stem}_{ts}{path.suffix}')
                # tieni solo le ultime 5 versioni per file (rotanti); regex esatta
                # sullo stem, così 'nuovo' non conta (e cancella) le copie di 'nuovo_cover'
                old = sorted(f for f in bak_dir.glob(f'{path.stem}_*{path.suffix}')
                             if (m := _BAK_RECENTE_RE.match(f.name)) and m.group('stem') == path.stem)
                for f in old[:-5]:
                    f.unlink(missing_ok=True)
                # snapshot giornaliero separato: solo se non esiste già uno per oggi
                # (non viene toccato dalla rotazione dei 5 rotanti)
                daily_dir = bak_dir / '_daily'
                daily_dir.mkdir(exist_ok=True)
                day = _time.strftime('%Y-%m-%d')
                daily_file = daily_dir / f'{path.stem}_{day}{path.suffix}'
                if not daily_file.exists():
                    shutil.copy2(path, daily_file)
            tmp.rename(path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise


def _is_global_week_chiusa(timone: str) -> bool:
    """True se la settimana che si sta accedendo è chiusa (flag per-settimana)."""
    wid_param = request.args.get('week', '').strip()
    if wid_param and re.match(r'^\d{4}-\d{2}-\d{2}$', wid_param):
        return is_week_chiusa(timone, wid_param)
    return get_week_meta(timone).get('chiusa', False)


@app.route('/api/save/<key>', methods=['POST'])
def save(key):
    if _sola_lettura(): return jsonify({'error': 'Accesso in sola lettura'}), 403
    if not VALID_KEY.match(key):
        return jsonify({'error': 'chiave non valida'}), 400
    timone = timone_from_key(key)
    if timone and _is_global_week_chiusa(timone):
        return jsonify({'error': 'settimana chiusa', 'chiusa': True}), 403
    data = request.get_json(force=True, silent=True) or {}
    d    = resolve_week_dir(timone) if timone else DATA_DIR
    path = d / f'{key}.json'
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))
    return jsonify({'ok': True, 'mtime': path.stat().st_mtime})


@app.route('/api/patch/<key>', methods=['POST'])
def patch_rows(key):
    if _sola_lettura(): return jsonify({'error': 'Accesso in sola lettura'}), 403
    if not VALID_KEY.match(key):
        return jsonify({'error': 'chiave non valida'}), 400
    timone = timone_from_key(key)
    if timone and _is_global_week_chiusa(timone):
        return jsonify({'error': 'settimana chiusa', 'chiusa': True}), 403
    body    = request.get_json(force=True, silent=True) or {}
    patches = body.get('patches', {})   # { codice: { campo: valore } }
    if not patches:
        return jsonify({'ok': True, 'mtime': None})
    d    = resolve_week_dir(timone) if timone else DATA_DIR
    path = d / f'{key}.json'
    try:
        existing = json.loads(path.read_text('utf-8')) if path.exists() else {'rows': []}
    except Exception:
        existing = {'rows': []}
    rows = existing.get('rows', [])
    applied = 0
    for codice, fields in patches.items():
        row = next((r for r in rows if r.get('codice') == codice), None)
        if row is not None:
            row.update(fields)
            applied += 1
    _atomic_write(path, json.dumps(existing, ensure_ascii=False, indent=2))
    return jsonify({'ok': True, 'mtime': path.stat().st_mtime, 'applied': applied})


_UPDATE_FIELDS = {'orario', 'titolo', 'tipo', 'personaggio', 'anno', 'stagione', 'note', 'trama', 'vedi_trama'}

@app.route('/api/update/<key>', methods=['POST'])
def update_rows(key):
    if _sola_lettura(): return jsonify({'error': 'Accesso in sola lettura'}), 403
    """Aggiorna campi di testo per codice. Usato da carica_timone.
    Body: { "updates": [{ "codice": "...", "titolo": "...", ... }] }
    Risposta: { "ok": true, "updated": N }
    """
    if not VALID_KEY.match(key):
        return jsonify({'error': 'chiave non valida'}), 400
    timone = timone_from_key(key)
    if timone and _is_global_week_chiusa(timone):
        return jsonify({'error': 'settimana chiusa', 'chiusa': True}), 403
    body    = request.get_json(force=True, silent=True) or {}
    updates = body.get('updates', [])
    if not updates:
        return jsonify({'error': 'nessun aggiornamento'}), 400
    d    = resolve_week_dir(timone) if timone else DATA_DIR
    path = d / f'{key}.json'
    try:
        existing = json.loads(path.read_text('utf-8')) if path.exists() else {'rows': []}
    except Exception:
        existing = {'rows': []}
    rows     = existing.get('rows', [])
    by_code  = {r.get('codice'): r for r in rows if r.get('codice')}
    updated  = 0
    for upd in updates:
        codice = upd.get('codice', '').strip()
        if not codice or codice not in by_code:
            continue
        row = by_code[codice]
        for field in _UPDATE_FIELDS:
            if field in upd:
                row[field] = upd[field]
        updated += 1
    if updated == 0:
        return jsonify({'error': 'nessun codice abbinato'}), 400
    _atomic_write(path, json.dumps(existing, ensure_ascii=False, indent=2))
    return jsonify({'ok': True, 'updated': updated})


@app.route('/api/load/<key>')
def load(key):
    if not VALID_KEY.match(key):
        return jsonify({'error': 'chiave non valida'}), 400
    timone = timone_from_key(key)
    d      = resolve_week_dir(timone) if timone else DATA_DIR
    path   = d / f'{key}.json'
    if path.exists():
        return jsonify(json.loads(path.read_text('utf-8')))
    return jsonify({'rows': []})


def _versioni_di(path: pathlib.Path) -> list[tuple[str, pathlib.Path]]:
    """Copie di backup di `path`: (fonte, file). Regex esatta sullo stem,
    così 'dipiu' non prende le copie di 'dipiu_cover'."""
    bak_dir = path.parent / '_backup'
    out = []
    for fonte, d, rx in (('recente', bak_dir, _BAK_RECENTE_RE),
                         ('giorno', bak_dir / '_daily', _BAK_GIORNO_RE)):
        if not d.is_dir():
            continue
        for f in d.glob(f'{path.stem}_*.json'):
            m = rx.match(f.name)
            if m and m.group('stem') == path.stem:
                out.append((fonte, f))
    return out

def _riassunto_righe(rows: list) -> dict:
    compilate = [r for r in rows if isinstance(r, dict) and not r.get('_separator')
                 and any((r.get(c) or '').strip() for c in ('titolo', 'personaggio', 'trama'))]
    return {
        'compilate': len(compilate),
        'anteprima': [{'codice': r.get('codice', ''), 'titolo': r.get('titolo', ''),
                       'personaggio': r.get('personaggio', '')} for r in compilate],
    }


@app.route('/api/versioni/<key>')
def versioni(key):
    """Solo admin: versioni salvate di un timone/giorno (5 recenti + 1 al giorno)."""
    if session.get('ruolo') != 'admin':
        return jsonify({'error': 'solo admin'}), 403
    if not VALID_KEY.match(key):
        return jsonify({'error': 'chiave non valida'}), 400
    timone = timone_from_key(key)
    d      = resolve_week_dir(timone) if timone else DATA_DIR
    path   = d / f'{key}.json'
    elenco = []
    candidati = [('attuale', path)] if path.exists() else []
    for fonte, f in candidati + _versioni_di(path):
        try:
            rows = json.loads(f.read_text('utf-8')).get('rows', [])
        except Exception:
            continue   # copia illeggibile: non proporla
        elenco.append({'id': f.name if fonte != 'attuale' else '', 'fonte': fonte,
                       'mtime': f.stat().st_mtime, **_riassunto_righe(rows)})
    elenco.sort(key=lambda v: v['mtime'], reverse=True)
    return jsonify({'versioni': elenco})


@app.route('/api/ripristina/<key>', methods=['POST'])
def ripristina(key):
    """Solo admin: rimette una versione di backup. La versione attuale finisce
    tra le copie recenti (via _atomic_write), quindi il ripristino è annullabile."""
    if session.get('ruolo') != 'admin':
        return jsonify({'error': 'solo admin'}), 403
    if not VALID_KEY.match(key):
        return jsonify({'error': 'chiave non valida'}), 400
    nome = (request.get_json(force=True, silent=True) or {}).get('id', '')
    timone = timone_from_key(key)
    d      = resolve_week_dir(timone) if timone else DATA_DIR
    path   = d / f'{key}.json'
    scelta = next((f for _, f in _versioni_di(path) if f.name == nome), None)
    if not scelta:
        return jsonify({'error': 'versione non trovata'}), 404
    try:
        data = json.loads(scelta.read_text('utf-8'))
        if not isinstance(data.get('rows'), list):
            raise ValueError('rows mancante')
    except Exception:
        return jsonify({'error': 'versione illeggibile'}), 422
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))
    print(f'[RIPRISTINO] {path.parent.name}/{key} ← {scelta.name}')
    return jsonify({'ok': True, 'mtime': path.stat().st_mtime})


@app.route('/api/mtime/<key>')
def data_mtime(key):
    if not VALID_KEY.match(key):
        return jsonify({'error': 'chiave non valida'}), 400
    timone = timone_from_key(key)
    d      = resolve_week_dir(timone) if timone else DATA_DIR
    path   = d / f'{key}.json'
    return jsonify({'mtime': path.stat().st_mtime if path.exists() else None})


@app.route('/api/list')
def list_timoni():
    week_param = request.args.get('week', '').strip()
    saved = {}
    for timone in KNOWN_TIMONI:
        if week_param and re.match(r'^\d{4}-\d{2}-\d{2}$', week_param):
            wid = week_param
        else:
            wid = (get_week_meta(timone).get('week_id') or '').strip()
        if not wid:
            continue   # nessuna settimana impostata, nulla da contare
        d      = DATA_DIR / wid
        prefix = timone + '_'
        for f in d.glob('*.json'):
            # considera solo i file che appartengono a questo timone
            if not (f.stem == timone or f.stem.startswith(prefix)):
                continue
            try:
                data = json.loads(f.read_text('utf-8'))
                rows = data.get('rows', [])
                saved[f.stem] = {
                    'total':       len(rows),
                    'gialli':      sum(1 for r in rows if r.get('colore') == 'giallo'),
                    'rossi':       sum(1 for r in rows if r.get('colore') == 'rosso'),
                    'da_lavorare': sum(1 for r in rows if not r.get('spunta') and not r.get('_separator')),
                }
            except Exception:
                pass
    return jsonify(saved)


# ── Gestione settimana ────────────────────────────────────────────────────────

@app.route('/api/week/<timone>', methods=['GET'])
def get_week(timone):
    if timone not in KNOWN_TIMONI:
        return jsonify({'error': 'timone non valido'}), 400
    return jsonify(get_week_meta(timone))


@app.route('/api/week/<timone>', methods=['POST'])
def set_week(timone):
    if _sola_lettura(): return jsonify({'error': 'Accesso in sola lettura'}), 403
    if timone not in KNOWN_TIMONI:
        return jsonify({'error': 'timone non valido'}), 400
    body    = request.get_json(force=True, silent=True) or {}
    dal     = body.get('dal', '').strip()
    al      = body.get('al', '').strip()
    current = get_week_meta(timone)
    new_wid = dal   # la data di inizio è l'identificatore della settimana
    changed = new_wid != current.get('week_id', '')
    new_meta = {'dal': dal, 'al': al, 'week_id': new_wid}
    set_week_meta(timone, new_meta)
    if new_wid:
        (DATA_DIR / new_wid).mkdir(exist_ok=True)
        set_week_chiusa_flag(timone, new_wid, False)  # impostare come globale rimuove il flag chiusa
    chiusa = is_week_chiusa(timone, new_wid) if new_wid else False
    return jsonify({'ok': True, 'changed': changed, 'chiusa': chiusa, **new_meta})


@app.route('/api/week/<timone>/chiudi', methods=['POST'])
def chiudi_week(timone):
    if _sola_lettura(): return jsonify({'error': 'Accesso in sola lettura'}), 403
    if session.get('ruolo') not in ('editor', 'admin'):
        return jsonify({'error': 'Solo editor e admin possono chiudere le settimane'}), 403
    if timone not in KNOWN_TIMONI:
        return jsonify({'error': 'timone non valido'}), 400
    week_id = get_week_meta(timone).get('week_id', '')
    if week_id:
        set_week_chiusa_flag(timone, week_id, True)
    return jsonify({'ok': True})


@app.route('/api/week/<timone>/chiudi-archiviata', methods=['POST'])
def chiudi_week_archiviata(timone):
    if session.get('ruolo') not in ('editor', 'admin'):
        return jsonify({'error': 'Solo editor e admin possono chiudere le settimane'}), 403
    if timone not in KNOWN_TIMONI:
        return jsonify({'error': 'timone non valido'}), 400
    body = request.get_json(force=True, silent=True) or {}
    week_id = body.get('week_id', '').strip()
    if not week_id or not re.match(r'^\d{4}-\d{2}-\d{2}$', week_id):
        return jsonify({'error': 'week_id non valido'}), 400
    if week_id == get_week_meta(timone).get('week_id', ''):
        return jsonify({'error': 'Usa /chiudi per la settimana corrente'}), 400
    set_week_chiusa_flag(timone, week_id, True)
    return jsonify({'ok': True})


@app.route('/api/copia-titoli/<key>')
def copia_titoli(key):
    """Restituisce i soli titoli (senza personaggi) dalla settimana precedente,
    pronti per essere importati come righe 'copiato' nella settimana corrente."""
    if not VALID_KEY.match(key):
        return jsonify({'error': 'chiave non valida'}), 400
    timone = timone_from_key(key)
    if not timone:
        return jsonify({'error': 'timone non valido'}), 400

    req_wid = request.args.get('week', '').strip()
    if req_wid and re.match(r'^\d{4}-\d{2}-\d{2}$', req_wid):
        current_wid = req_wid
    else:
        current_wid = (get_week_meta(timone).get('week_id') or '').strip()

    # La settimana precedente è sempre esattamente 7 giorni prima.
    prev_wid = None
    if current_wid:
        try:
            prev_date = date_.fromisoformat(current_wid) - timedelta(days=7)
            prev_wid = prev_date.isoformat()
        except Exception:
            pass

    if not prev_wid:
        return jsonify({'rows': [], 'prev_week': None})

    prev_path = DATA_DIR / prev_wid / f'{key}.json'
    if not prev_path.exists():
        return jsonify({'rows': [], 'prev_week': prev_wid})

    try:
        data = json.loads(prev_path.read_text('utf-8'))
        rows = data.get('rows', [])
        copied = [
            {
                'codice':      r.get('codice', ''),
                'titolo':      r.get('titolo', ''),
                'tipo':        r.get('tipo', ''),
                'orario':      r.get('orario', ''),
                'canale':      r.get('canale', ''),
                'personaggio': r.get('personaggio', ''),
            }
            for r in rows
            if not r.get('_separator') and (r.get('titolo') or r.get('personaggio'))
        ]
        return jsonify({'rows': copied, 'prev_week': prev_wid})
    except Exception:
        return jsonify({'rows': [], 'prev_week': prev_wid})


@app.route('/api/copy-target-list/<testata>')
def copy_target_list(testata):
    """Elenca le righe di destinazione candidate per la copia riga.
    - Per timoni TV: legge data/{week_id}/{testata}_{giorno}.json (404 se non esiste).
    - Per riviste: prova data/{week_id}/{testata}.json; se non esiste ripiega sul
      file più recente della stessa rivista (template read-only) e filtra per giorno.
      Se nessun file rivista esiste in alcuna settimana → 404.
    Sola lettura: non scrive mai.
    """
    if testata not in KNOWN_TIMONI:
        return jsonify({'error': 'testata non valida'}), 400
    week_id = request.args.get('week_id', '').strip()
    giorno  = request.args.get('giorno', '').strip().lower()
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', week_id):
        return jsonify({'error': 'week_id non valido'}), 400

    is_rivista = testata in _RIVISTE
    is_template = False

    if is_rivista:
        path = DATA_DIR / week_id / f'{testata}.json'
        if not path.exists():
            # ripiega sul file rivista più recente in un'altra settimana
            candidates = [
                p for p in DATA_DIR.glob(f'*/{testata}.json')
                if p.parent.name != week_id
                and re.match(r'^\d{4}-\d{2}-\d{2}$', p.parent.name)
                and '_backup' not in str(p)
            ]
            candidates.sort(key=lambda p: p.parent.name, reverse=True)
            if not candidates:
                return jsonify({'error': 'nessun template disponibile', 'no_template': True}), 404
            path = candidates[0]
            is_template = True
    else:
        if not giorno:
            return jsonify({'error': 'giorno mancante'}), 400
        path = DATA_DIR / week_id / f'{testata}_{giorno}.json'
        if not path.exists():
            return jsonify({'error': 'timone destinazione senza dati per questa settimana', 'no_file': True}), 404

    try:
        content = json.loads(path.read_text('utf-8'))
    except Exception:
        return jsonify({'error': 'errore lettura file'}), 500

    rows = content.get('rows', [])

    if is_rivista:
        gLabel = _GIORNO_LABEL.get(giorno)
        rows_with_giorno = [r for r in rows if r.get('giorno')]
        if gLabel and rows_with_giorno:
            rows = [r for r in rows if r.get('giorno') == gLabel]

    return jsonify({'ok': True, 'rows': rows, 'template': is_template})


@app.route('/api/copy-row', methods=['POST'])
def copy_row():
    if _sola_lettura(): return jsonify({'error': 'Accesso in sola lettura'}), 403
    body          = request.get_json(force=True, silent=True) or {}
    from_key      = body.get('from_key', '')
    to_key        = body.get('to_key', '')
    row_id        = body.get('row_id', '')
    target_codice = body.get('target_codice')   # codice della riga dest. da riempire
    week_id       = body.get('week_id', '').strip()
    force         = bool(body.get('force', False))

    if not VALID_KEY.match(from_key) or not VALID_KEY.match(to_key):
        return jsonify({'error': 'chiave non valida'}), 400

    to_timone = timone_from_key(to_key)
    if to_timone and _is_global_week_chiusa(to_timone):
        return jsonify({'error': 'settimana chiusa', 'chiusa': True}), 403

    if week_id and re.match(r'^\d{4}-\d{2}-\d{2}$', week_id):
        d = DATA_DIR / week_id
        d.mkdir(exist_ok=True)
    else:
        from_timone = timone_from_key(from_key)
        d = week_data_dir(from_timone) if from_timone else DATA_DIR

    from_path = d / f'{from_key}.json'
    to_path   = d / f'{to_key}.json'

    if not to_path.exists():
        return jsonify({'error': 'timone destinazione senza dati per questa settimana', 'no_file': True}), 404

    try:
        from_data = json.loads(from_path.read_text('utf-8')) if from_path.exists() else {'rows': []}
    except Exception:
        from_data = {'rows': []}

    row = next((r for r in from_data.get('rows', []) if r.get('id') == row_id), None)
    if row is None:
        return jsonify({'error': 'riga non trovata'}), 404

    try:
        to_data = json.loads(to_path.read_text('utf-8'))
    except Exception:
        return jsonify({'error': 'errore lettura file destinazione'}), 500

    _COPY_FIELDS = ('titolo', 'personaggio', 'orario', 'canale', 'tipo', 'anno', 'stagione', 'trama', 'note')
    _WORKED_FIELDS = ('titolo', 'personaggio', 'trama')
    _TIPO_PLACEHOLDER = 'Programma TV'  # default che applyTemplate imposta a ogni riga nuova

    if not target_codice:
        return jsonify({'error': 'riga di destinazione non specificata'}), 400

    rows = to_data.get('rows', [])
    target = next((r for r in rows if r.get('codice') == target_codice), None)
    if target is None:
        return jsonify({'error': 'riga di destinazione non trovata'}), 404

    # Protezione a livello di riga: se il target ha già uno dei tre campi cardine
    # (titolo/personaggio/trama) è "lavorato". Senza force, blocca del tutto.
    # Con force (utente ha confermato nel popup), sovrascrive.
    if not force and any(target.get(f, '') for f in _WORKED_FIELDS):
        current = {f: target.get(f, '') for f in _WORKED_FIELDS if target.get(f, '')}
        return jsonify({'error': 'riga già lavorata', 'worked': True, 'current': current}), 409

    copied  = []
    skipped = []
    if force:
        # Sovrascrittura completa: tutti i campi sorgente non vuoti sovrascrivono il target
        for f in _COPY_FIELDS:
            src_val = row.get(f, '')
            if src_val:
                target[f] = src_val
                copied.append(f)
    else:
        # Merge campo-per-campo: scrivi solo se target è vuoto (mai sovrascrivere)
        for f in _COPY_FIELDS:
            src_val = row.get(f, '')
            if not src_val:
                continue
            tgt_val = target.get(f, '')
            # 'Programma TV' su tipo del target è il default di applyTemplate, non un
            # dato utente: va trattato come vuoto per permettere alla sorgente di
            # sovrascriverlo (es. source è Film, target è al default → deve diventare Film).
            if f == 'tipo' and tgt_val == _TIPO_PLACEHOLDER:
                tgt_val = ''
            if tgt_val:
                skipped.append(f)
            else:
                target[f] = src_val
                copied.append(f)

    if not copied:
        return jsonify({'ok': True, 'copied': [], 'skipped': skipped, 'no_changes': True})

    to_data['rows'] = rows
    _atomic_write(to_path, json.dumps(to_data, ensure_ascii=False, indent=2))
    return jsonify({'ok': True, 'copied': copied, 'skipped': skipped})


@app.route('/api/week/<timone>/riapri', methods=['POST'])
def riapri_week(timone):
    if session.get('ruolo') not in ('editor', 'admin'):
        return jsonify({'ok': False, 'error': 'non autorizzato'}), 403
    if timone not in KNOWN_TIMONI:
        return jsonify({'error': 'timone non valido'}), 400
    body = request.get_json(force=True, silent=True) or {}
    week_id = body.get('week_id') or get_week_meta(timone).get('week_id', '')
    if week_id:
        set_week_chiusa_flag(timone, week_id, False)
    return jsonify({'ok': True})


@app.route('/api/archive/<timone>')
def list_archive(timone):
    if timone not in KNOWN_TIMONI:
        return jsonify({'error': 'timone non valido'}), 400
    current_wid = (get_week_meta(timone).get('week_id') or '').strip()
    weeks = []
    for d in sorted(DATA_DIR.iterdir(), reverse=True):
        if not d.is_dir() or d.name.startswith('_') or d.name == current_wid:
            continue
        try:
            dal = date_.fromisoformat(d.name)
        except ValueError:
            continue
        has_data = any(
            f.stem == timone or f.stem.startswith(timone + '_')
            for f in d.glob('*.json')
        )
        if has_data:
            al = dal + timedelta(days=6)
            weeks.append({'week_id': d.name, 'dal': d.name, 'al': al.isoformat(),
                          'chiusa': is_week_chiusa(timone, d.name)})
    return jsonify(weeks)


# ── Settimane applicate (tracking per "Altre settimane") ──────────────────────

def _applicate_path(timone: str) -> pathlib.Path:
    return WEEKS_DIR / f'applicate_{timone}.json'

def get_applicate(timone: str) -> list:
    p = _applicate_path(timone)
    try:
        return json.loads(p.read_text('utf-8')) if p.exists() else []
    except Exception:
        return []

def add_applicata(timone: str, week_id: str) -> None:
    ids = get_applicate(timone)
    if week_id not in ids:
        ids.append(week_id)
        _applicate_path(timone).write_text(json.dumps(ids), encoding='utf-8')


@app.route('/api/week/<timone>/segna-applicata', methods=['POST'])
def segna_applicata(timone):
    if _sola_lettura(): return jsonify({'ok': False}), 403
    if timone not in KNOWN_TIMONI:
        return jsonify({'error': 'timone non valido'}), 400
    body = request.get_json(force=True, silent=True) or {}
    week_id = body.get('week_id', '').strip()
    if week_id and re.match(r'^\d{4}-\d{2}-\d{2}$', week_id):
        add_applicata(timone, week_id)
    return jsonify({'ok': True})


@app.route('/api/week/<timone>/applicate')
def list_applicate(timone):
    if timone not in KNOWN_TIMONI:
        return jsonify({'error': 'timone non valido'}), 400
    current_wid = get_week_meta(timone).get('week_id', '')
    ids = [w for w in get_applicate(timone) if w != current_wid and not is_week_chiusa(timone, w)]
    return jsonify({'week_ids': ids})


@app.route('/api/archive/load/<week_id>/<key>')
def archive_load(week_id, key):
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', week_id):
        return jsonify({'error': 'week_id non valido'}), 400
    if not VALID_KEY.match(key):
        return jsonify({'error': 'chiave non valida'}), 400
    path = DATA_DIR / week_id / f'{key}.json'
    if path.exists():
        return jsonify(json.loads(path.read_text('utf-8')))
    return jsonify({'rows': []})


# ── Ricerca in archivio (sola lettura) ────────────────────────────────────────
# Cerca titolo/personaggio in tutte le settimane passate (chiuse o no) delle
# testate visibili all'utente. Per ogni file teniamo in memoria solo i campi che
# servono, ricalcolati quando il file cambia (chiave: mtime + dimensione).
_RICERCA_CAMPI = ('codice', 'titolo', 'personaggio', 'canale', 'orario', 'giorno')
_ricerca_cache: dict[str, tuple[int, int, list]] = {}
_ricerca_lock  = threading.Lock()

def _norm_ricerca(s: str) -> str:
    s = unicodedata.normalize('NFKD', s or '')
    return ''.join(c for c in s if not unicodedata.combining(c)).lower()

def _righe_ricerca(path: pathlib.Path) -> list:
    st = path.stat()
    k  = str(path)
    with _ricerca_lock:
        hit = _ricerca_cache.get(k)
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    try:
        rows = json.loads(path.read_text('utf-8')).get('rows', [])
    except Exception:
        rows = []
    righe = []
    for r in rows:
        if not isinstance(r, dict) or r.get('_separator'):
            continue
        if not (r.get('titolo') or r.get('personaggio')):
            continue
        riga = {c: str(r.get(c) or '').strip() for c in _RICERCA_CAMPI}
        riga['_cerca'] = _norm_ricerca(riga['titolo'] + ' ' + riga['personaggio'])
        righe.append(riga)
    with _ricerca_lock:
        _ricerca_cache[k] = (st.st_mtime_ns, st.st_size, righe)
    return righe

@app.route('/api/archive/search')
def archive_search():
    parole = _norm_ricerca(request.args.get('q', '')).split()
    if not parole or len(''.join(parole)) < 2:
        return jsonify({'risultati': [], 'troppi': False, 'canali': []})
    ruolo   = session.get('ruolo', '')
    visibili = set(KNOWN_TIMONI) if ruolo == 'admin' else set(TIMONI_ATTIVI) & KNOWN_TIMONI
    # filtri facoltativi: una sola testata, un solo canale
    filtro_timone = request.args.get('timone', '').strip()
    if filtro_timone:
        visibili &= {filtro_timone}
    filtro_canale = request.args.get('canale', '').strip().upper()
    correnti = {t: (get_week_meta(t).get('week_id') or '').strip() for t in visibili}
    LIMITE = 300
    risultati = []
    troppi = False
    canali: dict[str, list] = {}  # canali in cui compare la ricerca (prima del filtro canale): MAIUSC → [nome, righe]
    for d in sorted(DATA_DIR.iterdir(), reverse=True):
        if not d.is_dir() or not re.match(r'^\d{4}-\d{2}-\d{2}$', d.name):
            continue
        for f in sorted(d.glob('*.json')):
            key = f.stem
            timone = timone_from_key(key)
            if not VALID_KEY.match(key) or timone not in visibili:
                continue
            # solo settimane passate: la corrente e le successive si aprono dall'app
            if correnti[timone] and d.name >= correnti[timone]:
                continue
            for r in _righe_ricerca(f):
                if not all(p in r['_cerca'] for p in parole):
                    continue
                canale = r['canale'].upper()
                if canale:
                    canali.setdefault(canale, [r['canale'], 0])[1] += 1
                if filtro_canale and canale != filtro_canale:
                    continue
                if len(risultati) < LIMITE:
                    risultati.append({**{c: r[c] for c in _RICERCA_CAMPI},
                                      'week_id': d.name, 'key': key, 'timone': timone,
                                      'chiusa': is_week_chiusa(timone, d.name)})
                else:
                    troppi = True
    return jsonify({'risultati': risultati, 'troppi': troppi,
                    'canali': sorted(canali.values())})


@app.route('/autocomplete_titoli', methods=['POST'])
def autocomplete_titoli():
    global _et50_ok
    data = request.json or {}
    q = data.get('q', '').strip()
    if len(q) < 2:
        return jsonify([])
    if not _et50_ok:
        et50_login()

    def _query():
        return _et50.post(f'{ET50_BASE}/vfilmpgmtv/custom/findAllCustom',
                          json={'term': q}, timeout=10)
    try:
        r = _query()
        if r.status_code == 401:
            _et50_ok = False
            et50_login()
            r = _query()
        if r.status_code != 200:
            return jsonify([])
        suggestions = [
            {
                'titolo':   item.get('titolo', ''),
                'tipo':     item.get('tipo', ''),
                'codtipo':  item.get('codtipo', ''),
                'anno':     item.get('annoedizione'),
                'edizione': item.get('edizione', ''),
            }
            for item in r.json()[:20]
            if item.get('titolo')
        ]
        return jsonify(suggestions)
    except Exception as e:
        print(f'[AC] Errore: {e}')
        return jsonify([])


def _cast_da_titolo(titolo: str) -> list:
    """Cerca il titolo in InfoTv (TV, film, sport) e restituisce i nomi del cast."""
    body = {
        "text": titolo,
        "film": True, "tv": True, "personaggi": False, "sport": True,
        "filter": "1", "scheda": True, "foto": False,
        "tvmenu": False, "onlyfoto": False, "usableByTvmenu": False,
        "incomplete": False, "parameters": [], "area": None,
    }
    try:
        r = _prjdia.post(PRJDIA_SEARCH_API, json=body, timeout=8)
        if r.status_code != 200:
            return []
        data = r.json()
        titolo_low = titolo.lower()
        for chiave in ('listaSchedeTv', 'listaSchedeCinema', 'listaSchedeSport'):
            shows = data.get(chiave, [])
            if not shows:
                continue
            match = next(
                (s for s in shows if (s.get('titolo') or '').lower() == titolo_low),
                next((s for s in shows if len(s.get('titolo') or '') >= 5
                      and (s.get('titolo') or '').lower() in titolo_low), None)
            )
            if match is None:
                continue
            cast_str = match.get('cast') or ''
            print(f'[AC-P CAST/{chiave}] show={match.get("titolo")!r} cast={cast_str[:120]!r}')
            nomi = [p.strip() for p in cast_str.split(';') if p.strip()]
            if nomi:
                return nomi
        return []
    except Exception as e:
        print(f'[AC-P CAST] errore: {e}')
        return []


@app.route('/autocomplete_personaggi', methods=['POST'])
def autocomplete_personaggi():
    global _prjdia_ok
    data = request.json or {}
    q      = data.get('q', '').strip()
    titolo = data.get('titolo', '').strip()
    if len(q) < 2:
        return jsonify([])
    if not _prjdia_ok:
        prjdia_login()

    body_p = {
        "text": q,
        "film": False, "tv": False, "personaggi": True, "sport": False,
        "filter": "1", "scheda": True, "foto": False,
        "tvmenu": False, "onlyfoto": False, "usableByTvmenu": False,
        "incomplete": False, "parameters": [], "area": None,
    }

    try:
        r = _prjdia.post(PRJDIA_SEARCH_API, json=body_p, timeout=10)
        if r.status_code == 401:
            _prjdia_ok = False
            prjdia_login()
            r = _prjdia.post(PRJDIA_SEARCH_API, json=body_p, timeout=10)
        if r.status_code != 200:
            return jsonify([])

        seen = set()
        suggestions = []

        # ── 1. schede personaggio autonome ────────────────────────────────────
        for item in r.json().get('listaSchedePersonaggi', []):
            nome = _invert_nome(item.get('nomearte') or item.get('nomeanagrafico') or '')
            if nome and nome not in seen:
                seen.add(nome)
                suggestions.append({
                    'nome':        nome,
                    'professione': (item.get('professione') or '').strip(),
                })

        # ── 2. cast dallo show del titolo corrente (sempre, se disponibile) ────
        if titolo:
            q_low = q.lower()
            for nome in _cast_da_titolo(titolo):
                if nome and q_low in nome.lower() and nome not in seen:
                    seen.add(nome)
                    suggestions.append({'nome': nome, 'professione': ''})

        return jsonify(suggestions[:20])
    except Exception as e:
        print(f'[AC-P] Errore: {e}')
        return jsonify([])


@app.route('/tif_thumb')
def tif_thumb():
    cartella  = request.args.get('cartella', '').strip()
    codice    = request.args.get('codice', '').strip()
    scontorno = request.args.get('scontorno', '0') == '1'
    path = _safe_path(cartella, codice)
    if not path:
        return '', 400
    path_lower = _safe_path(cartella, codice.lower())
    is_scont   = '_scont' in codice.lower() or scontorno

    def _do():
        if is_scont:
            actual = None
            if scontorno and '_scont' not in codice.lower():
                # tutti_scont: file _scont cercati via scandir con prefix match
                # (bypass SMB stat cache per file appena comparsi); canvas come fallback
                # strip _NEW suffix (marker UI) prima di costruire il prefix
                codice_lc = codice.lower()
                base_lc = codice_lc[:-4] if codice_lc.endswith('_new') else codice_lc
                prefix = base_lc + '_scont'
            else:
                prefix = codice.lower()
                if prefix.endswith('_new'):
                    prefix = prefix[:-4]
            scont_found: dict[str, str] = {}
            try:
                with os.scandir(cartella) as it:
                    for entry in it:
                        nl = entry.name.lower()
                        stem, ext = os.path.splitext(nl)
                        if ext in ('.psd', '.jpg', '.jpeg'):
                            # strip _new dal stem (come fa tif_mtime) per matchare lun_03_scont_new.psd
                            match_stem = stem[:-4] if stem.endswith('_new') else stem
                            if _stem_matches(match_stem, prefix):
                                scont_found.setdefault(ext, entry.path)
            except OSError:
                pass
            for ext in ('.psd', '.jpg', '.jpeg'):
                if ext in scont_found:
                    actual = scont_found[ext]
                    break
            if actual is None and scontorno and '_scont' not in codice.lower():
                # fallback canvas (file senza _scont)
                for ext in ('.psd', '.jpg', '.jpeg'):
                    for base in (codice, codice.lower()):
                        p = os.path.join(cartella, base + ext)
                        if os.path.isfile(p):
                            actual = p
                            break
                    if actual:
                        break
        else:
            actual = path if os.path.isfile(path) else (path_lower if path_lower and os.path.isfile(path_lower) else None)
        if actual is None:
            return None
        ext = pathlib.Path(actual).suffix.lower()
        if ext == '.psd':
            # il PSD si elabora fuori da _io_pool, nella coda dedicata (vedi _psd_thumb_cached)
            return actual
        else:
            with Image.open(actual) as img:
                img.thumbnail((192, 144))
                buf = io.BytesIO()
                img.convert('RGB').save(buf, format='JPEG', quality=85)
                buf.seek(0)
                return buf.read()
    try:
        data = _smb_call(_do)
    except FuturesTimeoutError:
        print(f'[THUMB] timeout SMB: {path}')
        return '', 503
    except Exception as e:
        print(f'[THUMB] {e}')
        return '', 500
    try:
        if isinstance(data, str):
            data = _psd_thumb_cached(data, 192, (192, 144), 85)
        if data is None:
            return '', 404
        return Response(data, mimetype='image/jpeg', headers={'Cache-Control': 'no-cache'})
    except FuturesTimeoutError:
        print(f'[THUMB] PSD ancora in coda: {path}')
        return '', 503
    except Exception as e:
        print(f'[THUMB] {e}')
        return '', 500




def _stem_matches(stem: str, prefix: str) -> bool:
    """True se lo stem del file (senza estensione, minuscolo) corrisponde al prefisso del codice.
    Accetta suffissi come ' (2026)' o ' (s1)' ma rifiuta caratteri alfanumerici o '_' subito dopo."""
    if stem == prefix:
        return True
    if not stem.startswith(prefix):
        return False
    c = stem[len(prefix)]
    return c != '_' and not c.isalnum()


@app.route('/tif_mtime', methods=['POST'])
def tif_mtime():
    data        = request.json or {}
    files       = data.get('files', [])
    tutti_scont = bool(data.get('scontorni', False))

    # Raggruppa per cartella: una sola scandir per directory evita la
    # incoerenza tra la cache degli attributi e quella delle directory di macOS SMB.
    by_cartella: dict[str, list[str]] = {}
    for f in files:
        cartella = f.get('cartella', '')
        codice   = f.get('codice', '')
        if cartella and codice:
            by_cartella.setdefault(cartella, []).append(codice)

    def _scan_dir(cartella: str, codici: list[str]) -> tuple[dict[str, int | None], list[str]]:
        SCONT_EXTS = {'.psd', '.jpg', '.jpeg'}
        tif_exact: dict[str, str] = {}
        scont_prefixes: list[tuple[str, str]] = []  # (prefix_lc, codice)

        for c in codici:
            tif_exact[c.lower() + '.tif'] = c
            if '_scont' in c.lower() or tutti_scont:
                if tutti_scont and '_scont' not in c.lower():
                    # Per tutti_scont: traccia solo i file _scont, non il canvas
                    prefix = c.lower() + '_scont'
                else:
                    prefix = c.lower()
                scont_prefixes.append((prefix, c))

        out = {c: None for c in codici}
        new_set: set[str] = set()
        # Codici _scont che hanno ANCHE un .tif con lo stesso nome (es. DipiùTV lun_3c_scont.tif,
        # mer_3b_scont.tif: voluti). La data del .tif non deve coprire quella del PSD/JPG:
        # alla fine si prende la più recente tra le due.
        tif_scont: dict[str, int] = {}
        try:
            with os.scandir(cartella) as it:
                for entry in it:
                    name_lc = entry.name.lower()
                    # .tif: match esatto
                    c = tif_exact.get(name_lc)
                    if c is not None:
                        try:
                            mt = round(entry.stat(follow_symlinks=False).st_mtime)
                            if '_scont' in c.lower():
                                tif_scont[c] = mt
                            else:
                                out[c] = mt
                        except OSError:
                            pass
                        continue
                    # scont: prefix match (accetta suffissi anno/stagione come " (2026)" o " (s1)")
                    if not scont_prefixes:
                        continue
                    stem_lc, ext_lc = os.path.splitext(name_lc)
                    if ext_lc not in SCONT_EXTS:
                        continue
                    is_new = stem_lc.endswith('_new')
                    base_stem = stem_lc[:-4] if is_new else stem_lc
                    for prefix, c in scont_prefixes:
                        if _stem_matches(base_stem, prefix):
                            if is_new:
                                new_set.add(c)
                                try:
                                    out[c] = round(entry.stat(follow_symlinks=False).st_mtime)
                                except OSError:
                                    pass
                            elif out[c] is None:
                                try:
                                    out[c] = round(entry.stat(follow_symlinks=False).st_mtime)
                                except OSError:
                                    pass
                            break
        except OSError:
            pass
        for c, mt in tif_scont.items():
            out[c] = mt if out[c] is None else max(out[c], mt)
        return out, list(new_set)

    result: dict[str, int | None] = {}
    new_codici: list[str] = []
    futures = {
        _io_pool.submit(_scan_dir, cartella, codici): cartella
        for cartella, codici in by_cartella.items()
    }
    for future in futures:
        try:
            mtimes, news = future.result(timeout=8)
            result.update(mtimes)
            new_codici.extend(news)
        except Exception:
            pass
    return jsonify({**result, '_new': new_codici})



@app.route('/tlp_thumb')
def tlp_thumb():
    rel = request.args.get('rel', '').strip()
    if not rel or '..' in rel:
        return '', 400
    path = str(TLP_SCONTORNI / rel)
    try:
        pathlib.Path(path).resolve().relative_to(TLP_SCONTORNI.resolve())
    except ValueError:
        return '', 400
    if not os.path.isfile(path):
        return '', 404

    ext = pathlib.Path(path).suffix.lower()
    if ext == '.psd':
        try:
            jpeg = _psd_thumb_cached(path, 100, (100, 75), 80)
            if jpeg:
                return Response(jpeg, mimetype='image/jpeg',
                                headers={'Cache-Control': 'max-age=3600'})
        except FuturesTimeoutError:
            print(f'[TLP_THUMB] PSD ancora in coda: {path}')
            return '', 503
        except Exception as e:
            print(f'[TLP_THUMB psd] {e}')
    else:
        try:
            with Image.open(path) as img:
                img.thumbnail((100, 75))
                buf = io.BytesIO()
                img.convert('RGB').save(buf, format='JPEG', quality=80)
                buf.seek(0)
                return Response(buf.read(), mimetype='image/jpeg',
                                headers={'Cache-Control': 'max-age=3600'})
        except Exception as e:
            print(f'[TLP_THUMB PIL] {e}')
    return '', 404


@app.route('/cerca_scontorno_titolo', methods=['POST'])
def cerca_scontorno_titolo():
    if session.get('ruolo') not in ('editor', 'admin'):
        return jsonify({'error': 'non autorizzato'}), 403
    data      = request.json or {}
    titolo    = data.get('titolo', '').strip()
    categoria = data.get('categoria', '').strip()
    if not titolo or categoria not in CATEGORIE_TLP:
        return jsonify({'results': [], 'error': 'parametri mancanti'}), 400

    cartella = TLP_SCONTORNI / CATEGORIE_TLP[categoria]
    if not cartella.exists():
        return jsonify({'results': [], 'error': 'cartella non trovata'})

    titolo_lower = unicodedata.normalize('NFC', strip_articolo(titolo)).lower()
    is_serie = categoria in ('serie', 'soap', 'cartoni')
    results: list[dict] = []
    try:
        for f in cartella.rglob('*'):
            if f.suffix.lower() not in ('.psd', '.jpg', '.jpeg'):
                continue
            label = f.parent.name if is_serie else f.stem
            nome  = unicodedata.normalize('NFC', strip_articolo(strip_parens(label))).lower()
            if titolo_lower in nome:
                results.append({
                    'path':     str(f),
                    'nome':     label,
                    'relativo': str(f.relative_to(TLP_SCONTORNI)),
                })
    except Exception as e:
        print(f'[CERCA_SCONT_T] {e}')
    results.sort(key=lambda r: pathlib.Path(r['path']).name.lower())
    return jsonify({'results': results})


@app.route('/cerca_scontorno_personaggio', methods=['POST'])
def cerca_scontorno_personaggio():
    if session.get('ruolo') not in ('editor', 'admin'):
        return jsonify({'error': 'non autorizzato'}), 403
    data        = request.json or {}
    personaggio = data.get('personaggio', '').strip()
    if not personaggio:
        return jsonify({'results': [], 'error': 'personaggio mancante'}), 400

    # personaggio qui è la singola parola (cognome) scelta dall'utente nel dropdown
    lettera = personaggio[0].upper() if personaggio else ''
    base    = TLP_SCONTORNI / '__PERSONAGGI'
    lett_d  = base / f'{lettera}_personaggi'
    search  = lett_d if lett_d.exists() else base

    termine = personaggio.lower()
    results: list[dict] = []
    try:
        for f in search.rglob('*'):
            if f.suffix.lower() not in ('.psd', '.jpg', '.jpeg'):
                continue
            if termine in f.stem.lower():
                results.append({
                    'path':     str(f),
                    'nome':     f.stem,
                    'relativo': str(f.relative_to(TLP_SCONTORNI)),
                })
    except Exception as e:
        print(f'[CERCA_SCONT_P] {e}')
    results.sort(key=lambda r: r['nome'].lower())
    return jsonify({'results': results})


@app.route('/apri_scontorno', methods=['POST'])
def apri_scontorno():
    if session.get('ruolo') not in ('editor', 'admin'):
        return jsonify({'ok': False, 'error': 'non autorizzato'}), 403
    data = request.json or {}
    path = data.get('path', '').strip()
    if not path:
        return jsonify({'ok': False, 'error': 'percorso mancante'}), 400
    try:
        pathlib.Path(path).resolve().relative_to(TLP_SCONTORNI.resolve())
    except ValueError:
        return jsonify({'ok': False, 'error': 'percorso non valido'}), 400
    if not os.path.isfile(path):
        return jsonify({'ok': False, 'error': 'file non trovato'}), 404
    try:
        subprocess.Popen(['open', path])
        return jsonify({'ok': True})
    except Exception as e:
        print(f'[APRI_SCONT] {e}')
        return jsonify({'ok': False, 'error': str(e)}), 500




@app.route('/scarica_scontorno')
def scarica_scontorno():
    if session.get('ruolo') not in ('editor', 'admin'):
        return 'non autorizzato', 403
    rel = request.args.get('rel', '').strip()
    if not rel:
        return 'percorso mancante', 400
    try:
        full = (TLP_SCONTORNI / rel).resolve()
        full.relative_to(TLP_SCONTORNI.resolve())
    except ValueError:
        return 'percorso non valido', 400
    if not full.is_file():
        return 'file non trovato', 404
    ext = full.suffix.lower()
    mime = ('image/vnd.adobe.photoshop' if ext == '.psd'
            else 'image/tiff'           if ext in ('.tif', '.tiff')
            else 'image/jpeg')
    return send_file(str(full), mimetype=mime, as_attachment=True, download_name=full.name)


_DIPIU_CARTELLE = {
    'personaggi': 'PERSONAGGI',
    'serie':      'SERIE',
    'soap':       'SOAP',
    'sport':      'SPORT',
}

@app.route('/cerca_fotina_dipiu', methods=['POST'])
def cerca_fotina_dipiu():
    if session.get('ruolo') not in ('editor', 'admin'):
        return jsonify({'error': 'non autorizzato'}), 403
    data        = request.json or {}
    categoria   = data.get('categoria',   '').strip()
    titolo      = data.get('titolo',      '').strip()
    personaggio = data.get('personaggio', '').strip()

    if categoria not in _DIPIU_CARTELLE:
        return jsonify({'results': [], 'error': 'categoria non valida'}), 400

    cartella = TLP_DIPIU_FOTINE / _DIPIU_CARTELLE[categoria]
    if not cartella.exists():
        return jsonify({'results': [], 'error': 'cartella non trovata'})

    results: list[dict] = []
    _NUM_TRAIL = re.compile(r'\d+$')
    try:
        for f in cartella.rglob('*'):
            if f.suffix.lower() != '.tif':
                continue
            stem      = _NUM_TRAIL.sub('', f.stem).strip()
            stem_low  = stem.lower()

            if categoria == 'personaggi':
                if personaggio and personaggio.lower() in stem_low:
                    results.append({'path': str(f), 'nome': f.stem,
                                    'relativo': str(f.relative_to(TLP_SCONTORNI))})

            elif categoria in ('serie', 'soap'):
                tit_key = strip_articolo(titolo).lower()
                if tit_key and tit_key in stem_low:
                    if not personaggio or personaggio.lower() in stem_low:
                        results.append({'path': str(f), 'nome': f.stem,
                                        'relativo': str(f.relative_to(TLP_SCONTORNI))})

            elif categoria == 'sport':
                if personaggio and personaggio.lower() in stem_low:
                    if not titolo or titolo.lower() in stem_low:
                        results.append({'path': str(f), 'nome': f.stem,
                                        'relativo': str(f.relative_to(TLP_SCONTORNI))})
    except Exception as e:
        print(f'[CERCA_FOTINA_DIPIU] {e}')

    results.sort(key=lambda r: r['nome'].lower())
    return jsonify({'results': results})


if __name__ == '__main__':
    _debug = os.environ.get('FLASK_DEBUG', 'false').lower() == 'true'
    _cert = os.environ.get('SSL_CERT')
    _key = os.environ.get('SSL_KEY')
    _ssl = (_cert, _key) if _cert and _key else None
    app.run(host='0.0.0.0', port=5010, debug=_debug, use_reloader=False, ssl_context=_ssl)
