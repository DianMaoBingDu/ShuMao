import sqlite3
import re
import csv
import os
from collections import defaultdict

TONE_MARKS = {
    'a': 'āáǎàa',
    'e': 'ēéěèe',
    'i': 'īíǐìi',
    'o': 'ōóǒòo',
    'u': 'ūúǔùu',
    'v': 'ǖǘǚǜü',
    'ü': 'ǖǘǚǜü',
}

TONE_CHAR_MAP = {}
for _base, _forms in TONE_MARKS.items():
    _norm_base = 'v' if _base in ('v', 'ü') else _base
    for _idx, _ch in enumerate(_forms[:4]):
        TONE_CHAR_MAP[_ch] = (_norm_base, _idx + 1)
    TONE_CHAR_MAP[_forms[4]] = (_norm_base, 0)


def normalize_pinyin_numbered(s):
    """Normalize CC-CEDICT numbered pinyin for searching: lowercase, no spaces, u:/ü -> v."""
    out = s.lower().replace('u:', 'v').replace('ü', 'v')
    return re.sub(r'[\s\'’·,]', '', out)


def normalize_pinyin_clean(s):
    """Normalize pinyin without tone numbers or spaces, mapping u:/ü -> v."""
    return re.sub(r'[0-9]', '', normalize_pinyin_numbered(s))


def tone_marked_to_numbered(s):
    """Convert tone-marked pinyin like 'nǚ' or 'māo' to compact lowercase numbered form ('nv3', 'mao1')."""
    out = []
    for token in re.split(r'[\s\'’]+', s.strip().lower()):
        if not token:
            continue
        token = token.replace('u:', 'v')
        tone = 0
        chars = []
        for ch in token:
            if ch in TONE_CHAR_MAP:
                base, t = TONE_CHAR_MAP[ch]
                chars.append(base)
                if t:
                    tone = t
            elif ch == 'ü':
                chars.append('v')
            else:
                chars.append(ch)
        if tone:
            out.append(''.join(chars) + str(tone))
        else:
            out.append(''.join(chars))
    return ''.join(out)


def is_cjk_char(ch):
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF or
        0x4E00 <= code <= 0x9FFF or
        0x20000 <= code <= 0x323AF
    )


def decode_pinyin(s):
    # s is like "ni3 hao3" or "nu:4"
    words = s.split(' ')
    new_words = []

    for word in words:
        if not word:
            continue

        # Detect tone number
        if word[-1].isdigit():
            try:
                tone = int(word[-1])
                base = word[:-1]
            except ValueError:
                tone = 5
                base = word
        else:
            tone = 5
            base = word

        # Handle u: -> ü
        base = base.replace('u:', 'ü')
        base = base.replace('U:', 'Ü')

        if tone < 1 or tone > 5:
            new_words.append(word)
            continue

        if tone == 5:
            new_words.append(base)
            continue

        # Find which vowel to mark
        vowels = 'aeiouvü'
        idx_to_mark = -1

        # Check for 'a' or 'e'
        if 'a' in base:
            idx_to_mark = base.find('a')
        elif 'e' in base:
            idx_to_mark = base.find('e')
        elif 'ou' in base:
            idx_to_mark = base.find('o')
        else:
            # Find last vowel
            for i in range(len(base) - 1, -1, -1):
                if base[i].lower() in vowels:
                    idx_to_mark = i
                    break

        if idx_to_mark != -1:
            char = base[idx_to_mark]
            lower_char = char.lower()
            if lower_char in TONE_MARKS:
                # tone 1 is index 0
                replacement = TONE_MARKS[lower_char][tone - 1]
                if char.isupper():
                    replacement = replacement.upper()

                base = base[:idx_to_mark] + replacement + base[idx_to_mark + 1:]

        new_words.append(base)

    return ' '.join(new_words)


def parse_line(line):
    # Format: Traditional Simplified [pin1 yin1] /glossary 1/glossary 2/
    match = re.match(r'(\S+)\s+(\S+)\s+\[(.*?)\]\s+/(.*)/', line)
    if match:
        traditional = match.group(1)
        simplified = match.group(2)
        pinyin = match.group(3)
        definitions = match.group(4)

        pinyin_numbered = normalize_pinyin_numbered(pinyin)
        pinyin_clean = normalize_pinyin_clean(pinyin)
        pinyin_marks = decode_pinyin(pinyin)

        return traditional, simplified, pinyin, pinyin_clean, pinyin_numbered, pinyin_marks, definitions
    return None


