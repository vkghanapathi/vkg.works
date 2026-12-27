"""
build.py — Static site builder for vkg.works
Usage: python scripts/build.py --site-url https://vkg.works [--social]
"""
from __future__ import annotations
import argparse
import html as html_mod
import json
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape

from converters import (
    ArticleData, CONVERTERS,
    convert_audio, convert_video_md, convert_coverage, convert_markdown,
    convert_book_folder,
)
import rss as rss_module

# ─── Paths ──────────────────────────────────────────────────────────────────
ROOT = Path(__file__).parent.parent
CONTENT_DIR = ROOT / 'content'
TEMPLATES_DIR = ROOT / 'templates'
ASSETS_DIR = ROOT / 'assets'
STATE_FILE = ROOT / 'state' / 'posted.json'
REGISTRY_FILE = ROOT / 'state' / 'registry.json'
SITE_DIR = ROOT / 'site'

SECTION_PREFIX = {
    'articles': 'A',  'poems': 'P',  'songs': 'S',  'books': 'B',
    'audio': 'AU',    'video': 'V',  'projects': 'PR', 'coverage': 'C',
}

SECTIONS = ['articles', 'poems', 'songs', 'books', 'audio', 'video',
            'projects', 'live', 'coverage', 'contact']

# Template to use per section
SECTION_TEMPLATES = {
    'articles': 'article.html',
    'poems':    'poem_song.html',
    'songs':    'poem_song.html',
    'books':    'book.html',
    'audio':    'audio.html',
    'video':    'video.html',
    'projects': 'article.html',
    'coverage': 'coverage_gallery.html',
}

SECTION_TITLES = {
    'articles': 'Articles',
    'poems':    'Poems',
    'songs':    'Songs',
    'books':    'Books',
    'audio':    'Audio',
    'video':    'Video',
    'projects': 'Projects',
    'live':     'Live',
    'coverage': 'Coverage',
    'contact':  'Contact',
}

# Sections that get a full-screen recitation slideshow at /{section}/{slug}/slideshow/
SLIDESHOW_SECTIONS = {'poems', 'songs'}

QUEUE_STATUSES = {'planned', 'draft', 'in-progress', 'in progress', 'incomplete'}
PUBLISHED_STATUS = 'published'


# ─── Registry ───────────────────────────────────────────────────────────────
def load_registry() -> dict:
    if REGISTRY_FILE.exists():
        return json.loads(REGISTRY_FILE.read_text(encoding='utf-8'))
    return {s: {} for s in SECTION_PREFIX}


def save_registry(registry: dict) -> None:
    REGISTRY_FILE.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY_FILE.write_text(
        json.dumps(registry, indent=2, ensure_ascii=False),
        encoding='utf-8'
    )


def assign_refs(sections: dict, registry: dict) -> None:
    """Assign permanent A·0001-style refs to every item. Idempotent."""
    for section, items in sections.items():
        if section not in SECTION_PREFIX:
            continue
        prefix = SECTION_PREFIX[section]
        reg = registry.setdefault(section, {})
        next_num = max(reg.values(), default=0) + 1
        for item in sorted(items, key=lambda x: x.date or '0000-00-00'):
            if item.slug not in reg:
                reg[item.slug] = next_num
                next_num += 1
            item.ref = f"{prefix}·{reg[item.slug]:04d}"


# ─── Jinja2 env ─────────────────────────────────────────────────────────────
def _make_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(['html']),
        keep_trailing_newline=True,
    )
    # urlencode filter for pdf_embed template
    from urllib.parse import quote
    env.filters['urlencode'] = lambda s: quote(str(s), safe='/:')

    # author cross-linking: resolve a display name -> /authors/<slug>/ (or #slug).
    # Lazy per-call read of the map emitted by build_authors.py, so order is irrelevant.
    def _author_url(name):
        if not name:
            return None
        rf = REGISTRY_FILE.parent / 'authors_resolved.json'
        if not rf.exists():
            return None
        try:
            m = json.loads(rf.read_text(encoding='utf-8'))
        except Exception:
            return None
        e = m.get(str(name))
        return e['url'] if e else None
    env.filters['author_url'] = _author_url
    return env


