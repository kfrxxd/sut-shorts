#!/usr/bin/env python3
"""
Суть без Воды — автоматическая сборка YouTube Shorts.

Получает сценарий (из приложения Newsroom через GitHub repository_dispatch),
озвучивает его, подбирает картинки к каждой сцене, собирает вертикальное видео
1080×1920 в фирменном стиле и присылает готовый MP4 с названием, описанием и тегами в Telegram.
"""
import asyncio
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import traceback
import urllib.parse
import urllib.request

import cv2
import numpy as np

# ---------------------------------------------------------------- настройки
W, H = 1080, 1920          # размер кадра
TOP_H = 1100               # высота верхней картинки, ниже — размытый фон
SUB_Y = TOP_H              # центр субтитров — на границе картинки и фона
FPS = 30
VOICE = os.environ.get('VOICE') or 'ru-RU-DmitryNeural'   # или ru-RU-SvetlanaNeural
RATE = os.environ.get('VOICE_RATE') or '+12%'
SCENE_MIN, SCENE_MAX = 1.5, 2.6                         # длина сцены, сек
BOOSTY = 'https://boosty.to/bezvodi_official/donate'
UA = 'SutBezVodyShorts/1.0 (https://github.com; contact via Telegram)'

ROOT = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(ROOT, 'work')
OUT = os.path.join(ROOT, 'out')
ASSETS = os.path.join(ROOT, 'assets')
FONTS = os.path.join(ROOT, 'fonts')


# Обработка голоса (выбирается переменной VOICE_FX на GitHub): studio | radio | warm | none
LOUD = 'alimiter=limit=0.95,loudnorm=I=-14:TP=-1.5:LRA=9'
VOICE_FX = {
    # чистый «студийный» звук: убрать гул и шум, подчеркнуть разборчивость, выровнять громкость
    'studio': ('highpass=f=80,afftdn=nf=-25,equalizer=f=120:t=q:w=1:g=2,equalizer=f=280:t=q:w=1.2:g=-2.5,'
               'equalizer=f=4000:t=q:w=1.5:g=3,deesser=i=0.4,'
               'acompressor=threshold=-18dB:ratio=3:attack=5:release=90:makeup=2,' + LOUD),
    # плотный «дикторский/радио» звук: сильнее компрессия и присутствие, как у новостных каналов
    'radio': ('highpass=f=90,afftdn=nf=-25,equalizer=f=150:t=q:w=1:g=3,equalizer=f=300:t=q:w=1.2:g=-3,'
              'equalizer=f=3500:t=q:w=1.2:g=4.5,aexciter=amount=1.5:freq=5000,deesser=i=0.5,'
              'acompressor=threshold=-22dB:ratio=5:attack=3:release=60:makeup=4,' + LOUD),
    # мягкий «тёплый» звук: больше низа, меньше резкости
    'warm': ('highpass=f=70,afftdn=nf=-25,bass=g=3:f=140,equalizer=f=3000:t=q:w=1.5:g=1.5,treble=g=-1.5:f=8000,'
             'deesser=i=0.5,acompressor=threshold=-20dB:ratio=2.5:attack=8:release=120:makeup=2,' + LOUD),
    'none': 'highpass=f=70,' + LOUD,
}


def voice_fx(name=None):
    return VOICE_FX.get((name or os.environ.get('VOICE_FX') or 'studio').strip(), VOICE_FX['studio'])


def env(k, d=''):
    return (os.environ.get(k) or d).strip()


def log(*a):
    print('[shorts]', *a, flush=True)


# ---------------------------------------------------------------- сеть
def http(url, data=None, headers=None, timeout=40, method=None):
    h = {'User-Agent': UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def http_json(url, payload=None, headers=None, timeout=60):
    data = None
    hh = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode()
        hh['Content-Type'] = 'application/json'
    return json.loads(http(url, data, hh, timeout).decode('utf-8'))


def download(url, path, headers=None):
    try:
        data = http(url, headers=headers, timeout=60)
        if len(data) < 2000:
            return None
        with open(path, 'wb') as f:
            f.write(data)
        return path
    except Exception as e:
        log('download fail', url[:90], e)
        return None


# ---------------------------------------------------------------- Telegram
def tg(method, payload=None, files=None):
    token = env('TG_TOKEN')
    if not token:
        return None
    url = f'https://api.telegram.org/bot{token}/{method}'
    if files:
        cmd = ['curl', '-s', '-X', 'POST', url]
        for k, v in (payload or {}).items():
            cmd += ['--form-string', f'{k}={v}']
        for k, p in files.items():
            cmd += ['-F', f'{k}=@{p}']
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=600).stdout
        return json.loads(out or '{}')
    return http_json(url, payload or {})


def tg_text(text):
    try:
        tg('sendMessage', {'chat_id': env('TG_CHAT_ID'), 'text': text[:4000], 'parse_mode': 'HTML',
                           'disable_web_page_preview': True})
    except Exception as e:
        log('tg fail', e)


def esc(s):
    return str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


# ---------------------------------------------------------------- текст
def no_plus(t):
    return re.sub(r'\+(?=[аеёиоуыэюяАЕЁИОУЫЭЮЯ])', '', t)


def clean_script(text):
    t = re.sub(r'\[[^\]]*\]', ' ', str(text))          # [пометки] не озвучиваем
    t = re.sub(r'[*_#>`~]+', ' ', t)                   # markdown
    t = re.sub(r'https?://\S+', ' ', t)
    t = re.sub(r'[ \t]+', ' ', t)
    t = re.sub(r'\n{2,}', '\n', t).strip()
    return t