def load_hsk_maps(hsk_path):
    """Build exact (simplified, pinyin) HSK 3.0 lookup maps, avoiding homograph leakage."""
    exact_map = {}       # (simplified, normalized_numbered_or_marked) -> level
    cedict_map = {}      # (simplified, normalized_numbered) -> level
    fallback_words = {}  # simplified -> min level (used only when CEDICT pinyin is neutral/variant or unmapped)

    with open(hsk_path, 'r', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        for row in reader:
            level_str = row['Level'].strip()
            level = int(level_str.split('-')[0]) if '-' in level_str else int(level_str)

            # 1. Most precise: explicit CEDICT mapping like "綠|绿[lu:4]"
            cedict_ref = (row.get('CEDICT') or '').strip()
            if cedict_ref:
                m = re.match(r'[^|]+\|([^[]+)\[([^\]]+)\]', cedict_ref)
                if m:
                    c_simp = m.group(1).strip()
                    c_pin = normalize_pinyin_numbered(m.group(2))
                    prev = cedict_map.get((c_simp, c_pin))
                    if prev is None or level < prev:
                        cedict_map[(c_simp, c_pin)] = level

            # 2. Match Simplified/Pinyin columns (including '|' variants like "爸爸|爸" / "bàba|bà")
            words = [w.strip() for w in row['Simplified'].split('|')]
            pinyins = [p.strip() for p in (row.get('Pinyin') or '').split('|')]
            for i, w in enumerate(words):
                if not w:
                    continue
                if i < len(pinyins) and pinyins[i]:
                    p_key = tone_marked_to_numbered(pinyins[i])
                    prev = exact_map.get((w, p_key))
                    if prev is None or level < prev:
                        exact_map[(w, p_key)] = level
                    # Also index neutral-tone-stripped key for 1-syllable/light-tone diffs (de5 vs de)
                    p_no5 = re.sub(r'5(?=$|\D)', '', p_key)
                    if p_no5 != p_key:
                        prev = exact_map.get((w, p_no5))
                        if prev is None or level < prev:
                            exact_map[(w, p_no5)] = level
                if not cedict_ref:
                    prev = fallback_words.get(w)
                    if prev is None or level < prev:
                        fallback_words[w] = level

    return cedict_map, exact_map, fallback_words


def lookup_hsk_level(simplified, pinyin_numbered, cedict_map, exact_map, fallback_words):
    key = (simplified, pinyin_numbered)
    if key in cedict_map:
        return cedict_map[key]
    if key in exact_map:
        return exact_map[key]
    # Neutral tone in CC-CEDICT is explicitly '5' (e.g. 'de5', 'ba4ba5'), while HSK leaves neutral tones unmarked ('de', 'baba')
    no5_key = (simplified, re.sub(r'5(?=$|\D)', '', pinyin_numbered))
    if no5_key in exact_map:
        return exact_map[no5_key]
    # Only fall back to un-pinned word map for entries with no CEDICT column in HSK 3.0
    if simplified in fallback_words:
        return fallback_words[simplified]
    return 0


def main():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    resources_dir = os.path.join(base_dir, 'resources')
    db_path = os.path.join(resources_dir, 'dictionary.db')
    dict_path = os.path.join(resources_dir, 'cedict_ts.u8')
    tato_filename = os.path.join(resources_dir, 'en_cn_sentence_pairs.tsv')
    hsk_path = os.path.join(resources_dir, 'hsk30.csv')

    conn = sqlite3.connect(db_path)
    c = conn.cursor()

    c.execute('DROP TABLE IF EXISTS dictionary')
    c.execute('''
        CREATE TABLE dictionary (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            traditional TEXT,
            simplified TEXT,
            pinyin TEXT,
            pinyin_clean TEXT,
            pinyin_numbered TEXT,
            pinyin_marks TEXT,
            definitions TEXT,
            has_examples INTEGER DEFAULT 0,
            has_stroke INTEGER DEFAULT 0,
            hsk_level INTEGER DEFAULT 0
        )
    ''')

    c.execute('CREATE INDEX idx_traditional ON dictionary(traditional)')
    c.execute('CREATE INDEX idx_simplified ON dictionary(simplified)')
    c.execute('CREATE INDEX idx_pinyin_clean ON dictionary(pinyin_clean)')
    c.execute('CREATE INDEX idx_pinyin_numbered ON dictionary(pinyin_numbered)')
    c.execute('CREATE INDEX idx_has_examples ON dictionary(has_examples)')
    c.execute('CREATE INDEX idx_hsk_level ON dictionary(hsk_level)')

    print("Reading HSK word list...")
    cedict_map, exact_map, fallback_words = {}, {}, {}
    try:
        cedict_map, exact_map, fallback_words = load_hsk_maps(hsk_path)
        print(f"Loaded {len(cedict_map)} CEDICT-pinned and {len(exact_map)} pinyin-matched HSK entries.")
    except Exception as e:
        print(f"Warning: Could not parse HSK file: {e}")

    print("Reading dictionary file...")

    entries = []
    word_to_ids = defaultdict(list)  # simplified/traditional -> all matching entry indices

    try:
        with open(dict_path, 'r', encoding='utf-8') as f:
            count = 0
            for line in f:
                if line.startswith('#') or line.startswith('%'):
                    continue

                parts = parse_line(line.strip())
                if parts:
                    # parts: trad, simp, pinyin, clean, numbered, marks, defs
                    traditional, simplified, _, _, pinyin_numbered, _, _ = parts
                    entry_list = list(parts)

                    has_stroke = 1 if any(is_cjk_char(ch) for ch in simplified) else 0
                    hsk_level = lookup_hsk_level(simplified, pinyin_numbered, cedict_map, exact_map, fallback_words)

                    entry_list.append(0)  # has_examples placeholder
                    entry_list.append(has_stroke)
                    entry_list.append(hsk_level)

                    entries.append(entry_list)
                    word_to_ids[simplified].append(count)
                    if traditional != simplified:
                        word_to_ids[traditional].append(count)
                    count += 1

        print(f"Loaded {len(entries)} dictionary entries.")

        print("Creating sentences table...")
        c.execute('DROP TABLE IF EXISTS sentences')
        c.execute('''
            CREATE TABLE sentences (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chinese TEXT,
                english TEXT
            )
        ''')
        c.execute('CREATE INDEX idx_sentences_chinese ON sentences(chinese)')

        print(f"Parsing Tatoeba sentences from {tato_filename}...")
        tato_sentences_list = []
        # utf-8-sig strips the leading BOM (\ufeff) present in Tatoeba exports
        with open(tato_filename, 'r', encoding='utf-8-sig') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                parts = line.split('\t')
                if len(parts) < 4:
                    continue
                tato_sentences_list.append((parts[1], parts[3].rstrip('\r\n')))

        c.executemany('INSERT INTO sentences (chinese, english) VALUES (?, ?)', tato_sentences_list)

        print("Scoring dictionary entries based on example sentence availability...")
        matched_words = set()
        for chinese_sentence, _ in tato_sentences_list:
            s_len = len(chinese_sentence)
            for i in range(s_len):
                for length in range(1, 5):
                    if i + length > s_len:
                        break
                    sub = chinese_sentence[i:i + length]
                    if sub in word_to_ids:
                        matched_words.add(sub)
        for word in matched_words:
            for idx in word_to_ids[word]:
                entries[idx][7] = 1

        print("Inserting entries into database...")
        c.executemany(
            'INSERT INTO dictionary (traditional, simplified, pinyin, pinyin_clean, pinyin_numbered, pinyin_marks, definitions, has_examples, has_stroke, hsk_level) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            entries,
        )

        print("Populating FTS index...")
        c.execute('DROP TABLE IF EXISTS dictionary_fts')
        c.execute('''
            CREATE VIRTUAL TABLE dictionary_fts USING fts5(
                traditional, simplified, pinyin, definitions,
                content='dictionary',
                content_rowid='id'
            )
        ''')
        c.execute('''
            INSERT INTO dictionary_fts(rowid, traditional, simplified, pinyin, definitions)
            SELECT id, traditional, simplified, pinyin, definitions FROM dictionary
        ''')

        conn.commit()
        print("Done!")

    except FileNotFoundError:
        print(f"Error: {dict_path} not found.")
    except Exception as e:
        print(f"Error: {e}")
    finally:
        conn.close()

if __name__ == '__main__':
    main()