# ─── Scanning ───────────────────────────────────────────────────────────────
def scan_section(section: str) -> list[ArticleData]:
    section_dir = CONTENT_DIR / section
    if not section_dir.exists():
        return []

    items: list[ArticleData] = []
    text_exts = set(CONVERTERS.keys())
    audio_exts = {'.mp3', '.m4a', '.ogg', '.wav'}
    processed_slugs: set[str] = set()

    if section == 'audio':
        for f in sorted(section_dir.iterdir()):
            if f.suffix.lower() in audio_exts:
                md_companion = f.with_suffix('.md')
                data = convert_audio(f, section, md_companion if md_companion.exists() else None)
                if data.slug not in processed_slugs:
                    items.append(data)
                    processed_slugs.add(data.slug)
        return _sort_items(items)

    if section == 'video':
        for f in sorted(section_dir.iterdir()):
            if f.suffix.lower() == '.md':
                data = convert_video_md(f, section)
                if data.slug not in processed_slugs:
                    items.append(data)
                    processed_slugs.add(data.slug)
        return _sort_items(items)

    if section == 'coverage':
        for entry in sorted(section_dir.iterdir()):
            if entry.is_dir():
                data = convert_coverage(entry, section)
                if data.slug not in processed_slugs:
                    items.append(data)
                    processed_slugs.add(data.slug)
            elif entry.suffix.lower() == '.md':
                data = convert_coverage(entry, section)
                if data.slug not in processed_slugs:
                    items.append(data)
                    processed_slugs.add(data.slug)
        return _sort_items(items)

    if section == 'books':
        for entry in sorted(section_dir.iterdir()):
            if entry.is_dir() and not entry.name.startswith('.'):
                try:
                    data = convert_book_folder(entry, section)
                except Exception as e:
                    print(f'  WARNING: book {entry.name}: {e}', file=sys.stderr)
                    continue
                if data.slug not in processed_slugs:
                    items.append(data)
                    processed_slugs.add(data.slug)
        return _sort_items(items)

    for f in sorted(section_dir.iterdir()):
        if not f.is_file():
            continue
        suffix = f.suffix.lower()
        if suffix not in text_exts:
            continue
        # Skip .md sidecars — their metadata is read by convert_docx instead
        if suffix == '.md' and f.with_suffix('.docx').exists():
            continue
        converter = CONVERTERS[suffix]
        try:
            data = converter(f, section)
        except Exception as e:
            print(f'  WARNING: failed to convert {f}: {e}', file=sys.stderr)
            continue
        if data.slug not in processed_slugs:
            items.append(data)
            processed_slugs.add(data.slug)

    return _sort_items(items)


def _sort_items(items: list[ArticleData]) -> list[ArticleData]:
    return sorted(items, key=lambda x: x.date or '0000-00-00', reverse=True)


def _get_categories(items: list[ArticleData]) -> list[str]:
    """Return ordered unique categories preserving first-seen order."""
    seen: list[str] = []
    for item in items:
        if item.category and item.category not in seen:
            seen.append(item.category)
    return seen


def scan_all_sections() -> dict[str, list[ArticleData]]:
    print('Scanning content...')
    sections: dict[str, list[ArticleData]] = {}
    for s in SECTIONS:
        if s in ('live', 'contact'):
            continue
        items = scan_section(s)
        sections[s] = items
        print(f'  {s}: {len(items)} item(s)')
    return sections