# ---------------------------------------------------------------- голос
async def _edge(text, mp3, voice=None):
    import edge_tts
    try:
        comm = edge_tts.Communicate(text, voice or VOICE, rate=RATE, boundary='WordBoundary')
    except TypeError:
        comm = edge_tts.Communicate(text, voice or VOICE, rate=RATE)
    words, sentences = [], []
    with open(mp3, 'wb') as f:
        async for ch in comm.stream():
            if ch['type'] == 'audio':
                f.write(ch['data'])
            elif ch['type'] == 'WordBoundary':
                s = ch['offset'] / 1e7
                words.append([s, s + ch['duration'] / 1e7, ch['text']])
            elif ch['type'] == 'SentenceBoundary':
                s = ch['offset'] / 1e7
                sentences.append([s, s + ch['duration'] / 1e7, ch['text']])
    return words, sentences


def spread_words(sentences):
    """Если сервис дал только границы предложений — делим время по длине слов."""
    out = []
    for s, e, txt in sentences:
        ws = txt.split()
        total = sum(len(w) + 1 for w in ws) or 1
        t = s
        for w in ws:
            d = (e - s) * (len(w) + 1) / total
            out.append([t, t + d, w])
            t += d
    return out


def transcribe_words(audio_path):
    """Расставляет слова по времени через распознавание речи (faster-whisper)."""
    wav = os.path.join(WORK, 'asr.wav')
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', audio_path, '-ac', '1', '-ar', '16000', wav], check=True)
    log('распознаю слова для субтитров…')
    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', 'faster-whisper'], check=True)
    from faster_whisper import WhisperModel
    model = WhisperModel(env('WHISPER_MODEL', 'small'), device='cpu', compute_type='int8')
    segs, _ = model.transcribe(wav, language='ru', word_timestamps=True, vad_filter=True)
    words = []
    for sg in segs:
        for w in (sg.words or []):
            if w.word.strip():
                words.append([w.start, w.end, w.word.strip()])
    if not words:
        raise RuntimeError('Не удалось распознать слова в озвучке')
    return words


def tts_edge(text):
    mp3 = os.path.join(WORK, 'voice.mp3')
    last = None
    for attempt in range(3):
        try:
            words, sentences = asyncio.run(_edge(text, mp3))
            if not words and sentences:
                words = spread_words(sentences)
            if words and os.path.getsize(mp3) > 1000:
                return mp3, words
            last = 'пустой ответ'
        except Exception as e:
            last = e
            log('edge attempt', attempt, repr(e))
            time.sleep(4)
    raise RuntimeError(f'Microsoft: {last}')


def tts_gemini(text, voice=None, align=True):
    key = env('GEMINI_KEY')
    if not key:
        raise RuntimeError('Gemini: нет ключа')
    base = 'https://generativelanguage.googleapis.com/v1beta'
    try:
        models = http_json(f'{base}/models?key={key}&pageSize=200').get('models', [])
        names = [m['name'] for m in models if 'tts' in m['name']
                 and 'generateContent' in (m.get('supportedGenerationMethods') or [])]
        names.sort(key=lambda n: ('pro' in n, n), reverse=False)   # сначала flash (дешевле лимиты)
    except Exception:
        names = []
    names = names or ['models/gemini-2.5-flash-preview-tts']
    prompt = ('Прочитай как диктор новостей: уверенно, живо, в среднем темпе, без пауз между фразами. Текст: ' + text)
    last = None
    for name in names[:3]:
        try:
            r = http_json(f'{base}/{name}:generateContent?key={key}', {
                'contents': [{'parts': [{'text': prompt}]}],
                'generationConfig': {'responseModalities': ['AUDIO'], 'speechConfig': {
                    'voiceConfig': {'prebuiltVoiceConfig': {'voiceName': voice or env('GEMINI_VOICE', 'Charon')}}}},
            }, timeout=180)
            part = r['candidates'][0]['content']['parts'][0]['inlineData']
            import base64
            pcm = base64.b64decode(part['data'])
            raw = os.path.join(WORK, 'gemini.pcm')
            with open(raw, 'wb') as f:
                f.write(pcm)
            rate = re.search(r'rate=(\d+)', part.get('mimeType', '')) 
            wav = os.path.join(WORK, f'voice_gemini_{voice or "main"}.wav')
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 's16le', '-ar', rate.group(1) if rate else '24000',
                            '-ac', '1', '-i', raw, wav], check=True)
            log('gemini tts ok:', name)
            return wav, (transcribe_words(wav) if align else [])
        except Exception as e:
            last = e
            log('gemini tts fail', name, repr(e)[:300])
    raise RuntimeError(f'Gemini: {last}')


def tts_google(text):
    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', 'gTTS'], check=True)
    from gtts import gTTS
    mp3 = os.path.join(WORK, 'voice_google.mp3')
    gTTS(text, lang='ru').save(mp3)
    fast = os.path.join(WORK, 'voice_google_fast.mp3')
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', mp3, '-af', 'atempo=1.15', fast], check=True)
    return fast, transcribe_words(fast)


