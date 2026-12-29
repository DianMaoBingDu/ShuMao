from flask import Flask, render_template, request, g
from markupsafe import Markup, escape
from urllib.parse import quote, urlsplit
import json
import logging
import sqlite3
import re
import random
import os
import sys
import threading
import time
from convert import (
    decode_pinyin,
    is_cjk_char,
    normalize_pinyin_clean,
    normalize_pinyin_numbered,
    tone_marked_to_numbered,
)

app = Flask(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE = os.path.join(BASE_DIR, 'resources', 'dictionary.db')

MAX_LOG_TEXT_CHARS = 120
_BOT_UA_RE = re.compile(
    r'bot|crawl|spider|slurp|mediapartners|facebookexternalhit|preview|'
    r'curl|wget|python-requests|httpx|go-http-client|headless|uptime|monitor',
    re.IGNORECASE,
)


def _configure_logging():
    log = logging.getLogger('shumao')
    level_name = os.environ.get('LOG_LEVEL', 'INFO').upper()
    level = getattr(logging, level_name, None)
    log.setLevel(level if isinstance(level, int) else logging.INFO)
    if not log.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            logging.Formatter(
                '%(asctime)s %(levelname)-8s %(name)s: %(message)s',
                datefmt='%Y-%m-%d %H:%M:%S',
            )
        )
        log.addHandler(handler)
    log.propagate = False
    return log


logger = _configure_logging()


def _format_log_text(text, max_chars=MAX_LOG_TEXT_CHARS):
    """Format arbitrary text as a single-line, JSON-escaped value keeping CJK readable."""
    if len(text) > max_chars:
        text = text[:max_chars] + '...'
    return json.dumps(text, ensure_ascii=False)


def _get_referrer_tag():
    raw_ref = request.referrer
    if not raw_ref:
        return 'direct'
    try:
        ref_host = (urlsplit(raw_ref).hostname or '').lower()
    except ValueError:
        return None
    if not ref_host:
        return None
    req_host = (urlsplit(f'http://{request.host}').hostname or '').lower()
    if ref_host == req_host:
        return None
    return ref_host


@app.before_request
def _start_request_timer():
    g._req_start = time.perf_counter()


@app.after_request
def _log_request(response):
    if request.endpoint == 'static' or request.path.startswith('/static/'):
        return response

    start = getattr(g, '_req_start', None)
    duration_ms = (time.perf_counter() - start) * 1000 if start is not None else 0.0

    parts = [f'{request.method} {request.path} {response.status_code} {duration_ms:.1f}ms']
    meta = getattr(g, '_log_meta', None)
    if meta:
        for k, v in meta.items():
            parts.append(f'{k}={v}')

    ref = _get_referrer_tag()
    if ref and (
        ref != 'direct'
        or (not meta and response.status_code == 200 and request.endpoint in ('index', 'about', 'search', 'analyze'))
    ):
        parts.append(f'ref={ref}')

    ua = request.user_agent.string or ''
    if ua and _BOT_UA_RE.search(ua):
        parts.append('bot=1')

    logger.info(' '.join(parts))
    return response


# Preload Stanza pipelines in the background shortly after boot so server startup stays instant
# and /analyze requests don't wait on model loading. Set STANZA_PRELOAD=0 to disable.
stanza_model_dir = os.path.join(BASE_DIR, 'resources', 'stanza_resources')
_stanza_pipelines = {}
_stanza_lock = threading.Lock()
_stanza_preload_enabled = os.environ.get('STANZA_PRELOAD', '1').lower() not in ('0', 'false', 'no', 'off')
_stanza_preload_started = False
_stanza_preload_lock = threading.Lock()


def get_stanza_pipeline(model):
    """Lazily import and load the requested Stanza pipeline ('zh-hans' or 'zh-hant')."""
    lang = 'zh-hant' if model == 'hant' else 'zh-hans'
    if lang in _stanza_pipelines:
        return _stanza_pipelines[lang]
    with _stanza_lock:
        if lang in _stanza_pipelines:
            return _stanza_pipelines[lang]
        import stanza
        os.makedirs(stanza_model_dir, exist_ok=True)
        load_start = time.perf_counter()
        logger.info('Loading Stanza pipeline (%s)...', lang)
        pipeline = stanza.Pipeline(
            lang,
            model_dir=stanza_model_dir,
            processors='tokenize,pos',
            download_method=None,
        )
        _stanza_pipelines[lang] = pipeline
        logger.info('Stanza pipeline (%s) loaded in %.1fms', lang, (time.perf_counter() - load_start) * 1000)
        return pipeline