# ─── Rendering ──────────────────────────────────────────────────────────────
def render_site(sections: dict[str, list[ArticleData]], site_url: str, env: Environment) -> None:
    print('Rendering site...')
    SITE_DIR.mkdir(parents=True, exist_ok=True)

    # Copy assets
    site_assets = SITE_DIR / 'assets'
    if site_assets.exists():
        shutil.rmtree(site_assets)
    if ASSETS_DIR.exists():
        shutil.copytree(str(ASSETS_DIR), str(site_assets))
        print('  Copied assets/')

    # Separate queue items (planned/draft) from published items
    queue_items: list[ArticleData] = []
    for section_name in list(sections.keys()):
        regular, queued = [], []
        for item in sections[section_name]:
            status = (item.status or '').strip().lower()
            # Queue: draft/incomplete/blank/unknown — only 'published' stays live
            if status != PUBLISHED_STATUS:
                queued.append(item)
            else:
                regular.append(item)
        sections[section_name] = regular
        queue_items.extend(queued)

    # Render home page
    all_items = [item for items in sections.values() for item in items]
    featured_items = [i for i in all_items if getattr(i, 'featured', False)]
    latest_items = sorted(
        [i for i in all_items if i.date],
        key=lambda x: x.date, reverse=True
    )[:7]
    # Extra hero portraits: any assets/img/vkg-hero-*.jpg|jpeg|png, in name order.
    # Drop a file in and it appears on the home page — no code change needed.
    hero_extra = sorted(
        f'/assets/img/{p.name}'
        for p in ASSETS_DIR.glob('img/vkg-hero-*')
        if p.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp')
    )
    home_tmpl = env.get_template('home.html')
    (SITE_DIR / 'index.html').write_text(
        home_tmpl.render(
            sections=sections,
            featured_items=featured_items,
            latest_items=latest_items,
            hero_extra=hero_extra,
            site_url=site_url,
        ),
        encoding='utf-8'
    )
    print('  Rendered index.html')

    # Render section list pages
    list_tmpl = env.get_template('section_list.html')
    for section_name, items in sections.items():
        sec_dir = SITE_DIR / section_name
        sec_dir.mkdir(parents=True, exist_ok=True)
        categories = _get_categories(items)
        (sec_dir / 'index.html').write_text(
            list_tmpl.render(
                section_name=section_name,
                section_title=SECTION_TITLES.get(section_name, section_name.title()),
                items=items,
                categories=categories,
                active_category=None,
            ),
            encoding='utf-8'
        )
        # Render per-category sub-pages
        if categories:
            section_title = SECTION_TITLES.get(section_name, section_name.title())
            for cat in categories:
                cat_slug = cat.lower().replace(' ', '-')
                filtered = [item for item in items if item.category == cat]
                cat_dir = sec_dir / cat_slug
                cat_dir.mkdir(parents=True, exist_ok=True)
                (cat_dir / 'index.html').write_text(
                    list_tmpl.render(
                        section_name=section_name,
                        section_title=section_title,
                        items=filtered,
                        categories=categories,
                        active_category=cat,
                    ),
                    encoding='utf-8'
                )

    # Render individual item pages
    show_tmpl = env.get_template('slideshow.html')
    show_count = 0
    for section_name, items in sections.items():
        tmpl_name = SECTION_TEMPLATES.get(section_name)
        if not tmpl_name:
            continue
        for item in items:
            item_dir = SITE_DIR / section_name / item.slug
            item_dir.mkdir(parents=True, exist_ok=True)

            # Recitation slideshow — one shloka per full-screen slide.
            # Split first, so the item page knows whether to show the link.
            verses = []
            if section_name in SLIDESHOW_SECTIONS and not item.is_pdf:
                verses = split_verses(item.body_html)

            item_tmpl = env.get_template('pdf_embed.html' if item.is_pdf else tmpl_name)
            ctx = _build_context(item, site_url)
            ctx['has_slideshow'] = bool(verses)
            html = item_tmpl.render(**ctx)
            (item_dir / 'index.html').write_text(html, encoding='utf-8')

            # Top-level alias: also output at /{alias}/ if frontmatter specifies it
            if getattr(item, 'top_level_alias', None):
                alias_dir = SITE_DIR / item.top_level_alias
                alias_dir.mkdir(parents=True, exist_ok=True)
                (alias_dir / 'index.html').write_text(html, encoding='utf-8')
                for old in item.redirect_from:
                    # An empty, climbing or section address would overwrite another page.
                    if not re.fullmatch(r'[\w-]+(/[\w-]+)*', old) or old in sections or old == item.top_level_alias:
                        raise ValueError(f'{item.title}: unusable redirect_from address {old!r}')
                    old_dir = SITE_DIR / old
                    old_dir.mkdir(parents=True, exist_ok=True)
                    (old_dir / 'index.html').write_text(
                        _redirect_page(f'/{item.top_level_alias}/', site_url, item.title), encoding='utf-8')

            if verses:
                show_dir = item_dir / 'slideshow'
                show_dir.mkdir(parents=True, exist_ok=True)
                (show_dir / 'index.html').write_text(
                    show_tmpl.render(
                        title=item.title,
                        slug=item.slug,
                        section_name=section_name,
                        lang=(getattr(item, 'language', None) or 'sa').split(';')[0],
                        verses=verses,
                        verses_json=json.dumps(verses, ensure_ascii=False),
                    ),
                    encoding='utf-8',
                )
                show_count += 1

            # Copy associated binary files
            _copy_item_assets(item, item_dir)

    print(f'  Rendered {sum(len(v) for v in sections.values())} item pages')
    if show_count:
        print(f'  Rendered {show_count} recitation slideshows')

    # Render book chapter pages
    chapter_tmpl = env.get_template('book_chapter.html')
    ch_count = 0
    for item in sections.get('books', []):
        chs = getattr(item, 'chapters', [])
        if not chs:
            continue
        book_dir = SITE_DIR / 'books' / item.slug
        for i, ch in enumerate(chs):
            ch_dir = book_dir / ch['slug']
            ch_dir.mkdir(parents=True, exist_ok=True)
            (ch_dir / 'index.html').write_text(
                chapter_tmpl.render(
                    title=f"{ch['title']} — {item.title}",
                    book_title=item.title,
                    book_slug=item.slug,
                    chapter_title=ch['title'],
                    body_html=ch['body_html'],
                    prev_chapter=chs[i - 1] if i > 0 else None,
                    next_chapter=chs[i + 1] if i < len(chs) - 1 else None,
                    chapter_num=i + 1,
                    total_chapters=len(chs),
                    author=item.author,
                    uid=getattr(item, 'uid', None),
                ),
                encoding='utf-8',
            )
            ch_count += 1
    if ch_count:
        print(f'  Rendered {ch_count} book chapter pages')

    # Compositions index: every published item with an address under /compose/
    composed = sorted((i for items in sections.values() for i in items
                       if (getattr(i, 'top_level_alias', None) or '').startswith('compose/')),
                      key=lambda i: i.date or '', reverse=True)
    if composed:
        compose_dir = SITE_DIR / 'compose'
        compose_dir.mkdir(parents=True, exist_ok=True)
        (compose_dir / 'index.html').write_text(
            env.get_template('compose.html').render(items=composed), encoding='utf-8')

    # Render live page
    _render_live(env)

    # Render contact page
    contact_tmpl = env.get_template('contact.html')
    contact_dir = SITE_DIR / 'contact'
    contact_dir.mkdir(parents=True, exist_ok=True)
    (contact_dir / 'index.html').write_text(
        contact_tmpl.render(), encoding='utf-8'
    )

    # Render queue page (planned + draft items)
    queue_tmpl = env.get_template('queue.html')
    queue_dir = SITE_DIR / 'queue'
    queue_dir.mkdir(parents=True, exist_ok=True)
    (queue_dir / 'index.html').write_text(
        queue_tmpl.render(queue_items=queue_items),
        encoding='utf-8'
    )

    # Render master catalogue page
    _render_catalogue(sections, queue_items, env)


