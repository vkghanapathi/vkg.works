"""
lyric_video.py - Render a lyric video per language for a song that has `lyrics_tabs`.

Runs on the author's machine (needs ffmpeg, OpenCV, Pillow, Playwright), not in CI.
The lyrics and meanings come from the song's frontmatter; the timings from a JSON file.

    python scripts/lyric_video.py scripts/lyric_videos/ganapati-bhajan.json \
        --photos <dir> --audio <master.wav> --master-dir <dir for 1080p files> [--langs te,en]
"""
from __future__ import annotations
import argparse
import html
import json
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import frontmatter
import numpy as np
from PIL import Image

ROOT = Path(__file__).parent.parent
W, H, FPS = 1920, 1080, 25
PANEL = (50, 40, 750, 1000)      # x, y, w, h of the picture panel
FADE = 1.0                        # seconds of cross-fade between pictures
STEPS = 7                         # frames of cross-fade between text states
FONT_DIR = (ROOT / 'assets' / 'fonts').as_uri()

CSS = f"""
@font-face {{ font-family: VijayaDV; src: url('{FONT_DIR}/VijayaDV.woff2'); }}
* {{ margin: 0; box-sizing: border-box; }}
body {{ width: {W}px; height: {H}px; background: transparent; color: #fff6e0;
        font-family: 'Nirmala UI', sans-serif; text-shadow: 0 2px 8px #000; }}
main {{ position: absolute; left: 860px; top: 40px; width: 1010px; height: 1000px;
        display: flex; flex-direction: column; justify-content: center; }}
.ln {{ margin-bottom: 14px; color: #eadcc0; }}
.ln b {{ display: block; font: 400 68px/1.3 VijayaDV, 'Nirmala UI'; }}
.ln i {{ display: block; font-style: normal; font-size: 34px; line-height: 1.35; }}
.on {{ color: #ffcf5a; }}
.mean {{ margin-top: 22px; padding-top: 24px; border-top: 3px solid #e8c870;
         font-size: 44px; line-height: 1.45; }}
.title b {{ display: block; font: 400 112px/1.3 VijayaDV; color: #ffcf5a; }}
.title p {{ font-size: 42px; line-height: 1.5; margin-top: 18px; }}
"""


def cover(img: np.ndarray, w: int, h: int) -> np.ndarray:
    ih, iw = img.shape[:2]
    s = max(w / iw, h / ih)
    r = cv2.resize(img, (round(iw * s), round(ih * s)), interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC)
    y, x = (r.shape[0] - h) // 2, (r.shape[1] - w) // 2
    return r[y:y + h, x:x + w]