def tts(text):
    errors = []
    order = [tts_edge, tts_gemini, tts_google]
    if env('TTS_FIRST') == 'gemini':
        order = [tts_gemini, tts_edge, tts_google]
    elif env('TTS_FIRST') == 'chatterbox':
        order = [tts_chatterbox, tts_gemini, tts_edge, tts_google]
    for fn in order:
        try:
            audio, words = fn(text if fn is tts_chatterbox else no_plus(text))
            log('голос:', fn.__name__)
            return audio, words
        except Exception as e:
            errors.append(str(e)[:160])
            log('tts fail', fn.__name__, repr(e)[:300])
    raise RuntimeError('Озвучка не получилась: ' + ' | '.join(errors))


def latest_voice_file(required=True):
    """Последнее голосовое/аудио, присланное боту за последние 24 часа."""
    upd = tg('getUpdates', {'limit': 100}) or {}
    chat = str(env('TG_CHAT_ID'))
    voice = None
    for u in (upd.get('result') or []):
        m = u.get('message') or {}
        if str((m.get('chat') or {}).get('id')) != chat:
            continue
        doc = m.get('document') or {}
        v = m.get('voice') or m.get('audio') or (doc if str(doc.get('mime_type', '')).startswith('audio') else None)
        if v:
            voice = v
    if not voice:
        if required:
            raise RuntimeError('Не нашёл голосовое. Сначала отправь боту голосовое, потом запускай.')
        return None
    info = tg('getFile', {'file_id': voice['file_id']})
    path = info['result']['file_path']
    raw = os.path.join(WORK, 'tg_voice_raw')
    download(f"https://api.telegram.org/file/bot{env('TG_TOKEN')}/{path}", raw)
    return raw


def own_voice():
    raw = latest_voice_file()
    return raw, transcribe_words(raw)


def voice_ref():
    """Образец голоса для клонирования: assets/voice_ref.* в репозитории."""
    for ext in ('wav', 'mp3', 'ogg', 'm4a', 'oga'):
        p = os.path.join(ASSETS, 'voice_ref.' + ext)
        if os.path.exists(p):
            return p
    return None


CB_WORKER = r"""
import json, sys, wave, os, re
import numpy as np
import torch
torch.set_num_threads(os.cpu_count() or 2)
from chatterbox.mtl_tts import ChatterboxMultilingualTTS
job = json.load(open(sys.argv[1], encoding='utf-8'))

# --- ударения: модель обучена на тексте с ударениями (знак U+0301 после ударной гласной)
VOW = 'аеёиоуыэюяАЕЁИОУЫЭЮЯ'
ACUTE = chr(0x301)


def plus_to_acute(word):
    n_vow = sum(ch in VOW for ch in word)
    out, i = '', 0
    while i < len(word):
        ch = word[i]
        if ch == '+' and i + 1 < len(word) and word[i + 1] in VOW:
            v = word[i + 1]
            out += v if (n_vow <= 1 or v in 'ёЁ') else v + ACUTE   # односложные и «ё» — без знака
            i += 2
            continue
        if ch != '+':
            out += ch
        i += 1
    return out


try:
    from silero_stress import load_accentor
    ACC = load_accentor()
except Exception as e:
    print('stress: не загрузился', e, flush=True)
    ACC = None


def add_stress(text):
    words = text.split()
    manual = {i: w for i, w in enumerate(words) if '+' in w}        # ручные ударения: топл+ива
    auto = text.replace('+', '')
    if ACC is not None:
        try:
            auto = ACC(auto)
        except Exception as e:
            print('stress fail', e, flush=True)
    aw = auto.split()
    if len(aw) == len(words):
        for i, w in manual.items():
            aw[i] = w
        auto = ' '.join(aw)
    return re.sub(r'\S+', lambda m: plus_to_acute(m.group(0)), auto)

model = ChatterboxMultilingualTTS.from_pretrained(device='cpu')
gap = np.zeros(int(model.sr * 0.12), dtype=np.float32)
chunks = []
for i, part in enumerate(job['parts']):
    part = add_stress(part)
    print(f'chatterbox {i + 1}/{len(job["parts"])}:', part, flush=True)
    wav = model.generate(part, language_id='ru', audio_prompt_path=job['ref'] if i == 0 else None,
                         exaggeration=job['exaggeration'], cfg_weight=job['cfg'])
    chunks += [wav.squeeze(0).numpy().astype(np.float32), gap]
audio = np.concatenate(chunks)
with wave.open(job['out'], 'wb') as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(model.sr)
    w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
"""


def cb_python():
    """Отдельное окружение для Chatterbox: у него свои версии numpy/torch, чтобы не конфликтовать со сборкой."""
    venv = os.path.join(ROOT, '.cbenv')
    py = os.path.join(venv, 'bin', 'python')
    if not os.path.exists(py):
        log('ставлю Chatterbox в отдельное окружение (3–5 минут)…')
        subprocess.run([sys.executable, '-m', 'venv', venv], check=True)
        subprocess.run([py, '-m', 'pip', 'install', '-q', '--upgrade', 'pip'], check=True)
        subprocess.run([py, '-m', 'pip', 'install', '-q', 'torch==2.6.0', 'torchaudio==2.6.0',
                        '--index-url', 'https://download.pytorch.org/whl/cpu'], check=True)
        subprocess.run([py, '-m', 'pip', 'install', '-q', 'chatterbox-tts', 'silero-stress'], check=True)
    return py


def split_parts(text, limit=220):
    parts, cur = [], ''
    for snt in re.split(r'(?<=[.!?…])\s+', text.replace('\n', ' ')):
        if cur and len(cur) + len(snt) > limit:
            parts.append(cur)
            cur = snt
        else:
            cur = (cur + ' ' + snt).strip()
    if cur:
        parts.append(cur)
    return parts


