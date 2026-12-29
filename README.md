# ShuMao
ShuMao (书猫, lit. book cat) is an English-Chinese dictionary website inspired by MDBG.
Unlike most online dictionaries, ShuMao is open-source and does not rely on external network services at runtime, allowing it to be self-hosted for privacy or reliability.

## Quick Start

### 1. Install Dependencies
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

> **Note (GPU vs. CPU-only):** `requirements.txt` keeps the default PyTorch build so NVIDIA GPU / CUDA and Apple Silicon MPS machines can accelerate Stanza automatically. If you are deploying on a lightweight **CPU-only** Linux server or VPS and want to skip ~2.5 GB of unused CUDA packages, install CPU-only PyTorch first:
> ```bash
> pip install torch --index-url https://download.pytorch.org/whl/cpu
> pip install -r requirements.txt
> ```

### 2. Download Offline Data & Build the Database
```bash
python setup.py
```
This downloads CC-CEDICT, HSK 3.0, Tatoeba Mandarin–English sentence pairs, Hanzi Writer stroke-order JSON files, and Stanza (`zh-hans`, `zh-hant`) models into `resources/` and `static/hanzi-writer-data/`.

It also upgrades any legacy non-zipfile Stanza `.pt` checkpoints to PyTorch zipfile format so modern PyTorch 2.6+ (`weights_only=True`) loads them safely on both CPU and GPU.

Optional flags:
- `python setup.py --force` — re-download all datasets and models
- `python setup.py --skip-stanza` — skip downloading Stanza models (dictionary search works without them)

### 3. Run the Server
```bash
python app.py
# or:
flask --app app run
```
Server startup stays fast because installed Stanza models preload in the background shortly after boot (set `STANZA_PRELOAD=0` to disable preloading, and `LOG_LEVEL=DEBUG` for verbose logs).

## Technical Architecture
ShuMao is powered by a Python Flask web server serving a vanilla HTML/CSS/JS frontend.
Dictionary entries, HSK 3.0 per-reading levels, normalized pinyin, and example sentences are stored in a SQLite database with FTS5 full-text search.

## Features
- Chinese, English, numbered pinyin (`nv3`, `mao1`), and tone-marked pinyin (`nǚ`, `māo`) search
- Simplified / Traditional toggle (`简 / 繁`) persisted in `localStorage`
- Character breakdown with canonical traditional forms and interactive Hanzi Writer stroke-order animations
- Offline WebAssembly handwriting recognition (HanziLookup)
- Sentence analysis with lazy-loaded Stanza (`zh-hans` / `zh-hant`) and dictionary-guided fallback splitting

## Resources
[CC-CEDICT](https://www.mdbg.net/chinese/dictionary?page=cc-cedict): Chinese-English dictionary

[Hanzi Writer](https://hanziwriter.org/): Stroke order animations

[HanziLookup](https://github.com/gugray/hanzi_lookup): Chinese handwriting recognition

[HSK 3.0 Vocabulary](https://github.com/ivankra/hsk30): HSK 3.0 word tagging

[Stanza](https://stanfordnlp.github.io/stanza/): Chinese grammar analysis

[Tatoeba](https://tatoeba.org/): Example translated sentences