def _render_catalogue(sections: dict, queue_items: list, env: Environment) -> None:
    """Render the master catalogue page — published items only."""
    # Catalogue shows only published items (sections dict at this point is already filtered)
    all_items: list[ArticleData] = []
    for items in sections.values():
        all_items.extend(items)

    # Sort by uid (natural numeric order), falling back to date then title
    def _sort_key(item: ArticleData):
        uid = getattr(item, 'uid', None) or ''
        return uid if uid else '\xff' + (item.date or '0000') + item.title

    catalogue_items = sorted(all_items, key=_sort_key)

    # Derive filter option lists (sorted, non-empty values only)
    sections_available = sorted({i.section for i in catalogue_items if i.section})
    languages_available = sorted({i.language for i in catalogue_items if getattr(i, 'language', None)})
    subjects_available  = sorted({i.subject  for i in catalogue_items if getattr(i, 'subject',  None)})

    # Per-section counts for stats strip
    from collections import Counter
    section_counts = Counter(i.section for i in catalogue_items if i.section)

    cat_tmpl = env.get_template('catalogue.html')
    cat_dir  = SITE_DIR / 'catalogue'
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / 'index.html').write_text(
        cat_tmpl.render(
            catalogue_items=catalogue_items,
            total=len(catalogue_items),
            sections_available=sections_available,
            languages_available=languages_available,
            subjects_available=subjects_available,
            section_counts=section_counts,
        ),
        encoding='utf-8'
    )
    print(f'  Rendered catalogue ({len(catalogue_items)} items)')

    # Authors & Publications layer (additive; safe if it fails)
    try:
        import build_authors
        build_authors.render(env)
    except Exception as e:
        print(f'  WARNING: build_authors failed: {e}', file=sys.stderr)