def tts_chatterbox(text, ref=None, align=True, out_name='voice_chatterbox.wav'):
    """Chatterbox Multilingual (MIT): открытая модель, работает на сервере GitHub, умеет клонировать голос."""
    py = cb_python()
    ref = ref or voice_ref()
    ref_wav = None
    if ref:
        ref_wav = os.path.join(WORK, 'ref24k.wav')
        # образец: моно, без тишины по краям, не длиннее 20 секунд
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', ref, '-ac', '1', '-ar', '24000', '-t', '20',
                        '-af', 'silenceremove=start_periods=1:start_threshold=-45dB,areverse,'
                               'silenceremove=start_periods=1:start_threshold=-45dB,areverse,loudnorm',
                        ref_wav], check=True)
    out = os.path.join(WORK, out_name)
    job = os.path.join(WORK, 'cb_job.json')
    with open(job, 'w', encoding='utf-8') as f:
        # модель говорит не больше ~40 секунд за раз — озвучиваем по предложениям
        json.dump({'parts': split_parts(text), 'ref': ref_wav, 'out': out,
                   'exaggeration': float(env('CB_EXAGGERATION', '0.5')), 'cfg': float(env('CB_CFG', '0.5'))},
                  f, ensure_ascii=False)
    worker = os.path.join(WORK, 'cb_worker.py')
    with open(worker, 'w', encoding='utf-8') as f:
        f.write(CB_WORKER)
    r = subprocess.run([py, worker, job], capture_output=True, text=True)
    print(r.stdout[-3000:], r.stderr[-6000:], flush=True)
    if r.returncode != 0 or not os.path.exists(out):
        last = [ln for ln in r.stderr.strip().splitlines() if ln.strip()][-1:] or ['неизвестная ошибка']
        raise RuntimeError('Chatterbox: ' + last[0][:200])
    return out, (transcribe_words(out) if align else [])


def audio_duration(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path],
                         capture_output=True, text=True).stdout.strip()
    return float(out or 0)