def render_background(cfg: dict, photos: Path, out: Path) -> None:
    """Blurred picture full-frame, sharp picture in the panel with a slow zoom."""
    px, py, pw, ph = PANEL
    pics = {}
    for name, spec in cfg['pictures'].items():
        img = np.array(Image.open(photos / spec['file']).convert('RGB'))[:, :, ::-1]
        if 'crop' in spec:
            x0, y0, x1, y1 = spec['crop']
            img = img[y0:y1, x0:x1]
        back = cv2.GaussianBlur(cv2.resize(cover(img, W // 4, H // 4), (W, H)), (0, 0), 22)
        pics[name] = ((back * 0.30).astype(np.uint8), cover(np.ascontiguousarray(img), pw * 5 // 4, ph * 5 // 4))

    shots, total = cfg['shots'], cfg['duration']

    def frame(i: int, t: float) -> np.ndarray:
        start, name = shots[i]
        end = shots[i + 1][0] if i + 1 < len(shots) else total
        back, sharp = pics[name]
        k = min(1.0, max(0.0, (t - start) / (end - start + FADE)))
        k = 1 - k if i % 2 else k                       # alternate zoom in / out
        s = 0.8 * (1 + 0.10 * k)                        # 0.8 = panel size exactly
        m = np.float32([[s, 0, pw / 2 - s * sharp.shape[1] / 2], [0, s, ph / 2 - s * sharp.shape[0] / 2]])
        f = back.copy()
        f[py - 4:py + ph + 4, px - 4:px + pw + 4] = (112, 200, 232)
        f[py:py + ph, px:px + pw] = cv2.warpAffine(sharp, m, (pw, ph), flags=cv2.INTER_LINEAR,
                                                   borderMode=cv2.BORDER_REPLICATE)
        return f

    enc = subprocess.Popen(
        ['ffmpeg', '-y', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', f'{W}x{H}', '-r', str(FPS),
         '-i', '-', '-c:v', 'h264_nvenc', '-cq', '15', '-pix_fmt', 'yuv420p', str(out)], stdin=subprocess.PIPE)
    i = 0
    for n in range(round(total * FPS)):
        t = n / FPS
        while i + 1 < len(shots) and t >= shots[i + 1][0]:
            i += 1
        f = frame(i, t)
        if i and t < shots[i][0] + FADE:
            a = (t - shots[i][0]) / FADE
            f = cv2.addWeighted(f, a, frame(i - 1, t), 1 - a, 0)
        enc.stdin.write(f.tobytes())
    enc.stdin.close()
    if enc.wait():
        raise RuntimeError('background encode failed')


def cue_html(cue: list, tabs: dict, cfg: dict, lang: str) -> str:
    _, key, line = cue
    if key in cfg['cards']:
        card = cfg['cards'][key]
        body = f"<div class=title><b>{html.escape(card['title'])}</b>" + \
               ''.join(f'<p>{html.escape(p)}</p>' for p in card['lines']) + '</div>'
    else:
        st = tabs['stanzas'][key]
        script = st.get('script', {}).get(lang)
        rows = ''
        for n, ln in enumerate(st['lines']):
            sub = f'<i>{html.escape(script[n])}</i>' if script else ''
            rows += f"<div class='ln {'on' if n == line else ''}'><b>{html.escape(ln)}</b>{sub}</div>"
        body = f"{rows}<div class=mean>{html.escape(st['meaning'][lang])}</div>"
    return f'<!doctype html><meta charset=utf-8><style>{CSS}</style><main lang={lang}>{body}</main>'


def render_text(cfg: dict, tabs: dict, lang: str, page, tmp: Path) -> Path:
    """One transparent PNG per cue plus short blends; returns an ffconcat list."""
    states, cache = [], {}
    for cue in cfg['cues']:
        k = (cue[1], cue[2])
        if k not in cache:
            src = tmp / f'{lang}.html'
            src.write_text(cue_html(cue, tabs, cfg, lang), encoding='utf-8')
            page.goto(src.as_uri())
            page.evaluate('document.fonts.ready')
            over = page.evaluate("(() => { const m = document.querySelector('main');"
                                 " return m.scrollHeight - m.clientHeight; })()")
            if over > 0:
                raise RuntimeError(f'{lang} {k}: text overflows the frame by {over}px')
            png = tmp / f'{lang}-{k[0]}-{k[1]}.png'
            page.screenshot(path=str(png), omit_background=True)
            cache[k] = png
        states.append((cue[0], cache[k]))

    seq, prev = ['ffconcat version 1.0'], np.zeros((H, W, 4), np.float32)
    used = 0                                            # frames written so far
    for i, (start, png) in enumerate(states):
        end = states[i + 1][0] if i + 1 < len(states) else cfg['duration']
        rgba = np.array(Image.open(png)).astype(np.float32)
        rgba[..., :3] *= rgba[..., 3:] / 255            # premultiply so blends stay clean
        for s in range(1, STEPS):
            mix = prev + (rgba - prev) * s / STEPS
            a = np.maximum(mix[..., 3:], 1e-3)
            mix = np.dstack([np.minimum(mix[..., :3] * 255 / a, 255), mix[..., 3:]])
            f = tmp / f'{lang}-x{i:02d}-{s}.png'
            Image.fromarray(mix.round().astype(np.uint8)).save(f, compress_level=1)
            seq += [f"file '{f.name}'", f'duration {1 / FPS}']
        hold = round(end * FPS) - used - (STEPS - 1)
        seq += [f"file '{png.name}'", f'duration {hold / FPS}']
        used += hold + STEPS - 1
        prev = rgba
    seq.append(seq[-2])
    out = tmp / f'{lang}.ffconcat'
    out.write_text('\n'.join(seq), encoding='utf-8')
    return out


def encode(bg: Path, text: Path, audio: Path, master: Path, web: Path, duration: float) -> None:
    subprocess.run(
        ['ffmpeg', '-y', '-v', 'error', '-i', str(bg), '-f', 'concat', '-i', str(text), '-i', str(audio),
         '-filter_complex', f'[1:v]fps={FPS},format=rgba[t];[0:v][t]overlay=format=auto,format=yuv420p,split[a][b];'
                            '[b]scale=1280:720[w]',
         '-map', '[a]', '-map', '2:a', '-c:v', 'h264_nvenc', '-cq', '29', '-c:a', 'aac', '-b:a', '192k',
         '-t', str(duration), '-movflags', '+faststart', str(master),
         '-map', '[w]', '-map', '2:a', '-c:v', 'libx264', '-preset', 'fast', '-crf', '31', '-threads', '6',
         '-c:a', 'aac', '-b:a', '128k', '-t', str(duration), '-movflags', '+faststart', str(web)], check=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('config', type=Path)
    ap.add_argument('--photos', type=Path, required=True)
    ap.add_argument('--audio', type=Path, required=True)
    ap.add_argument('--master-dir', type=Path, required=True)
    ap.add_argument('--langs', default='te,kn,ml,hi,en')
    a = ap.parse_args()
    cfg = json.loads(a.config.read_text(encoding='utf-8'))
    song = ROOT / cfg['song']
    tabs = frontmatter.load(str(song)).metadata['lyrics_tabs']
    web_dir = song.parent / cfg['slug']
    a.master_dir.mkdir(parents=True, exist_ok=True)
    web_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix='lyric-'))
    try:
        from playwright.sync_api import sync_playwright
        texts = {}
        with ThreadPoolExecutor(3) as pool:
            bg = tmp / 'bg.mp4'
            bg_job = pool.submit(render_background, cfg, a.photos, bg)
            with sync_playwright() as p:
                b = p.chromium.launch()
                page = b.new_page(viewport={'width': W, 'height': H})
                for lang in a.langs.split(','):
                    texts[lang] = render_text(cfg, tabs, lang, page, tmp)
                b.close()
            bg_job.result()
            jobs = [pool.submit(encode, bg, t, a.audio, a.master_dir / f"{cfg['slug']}-{lang}{cfg.get('suffix', '')}-1080p.mp4",
                                web_dir / f"{cfg['slug']}-{lang}{cfg.get('suffix', '')}.mp4", cfg['duration'])
                    for lang, t in texts.items()]
            for j in jobs:
                j.result()
        print('rendered', ', '.join(texts))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    main()