# ─── Verse splitting (for the recitation slideshow) ─────────────────────────
# Lines like "1.   शरीरभ्रान्तिनिवारणम्" open a verse; a leading number with a
# short title is a section heading, a bare number is just a marker.
_VERSE_HEADING = re.compile(r'^\s*([0-9]{1,3}|[०-९]{1,3})\s*[.)।॥:\-]*\s*(.{0,60})$')
# Traditional closing marker: "॥ ५ ॥" or "।। 5 ।।" at the end of a line.
_VERSE_CLOSER = re.compile(r'[।॥]{1,2}\s*[0-9०-९]{1,3}\s*[।॥]{1,2}\s*$')
_TAG = re.compile(r'<[^>]+>')


_DEVA_DIGITS = str.maketrans('०१२३४५६७८९', '0123456789')


def _html_paragraphs(body_html: str) -> list[str]:
    """Flatten body_html into a list of plain-text lines, blanks dropped."""
    if not body_html:
        return []
    text = re.sub(r'(?i)<br\s*/?>', '\n', body_html)
    text = re.sub(r'(?i)</(p|div|h[1-6]|li|tr)>', '\n', text)
    text = _TAG.sub('', text)
    text = html_mod.unescape(text)
    # DOCX conversion leaves non-breaking spaces in the numbered headings.
    text = text.replace(' ', ' ')
    return [ln.strip() for ln in text.split('\n') if ln.strip()]


def _heading_number(line: str) -> int | None:
    """The work's own verse number from a heading like '12.  प्राणोत्क्रान्तिः'."""
    m = _VERSE_HEADING.match(line)
    if not m:
        return None
    try:
        return int(m.group(1).translate(_DEVA_DIGITS))
    except ValueError:
        return None


def _tidy(line: str) -> str:
    """Collapse the runs of whitespace that DOCX numbering leaves behind."""
    return re.sub(r'\s{2,}', ' ', line).strip()