# ---------------------------------------------------------------- сцены
def plan_scenes(words, total):
    scenes, cur = [], []
    for i, w in enumerate(words):
        cur.append(w)
        dur = w[1] - cur[0][0]
        end_sentence = bool(re.search(r'[.!?…]$', w[2]))
        nxt_gap = (words[i + 1][0] - w[1]) if i + 1 < len(words) else 0
        if dur >= SCENE_MAX or (dur >= SCENE_MIN and (end_sentence or nxt_gap > 0.25 or re.search(r'[,;:—]$', w[2]))):
            scenes.append(cur)
            cur = []
    if cur:
        if scenes and cur[-1][1] - cur[0][0] < 1.0:
            scenes[-1] += cur
        else:
            scenes.append(cur)
    out = []
    for i, sw in enumerate(scenes):
        start = 0.0 if i == 0 else sw[0][0]
        end = scenes[i + 1][0][0] if i + 1 < len(scenes) else total
        out.append({'start': start, 'end': end, 'text': ' '.join(x[2] for x in sw)})
    # ведущий: 2-я сцена, середина и финал (как в референсе — между кадрами новости)
    n = len(out)
    hosts = set()
    if n >= 3:
        hosts.add(1)
    if n >= 7:
        hosts.add(n // 2)
    if n >= 5:
        hosts.add(n - 1)
    for i, s in enumerate(out):
        s['host'] = i in hosts
    return out


# ---------------------------------------------------------------- ИИ: картинки и тексты
def gemini(prompt):
    key = env('GEMINI_KEY')
    if not key:
        return None
    base = 'https://generativelanguage.googleapis.com/v1beta'
    try:
        models = http_json(f'{base}/models?key={key}&pageSize=200').get('models', [])
        names = [m['name'] for m in models
                 if 'generateContent' in (m.get('supportedGenerationMethods') or [])
                 and 'flash' in m['name'] and not re.search(r'image|tts|live|audio|thinking|exp|preview', m['name'])]

        def ver(n):
            v = re.findall(r'(\d+(?:\.\d+)?)', n)
            return float(v[0]) if v else 0
        names.sort(key=lambda n: (ver(n), 'lite' not in n), reverse=True)
        names = names[:4] or ['models/gemini-2.5-flash']
    except Exception as e:
        log('gemini list fail', e)
        names = ['models/gemini-2.5-flash', 'models/gemini-2.0-flash']
    for name in names:
        try:
            r = http_json(f'{base}/{name}:generateContent?key={key}', {
                'contents': [{'parts': [{'text': prompt}]}],
                'generationConfig': {'temperature': 0.6, 'responseMimeType': 'application/json'},
            }, timeout=90)
            txt = r['candidates'][0]['content']['parts'][0]['text']
            log('gemini ok:', name)
            return json.loads(txt)
        except Exception as e:
            log('gemini fail', name, e)
    return None


def ai_plan(script, scenes, p):
    scene_list = '\n'.join(f'{i + 1}. {s["text"]}' for i, s in enumerate(scenes))
    prompt = f"""Ты редактор YouTube-канала «Суть без Воды» (короткие новости без воды, мировые события, наука, технологии, игры).
Новость: {p.get('title', '')}
Сценарий Shorts:
{script}

Сцены ролика (по порядку):
{scene_list}

Верни JSON строго такого вида:
{{"title": "...", "description": "...", "tags": ["..."], "scenes": [{{"query": "...", "type": "..."}}]}}
Правила:
- title: цепляющее название на русском, до 70 символов, без лжи и капса, в конце " #shorts".
- description: 2–3 предложения на русском — суть новости и почему это важно. Без ссылок и хэштегов.
- tags: 12–15 тегов (русские и английские), без #.
- scenes: ровно {len(scenes)} элементов, по одному на каждую сцену. query — 2–4 английских слова для поиска фото к этой сцене
  (конкретно: имя человека, название места, объект; если сцена абстрактная — визуальная метафора). type — person | place | object | event | abstract.
"""
    return gemini(prompt)


def fallback_queries(p, n):
    words = [w for w in re.findall(r'[A-Za-z][A-Za-z\-]{3,}', p.get('title_en', ''))
             if w.lower() not in {'that', 'with', 'from', 'this', 'will', 'have', 'after', 'about', 'their', 'says'}]
    base = ' '.join(words[:3]) or 'world news'
    return [{'query': base, 'type': 'event'} for _ in range(n)]


# ---------------------------------------------------------------- поиск картинок
def wikimedia(query, k=6):
    url = ('https://commons.wikimedia.org/w/api.php?action=query&format=json&generator=search&gsrnamespace=6'
           f'&gsrlimit={k}&gsrsearch={urllib.parse.quote(query + " filetype:bitmap")}'
           '&prop=imageinfo&iiprop=url|size|mime&iiurlwidth=1400')
    try:
        pages = (http_json(url).get('query') or {}).get('pages') or {}
    except Exception as e:
        log('wiki fail', e)
        return []
    res = []
    for pg in sorted(pages.values(), key=lambda x: x.get('index', 99)):
        ii = (pg.get('imageinfo') or [{}])[0]
        if ii.get('mime') in ('image/jpeg', 'image/png') and ii.get('width', 0) >= 600:
            res.append({'kind': 'image', 'url': ii.get('thumburl') or ii.get('url'), 'src': 'Wikimedia Commons'})
    return res


def pexels_photos(query, k=6):
    key = env('PEXELS_KEY')
    if not key:
        return []
    try:
        r = http_json(f'https://api.pexels.com/v1/search?per_page={k}&query={urllib.parse.quote(query)}',
                      headers={'Authorization': key})
    except Exception as e:
        log('pexels fail', e)
        return []
    return [{'kind': 'image', 'url': ph['src'].get('large2x') or ph['src']['original'], 'src': 'Pexels'}
            for ph in r.get('photos', [])]


def pexels_videos(query, k=5):
    key = env('PEXELS_KEY')
    if not key:
        return []
    try:
        r = http_json(f'https://api.pexels.com/videos/search?per_page={k}&query={urllib.parse.quote(query)}',
                      headers={'Authorization': key})
    except Exception as e:
        log('pexels video fail', e)
        return []
    res = []
    for v in r.get('videos', []):
        files = [f for f in v.get('video_files', []) if f.get('file_type') == 'video/mp4' and (f.get('height') or 0) >= 700]
        files.sort(key=lambda f: abs((f.get('height') or 0) - 1280))
        if files:
            res.append({'kind': 'video', 'url': files[0]['link'], 'src': 'Pexels'})
    return res


def pixabay_photos(query, k=6):
    key = env('PIXABAY_KEY')
    if not key:
        return []
    try:
        r = http_json(f'https://pixabay.com/api/?key={key}&image_type=photo&safesearch=true&per_page={max(k, 3)}'
                      f'&q={urllib.parse.quote(query[:95])}')
    except Exception as e:
        log('pixabay fail', e)
        return []
    return [{'kind': 'image', 'url': h.get('largeImageURL') or h.get('webformatURL'), 'src': 'Pixabay'}
            for h in r.get('hits', []) if h.get('largeImageURL') or h.get('webformatURL')]


def pixabay_videos(query, k=5):
    key = env('PIXABAY_KEY')
    if not key:
        return []
    try:
        r = http_json(f'https://pixabay.com/api/videos/?key={key}&safesearch=true&per_page={max(k, 3)}'
                      f'&q={urllib.parse.quote(query[:95])}')
    except Exception as e:
        log('pixabay video fail', e)
        return []
    res = []
    for h in r.get('hits', []):
        vids = h.get('videos') or {}
        for size in ('medium', 'large', 'small'):
            v = vids.get(size) or {}
            if v.get('url') and (v.get('height') or 0) >= 540:
                res.append({'kind': 'video', 'url': v['url'], 'src': 'Pixabay'})
                break
    return res


def openverse_photos(query, k=6):
    """Openverse: фото под свободными лицензиями, ключ не нужен. Только те, что можно использовать коммерчески."""
    url = ('https://api.openverse.org/v1/images/?license_type=commercial,modification&mature=false'
           f'&page_size={k}&q={urllib.parse.quote(query[:95])}')
    try:
        r = http_json(url)
    except Exception as e:
        log('openverse fail', e)
        return []
    res = []
    for h in r.get('results', []):
        if (h.get('width') or 0) < 700 or not h.get('url'):
            continue
        lic = (str(h.get('license', '')).upper() + ' ' + str(h.get('license_version', ''))).strip()
        who = h.get('creator') or 'автор неизвестен'
        res.append({'kind': 'image', 'url': h['url'], 'src': 'Openverse',
                    'credit': f"{who}, CC {lic}" if lic else who})
    return res


def stock_photos(q, k=6):
    return pexels_photos(q, k) + pixabay_photos(q, k) + openverse_photos(q, k)


def stock_videos(q, k=5):
    return pexels_videos(q, k) + pixabay_videos(q, k)


def find_visuals(scenes, plan, p):
    used, cache = set(), {}
    article = p.get('image') or ''
    for i, s in enumerate(scenes):
        if s['host']:
            continue
        q = plan[i]['query'] if i < len(plan) else 'news'
        typ = plan[i].get('type', 'event') if i < len(plan) else 'event'
        if q not in cache:
            if typ in ('person', 'place'):
                cands = wikimedia(q) + stock_photos(q) + stock_videos(q)
            elif typ == 'abstract':
                cands = stock_videos(q) + stock_photos(q) + wikimedia(q)
            else:
                cands = stock_videos(q, 3) + wikimedia(q, 4) + stock_photos(q)
            cache[q] = cands
        pick = next((c for c in cache[q] if c['url'] not in used), None)
        if pick is None and article and (i == 0 or article not in used):
            pick = {'kind': 'image', 'url': article, 'src': 'статья'}
        if pick:
            used.add(pick['url'])
        s['visual'] = pick
        s['query'] = q
    # первая сцена — лучше фото из самой новости (узнаваемо), если оно есть
    if article and not scenes[0]['host']:
        scenes[0]['visual'] = {'kind': 'image', 'url': article, 'src': 'статья'}
    # скачиваем
    for i, s in enumerate(scenes):
        v = s.get('visual')
        if not v:
            continue
        ext = '.mp4' if v['kind'] == 'video' else '.img'
        path = download(v['url'], os.path.join(WORK, f'scene{i}{ext}'))
        if path and v['kind'] == 'image' and cv2.imread(path) is None:
            path = None
        if not path:
            s['visual'] = None
        else:
            v['path'] = path


# ---------------------------------------------------------------- кадр
def cover(img, w, h):
    ih, iw = img.shape[:2]
    s = max(w / iw, h / ih)
    nw, nh = max(w, int(round(iw * s))), max(h, int(round(ih * s)))
    r = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC)
    x, y = (nw - w) // 2, (nh - h) // 2
    return r[y:y + h, x:x + w]