def _preload_stanza_pipelines(delay_seconds=1.0):
    """Warm up installed Stanza pipelines in the background after server boot."""
    if delay_seconds > 0:
        time.sleep(delay_seconds)
    for model, lang in (('hans', 'zh-hans'), ('hant', 'zh-hant')):
        if not os.path.isdir(os.path.join(stanza_model_dir, lang)):
            logger.info('Skipping Stanza preload (%s): model directory not found', lang)
            continue
        try:
            get_stanza_pipeline(model)
        except Exception as e:
            logger.error('Failed to preload Stanza pipeline (%s): %s: %s', lang, type(e).__name__, e)


def _start_stanza_preload():
    global _stanza_preload_started
    if not _stanza_preload_enabled:
        return
    with _stanza_preload_lock:
        if _stanza_preload_started:
            return
        _stanza_preload_started = True
    thread = threading.Thread(
        target=_preload_stanza_pipelines,
        name='stanza-preload',
        daemon=True,
    )
    thread.start()


_start_stanza_preload()

def get_db():
    db = getattr(g, '_database', None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row
    return db

@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, '_database', None)
    if db is not None:
        db.close()

def query_db(query, args=(), one=False):
    cur = get_db().execute(query, args)
    rv = cur.fetchall()
    cur.close()
    return (rv[0] if rv else None) if one else rv

@app.route('/')
def index():
    return render_template('index.html')

def is_variant_entry(definitions):
    """Return True if all slash-separated definitions are variant/cross-reference pointers."""
    defs = [d.strip().lower() for d in (definitions or '').split('/') if d.strip()]
    if not defs:
        return True
    return all(
        d.startswith(('variant of ', 'old variant of ', 'archaic variant of ', 'erhua variant of '))
        for d in defs
    )

def is_secondary_entry(definitions):
    """Return 0 for primary meanings, 1 for surname/bound-only/used-in entries, 2 for pure variants."""
    if is_variant_entry(definitions):
        return 2
    defs = [d.strip().lower() for d in (definitions or '').split('/') if d.strip()]
    if defs and all(d.startswith(('surname ', 'used in ')) for d in defs):
        return 1
    return 0


# Matches CC-CEDICT cross-references like:
#   隻|只[zhi1], 95後|95后[jiu3 wu3 hou4], B型超聲|B型超声[B xing2 chao1 sheng1], 道行[dao4 heng2]
# or standalone numbered pinyin brackets like [pou1]
_XREF_TOKEN = r'(?:[A-Za-z0-9]*[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af][A-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]*)'
_CEDICT_REF_RE = re.compile(
    rf'(?:(?P<trad>{_XREF_TOKEN})\|(?P<simp>{_XREF_TOKEN})|(?P<single>{_XREF_TOKEN}))?\[(?P<pinyin>[^\]]+)\]'
)
_NUMBERED_PINYIN_RE = re.compile(r'^[A-Za-züÜ:,\s\'·0-9-]*[1-5][A-Za-züÜ:,\s\'·0-9-]*$')


def _format_ref_pinyin(raw_pin):
    if _NUMBERED_PINYIN_RE.match(raw_pin):
        return decode_pinyin(raw_pin)
    return raw_pin


@app.template_filter('cedict_refs')
def format_cedict_refs(text):
    """Render CC-CEDICT inline references as safe clickable links with tone-marked pinyin."""
    if not text:
        return ''
    parts = []
    pos = 0
    for m in _CEDICT_REF_RE.finditer(text):
        start, end = m.span()
        if start > pos:
            chunk = str(escape(text[pos:start]))
            chunk = chunk.replace('CL:', '<span class="xref-cl" title="Classifier / measure word">CL:</span>')
            parts.append(chunk)

        trad = m.group('trad')
        simp = m.group('simp')
        single = m.group('single')
        raw_pin = m.group('pinyin')
        pin = _format_ref_pinyin(raw_pin)

        if trad and simp:
            href = '/search?q=' + quote(simp, safe='')
            if trad != simp:
                hanzi_html = (
                    f'<span class="xref-hanzi script-toggle" '
                    f'data-simp="{escape(simp)}" data-trad="{escape(trad)}">{escape(simp)}</span>'
                )
            else:
                hanzi_html = f'<span class="xref-hanzi">{escape(simp)}</span>'
            parts.append(
                f'<a href="{href}" class="xref-link" title="Look up {escape(simp)}">'
                f'{hanzi_html} <span class="xref-pinyin">{escape(pin)}</span></a>'
            )
        elif single:
            href = '/search?q=' + quote(single, safe='')
            parts.append(
                f'<a href="{href}" class="xref-link" title="Look up {escape(single)}">'
                f'<span class="xref-hanzi">{escape(single)}</span> '
                f'<span class="xref-pinyin">{escape(pin)}</span></a>'
            )
        else:
            # Standalone pronunciation bracket like "also pr. [pou1]"
            parts.append(f'<span class="xref-pinyin-inline">[{escape(pin)}]</span>')

        pos = end

    if pos < len(text):
        chunk = str(escape(text[pos:]))
        chunk = chunk.replace('CL:', '<span class="xref-cl" title="Classifier / measure word">CL:</span>')
        parts.append(chunk)

    return Markup(''.join(parts))