def split_verses(body_html: str) -> list[dict]:
    """Split a work's body into one entry per verse, for the slideshow.

    Returns [{'heading': str, 'text': str, 'num': int | None}, …] — 'num' is the
    work's own verse number where it prints one, so "jump to 42" reaches verse
    42 rather than the 42nd slide. Three strategies, in order: numbered headings
    (most of VKG's Sanskrit works), traditional trailing verse markers, and —
    failing both — one slide per line.
    """
    lines = _html_paragraphs(body_html)
    if not lines:
        return []

    # Strategy 1 — a numbered heading opens each verse.
    heads = [i for i, ln in enumerate(lines) if _VERSE_HEADING.match(ln)]
    if len(heads) >= 2:
        verses: list[dict] = []
        # Anything before the first numbered heading is an opening slide
        # (an invocation or the refrain line) — never dropped.
        if heads[0] > 0:
            verses.append({'heading': '', 'text': '\n'.join(lines[:heads[0]]), 'num': None})
        for n, start in enumerate(heads):
            end = heads[n + 1] if n + 1 < len(heads) else len(lines)
            body = lines[start + 1:end]
            num = _heading_number(lines[start])
            if body:
                verses.append({'heading': _tidy(lines[start]), 'text': '\n'.join(body),
                               'num': num})
            else:
                # A lone number with no following lines — keep it as its own slide.
                verses.append({'heading': '', 'text': _tidy(lines[start]), 'num': num})
        return verses

    # Strategy 2 — a trailing "॥ n ॥" closes each verse.
    closers = [i for i, ln in enumerate(lines) if _VERSE_CLOSER.search(ln)]
    if len(closers) >= 2:
        verses, start = [], 0
        for end in closers:
            m = re.search(r'([0-9०-९]{1,3})', _VERSE_CLOSER.search(lines[end]).group(0))
            num = int(m.group(1).translate(_DEVA_DIGITS)) if m else None
            verses.append({'heading': '', 'text': '\n'.join(lines[start:end + 1]),
                           'num': num})
            start = end + 1
        if start < len(lines):
            verses.append({'heading': '', 'text': '\n'.join(lines[start:]), 'num': None})
        return verses

    # Strategy 3 — one slide per line.
    return [{'heading': '', 'text': ln, 'num': None} for ln in lines]


def _redirect_page(target: str, site_url: str, title: str) -> str:
    """A static forwarding page (the host serves plain files)."""
    t = html_mod.escape(title)
    target, site_url = html_mod.escape(target), html_mod.escape(site_url)
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><title>{t}</title>'
            f'<link rel="canonical" href="{site_url}{target}"><meta http-equiv="refresh" content="0; url={target}">'
            f'</head><body><p><a href="{target}">{t}</a></p></body></html>')


def _build_context(item: ArticleData, site_url: str) -> dict:
    """Build Jinja2 template context from ArticleData."""
    page_url = f'{site_url}/{item.section}/{item.slug}/'
    ctx = {
        'title':        item.title,
        'date':         item.date,
        'date_display': item.date_display,
        'author':       item.author,
        'excerpt':      item.excerpt,
        'body_html':    item.body_html,
        'slug':         item.slug,
        'section_name': item.section,
        'site_url':     site_url,
        'page_url':     page_url,
    }
    if item.is_pdf:
        ctx['pdf_url'] = f'/{item.section}/{item.slug}/{item.pdf_filename}'
        ctx['filename'] = item.pdf_filename
    if item.audio_file:
        ctx['audio_url'] = f'/{item.section}/{item.slug}/{item.audio_file}'
        ctx['audio_filename'] = item.audio_file
        # notation_pdf field repurposed to store MIME type for audio items
        if item.section == 'audio':
            ctx['audio_mime'] = item.notation_pdf or 'audio/mpeg'
    if item.youtube_url:
        ctx['youtube_url'] = item.youtube_url
        ctx['youtube_embed_url'] = item.youtube_url
    if item.notation_pdf and item.section not in ('audio',):
        ctx['notation_pdf_url'] = f'/{item.section}/{item.slug}/{item.notation_pdf}'
    if item.pdf_file:
        ctx['pdf_url'] = f'/{item.section}/{item.slug}/{item.pdf_file}'
    if item.video_file:
        ctx['video_file_url'] = f'/{item.section}/{item.slug}/{item.video_file}'
    if item.coverage_type:
        ctx['coverage_type'] = item.coverage_type
    if item.source_url:
        ctx['source_url'] = item.source_url
    if item.photos:
        ctx['photos'] = item.photos
    if getattr(item, 'lyrics_tabs', None):
        ctx['lyrics_tabs'] = item.lyrics_tabs
    if item.ref:
        ctx['ref'] = item.ref
    if item.category:
        ctx['category'] = item.category
    if item.abstract:
        ctx['abstract'] = item.abstract
    if item.preamble:
        ctx['preamble'] = item.preamble
    if getattr(item, 'keywords', None):
        ctx['keywords'] = item.keywords
    if getattr(item, 'uid', None):
        ctx['uid'] = item.uid
    if getattr(item, 'language', None):
        ctx['language'] = item.language
    if getattr(item, 'map', None) and item.map_status == 'approved':
        ctx['map'] = item.map
        ctx['map_status'] = item.map_status
    if getattr(item, 'translation_en', None) and item.translation_status == 'approved':
        ctx['translation_en'] = item.translation_en
    if getattr(item, 'translation_te', None) and item.translation_status == 'approved':
        ctx['translation_te'] = item.translation_te
    if getattr(item, 'chapters', None):
        ctx['chapters'] = item.chapters
    return ctx