def make_bg(img):
    small = cover(img, 270, 480)
    small = cv2.GaussianBlur(small, (0, 0), 9)
    bg = cv2.resize(small, (W, H), interpolation=cv2.INTER_LINEAR)
    return cv2.convertScaleAbs(bg, alpha=0.62, beta=0)


class StillSource:
    """Фото с медленным наездом камеры (Ken Burns)."""
    ZOOM = 1.14

    def __init__(self, img, frames, zoom_in=True, focus_y=0.5):
        self.base = cover(img, int(W * self.ZOOM), int(TOP_H * self.ZOOM))
        self.bg = make_bg(img)
        self.frames = max(frames, 1)
        self.zoom_in = zoom_in
        bh, bw = self.base.shape[:2]
        self.cx, self.cy = bw / 2, bh * focus_y if focus_y != 0.5 else bh / 2
        self.dx = random.choice([-1, 1]) * bw * 0.02

    def frame(self, k):
        t = k / self.frames
        t = t * t * (3 - 2 * t)                       # плавно
        s0, s1 = 1 / self.ZOOM, 1 / self.ZOOM * 1.10
        s = s0 + (s1 - s0) * (t if self.zoom_in else 1 - t)
        M = cv2.getRotationMatrix2D((self.cx + self.dx * (t - 0.5), self.cy), 0, s)
        M[0, 2] += W / 2 - (self.cx + self.dx * (t - 0.5))
        M[1, 2] += TOP_H / 2 - self.cy
        return cv2.warpAffine(self.base, M, (W, TOP_H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)


class VideoSource:
    """Стоковое видео: кадры по порядку, при нехватке — по кругу."""

    def __init__(self, path, frames):
        self.cap = cv2.VideoCapture(path)
        self.fps = self.cap.get(cv2.CAP_PROP_FPS) or 30
        self.step = max(self.fps / FPS, 1.0)
        self.pos = 0.0
        ok, fr = self.cap.read()
        if not ok:
            raise ValueError('bad video')
        self.first = fr
        self.last = cover(fr, W, TOP_H)
        self.bg = make_bg(fr)
        self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
        self.read_idx = 0

    def frame(self, k):
        target = int(self.pos)
        self.pos += self.step
        fr = None
        while self.read_idx <= target:
            ok, f = self.cap.read()
            if not ok:
                self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                self.read_idx, self.pos = 0, self.step
                target = 0
                continue
            self.read_idx += 1
            fr = f
        if fr is not None:
            self.last = cover(fr, W, TOP_H)
        return self.last


def load_watermark():
    p = os.path.join(ASSETS, 'watermark.png')
    wm = cv2.imread(p, cv2.IMREAD_UNCHANGED)
    if wm is None:
        return None
    ww = 520
    wm = cv2.resize(wm, (ww, int(wm.shape[0] * ww / wm.shape[1])), interpolation=cv2.INTER_AREA)
    if wm.shape[2] == 3:
        wm = np.dstack([wm, np.full(wm.shape[:2], 255, np.uint8)])
    a = (wm[:, :, 3:4].astype(np.float32) / 255.0) * 0.55
    x = (W - wm.shape[1]) // 2
    y = int(H * 0.79) - wm.shape[0] // 2
    return wm[:, :, :3].astype(np.float32), a, x, y


def blend_wm(frame, wm):
    if wm is None:
        return frame
    rgb, a, x, y = wm
    h, w = rgb.shape[:2]
    roi = frame[y:y + h, x:x + w].astype(np.float32)
    frame[y:y + h, x:x + w] = (roi * (1 - a) + rgb * a).astype(np.uint8)
    return frame


# ---------------------------------------------------------------- субтитры
def ass_time(t):
    t = max(t, 0)
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = t % 60
    return f'{h}:{m:02d}:{s:05.2f}'


def make_ass(words, path, total):
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Word,Montserrat ExtraBold,100,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,8,3,5,40,40,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    for i, (s, e, w) in enumerate(words):
        nxt = words[i + 1][0] if i + 1 < len(words) else min(e + 0.6, total)
        end = max(nxt, s + 0.12)
        txt = w.replace('{', '').replace('}', '')
        color = r'\c&HFFE24F&' if re.search(r'\d', txt) else ''       # числа — фирменным голубым
        lines.append(f'Dialogue: 0,{ass_time(s)},{ass_time(end)},Word,,0,0,0,,'
                     f'{{\\pos({W // 2},{SUB_Y})\\fscx118\\fscy118\\t(0,90,\\fscx100\\fscy100){color}}}{txt}')
    with open(path, 'w', encoding='utf-8') as f:
        f.write(head + '\n'.join(lines) + '\n')


# ---------------------------------------------------------------- сборка
def render(scenes, words, audio, total, out_path):
    host_img = cv2.imread(os.path.join(ASSETS, 'host.jpg'))
    hh = host_img.shape[0]
    host_crop = host_img[int(hh * 0.15):int(hh * 0.80)]       # кот + стол + логотип
    wm = load_watermark()
    ass = os.path.join(WORK, 'subs.ass')
    make_ass(words, ass, total)

    vf = f"subtitles={ass}:fontsdir={FONTS}"
    af = voice_fx()
    cmd = ['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', f'{W}x{H}', '-r', str(FPS),
           '-i', '-', '-i', audio, '-vf', vf, '-af', af, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
           '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '160k', '-t', f'{total:.3f}', '-movflags', '+faststart', out_path]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    frame_no = 0
    zoom_flip = True
    for i, s in enumerate(scenes):
        end_frame = int(round(s['end'] * FPS))
        n = max(end_frame - frame_no, 1)
        v = s.get('visual')
        src = None
        try:
            if s['host'] or not v:
                src = StillSource(host_crop, n, zoom_in=True)
            elif v['kind'] == 'video':
                src = VideoSource(v['path'], n)
            else:
                src = StillSource(cv2.imread(v['path']), n, zoom_in=zoom_flip)
        except Exception as e:
            log('scene source fail', i, e)
            src = StillSource(host_crop, n)
        zoom_flip = not zoom_flip
        base = blend_wm(src.bg.copy(), wm)
        for k in range(n):
            fr = base.copy()
            fr[:TOP_H] = src.frame(k)
            proc.stdin.write(fr.tobytes())
        frame_no += n
    proc.stdin.close()
    if proc.wait() != 0:
        raise RuntimeError('ffmpeg не смог собрать видео')


# ---------------------------------------------------------------- метаданные
def build_meta(ai, p, scenes):
    title = (ai or {}).get('title') or (str(p.get('title', 'Новость')).strip()[:60] + ' #shorts')
    if '#shorts' not in title.lower():
        title = title[:90] + ' #shorts'
    desc_core = (ai or {}).get('description') or str(p.get('title', ''))
    tags = (ai or {}).get('tags') or ['новости', 'суть без воды', 'shorts', 'новости дня', 'world news']
    tags = [re.sub(r'^#', '', str(t)).strip() for t in tags if str(t).strip()][:15]
    hashtags = ' '.join('#' + re.sub(r'\s+', '', t) for t in tags[:4])
    credits = sorted({s['visual']['src'] for s in scenes if s.get('visual')})
    authors = sorted({s['visual']['credit'] for s in scenes if s.get('visual') and s['visual'].get('credit')})
    desc = (f"{desc_core}\n\n"
            f"Источник: {p.get('link', '')}\n"
            + (f"Изображения: {', '.join(credits)}\n" if credits else '')
            + (f"Фото: {'; '.join(authors)}\n" if authors else '')
            + f"\nПоддержать канал: {BOOSTY}\n\n{hashtags}")
    return {'title': title[:100], 'description': desc[:4900], 'tags': tags}


# ---------------------------------------------------------------- main
SAMPLE = ('Учёные впервые нашли гигантскую лягушку в Перу. Её длина — тридцать два сантиметра, это рекорд. '
          'А теперь интереснее: в джунглях, где её нашли, люди не были десятки лет. Вот и вся суть. Без воды.')


def voice_test(text):
    """Озвучивает один текст разными голосами и присылает в Telegram для сравнения."""
    text = clean_script(text) if len(clean_script(text)) > 20 else SAMPLE
    tg_text('🎧 Пробы голосов. Выбери понравившийся и напиши мне его название.')
    only_cb = env('ONLY_CB') == '1'
    for v in ([] if only_cb else ['ru-RU-DmitryNeural', 'ru-RU-SvetlanaNeural']):
        try:
            mp3 = os.path.join(WORK, f'{v}.mp3')
            asyncio.run(_edge(text, mp3, v))
            tg('sendAudio', {'chat_id': env('TG_CHAT_ID'), 'title': v, 'caption': f'Microsoft: {v}'}, {'audio': mp3})
        except Exception as e:
            tg_text(f'Microsoft {v}: не ответил ({esc(str(e)[:120])})')
    gem = {'Charon': 'спокойный, «информационный»', 'Orus': 'твёрдый', 'Fenrir': 'энергичный',
           'Iapetus': 'чёткий', 'Algieba': 'мягкий', 'Kore': 'женский, уверенный', 'Erinome': 'женский, чёткий'}
    for v, d in ({} if only_cb else gem).items():
        try:
            wav, _ = tts_gemini(text, voice=v, align=False)
            mp3 = wav.replace('.wav', '.mp3')
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', wav, '-b:a', '128k', mp3], check=True)
            tg('sendAudio', {'chat_id': env('TG_CHAT_ID'), 'title': f'Gemini {v}', 'caption': f'Gemini: {v} — {d}'}, {'audio': mp3})
        except Exception as e:
            tg_text(f'Gemini {v}: не получилось ({esc(str(e)[:120])})')
        time.sleep(22)    # бесплатный лимит Gemini — несколько запросов в минуту
    # Chatterbox: клон голоса из последнего голосового, присланного боту
    try:
        ref = latest_voice_file(required=False) or voice_ref()
        tg_text('⏳ Chatterbox: ставлю модель и озвучиваю ' + ('твоим голосом (из последнего голосового)…' if ref else 'стандартным голосом…'))
        wav, _ = tts_chatterbox(text, ref=ref, align=False)
        names = {'none': 'без обработки', 'studio': 'студия (чисто, разборчиво)',
                 'radio': 'радио (плотно, как у новостных каналов)', 'warm': 'тёплый (мягче, больше низа)'}
        for fx, title in names.items():
            mp3 = wav.replace('.wav', f'_{fx}.mp3')
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', wav, '-af', voice_fx(fx), '-b:a', '160k', mp3], check=True)
            tg('sendAudio', {'chat_id': env('TG_CHAT_ID'), 'title': f'Chatterbox — {fx}',
                             'caption': f'Chatterbox, обработка «{fx}»: {title}'}, {'audio': mp3})
    except Exception as e:
        traceback.print_exc()
        tg_text(f'Chatterbox: не получилось ({esc(str(e)[:200])})')


def load_payload():
    raw = env('PAYLOAD')
    p = {}
    if raw and raw != 'null':
        try:
            p = json.loads(raw) or {}
        except Exception:
            p = {}
    if not p.get('script') and env('INPUT_SCRIPT'):
        p = {'script': env('INPUT_SCRIPT'), 'title': env('INPUT_TITLE'), 'voice': env('INPUT_VOICE') == 'true'}
    return p


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(WORK, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)
    p = load_payload()
    if env('INPUT_MODE') == 'voices':
        voice_test(p.get('script', ''))
        return
    if env('INPUT_MODE') == 'chatterbox':          # только проба Chatterbox, без остальных голосов
        os.environ['ONLY_CB'] = '1'
        voice_test(p.get('script', ''))
        return
    script = clean_script(p.get('script', ''))
    if len(script) < 20:
        raise RuntimeError('Сценарий пустой или слишком короткий')
    log('сценарий:', len(script), 'символов')

    if p.get('voice'):
        audio, words = own_voice()
    else:
        audio, words = tts(script)
    total = audio_duration(audio) + 0.35
    log(f'голос: {total:.1f} c, слов: {len(words)}')
    if total > 179:
        tg_text('⚠️ Ролик длиннее 3 минут — Shorts столько не примет. Сократи сценарий.')

    scenes = plan_scenes(words, total)
    log('сцен:', len(scenes))
    ai = ai_plan(no_plus(script), scenes, p)
    plan = (ai or {}).get('scenes') or fallback_queries(p, len(scenes))
    find_visuals(scenes, plan, p)

    out_path = os.path.join(OUT, 'short.mp4')
    render(scenes, words, audio, total, out_path)
    meta = build_meta(ai, p, scenes)
    with open(os.path.join(OUT, 'meta.json'), 'w', encoding='utf-8') as f:
        json.dump({'meta': meta, 'scenes': [{k: v for k, v in s.items() if k != 'visual'} | {'visual': (s.get('visual') or {}).get('url')} for s in scenes]},
                  f, ensure_ascii=False, indent=1)
    log('готово:', out_path, os.path.getsize(out_path) // 1024, 'КБ')

    if env('TG_TOKEN'):
        cap = f"🎬 <b>Shorts готов</b>\n{esc(p.get('title', ''))}"
        r = tg('sendVideo', {'chat_id': env('TG_CHAT_ID'), 'caption': cap, 'parse_mode': 'HTML',
                             'supports_streaming': 'true', 'width': str(W), 'height': str(H),
                             'duration': str(int(total))}, {'video': out_path})
        if not (r or {}).get('ok'):
            tg('sendDocument', {'chat_id': env('TG_CHAT_ID'), 'caption': 'Shorts (файлом)'}, {'document': out_path})
        tg_text(f"<b>Название</b> (нажми, чтобы скопировать):\n<code>{esc(meta['title'])}</code>")
        tg_text(f"<b>Описание:</b>\n<code>{esc(meta['description'])}</code>")
        tg_text(f"<b>Теги:</b>\n<code>{esc(', '.join(meta['tags']))}</code>")


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        traceback.print_exc()
        run = f"{env('GITHUB_SERVER_URL', 'https://github.com')}/{env('GITHUB_REPOSITORY')}/actions/runs/{env('GITHUB_RUN_ID')}"
        tg_text(f"❌ Shorts не собрался: {esc(e)}\n<a href=\"{run}\">Подробнее</a>")
        sys.exit(1)
