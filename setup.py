#!/usr/bin/env python3
"""Download ShuMao's offline resources, prepare Stanza models, and build dictionary.db.

Usage:
    python setup.py [--force] [--skip-stanza]
"""

import argparse
import glob
import gzip
import io
import json
import os
import shutil
import tarfile
import urllib.request
import zipfile

import convert

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RESOURCES_DIR = os.path.join(BASE_DIR, 'resources')
STROKE_DIR = os.path.join(BASE_DIR, 'static', 'hanzi-writer-data')
STANZA_DIR = os.path.join(RESOURCES_DIR, 'stanza_resources')

CEDICT_URL = 'https://www.mdbg.net/chinese/export/cedict/cedict_1_0_ts_utf-8_mdbg.txt.gz'
HSK30_URL = 'https://raw.githubusercontent.com/ivankra/hsk30/master/hsk30.csv'
TATOEBA_API_URL = 'https://api.github.com/repos/leonsilicon/tatoeba-sentence-pairs-in-mandarin-chinese-english/contents/data'
HANZI_WRITER_TAR_URL = 'https://github.com/chanind/hanzi-writer-data/archive/refs/heads/master.tar.gz'

USER_AGENT = 'ShuMao-Setup/1.0 (+https://github.com/DianMaoBingDu/ShuMao)'


def fetch_bytes(url):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def download_cedict(force=False):
    dest = os.path.join(RESOURCES_DIR, 'cedict_ts.u8')
    if os.path.exists(dest) and not force:
        print(f'Skipping CC-CEDICT (already exists: {dest})')
        return
    print('Downloading CC-CEDICT...')
    gz_data = fetch_bytes(CEDICT_URL)
    raw = gzip.decompress(gz_data)
    with open(dest, 'wb') as f:
        f.write(raw)
    print(f'Saved CC-CEDICT ({len(raw) / 1024 / 1024:.1f} MB)')


def download_hsk30(force=False):
    dest = os.path.join(RESOURCES_DIR, 'hsk30.csv')
    if os.path.exists(dest) and not force:
        print(f'Skipping HSK 3.0 (already exists: {dest})')
        return
    print('Downloading HSK 3.0 vocabulary...')
    data = fetch_bytes(HSK30_URL)
    with open(dest, 'wb') as f:
        f.write(data)
    print(f'Saved HSK 3.0 ({len(data) / 1024:.0f} KB)')


def download_tatoeba(force=False):
    dest = os.path.join(RESOURCES_DIR, 'en_cn_sentence_pairs.tsv')
    if os.path.exists(dest) and not force:
        print(f'Skipping Tatoeba sentences (already exists: {dest})')
        return
    print('Looking up latest Tatoeba Mandarin-English TSV...')
    listing = json.loads(fetch_bytes(TATOEBA_API_URL).decode('utf-8'))
    tsv_entries = [item for item in listing if item.get('name', '').endswith('.tsv') and item.get('download_url')]
    if not tsv_entries:
        raise RuntimeError('No .tsv file found in Tatoeba dataset repository.')
    latest = sorted(tsv_entries, key=lambda x: x['name'])[-1]
    print(f"Downloading {latest['name']}...")
    data = fetch_bytes(latest['download_url'])
    with open(dest, 'wb') as f:
        f.write(data)
    print(f'Saved Tatoeba sentences ({len(data) / 1024 / 1024:.1f} MB)')


def download_hanzi_writer_data(force=False):
    if os.path.isdir(STROKE_DIR) and os.listdir(STROKE_DIR) and not force:
        print(f'Skipping Hanzi Writer data (already exists: {len(os.listdir(STROKE_DIR))} files)')
        return
    os.makedirs(STROKE_DIR, exist_ok=True)
    print('Downloading Hanzi Writer stroke-order JSON archive...')
    tar_bytes = fetch_bytes(HANZI_WRITER_TAR_URL)
    extracted = 0
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode='r:gz') as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            parts = member.name.split('/')
            if len(parts) == 3 and parts[1] == 'data' and parts[2].endswith('.json'):
                filename = os.path.basename(parts[2])
                target = os.path.join(STROKE_DIR, filename)
                src = tf.extractfile(member)
                if src is not None:
                    with open(target, 'wb') as out:
                        shutil.copyfileobj(src, out)
                    extracted += 1
    print(f'Extracted {extracted} Hanzi Writer character files.')


def migrate_stanza_checkpoints():
    """Re-save legacy non-zipfile Stanza .pt checkpoints so PyTorch 2.6+ weights_only=True loads them safely."""
    import torch

    upgraded = 0
    for path in sorted(glob.glob(os.path.join(STANZA_DIR, '**', '*.pt'), recursive=True)):
        if zipfile.is_zipfile(path):
            continue
        print(f'Upgrading legacy checkpoint format: {os.path.relpath(path, STANZA_DIR)}')
        real = os.path.realpath(path)
        obj = torch.load(real, map_location='cpu', weights_only=False)
        tmp = path + '.zip.tmp'
        torch.save(obj, tmp)
        # Verify the re-saved checkpoint passes weights_only=True before replacing
        torch.load(tmp, map_location='cpu', weights_only=True)
        if os.path.islink(path):
            os.unlink(path)
        else:
            os.chmod(path, 0o644)
        shutil.move(tmp, path)
        upgraded += 1
    if upgraded:
        print(f'Upgraded {upgraded} Stanza checkpoint(s) to PyTorch zipfile format.')
    else:
        print('All Stanza checkpoints are already in PyTorch zipfile format.')


def download_stanza_models(force=False):
    import stanza

    os.makedirs(STANZA_DIR, exist_ok=True)
    for lang in ('zh-hans', 'zh-hant'):
        lang_dir = os.path.join(STANZA_DIR, lang)
        if os.path.isdir(lang_dir) and not force:
            print(f'Skipping Stanza {lang} download (already exists: {lang_dir})')
            continue
        print(f'Downloading Stanza {lang} (tokenize, pos)...')
        stanza.download(lang, model_dir=STANZA_DIR, processors='tokenize,pos')
    migrate_stanza_checkpoints()


def main():
    parser = argparse.ArgumentParser(description='Set up offline data and models for ShuMao.')
    parser.add_argument('--force', action='store_true', help='Re-download resources even if already present.')
    parser.add_argument('--skip-stanza', action='store_true', help='Skip downloading Stanza NLP models.')
    args = parser.parse_args()

    os.makedirs(RESOURCES_DIR, exist_ok=True)

    download_cedict(force=args.force)
    download_hsk30(force=args.force)
    download_tatoeba(force=args.force)
    download_hanzi_writer_data(force=args.force)

    if not args.skip_stanza:
        download_stanza_models(force=args.force)

    print('Building resources/dictionary.db...')
    convert.main()
    print('Setup complete! Start the server with: python app.py')


if __name__ == '__main__':
    main()