def _copy_item_assets(item: ArticleData, item_dir: Path) -> None:
    """Copy binary files (PDF, audio, images) into the built item directory."""
    src_dir = CONTENT_DIR / item.section

    # Books: source files live in content/books/{slug}/
    if item.section == 'books':
        book_src = CONTENT_DIR / 'books' / item.slug
        if item.pdf_file and (book_src / item.pdf_file).exists():
            shutil.copy2(str(book_src / item.pdf_file), str(item_dir / item.pdf_file))
        for img_fname, img_bytes in getattr(item, 'extracted_images', []):
            (item_dir / img_fname).write_bytes(img_bytes)
        return

    # For coverage folders, source is the folder itself
    if item.section == 'coverage':
        coverage_folder = CONTENT_DIR / 'coverage' / item.slug
        if not coverage_folder.exists():
            # Try with date prefix
            for d in (CONTENT_DIR / 'coverage').iterdir():
                if d.is_dir() and d.name.endswith(f'-{item.slug}'):
                    coverage_folder = d
                    break
        if coverage_folder.exists():
            img_exts = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
            for img in coverage_folder.iterdir():
                if img.suffix.lower() in img_exts:
                    shutil.copy2(str(img), str(item_dir / img.name))
        return

    # Copy PDF
    for attr in ('pdf_filename', 'pdf_file'):
        fname = getattr(item, attr, None)
        if fname:
            src = src_dir / fname
            if src.exists():
                shutil.copy2(str(src), str(item_dir / fname))

    # Copy audio
    if item.audio_file:
        src = src_dir / item.audio_file
        if src.exists():
            shutil.copy2(str(src), str(item_dir / item.audio_file))

    # Media folder of a song with lyrics_tabs: content/songs/{slug}/
    if getattr(item, 'lyrics_tabs', None) and (src_dir / item.slug).is_dir():
        shutil.copytree(str(src_dir / item.slug), str(item_dir), dirs_exist_ok=True)

    # Copy notation PDF
    if item.notation_pdf and item.section not in ('audio',):
        src = src_dir / item.notation_pdf
        if src.exists():
            shutil.copy2(str(src), str(item_dir / item.notation_pdf))

    # Copy video file
    if item.video_file:
        src = src_dir / item.video_file
        if src.exists():
            shutil.copy2(str(src), str(item_dir / item.video_file))

    # Write extracted images (from DOCX inline images)
    for img_fname, img_bytes in getattr(item, 'extracted_images', []):
        (item_dir / img_fname).write_bytes(img_bytes)