@app.template_filter('cedict_plain')
def format_cedict_plain(text):
    """Format CC-CEDICT inline references as readable text with script-toggle spans (safe inside <summary>)."""
    if not text:
        return ''
    parts = []
    pos = 0
    for m in _CEDICT_REF_RE.finditer(text):
        start, end = m.span()
        if start > pos:
            parts.append(str(escape(text[pos:start])))
        trad = m.group('trad')
        simp = m.group('simp')
        single = m.group('single')
        pin = _format_ref_pinyin(m.group('pinyin'))
        if trad and simp:
            if trad != simp:
                parts.append(
                    f'<span class="script-toggle" data-simp="{escape(simp)}" data-trad="{escape(trad)}">'
                    f'{escape(simp)}</span> {escape(pin)}'
                )
            else:
                parts.append(f'{escape(simp)} {escape(pin)}')
        elif single:
            parts.append(f'{escape(single)} {escape(pin)}')
        else:
            parts.append(f'[{escape(pin)}]')
        pos = end
    if pos < len(text):
        parts.append(str(escape(text[pos:])))
    return Markup(''.join(parts))

def get_example_sentences(characters, limit=5):
    """Get example sentences containing the given characters, favoring concise sentences."""
    sql = '''SELECT chinese, english FROM sentences 
             WHERE chinese LIKE ? 
             LIMIT 50'''
    results = query_db(sql, [f"%{characters}%"])
    if not results:
        return []

    # Sample randomly from the top learner-length candidates (closest to ~10 chars)
    ranked = sorted(results, key=lambda r: abs(len(r['chinese']) - 10))
    pool = ranked[:min(len(ranked), max(limit * 4, 12))]
    sample_size = min(limit, len(pool))
    return random.sample(pool, sample_size)


@app.route('/about')
def about():
    return render_template('about.html')

_LEADING_EN_MARKER_RE = re.compile(r'^(?:to|a|an|the)\s+')
_PINYIN_SEP_RE = re.compile(r'[\s\'’·,]+')
_EXPLICIT_PINYIN_SEP_RE = re.compile(r'[\s\'’]')

_SKIP_DEF_PREFIXES = (
    'cl:',
    'variant of ',
    'old variant of ',
    'archaic variant of ',
    'erhua variant of ',
    'surname ',
    'used in ',
    'see ',
    'also written ',
    'also pr.',
)

MATCH_PRIORITY = {
    'exact_hanzi': 0,
    'exact_pinyin_toned': 0,
    'exact_def': 0,
    'exact_pinyin': 0,
    'starts_with_hanzi': 1,
    'starts_with_pinyin_toned': 1,
    'starts_with_pinyin_syllable': 2,
    'fts': 3,
    'starts_with_pinyin_partial': 4,
    'other': 5,
}


def normalize_pinyin_syllables(s):
    """Normalize pinyin to a list of lowercase syllables without tone numbers (u:/ü -> v)."""
    out = s.lower().replace('u:', 'v').replace('ü', 'v')
    out = re.sub(r'[0-9]', '', out)
    out = _PINYIN_SEP_RE.sub(' ', out).strip()
    return out.split() if out else []


def matches_syllable_boundary(row_pinyin, clean_query_no_tones, raw_query):
    """Return True if clean_query_no_tones aligns with complete leading syllable(s) of row_pinyin."""
    row_syllables = normalize_pinyin_syllables(row_pinyin or '')
    if not row_syllables:
        return False
    if _EXPLICIT_PINYIN_SEP_RE.search(raw_query.strip()):
        q_syllables = normalize_pinyin_syllables(raw_query)
        return bool(q_syllables) and row_syllables[:len(q_syllables)] == q_syllables
    acc = ''
    for syl in row_syllables:
        acc += syl
        if acc == clean_query_no_tones:
            return True
        if len(acc) > len(clean_query_no_tones):
            return False
    return False


def is_exact_english_def(definitions, query_lower):
    """Return True if query_lower matches an English definition (ignoring parentheticals, 'to '/'a '/'an '/'the ', and short 'X or Y')."""
    if not query_lower or not definitions:
        return False
    for raw_d in definitions.split('/'):
        entry = raw_d.strip()
        if not entry or entry.lower().startswith(_SKIP_DEF_PREFIXES):
            continue
        # Modern CC-CEDICT groups synonyms with ';' inside a single '/'-delimited sense
        for sub_d in entry.split(';'):
            d = sub_d.strip().lower()
            if not d or d.startswith(_SKIP_DEF_PREFIXES):
                continue
            d_core = re.sub(r'\([^)]*\)', ' ', d)
            d_core = ' '.join(d_core.split()).strip(' ,;:.')
            if not d_core:
                continue
            if d_core == query_lower:
                return True
            if _LEADING_EN_MARKER_RE.sub('', d_core) == query_lower:
                return True
            if ' or ' in d_core:
                alts = [p.strip() for p in d_core.split(' or ')]
                if len(alts) == 2 and all(len(a.split()) <= 2 for a in alts):
                    if query_lower in alts or any(_LEADING_EN_MARKER_RE.sub('', a) == query_lower for a in alts):
                        return True
    return False


