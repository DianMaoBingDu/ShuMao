from flask import Flask, render_template, request, g
import sqlite3
import re
import random
import os
import stanza
from convert import normalize_pinyin_clean, normalize_pinyin_numbered, tone_marked_to_numbered

app = Flask(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE = os.path.join(BASE_DIR, 'resources', 'dictionary.db')

# Initialize Stanza locally
stanza_model_dir = os.path.join(BASE_DIR, 'resources', 'stanza_resources')
if not os.path.exists(stanza_model_dir):
    os.makedirs(stanza_model_dir, exist_ok=True)

# Initialize global pipelines to keep them in memory
print("Loading Stanza pipelines...")
nlp_hans = stanza.Pipeline('zh-hans', model_dir=stanza_model_dir, processors='tokenize,pos', download_method=None)
nlp_hant = stanza.Pipeline('zh-hant', model_dir=stanza_model_dir, processors='tokenize,pos', download_method=None)
print("Stanza pipelines loaded!")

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

@app.route('/search')
def search():
    query = request.args.get('q', '').strip()
    page = request.args.get('page', 1, type=int)
    RESULTS_PER_PAGE = 20
    
    if not query:
        return render_template('index.html')
    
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
    
    all_results = []
    seen_ids = set()

    def add_unique_results(new_rows, match_type='other'):
        for row in new_rows:
            if row['id'] not in seen_ids:
                result = dict(row)
                result['_match_type'] = match_type  # For scoring
                all_results.append(result)
                seen_ids.add(row['id'])

    # 1. Exact matches (highest priority)
    if has_tones:
        exact_sql = 'SELECT * FROM dictionary WHERE traditional = ? OR simplified = ? OR pinyin_numbered = ?'
        exact_rows = query_db(exact_sql, [query, query, clean_query])
    else:
        exact_sql = 'SELECT * FROM dictionary WHERE traditional = ? OR simplified = ? OR pinyin_clean = ?'
        exact_rows = query_db(exact_sql, [query, query, clean_pinyin_no_tones])
    add_unique_results(exact_rows, 'exact')
    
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
    add_unique_results(start_rows, 'starts_with')
    
    # 3. English FTS (escape internal double quotes for valid FTS5 syntax)
    fts_sql = '''
        SELECT d.*, f.rank as fts_rank
        FROM dictionary d
        JOIN dictionary_fts f ON d.id = f.rowid
        WHERE dictionary_fts MATCH ? 
        ORDER BY rank 
        LIMIT 500
    '''
    escaped_query = query.replace('"', '""')
    fts_query = f'"{escaped_query}"'
    try:
        fts_rows = query_db(fts_sql, [fts_query])
        add_unique_results(fts_rows, 'fts')
    except Exception as e:
        print(f"FTS Error: {e}")
    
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
            
            # Use the higher priority match type
            priority_map = {'exact': 0, 'starts_with': 1, 'fts': 2, 'other': 3}
            if priority_map[result.get('_match_type', 'other')] < priority_map[existing.get('_match_type', 'other')]:
                existing['_match_type'] = result['_match_type']
                if 'fts_rank' in result:
                    existing['fts_rank'] = result['fts_rank']

    # Convert back to list and finalize merged fields
    all_results = []
    for entry in merged_results.values():
        entry['traditional'] = " / ".join(entry['traditional_variants'])
        entry['definitions'] = "/".join(entry['definition_list'])
        all_results.append(entry)

    # Score and sort results
    def score_result(result):
        match_type = result.get('_match_type', 'other')
        
        priority_map = {
            'exact': 0,
            'starts_with': 1,
            'fts': 2,
            'other': 3
        }
        priority = priority_map.get(match_type, 3)

        # Deprioritize pure variant/surname/used-in entries behind primary meanings
        secondary_penalty = is_secondary_entry(result.get('definitions', ''))
        
        # Data Quality Bonus (lower = better)
        data_score = 0
        if not result.get('has_examples'): data_score += 2
        if not result.get('has_stroke'): data_score += 5 # No stroke data is a big penalty
        
        # HSK Score (lower = better; levels 1-7 where 7 is 7-9)
        hsk_level = result.get('hsk_level', 0)
        hsk_score = hsk_level if hsk_level > 0 else 10
        
        # FTS Rank (for English searches)
        fts_rank = result.get('fts_rank', 0)
        
        # Length (shorter = better, prefer common words)
        length = len(result.get('simplified', ''))
        
        # Bonus if the query exactly matches one of the definitions (split by /)
        exact_def_bonus = 0
        if match_type == 'fts':
            defs = result.get('definitions', '').lower().split('/')
            if query.lower() in [d.strip() for d in defs]:
                exact_def_bonus = -10 # Big bonus for exact definition match
        
        return (priority, exact_def_bonus, secondary_penalty, hsk_score, data_score, fts_rank, length)
    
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

@app.route('/analyze')
def analyze():
    
    # Check if 'text' parameter exists in the URL
    if 'text' in request.args:
        text = request.args.get('text', '').strip()
        model = request.args.get('model', 'hans').strip()
        # If text is empty (user submitted empty form), use default
        if not text:
            text = "我喜欢可爱的猫"
    else:
        # Initial page load without query param
        text = ""
        model = "hans"
    
    if not text:
        return render_template('analyze.html', analyzed_segments=[], model=model)
    
    # Process text with Stanza using correct model
    if model == 'hant':
        doc = nlp_hant(text)
    else:
        doc = nlp_hans(text)
    
    analyzed_segments = []
    
    db = get_db()
    
    for sentence in doc.sentences:
        for word_obj in sentence.words:
            word = word_obj.text
            flag = word_obj.upos  # Universal POS tag
            # Get human readable POS tag
            human_pos = POS_MAPPING.get(flag, flag)

            # Skip purely whitespace segments if you want, or keep them for formatting
            if not word.strip():
                analyzed_segments.append({
                    'word': word,
                    'pos': 'Space',
                    'definitions': None
                })
                continue
                
            # Query dictionary for this word
            # We fetch ALL matches to handle homographs
            rows = query_db('SELECT * FROM dictionary WHERE simplified = ? OR traditional = ?', [word, word])
            
            segment_data = {
                'word': word,
                'pos': flag,
                'human_pos': human_pos,
                'pinyin': '',
                'definitions': '',
                'hsk_level': 0
            }
            
            if rows:
                groups = {}
                min_hsk = 100 
                
                for row in rows:
                    pinyin = row['pinyin_marks']
                    if not pinyin: pinyin = "Unknown"
                    
                    if pinyin not in groups:
                        groups[pinyin] = {'definitions': []}
                    
                    defs = row['definitions'].split('/')
                    for d in defs:
                        if d and d not in groups[pinyin]['definitions']:
                            groups[pinyin]['definitions'].append(d)
                    
                    hsk = row['hsk_level']
                    if hsk > 0 and hsk < min_hsk:
                        min_hsk = hsk
                
                # Convert to sorted list
                grouped_entries = []
                for pin, data in groups.items():
                    grouped_entries.append({
                        'pinyin': pin,
                        'definitions': data['definitions']
                    })
                grouped_entries.sort(key=lambda x: x['pinyin'])
                
                segment_data['grouped_entries'] = grouped_entries
                
                # Backwards compatibility
                segment_data['pinyin'] = " / ".join([g['pinyin'] for g in grouped_entries])
                all_defs = [d for g in grouped_entries for d in g['definitions']]
                segment_data['definitions'] = "/".join(all_defs)
                segment_data['hsk_level'] = min_hsk if min_hsk != 100 else 0
            else:
                # Fallback: maybe it's punctuation or a name not in dict
                pass
                
            analyzed_segments.append(segment_data)
        
    return render_template('analyze.html', text=text, analyzed_segments=analyzed_segments, model=model)


if __name__ == '__main__':
    app.run(debug=False)