def _render_live(env: Environment) -> None:
    live_dir = CONTENT_DIR / 'live'
    events_file = live_dir / 'events.yaml'
    stream_file = live_dir / 'stream.yaml'

    events = []
    stream_active = False
    stream_url = ''
    stream_title = ''

    if events_file.exists():
        data = yaml.safe_load(events_file.read_text(encoding='utf-8')) or {}
        events = data.get('events', [])
        # Filter out past events
        today = datetime.now(tz=timezone.utc).date().isoformat()
        events = [e for e in events if str(e.get('date', '')) >= today]

    if stream_file.exists():
        data = yaml.safe_load(stream_file.read_text(encoding='utf-8')) or {}
        stream_active = data.get('stream_active', False)
        stream_url = data.get('stream_url', '')
        stream_title = data.get('stream_title', 'Live')

    live_tmpl = env.get_template('live.html')
    live_out = SITE_DIR / 'live'
    live_out.mkdir(parents=True, exist_ok=True)
    (live_out / 'index.html').write_text(
        live_tmpl.render(
            events=events,
            stream_active=stream_active,
            stream_url=stream_url,
            stream_title=stream_title,
        ),
        encoding='utf-8'
    )


# ─── Social media state ──────────────────────────────────────────────────────
def load_posted() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding='utf-8'))
    return {}


def detect_new_items(sections: dict[str, list[ArticleData]]) -> list[tuple[str, ArticleData]]:
    posted = load_posted()
    new_items = []
    for section_name, items in sections.items():
        for item in items:
            key = f'{section_name}:{item.slug}'
            if key not in posted:
                new_items.append((section_name, item))
    return new_items


def save_posted(new_items: list[tuple[str, ArticleData]], platforms: list[str]) -> None:
    posted = load_posted()
    for section_name, item in new_items:
        key = f'{section_name}:{item.slug}'
        posted[key] = {
            'posted_at': datetime.now(tz=timezone.utc).isoformat(),
            'platforms': platforms,
            'title': item.title,
        }
    STATE_FILE.write_text(
        json.dumps(posted, indent=2, ensure_ascii=False),
        encoding='utf-8'
    )


# ─── Main ────────────────────────────────────────────────────────────────────
def main() -> None:
    parser = argparse.ArgumentParser(description='Build vkg.works static site')
    parser.add_argument('--site-url', default='https://vkg.works')
    parser.add_argument('--social', action='store_true',
                        help='Post new items to social media')
    parser.add_argument('--dry-run', action='store_true',
                        help='Build site but skip FTP and social (test mode)')
    args = parser.parse_args()

    site_url = args.site_url.rstrip('/')
    env = _make_env()

    # 1. Scan all content
    sections = scan_all_sections()

    # 1b. Assign permanent reference numbers
    registry = load_registry()
    assign_refs(sections, registry)

    # 2. Render static site
    render_site(sections, site_url, env)

    # 2b. Copy static pages (e.g. apps/, any hand-authored HTML)
    static_dir = ROOT / 'static'
    if static_dir.exists():
        for item in static_dir.rglob('*'):
            if item.is_file():
                dest = SITE_DIR / item.relative_to(static_dir)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(item), str(dest))
        print(f'  Copied static pages from static/')

    # 3. Generate RSS feed
    rss_output = SITE_DIR / 'rss.xml'
    rss_module.generate(sections, site_url, rss_output)
    print(f'  Generated rss.xml ({sum(len(v) for v in sections.values())} items)')

    # 4. Save updated registry
    save_registry(registry)

    # 5. Detect new items for social posting
    new_items = detect_new_items(sections)
    if new_items:
        print(f'  {len(new_items)} new item(s) detected for social media')

    # 6. Social posting (only if --social and not --dry-run)
    if args.social and not args.dry_run and new_items:
        import social as social_module
        posted_platforms = social_module.post_all(new_items, site_url)
        save_posted(new_items, posted_platforms)
        print(f'  Social media: posted to {posted_platforms}')
    elif new_items and not args.social:
        print('  (Use --social flag to post to social media)')

    print(f'\nBuild complete. Output: {SITE_DIR}')


if __name__ == '__main__':
    main()