def _classify_exact_match(row, query, clean_query, clean_pinyin_no_tones, has_tones, has_sep):
    if row['traditional'] == query or row['simplified'] == query:
        return 'exact_hanzi'
    if has_tones and row['pinyin_numbered'] == clean_query:
        return 'exact_pinyin_toned'
    if not has_tones and row['pinyin_clean'] == clean_pinyin_no_tones:
        if not has_sep or matches_syllable_boundary(row['pinyin'], clean_pinyin_no_tones, query):
            return 'exact_pinyin'
        return 'starts_with_pinyin_partial'
    return 'other'


def _classify_starts_with_match(row, query, clean_query, clean_pinyin_no_tones, has_tones):
    if row['traditional'].startswith(query) or row['simplified'].startswith(query):
        return 'starts_with_hanzi'
    if has_tones and row['pinyin_numbered'].startswith(clean_query):
        return 'starts_with_pinyin_toned'
    if not has_tones and row['pinyin_clean'].startswith(clean_pinyin_no_tones):
        if matches_syllable_boundary(row['pinyin'], clean_pinyin_no_tones, query):
            return 'starts_with_pinyin_syllable'
        return 'starts_with_pinyin_partial'
    return 'other'


@app.route('/search')
def search():
    query = request.args.get('q', '').strip()
    page = request.args.get('page', 1, type=int)
    RESULTS_PER_PAGE = 20
    
    if not query:
        return render_template('index.html')
    
    query_lower = query.lower()
    has_cjk = any(is_cjk_char(ch) for ch in query)
    has_sep = bool(_EXPLICIT_PINYIN_SEP_RE.search(query))

    # Check if query contains digits (tone numbers) or tone-marked pinyin vowels
    marked_numbered = tone_marked_to_numbered(query)
    has_tone_marks = any(ch.isdigit() for ch in marked_numbered) and not any(ch.isdigit() for ch in query)
    has_tones = any(char.isdigit() for char in query) or has_tone_marks

    # Normalize query (maps u:/ü -> v, strips spaces/apostrophes)
    if has_tone_marks:
        clean_query = marked_numbered
    else:
        clean_query = normalize_pinyin_numbered(query)
    clean_pinyin_no_tones = normalize_pinyin_clean(clean_query)
    
    db = get_db()
    
    results_by_id = {}

    def add_unique_results(new_rows, match_type_fn):
        for row in new_rows:
            match_type = match_type_fn(row) if callable(match_type_fn) else match_type_fn
            row_id = row['id']
            if row_id not in results_by_id:
                result = dict(row)
                result['_match_type'] = match_type
                results_by_id[row_id] = result
            else:
                existing = results_by_id[row_id]
                if MATCH_PRIORITY.get(match_type, 5) < MATCH_PRIORITY.get(existing.get('_match_type', 'other'), 5):
                    existing['_match_type'] = match_type
                if 'fts_rank' in row.keys():
                    new_rank = row['fts_rank']
                    if 'fts_rank' not in existing or new_rank < existing['fts_rank']:
                        existing['fts_rank'] = new_rank

    # 1. Exact matches (highest priority)
    if has_tones:
        exact_sql = 'SELECT * FROM dictionary WHERE traditional = ? OR simplified = ? OR pinyin_numbered = ?'
        exact_rows = query_db(exact_sql, [query, query, clean_query])
    else:
        exact_sql = 'SELECT * FROM dictionary WHERE traditional = ? OR simplified = ? OR pinyin_clean = ?'
        exact_rows = query_db(exact_sql, [query, query, clean_pinyin_no_tones])
    add_unique_results(
        exact_rows,
        lambda row: _classify_exact_match(row, query, clean_query, clean_pinyin_no_tones, has_tones, has_sep),
    )
    
    # Helper for bound index queries (e.g., 'shi' -> 'shj')
    def get_upper_bound(s):
        if not s: return ''
        return s[:-1] + chr(ord(s[-1]) + 1)

    # 2. Starts with
    if has_tones:
        start_sql = '''
            SELECT * FROM dictionary WHERE 
            (traditional >= ? AND traditional < ?) OR 
            (simplified >= ? AND simplified < ?) OR 
            (pinyin_numbered >= ? AND pinyin_numbered < ?) 
            LIMIT 500
        '''
        query_upper = get_upper_bound(query)
        pinyin_upper = get_upper_bound(clean_query)
        start_rows = query_db(start_sql, [query, query_upper, query, query_upper, clean_query, pinyin_upper])
    else:
        start_sql = '''
            SELECT * FROM dictionary WHERE 
            (traditional >= ? AND traditional < ?) OR 
            (simplified >= ? AND simplified < ?) OR 
            (pinyin_clean >= ? AND pinyin_clean < ?) 
            LIMIT 500
        '''
        query_upper = get_upper_bound(query)
        pinyin_upper = get_upper_bound(clean_pinyin_no_tones)
        start_rows = query_db(start_sql, [query, query_upper, query, query_upper, clean_pinyin_no_tones, pinyin_upper])
    add_unique_results(
        start_rows,
        lambda row: _classify_starts_with_match(row, query, clean_query, clean_pinyin_no_tones, has_tones),
    )
    
    # 3. English FTS (escape internal double quotes for valid FTS5 syntax)
    fts_sql = '''
        SELECT d.*, f.rank as fts_rank
        FROM dictionary d
        JOIN dictionary_fts f ON d.id = f.rowid
        WHERE dictionary_fts MATCH ? 
        ORDER BY rank 
        LIMIT 500
    '''
    fts_hsk_sql = '''
        SELECT d.*, f.rank as fts_rank
        FROM dictionary d
        JOIN dictionary_fts f ON d.id = f.rowid
        WHERE dictionary_fts MATCH ? AND d.hsk_level > 0
        ORDER BY d.hsk_level, rank
        LIMIT 200
    '''
    escaped_query = query.replace('"', '""')
    fts_query = f'"{escaped_query}"'
    try:
        fts_rows = query_db(fts_sql, [fts_query])
        add_unique_results(fts_rows, 'fts')
        # BM25 LIMIT 500 can drop common HSK words with long definitions (e.g. 和, 去, 是, 名字)
        if not has_cjk and not has_tones:
            fts_hsk_rows = query_db(fts_hsk_sql, [fts_query])
            add_unique_results(fts_hsk_rows, 'fts')
    except Exception as e:
        logger.warning('FTS error for q=%s: %s', _format_log_text(query), e)

    all_results = list(results_by_id.values())
    
    # Merging logic (sort primary/non-variant rows first so canonical traditional forms & definitions lead)
    def row_canonical_key(row):
        hsk = row.get('hsk_level', 0)
        return (is_secondary_entry(row.get('definitions', '')), hsk if hsk > 0 else 10, row.get('id', 0))

    all_results.sort(key=row_canonical_key)

    merged_results = {}
    for result in all_results:
        # Group by (simplified, pinyin_marks) case-insensitive
        key = (result['simplified'], result['pinyin_marks'].lower())
        
        if key not in merged_results:
            merged_results[key] = result
            merged_results[key]['traditional_variants'] = [result['traditional']]
            merged_results[key]['definition_list'] = [d for d in result['definitions'].split('/') if d]
        else:
            existing = merged_results[key]
            # Merge traditional variants preserving canonical-first order
            if result['traditional'] not in existing['traditional_variants']:
                existing['traditional_variants'].append(result['traditional'])
            
            # Merge definitions
            new_defs = result['definitions'].split('/')
            for d in new_defs:
                if d and d not in existing['definition_list']:
                    existing['definition_list'].append(d)
            
            # Update data flags (OR logic)
            existing['has_examples'] = existing.get('has_examples', 0) or result.get('has_examples', 0)
            existing['has_stroke'] = existing.get('has_stroke', 0) or result.get('has_stroke', 0)
            
            # Update HSK level (take the lower/easier one if both exist)
            l1 = existing.get('hsk_level', 0)
            l2 = result.get('hsk_level', 0)
            if l1 == 0: existing['hsk_level'] = l2
            elif l2 != 0: existing['hsk_level'] = min(l1, l2)
            
            # Use the higher priority match type and keep the best (lowest) FTS rank
            if MATCH_PRIORITY.get(result.get('_match_type', 'other'), 5) < MATCH_PRIORITY.get(existing.get('_match_type', 'other'), 5):
                existing['_match_type'] = result['_match_type']
            if 'fts_rank' in result:
                if 'fts_rank' not in existing or result['fts_rank'] < existing['fts_rank']:
                    existing['fts_rank'] = result['fts_rank']

    # Convert back to list, finalize merged fields, and promote exact English definition matches
    all_results = []
    for entry in merged_results.values():
        entry['traditional'] = " / ".join(entry['traditional_variants'])
        entry['definitions'] = "/".join(entry['definition_list'])
        if (
            not has_cjk
            and not has_tones
            and entry.get('_match_type') in ('fts', 'starts_with_pinyin_partial', 'starts_with_pinyin_syllable', 'other')
            and is_exact_english_def(entry['definitions'], query_lower)
        ):
            entry['_match_type'] = 'exact_def'
        all_results.append(entry)

    # Score and sort results
    def score_result(result):
        match_type = result.get('_match_type', 'other')
        priority = MATCH_PRIORITY.get(match_type, 5)

        # Deprioritize pure variant/surname/used-in entries behind primary meanings
        secondary_penalty = is_secondary_entry(result.get('definitions', ''))
        
        # Data Quality Bonus (lower = better)
        data_score = 0
        if not result.get('has_examples'): data_score += 2
        if not result.get('has_stroke'): data_score += 5 # No stroke data is a big penalty
        
        # HSK Score (lower = better; levels 1-7 where 7 is 7-9)
        hsk_level = result.get('hsk_level', 0)
        hsk_score = hsk_level if hsk_level > 0 else 10
        
        # FTS Rank (for English searches; negative BM25, lower = better)
        fts_rank = result.get('fts_rank', 0)
        
        # Length (shorter = better, prefer common words)
        length = len(result.get('simplified', ''))
        
        return (priority, secondary_penalty, hsk_score, data_score, fts_rank, length)
    
    all_results.sort(key=score_result)
    
    # Pagination
    total_results = len(all_results)
    total_pages = (total_results + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE  # Ceiling division
    start_idx = (page - 1) * RESULTS_PER_PAGE
    end_idx = start_idx + RESULTS_PER_PAGE
    paginated_results = all_results[start_idx:end_idx]
    
    prefetched_chars = {}
    chars_to_fetch = set()
    for result in paginated_results:
        if len(result['simplified']) >= 2:
            for char in result['simplified']:
                chars_to_fetch.add(char)
                
    if chars_to_fetch:
        placeholders = ','.join(['?'] * len(chars_to_fetch))
        char_rows = query_db(f'SELECT * FROM dictionary WHERE simplified IN ({placeholders}) AND length(simplified) = 1', list(chars_to_fetch))
        for row in char_rows:
            char = row['simplified']
            if char not in prefetched_chars:
                prefetched_chars[char] = []
            prefetched_chars[char].append(row)

    # Get example sentences and character breakdown for each result
    char_cache = {}
    for result in paginated_results:
        char_to_search = result['simplified']
        
        # 1. Examples
        examples = get_example_sentences(char_to_search, limit=3)
        result['examples'] = [dict(ex) for ex in examples]
        
        # 2. Character Breakdown (for words with 2+ characters)
        result['character_breakdown'] = []
        if len(char_to_search) >= 2:
            # We want to breakdown both simplified and traditional if they differ
            # But the breakdown is usually per character slot
            # So we iterate through the simplified characters
            primary_trad = result.get('traditional_variants', [result.get('traditional', '')])[0]
            for i, char in enumerate(char_to_search):
                if char in char_cache:
                    entry_copy = char_cache[char]
                else:
                    char_rows = prefetched_chars.get(char, [])
                    if char_rows:
                        # Sort so non-variant, HSK-tagged primary entries come first (e.g. 歡 before 懽)
                        sorted_char_rows = sorted(
                            char_rows,
                            key=lambda r: (
                                is_secondary_entry(r['definitions']),
                                r['hsk_level'] if r['hsk_level'] > 0 else 10,
                                r['id'],
                            ),
                        )

                        groups = {}  # pinyin -> {'definitions': [], 'traditional': [], 'secondary': int, 'hsk': int}
                        char_info = dict(sorted_char_rows[0])

                        for row in sorted_char_rows:
                            pinyin = row['pinyin_marks'] or "Unknown"
                            sec = is_secondary_entry(row['definitions'])
                            hsk = row['hsk_level'] if row['hsk_level'] > 0 else 10

                            if pinyin not in groups:
                                groups[pinyin] = {'definitions': [], 'traditional': [], 'secondary': sec, 'hsk': hsk}
                            else:
                                groups[pinyin]['secondary'] = min(groups[pinyin]['secondary'], sec)
                                groups[pinyin]['hsk'] = min(groups[pinyin]['hsk'], hsk)

                            for d in row['definitions'].split('/'):
                                if d and d not in groups[pinyin]['definitions']:
                                    groups[pinyin]['definitions'].append(d)

                            if row['traditional'] not in groups[pinyin]['traditional']:
                                groups[pinyin]['traditional'].append(row['traditional'])

                        grouped_entries = []
                        for pin, data in groups.items():
                            grouped_entries.append({
                                'pinyin': pin,
                                'definitions': data['definitions'],
                                'traditional': data['traditional'],
                                '_order': (data['secondary'], data['hsk'], pin),
                            })

                        grouped_entries.sort(key=lambda x: x.pop('_order'))

                        char_info['grouped_entries'] = grouped_entries
                        char_info['pinyin_marks'] = " / ".join([g['pinyin'] for g in grouped_entries])
                        all_defs = [d for g in grouped_entries for d in g['definitions']]
                        char_info['short_definitions'] = "/".join(all_defs[:4])

                        char_cache[char] = char_info
                        entry_copy = char_info
                    else:
                        entry_copy = None
                        char_cache[char] = None

                if entry_copy is not None:
                    # Prefer the parent word's own traditional character at this slot (e.g. 發 in 發現 vs 髮 in 頭髮)
                    if len(primary_trad) == len(char_to_search) and primary_trad[i] != entry_copy['traditional']:
                        entry_copy = dict(entry_copy)
                        entry_copy['traditional'] = primary_trad[i]
                    result['character_breakdown'].append(entry_copy)
                else:
                    result['character_breakdown'].append({
                        'simplified': char,
                        'traditional': primary_trad[i] if len(primary_trad) == len(char_to_search) else char,
                        'pinyin_marks': '',
                        'definitions': 'N/A',
                        'short_definitions': 'N/A'
                    })

        # Remove internal scoring/merge fields
        result.pop('_match_type', None)
        result.pop('traditional_variants', None)
        result.pop('definition_list', None)
    
    g._log_meta = {
        'q': _format_log_text(query),
        'results': total_results,
        'page': page,
    }

    return render_template('results.html', 
                         query=query,
                         results=paginated_results,
                         page=page,
                         total_pages=total_pages,
                         total_results=total_results,
                         results_per_page=RESULTS_PER_PAGE)

POS_MAPPING = {
    'ADJ': 'Adjective',
    'ADP': 'Adposition',
    'ADV': 'Adverb',
    'AUX': 'Auxiliary',
    'CCONJ': 'Conjunction',
    'DET': 'Determiner',
    'INTJ': 'Interjection',
    'NOUN': 'Noun',
    'NUM': 'Numeral',
    'PART': 'Particle',
    'PRON': 'Pronoun',
    'PROPN': 'Proper Noun',
    'PUNCT': 'Punctuation',
    'SCONJ': 'Conjunction',
    'SYM': 'Symbol',
    'VERB': 'Verb',
    'X': 'Other',
    'Space': 'Space'
}

MAX_ANALYZE_CHARS = 1000
COMMON_PARTICLES = frozenset('的地得了着过過吗嗎呢吧啊呀嘛啦')
COMMON_PRONOUNS = frozenset(('我', '你', '妳', '他', '她', '它', '牠', '我们', '我們', '你们', '你們', '他们', '他們', '她们', '她們', '这', '這', '那'))


def fetch_dict_entries_batch(words):
    """Fetch dictionary rows for a collection of words in a single batched query."""
    unique = [w for w in dict.fromkeys(words) if w]
    if not unique:
        return {}
    mapping = {}
    # Chunk to stay well under SQLite's bind parameter limit
    chunk_size = 400
    for start in range(0, len(unique), chunk_size):
        chunk = unique[start:start + chunk_size]
        placeholders = ','.join(['?'] * len(chunk))
        rows = query_db(
            f'SELECT * FROM dictionary WHERE simplified IN ({placeholders}) OR traditional IN ({placeholders})',
            chunk + chunk,
        )
        for row in rows:
            for key in (row['simplified'], row['traditional']):
                if key in chunk:
                    mapping.setdefault(key, []).append(row)
    return mapping


def split_oov_token(token, dict_map):
    """Split a merged out-of-vocabulary multi-char CJK token via greedy longest dictionary match."""
    parts = []
    i = 0
    n = len(token)
    while i < n:
        matched = None
        for end in range(n, i, -1):
            sub = token[i:end]
            if sub in dict_map:
                matched = sub
                break
        if matched:
            parts.append(matched)
            i += len(matched)
        else:
            parts.append(token[i])
            i += 1
    return parts


def build_segment_data(word, flag, rows):
    human_pos = POS_MAPPING.get(flag, flag)
    segment_data = {
        'word': word,
        'pos': flag,
        'human_pos': human_pos,
        'pinyin': '',
        'definitions': '',
        'hsk_level': 0,
        'grouped_entries': [],
        'has_dict': bool(rows),
    }
    if not rows:
        return segment_data

    # Deduplicate rows by id and sort canonically so primary/HSK readings come first
    seen_ids = set()
    unique_rows = []
    for row in rows:
        if row['id'] not in seen_ids:
            seen_ids.add(row['id'])
            unique_rows.append(row)
    unique_rows.sort(
        key=lambda r: (
            is_secondary_entry(r['definitions']),
            r['hsk_level'] if r['hsk_level'] > 0 else 10,
            r['id'],
        )
    )

    groups = {}
    min_hsk = 100
    for row in unique_rows:
        pinyin = row['pinyin_marks'] or "Unknown"
        sec = is_secondary_entry(row['definitions'])
        hsk = row['hsk_level'] if row['hsk_level'] > 0 else 10
        if pinyin not in groups:
            groups[pinyin] = {'definitions': [], 'secondary': sec, 'hsk': hsk}
        else:
            groups[pinyin]['secondary'] = min(groups[pinyin]['secondary'], sec)
            groups[pinyin]['hsk'] = min(groups[pinyin]['hsk'], hsk)

        for d in row['definitions'].split('/'):
            if d and d not in groups[pinyin]['definitions']:
                groups[pinyin]['definitions'].append(d)

        if 0 < row['hsk_level'] < min_hsk:
            min_hsk = row['hsk_level']

    grouped_entries = [
        {'pinyin': pin, 'definitions': data['definitions'], '_order': (data['secondary'], data['hsk'], pin)}
        for pin, data in groups.items()
    ]
    grouped_entries.sort(key=lambda x: x.pop('_order'))

    segment_data['grouped_entries'] = grouped_entries
    segment_data['pinyin'] = " / ".join(g['pinyin'] for g in grouped_entries)
    segment_data['definitions'] = "/".join(d for g in grouped_entries for d in g['definitions'])
    segment_data['hsk_level'] = min_hsk if min_hsk != 100 else 0
    return segment_data


@app.route('/analyze', methods=['GET', 'POST'])
def analyze():
    params = request.form if request.method == 'POST' else request.args
    if request.method == 'POST' or 'text' in params:
        text = params.get('text', '').strip()
        model = params.get('model', 'hans').strip()
        if model not in ('hans', 'hant'):
            model = 'hans'
        if not text:
            text = "我喜欢可爱的猫" if model == 'hans' else "我喜歡可愛的貓"
        orig_len = len(text)
        truncated = orig_len > MAX_ANALYZE_CHARS
        if truncated:
            text = text[:MAX_ANALYZE_CHARS]
        explicit_model = (request.method == 'POST') or ('model' in params)
    else:
        text = ""
        model = "hans"
        orig_len = 0
        truncated = False
        explicit_model = False

    if not text:
        return render_template(
            'analyze.html',
            text="",
            analyzed_segments=[],
            model=model,
            explicit_model=explicit_model,
            analysis_error=None,
            truncated=False,
        )

    g._log_meta = {
        'model': model,
        'len': orig_len,
        'trunc': int(truncated),
        'text': _format_log_text(text),
    }

    try:
        nlp = get_stanza_pipeline(model)
        doc = nlp(text)
    except Exception as e:
        g._log_meta['ok'] = 0
        logger.error(
            'Stanza analysis failed (model=%s, len=%d, text=%s): %s: %s',
            model,
            orig_len,
            _format_log_text(text),
            type(e).__name__,
            e,
            exc_info=logger.isEnabledFor(logging.DEBUG),
        )
        return render_template(
            'analyze.html',
            text=text,
            analyzed_segments=[],
            model=model,
            explicit_model=explicit_model,
            analysis_error=f"Sentence analysis models could not be loaded: {e}",
            truncated=truncated,
        )

    raw_tokens = [
        (word_obj.text, word_obj.upos)
        for sentence in doc.sentences
        for word_obj in sentence.words
    ]

    # 1. Batch lookup all tokens emitted by Stanza
    non_space_words = [w for w, _ in raw_tokens if w.strip()]
    dict_map = fetch_dict_entries_batch(non_space_words)

    # 2. Collect substrings of any OOV multi-character CJK tokens (e.g. Stanza merging 的猫)
    oov_candidates = set()
    for word, _ in raw_tokens:
        if len(word) >= 2 and word not in dict_map and all(is_cjk_char(ch) for ch in word):
            n = len(word)
            for i in range(n):
                for j in range(i + 1, n + 1):
                    sub = word[i:j]
                    if sub not in dict_map:
                        oov_candidates.add(sub)
    if oov_candidates:
        dict_map.update(fetch_dict_entries_batch(oov_candidates))

    # 3. Build segments (splitting OOV multi-char tokens only when every part resolves)
    analyzed_segments = []
    for word, flag in raw_tokens:
        if not word.strip():
            analyzed_segments.append({
                'word': word,
                'pos': 'Space',
                'definitions': None,
            })
            continue

        if len(word) >= 2 and word not in dict_map and all(is_cjk_char(ch) for ch in word):
            parts = split_oov_token(word, dict_map)
            if len(parts) > 1 and any(p in dict_map for p in parts):
                for part in parts:
                    if part in COMMON_PARTICLES:
                        part_flag = 'PART'
                    elif part in COMMON_PRONOUNS:
                        part_flag = 'PRON'
                    else:
                        part_flag = flag
                    analyzed_segments.append(build_segment_data(part, part_flag, dict_map.get(part, [])))
                continue

        analyzed_segments.append(build_segment_data(word, flag, dict_map.get(word, [])))

    return render_template(
        'analyze.html',
        text=text,
        analyzed_segments=analyzed_segments,
        model=model,
        explicit_model=explicit_model,
        analysis_error=None,
        truncated=truncated,
    )


if __name__ == '__main__':
    app.run(debug=False)
