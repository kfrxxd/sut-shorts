#!/usr/bin/env python3
"""
Суть без Воды — автоматическая сборка YouTube Shorts.

Получает сценарий (из приложения Newsroom через GitHub repository_dispatch),
озвучивает его, подбирает картинки к каждой сцене, собирает вертикальное видео
1080×1920 в фирменном стиле и присылает готовый MP4 с названием, описанием и тегами в Telegram.
"""
import asyncio
import json
import math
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
INTRO_T, OUTRO_T, TAIL = 0.6, 0.75, 0.95   # морозный переход в начале/конце, хвост после голоса, сек
TR = {}                                     # переходы из футажей: {'in': FootageTransition, 'out': ...}
MUSIC_MOOD = {}                             # настроение музыки, выбирает ИИ: calm | tense | upbeat | mystery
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


JOB = {}


def progress(stage, pct, msg='', meta=None):
    """Сообщает приложению Newsroom, на каком этапе сборка (если её запустили из приложения)."""
    if not str(JOB.get('url', '')).startswith('https://') or not JOB.get('id'):
        return
    body = {'type': 'progress', 'job': JOB['id'], 'token': JOB.get('token'), 'stage': stage, 'pct': int(pct), 'msg': msg}
    if meta:
        body['meta'] = meta
    try:
        req = urllib.request.Request(JOB['url'], data=json.dumps(body, ensure_ascii=False).encode(),
                                     headers={'Content-Type': 'application/json', 'User-Agent': UA}, method='POST')
        urllib.request.urlopen(req, timeout=15).read(200)
    except Exception as e:
        log('progress fail', e)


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
gap = np.zeros(int(model.sr * job.get('gap', 0.22)), dtype=np.float32)
chunks = []


def soften(x, sr):
    # убираем щелчки и резкие обрывы: плавное начало 10 мс и затухание 60 мс + немного тишины в конце
    x = x.copy()
    a, r = int(sr * 0.01), int(sr * 0.06)
    if len(x) > a + r:
        x[:a] *= np.linspace(0, 1, a)
        x[-r:] *= np.linspace(1, 0, r) ** 1.5
    return np.concatenate([x, np.zeros(int(sr * 0.08), np.float32)])

for i, part in enumerate(job['parts']):
    part = add_stress(part)
    print(f'chatterbox {i + 1}/{len(job["parts"])}:', part, flush=True)
    wav = model.generate(part, language_id='ru', audio_prompt_path=job['ref'] if i == 0 else None,
                         exaggeration=job['exaggeration'], cfg_weight=job['cfg'])
    chunks += [soften(wav.squeeze(0).numpy().astype(np.float32), model.sr), gap]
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


def split_parts(text, limit=140):
    parts, cur = [], ''
    for snt in re.split(r'(?<=[.!?…])\s+', text.replace('\n', ' ')):
        snt = snt.strip()
        if snt and snt[-1] not in '.!?…':
            snt += '.'                                   # фраза без точки в конце модель часто обрывает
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
    progress('voice', 12, 'Готовлю голос (первый запуск — дольше)…')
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
        json.dump({'parts': split_parts(text, int(env('CB_CHUNK', '140'))), 'ref': ref_wav, 'out': out,
                   'gap': float(env('CB_GAP', '0.22')),
                   'exaggeration': float(env('CB_EXAGGERATION', '0.5')), 'cfg': float(env('CB_CFG', '0.5'))},
                  f, ensure_ascii=False)
    worker = os.path.join(WORK, 'cb_worker.py')
    with open(worker, 'w', encoding='utf-8') as f:
        f.write(CB_WORKER)
    n_parts = len(split_parts(text, int(env('CB_CHUNK', '140'))))
    proc = subprocess.Popen([py, worker, job], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    import threading
    err_lines = []
    threading.Thread(target=lambda: err_lines.extend(proc.stderr.readlines()), daemon=True).start()
    for line in proc.stdout:
        print(line, end='', flush=True)
        m = re.match(r'chatterbox (\d+)/(\d+)', line)
        if m:
            k = int(m.group(1))
            progress('voice', 15 + 25 * (k - 1) / max(n_parts, 1), f'Озвучка: фраза {k} из {n_parts}')
    proc.wait()
    print(''.join(err_lines)[-6000:], flush=True)
    if proc.returncode != 0 or not os.path.exists(out):
        last = [ln for ln in ''.join(err_lines).strip().splitlines() if ln.strip()][-1:] or ['неизвестная ошибка']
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
    if n >= 12:
        hosts.add(int(n * 0.78))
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
{{"title": "...", "description": "...", "tags": ["..."], "mood": "...", "scenes": [{{"query": "...", "type": "...", "emotion": "..."}}]}}
Правила:
- title: цепляющее название на русском, до 70 символов, без лжи и капса, в конце " #shorts".
- description: 2–3 предложения на русском — суть новости и почему это важно. Без ссылок и хэштегов.
- tags: 12–15 тегов (русские и английские), без #.
- mood: настроение фоновой музыки — calm (спокойная, познавательная) | tense (тревожная, плохие новости)
  | upbeat (бодрая, хорошие новости, технологии, игры) | mystery (загадка, наука, космос).
- scenes: ровно {len(scenes)} элементов, по одному на каждую сцену. query — 2–4 английских слова для поиска фото к этой сцене
  (конкретно: имя человека, название места, объект; если сцена абстрактная — визуальная метафора). type — person | place | object | event | abstract.
  emotion — реакция кота-ведущего на эту фразу: wow (удивление, восторг) | shock (ужас, плохая новость) | think (вопрос, размышление)
  | serious (серьёзно, строго) | sad_ok (грустно, но держимся / сочувствие) | hello (привет, обращение к зрителю).
"""
    return gemini(prompt)


EMOTIONS = ['wow', 'shock', 'think', 'serious', 'sad_ok', 'hello']


def pick_emotions(scenes, plan):
    """Эмоция кота для каждой сцены-ведущего: из ИИ или по ключевым словам."""
    hosts = [i for i, s in enumerate(scenes) if s['host']]
    for k, i in enumerate(hosts):
        s = scenes[i]
        if i == len(scenes) - 1:
            s['emotion'] = 'desk'                    # финал — кот за студийным столом с логотипом
            continue
        e = (plan[i].get('emotion') if i < len(plan) else None) or ''
        if e not in EMOTIONS:
            t = s['text'].lower()
            if re.search(r'погиб|катастроф|опасн|взрыв|ужас|кризис|войн', t):
                e = 'shock'
            elif re.search(r'впервые|рекорд|невероят|удивит|крупнейш|прорыв', t):
                e = 'wow'
            elif '?' in t or re.search(r'почему|зачем|как так', t):
                e = 'think'
            elif re.search(r'к сожалению|грустн|увы', t):
                e = 'sad_ok'
            else:
                e = ['wow', 'think', 'serious'][k % 3]
        # не повторяем одну эмоцию подряд
        prev = scenes[hosts[k - 1]].get('emotion') if k else None
        if e == prev:
            e = next(x for x in ['think', 'wow', 'serious'] if x != prev)
        s['emotion'] = e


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
    ww = int(env('WM_WIDTH', '400'))
    wm = cv2.resize(wm, (ww, int(wm.shape[0] * ww / wm.shape[1])), interpolation=cv2.INTER_AREA)
    if wm.shape[2] == 3:
        wm = np.dstack([wm, np.full(wm.shape[:2], 255, np.uint8)])
    a = (wm[:, :, 3:4].astype(np.float32) / 255.0) * float(env('WM_OPACITY', '0.92'))
    x = (W - wm.shape[1]) // 2
    y = int(H * 0.80) - wm.shape[0] // 2
    return wm[:, :, :3].astype(np.float32), a, x, y


def blend_wm(frame, wm):
    if wm is None:
        return frame
    rgb, a, x, y = wm
    h, w = rgb.shape[:2]
    roi = frame[y:y + h, x:x + w].astype(np.float32)
    frame[y:y + h, x:x + w] = (roi * (1 - a) + rgb * a).astype(np.uint8)
    return frame


def load_cat(name):
    p = os.path.join(ASSETS, 'cats', name + '.png')
    img = cv2.imread(p, cv2.IMREAD_UNCHANGED)
    return img if img is not None and img.shape[2] == 4 else None


class CatSource:
    """Кот-ведущий с эмоцией на фоне студии: выпрыгивает с отскоком, потом медленный наезд."""

    def __init__(self, cat, studio, frames):
        self.frames = max(frames, 1)
        self.studio = studio
        self.bg = make_bg(studio)
        target_h = int(TOP_H * 0.86)
        s = target_h / cat.shape[0]
        big = cv2.resize(cat, (int(cat.shape[1] * s), target_h), interpolation=cv2.INTER_LANCZOS4)
        rgb = big[:, :, :3].astype(np.float32)
        blur = cv2.GaussianBlur(rgb, (0, 0), 1.2)
        rgb = np.clip(rgb * 1.5 - blur * 0.5, 0, 255)                  # лёгкая резкость после увеличения
        self.cat_rgb = rgb
        self.cat_a = big[:, :, 3:4].astype(np.float32) / 255.0

    def frame(self, k):
        t = k / FPS
        if t < 0.28:                                                     # отскок: 0.8 → 1.06 → 1.0
            u = t / 0.28
            sc = 0.8 + 0.26 * (u / 0.6) ** 0.7 if u < 0.6 else 1.06 - 0.06 * (u - 0.6) / 0.4
        else:
            sc = 1.0 + 0.035 * (k / self.frames)
        fr = self.studio.copy()
        h, w = self.cat_rgb.shape[:2]
        nw, nh = max(int(w * sc), 2), max(int(h * sc), 2)
        rgb = cv2.resize(self.cat_rgb, (nw, nh), interpolation=cv2.INTER_LINEAR)
        a = cv2.resize(self.cat_a, (nw, nh), interpolation=cv2.INTER_LINEAR)[:, :, None]
        x0 = (W - nw) // 2
        y0 = TOP_H - nh + int(nh * 0.02)
        xs, ys = max(x0, 0), max(y0, 0)
        xe, ye = min(x0 + nw, W), min(y0 + nh, TOP_H)
        cr = rgb[ys - y0:ye - y0, xs - x0:xe - x0]
        ca = a[ys - y0:ye - y0, xs - x0:xe - x0]
        roi = fr[ys:ye, xs:xe].astype(np.float32)
        fr[ys:ye, xs:xe] = (roi * (1 - ca) + cr * ca).astype(np.uint8)
        return fr


def make_studio(host_img):
    """Фон студии для кота с эмоцией: верх студийной картинки (глобус, неон, логотип), слегка размыт."""
    hh = host_img.shape[0]
    top = host_img[int(hh * 0.05):int(hh * 0.50)]
    st = cover(top, W, TOP_H)
    st = cv2.GaussianBlur(st, (0, 0), 5)
    return cv2.convertScaleAbs(st, alpha=0.75, beta=0)


# ---------------------------------------------------------------- морозный переход
def fractal_noise(w, h, seed, octaves=5):
    rng = np.random.default_rng(seed)
    acc = np.zeros((h, w), np.float32)
    amp, tot = 1.0, 0.0
    for o in range(octaves):
        gw, gh = max(2, int(4 * 2 ** o)), max(2, int(7 * 2 ** o))
        g = rng.random((gh, gw)).astype(np.float32)
        acc += cv2.resize(g, (w, h), interpolation=cv2.INTER_CUBIC) * amp
        tot += amp
        amp *= 0.55
    acc /= tot
    return (acc - acc.min()) / (acc.max() - acc.min() + 1e-6)


class Frost:
    """Белая изморозь: в начале кадр проступает из центра, в конце изморозь наползает с краёв."""

    def __init__(self, seed=7):
        sw, sh = W // 2, H // 2
        n1 = fractal_noise(sw, sh, seed)
        n2 = fractal_noise(sw, sh, seed + 1, 6)
        yy, xx = np.mgrid[0:sh, 0:sw].astype(np.float32)
        r = np.sqrt(((xx - sw / 2) / (sw / 2)) ** 2 + ((yy - sh * 0.42) / (sh / 2)) ** 2) / 1.42
        self.field = cv2.resize((r * 0.68 + n1 * 0.32).astype(np.float32), (W, H), interpolation=cv2.INTER_LINEAR)
        veins = np.clip(1 - np.abs(n2 - 0.5) * 9, 0, 1)                 # тонкие «ледяные» прожилки
        tex = 251 - veins * 20 - n1 * 7
        tex = cv2.resize(tex.astype(np.float32), (W, H), interpolation=cv2.INTER_LINEAR)
        tex = np.dstack([tex * 0.985, tex * 0.99, tex])                  # чуть холодный оттенок
        self.tex = np.clip(tex, 0, 255).astype(np.float32)

    def apply(self, frame, level):
        """level: 0 — кадр полностью виден, 1 — всё в изморози."""
        if level <= 0.001:
            return frame
        thr = (1 - level) * 1.15                                         # видна область, где field < thr
        m = np.clip((thr - self.field) / 0.05, 0, 1)[:, :, None]
        out = frame.astype(np.float32) * m + self.tex * (1 - m)
        return out.astype(np.uint8)


class FootageTransition:
    """Переход из футажа (assets/transitions/<имя>): кадры с прозрачностью + свой звук.
    Вход — открывает кадр (от момента полного закрытия до конца), выход — закрывает (от начала до закрытия)."""

    def __init__(self, name, mode):
        root = os.path.join(ASSETS, 'transitions')
        meta = json.load(open(os.path.join(root, 'meta.json'), encoding='utf-8'))[name]
        cap = cv2.VideoCapture(os.path.join(root, name + '.mp4'))              # футаж на зелёном фоне
        self.frames = []
        while True:
            ok, f = cap.read()
            if not ok:
                break
            self.frames.append(f)
        if not self.frames:
            raise ValueError('пустой футаж ' + name)
        self.fps, self.mode = meta['fps'], mode
        n = meta['frames']
        reveals = meta['cover_end'] < n - 3                       # после закрытия есть открытие
        if mode == 'in':
            self.seq = list(range(meta['cover_end'], n)) if reveals else list(range(meta['cover_start'], -1, -1))
            self.snd_from = max(0.0, meta['cover_end'] / self.fps - 0.3) if reveals else 0.0
        else:
            self.seq = list(range(0, meta['cover_start'] + 1))
            self.snd_from = 0.0
        self.dur = len(self.seq) / self.fps
        self.cache = {}
        self.sound = os.path.join(root, name + '.wav')

    def _frame(self, idx):
        if idx not in self.cache:
            f = self.frames[min(idx, len(self.frames) - 1)].astype(np.float32)
            b, g, r = f[:, :, 0], f[:, :, 1], f[:, :, 2]
            key = g - np.maximum(r, b)                                    # «насколько зелёный»
            a = 1 - np.clip((key - 30) / 45, 0, 1)
            g = np.minimum(g, (r + b) / 2 + 4)                            # убираем зелёный ореол без фиолетового оттенка
            rgb = np.dstack([b, g, r])
            rgb = cv2.bilateralFilter(rgb, 7, 18, 5)                      # сглаживаем «квадратики» сжатия на заливках
            rgb = cv2.resize(rgb, (W, H), interpolation=cv2.INTER_CUBIC)
            a = cv2.resize(a, (W, H), interpolation=cv2.INTER_LINEAR)
            a = cv2.GaussianBlur(a, (0, 0), 2.2)                          # ровный «векторный» край:
            a = np.clip((a - 0.5) * 3.2 + 0.5, 0, 1)                      # размыть и снова сделать резким
            self.cache[idx] = (np.clip(rgb, 0, 255), a[:, :, None])
        return self.cache[idx]

    def apply(self, frame, t_local):
        """t_local — секунды от начала перехода."""
        k = int(t_local * self.fps)
        if self.mode == 'in' and k >= len(self.seq):
            return frame
        k = min(max(k, 0), len(self.seq) - 1)
        rgb, a = self._frame(self.seq[k])
        return (frame.astype(np.float32) * (1 - a) + rgb * a).astype(np.uint8)


def make_transitions():
    """Переходы входа/выхода: футажи из assets/transitions или морозный (frost), если футажей нет."""
    res = {}
    for mode, key, default in (('in', 'TR_IN', 'feathers'), ('out', 'TR_OUT', 'clouds_cover')):
        name = env(key, default)
        try:
            if name != 'frost' and os.path.exists(os.path.join(ASSETS, 'transitions', name + '.mp4')):
                res[mode] = FootageTransition(name, mode)
                continue
        except Exception as e:
            log('transition fail', name, e)
        res[mode] = None
    return res


def frost_level(t, total):
    if t < INTRO_T:
        u = t / INTRO_T
        return 1 - (1 - (1 - u) ** 3)                                    # быстро раскрывается, мягко затихает
    if t > total - OUTRO_T:
        u = (t - (total - OUTRO_T)) / OUTRO_T
        return min(1.0, u ** 1.6 * 1.05)
    return 0.0


# ---------------------------------------------------------------- саунд-дизайн (звуки синтезируются, без чужих сэмплов)
SR = 48000


def _env(n, attack, release):
    e = np.ones(n, np.float32)
    a, r = max(int(attack * SR), 1), max(int(release * SR), 1)
    e[:a] = np.linspace(0, 1, a) ** 2
    e[-r:] *= np.linspace(1, 0, r) ** 2
    return e


def sfx_whoosh(dur=0.45, rising=True, seed=0):
    n = int(dur * SR)
    rng = np.random.default_rng(seed)
    noise = rng.standard_normal(n).astype(np.float32)
    f = np.linspace(300, 3800, n) if rising else np.linspace(3800, 300, n)
    out = np.zeros(n, np.float32)
    y1 = y2 = 0.0
    for i in range(n):                                                    # резонансный фильтр с плавающей частотой
        w = 2 * math.pi * f[i] / SR
        r = 0.985
        y = noise[i] * (1 - r) * 4 + 2 * r * math.cos(w) * y1 - r * r * y2
        y2, y1 = y1, y
        out[i] = y
    out /= (np.abs(out).max() + 1e-6)
    peak = 0.7 if rising else 0.3
    e = np.interp(np.linspace(0, 1, n), [0, peak, 1], [0, 1, 0]).astype(np.float32) ** 1.5
    return out * e


def sfx_pop():
    n = int(0.12 * SR)
    t = np.arange(n) / SR
    f = 900 * np.exp(-t * 28) + 220
    ph = 2 * math.pi * np.cumsum(f) / SR
    return (np.sin(ph) * np.exp(-t * 32)).astype(np.float32)


def sfx_boom():
    n = int(0.7 * SR)
    t = np.arange(n) / SR
    f = 95 * np.exp(-t * 4) + 38
    ph = 2 * math.pi * np.cumsum(f) / SR
    body = np.sin(ph) * np.exp(-t * 5.5)
    click = np.random.default_rng(3).standard_normal(n) * np.exp(-t * 90) * 0.25
    return (body + click).astype(np.float32) / 1.2


def sfx_shimmer():
    """Лёгкий «ледяной» звон для морозного перехода."""
    n = int(0.9 * SR)
    t = np.arange(n) / SR
    s = np.zeros(n, np.float32)
    for k, f in enumerate([2093, 2637, 3136, 4186]):
        d = int(k * 0.06 * SR)
        s[d:] += (np.sin(2 * math.pi * f * t[:n - d]) * np.exp(-t[:n - d] * 6)).astype(np.float32) * 0.25
    return s


def _note(name):
    """Частота ноты, например 'A2'."""
    names = {'C': -9, 'C#': -8, 'D': -7, 'D#': -6, 'E': -5, 'F': -4, 'F#': -3, 'G': -2, 'G#': -1, 'A': 0, 'A#': 1, 'B': 2}
    return 440.0 * 2 ** ((names[name[:-1]] + (int(name[-1]) - 4) * 12) / 12)


def make_bed(dur, seed=1):
    """Фоновая подложка «новостной студии»: тёплый пэд, мягкий бас и тихий тикающий пульс.
    Генерируется программой — без чужой музыки и проблем с авторскими правами."""
    n = int(dur * SR)
    t = np.arange(n, dtype=np.float32) / SR
    bpm = 96
    bar = 4 * 60 / bpm
    prog = [['A2', 'E3', 'A3', 'C4', 'E4'], ['F2', 'C3', 'F3', 'A3', 'C4'],
            ['C3', 'G3', 'C4', 'E4', 'G4'], ['G2', 'D3', 'G3', 'B3', 'D4']]
    pad = np.zeros(n, np.float32)
    bass = np.zeros(n, np.float32)
    seg = int(2 * bar * SR)                                              # аккорд меняется каждые 2 такта
    for c in range(0, n, seg):
        chord = prog[(c // seg) % len(prog)]
        m = min(seg + int(0.6 * SR), n - c)                               # лёгкое перекрытие для плавности
        tt = t[:m]
        env = np.minimum(1, tt / 0.9) * np.minimum(1, (m / SR - tt) / 0.9)
        part = np.zeros(m, np.float32)
        for k, nm in enumerate(chord):
            f = _note(nm)
            for det in (-0.25, 0.25):                                     # два чуть расстроенных голоса = «тепло»
                ph = 2 * math.pi * (f * (1 + det / 100)) * tt
                part += (np.sin(ph) + 0.25 * np.sin(2 * ph) + 0.1 * np.sin(3 * ph)) * (0.9 if k else 0.6)
        lfo = 0.85 + 0.15 * np.sin(2 * math.pi * 0.18 * tt)
        pad[c:c + m] += part * env * lfo
        fb = _note(chord[0]) / 2
        bass[c:c + m] += np.sin(2 * math.pi * fb * tt) * env
    pad = pad / (np.abs(pad).max() + 1e-6)
    # мягкий «тик» на каждую восьмую — ощущение новостного ритма
    rng = np.random.default_rng(seed)
    tick = np.zeros(n, np.float32)
    step = int(60 / bpm / 2 * SR)
    click = (rng.standard_normal(int(0.03 * SR)) * np.exp(-np.arange(int(0.03 * SR)) / SR * 160)).astype(np.float32)
    click = np.diff(click, prepend=0)                                     # убираем низ — остаётся «щелчок»
    for k, i in enumerate(range(0, n - len(click), step)):
        tick[i:i + len(click)] += click * (1.0 if k % 2 == 0 else 0.55)
    tick /= (np.abs(tick).max() + 1e-6)
    bed = pad * 0.55 + bass / (np.abs(bass).max() + 1e-6) * 0.35 + tick * 0.12
    fade = np.minimum(1, np.minimum(t / 0.8, (dur - t) / 1.0))
    return (bed * fade / (np.abs(bed).max() + 1e-6)).astype(np.float32)


MOOD = {'calm': 'спокойно', 'tense': 'тревожно', 'upbeat': 'бодро', 'mystery': 'загадочно'}


def pick_music(mood=None):
    """Трек из assets/music/. Имя файла начинается с настроения: calm_..., tense_..., upbeat_..., mystery_...
    Берётся трек под настроение новости; если такого нет — любой. Повторы чередуются случайно."""
    folder = os.path.join(ASSETS, 'music')
    files = [f for f in (os.listdir(folder) if os.path.isdir(folder) else [])
             if f.lower().endswith(('.mp3', '.wav', '.m4a', '.ogg'))]
    if not files:
        for ext in ('mp3', 'wav', 'm4a', 'ogg'):                  # старый вариант: один файл assets/bg.mp3
            p = os.path.join(ASSETS, 'bg.' + ext)
            if os.path.exists(p):
                return p
        return None
    fit = [f for f in files if mood and f.lower().startswith(mood)]
    choice = random.choice(fit or files)
    log('музыка:', choice, '(настроение:', mood, ')')
    return os.path.join(folder, choice)


def load_bg_music(dur, mood=None):
    """Своя музыка из assets/music/ (или assets/bg.mp3) — играет по кругу под длину ролика."""
    for p in [pick_music(mood)]:
        if p:
            out = os.path.join(WORK, 'bg.wav')
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-stream_loop', '-1', '-i', p, '-t', f'{dur:.2f}',
                            '-ac', '1', '-ar', str(SR), '-af', f'afade=t=in:d=0.8,afade=t=out:st={max(dur - 1.2, 0):.2f}:d=1.2,loudnorm=I=-20',
                            out], check=True)
            import wave
            with wave.open(out, 'rb') as w:
                return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    return None


def duck(voice, n):
    """Огибающая голоса: фон тише, когда говорит голос, и чуть громче в паузах."""
    v = np.zeros(n, np.float32)
    v[:min(len(voice), n)] = np.abs(voice[:n])
    win = int(0.05 * SR)
    env = np.convolve(v, np.ones(win, np.float32) / win, mode='same')
    env = np.convolve(env, np.ones(int(0.25 * SR), np.float32) / int(0.25 * SR), mode='same')   # плавно
    talk = np.clip(env / (env.max() * 0.25 + 1e-6), 0, 1)
    return 1 - 0.55 * talk


def build_audio(voice_path, total, scenes):
    """Голос с обработкой + звуки: переходы, склейки, появление кота."""
    vwav = os.path.join(WORK, 'voice_fx.wav')
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', voice_path, '-af', voice_fx(), '-ac', '1', '-ar', str(SR),
                    vwav], check=True)
    import wave
    with wave.open(vwav, 'rb') as w:
        voice = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    n = int((total + 0.2) * SR)
    mix = np.zeros(n, np.float32)
    mix[:min(len(voice), n)] += voice[:n]
    # фон под голосом: своя музыка (assets/bg.mp3) или сгенерированная подложка; BG=none — без фона
    bg_mode = env('BG', 'auto')
    if bg_mode != 'none':
        bed = load_bg_music(n / SR, MUSIC_MOOD.get('mood')) if bg_mode in ('auto', 'file') else None
        if bed is None and bg_mode != 'file':
            bed = make_bed(n / SR)
        if bed is not None:
            bed = np.pad(bed, (0, max(0, n - len(bed))))[:n]
            mix += bed * duck(voice, n) * float(env('BG_LEVEL', '0.14'))
    lvl = float(env('SFX_LEVEL', '1.0'))
    if lvl <= 0:
        return vwav

    def add(sound, at, gain):
        i = int(max(at, 0) * SR)
        j = min(i + len(sound), n)
        if j > i:
            mix[i:j] += sound[:j - i] * gain * lvl

    def load_wav(path, start=0.0):
        try:
            with wave.open(path, 'rb') as w:
                x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
            return x[int(start * SR):]
        except Exception:
            return None

    tin, tout = TR.get('in'), TR.get('out')
    snd = load_wav(tin.sound, tin.snd_from) if tin else None
    if snd is not None:
        add(snd, 0.0, float(env('TR_VOLUME', '0.6')))                    # родной звук перехода
    else:
        add(sfx_whoosh(0.55, True, 1), 0.0, 0.35)                        # вход: «вжух»
        add(sfx_shimmer(), 0.0, 0.10)
    add(sfx_boom(), 0.05, 0.22)
    for k, s in enumerate(scenes[1:], 1):                                 # тихий «вжух» на каждой склейке
        if s.get('emotion'):
            add(sfx_pop(), s['start'], 0.22)
        else:
            add(sfx_whoosh(0.28, True, 10 + k), s['start'] - 0.2, 0.09)
    snd = load_wav(tout.sound) if tout else None
    if snd is not None:
        add(snd, total - tout.dur, float(env('TR_VOLUME', '0.6')))
    else:
        add(sfx_whoosh(0.8, False, 5), total - OUTRO_T - 0.05, 0.30)      # выход
        add(sfx_shimmer(), total - OUTRO_T + 0.1, 0.10)
    peak = np.abs(mix).max()
    if peak > 0.98:
        mix *= 0.98 / peak
    out = os.path.join(WORK, 'mix.wav')
    with wave.open(out, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((mix * 32767).astype(np.int16).tobytes())
    return out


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
    studio = make_studio(host_img)
    wm = load_watermark()
    frost = Frost()
    ass = os.path.join(WORK, 'subs.ass')
    make_ass(words, ass, total)
    mix = build_audio(audio, total, scenes)

    vf = f"subtitles={ass}:fontsdir={FONTS}"
    cmd = ['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', f'{W}x{H}', '-r', str(FPS),
           '-i', '-', '-i', mix, '-vf', vf, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
           '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-t', f'{total:.3f}', '-movflags', '+faststart', out_path]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    frame_no = 0
    zoom_flip = True
    for i, s in enumerate(scenes):
        end_frame = int(round(s['end'] * FPS))
        n = max(end_frame - frame_no, 1)
        v = s.get('visual')
        src = None
        try:
            emo = s.get('emotion')
            cat = load_cat(emo) if emo and emo != 'desk' else None
            if cat is not None:
                src = CatSource(cat, studio, n)
            elif s['host'] or not v:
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
        progress('render', 55 + 38 * i / max(len(scenes), 1), f'Монтаж: сцена {i + 1} из {len(scenes)}')
        for k in range(n):
            fr = base.copy()
            fr[:TOP_H] = src.frame(k)
            t = (frame_no + k) / FPS
            tin, tout = TR.get('in'), TR.get('out')
            if tin:
                fr = tin.apply(fr, t)
            elif t < INTRO_T:
                fr = frost.apply(fr, frost_level(t, total))
            if tout:
                if t >= total - tout.dur:
                    fr = tout.apply(fr, t - (total - tout.dur))
            elif t > total - OUTRO_T:
                fr = frost.apply(fr, frost_level(t, total))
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
            + (f"Источник: {p.get('link', '')}\n" if str(p.get('link', '')).startswith('http') else '')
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
    JOB.update((p.get('job') or {}) if isinstance(p.get('job'), dict) else {})
    progress('start', 5, 'Сервер запущен')
    script = clean_script(p.get('script', ''))
    if len(script) < 20:
        raise RuntimeError('Сценарий пустой или слишком короткий')
    log('сценарий:', len(script), 'символов')

    progress('voice', 10, 'Озвучка…')
    if p.get('voice'):
        audio, words = own_voice()
    else:
        audio, words = tts(script)
    progress('voice', 42, 'Озвучка готова')
    TR.update(make_transitions())
    out_dur = TR['out'].dur if TR.get('out') else OUTRO_T
    total = audio_duration(audio) + max(TAIL, out_dur * 0.85)
    log(f'голос: {total:.1f} c, слов: {len(words)}')
    if total > 179:
        tg_text('⚠️ Ролик длиннее 3 минут — Shorts столько не примет. Сократи сценарий.')

    scenes = plan_scenes(words, total)
    log('сцен:', len(scenes))
    progress('visuals', 45, f'Подбираю картинки: {len(scenes)} сцен')
    ai = ai_plan(no_plus(script), scenes, p)
    plan = (ai or {}).get('scenes') or fallback_queries(p, len(scenes))
    find_visuals(scenes, plan, p)
    pick_emotions(scenes, plan)
    m = str((ai or {}).get('mood', '')).lower()
    MUSIC_MOOD['mood'] = m if m in MOOD else None

    out_path = os.path.join(OUT, 'short.mp4')
    progress('render', 55, 'Монтирую видео…')
    render(scenes, words, audio, total, out_path)
    meta = build_meta(ai, p, scenes)
    with open(os.path.join(OUT, 'meta.json'), 'w', encoding='utf-8') as f:
        json.dump({'meta': meta, 'scenes': [{k: v for k, v in s.items() if k != 'visual'} | {'visual': (s.get('visual') or {}).get('url')} for s in scenes]},
                  f, ensure_ascii=False, indent=1)
    log('готово:', out_path, os.path.getsize(out_path) // 1024, 'КБ')

    progress('upload', 95, 'Отправляю в Telegram…')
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
    progress('done', 100, 'Готово — видео в Telegram',
             {'title': meta['title'], 'description': meta['description'], 'tags': ', '.join(meta['tags'])})


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        traceback.print_exc()
        run = f"{env('GITHUB_SERVER_URL', 'https://github.com')}/{env('GITHUB_REPOSITORY')}/actions/runs/{env('GITHUB_RUN_ID')}"
        tg_text(f"❌ Shorts не собрался: {esc(e)}\n<a href=\"{run}\">Подробнее</a>")
        progress('error', 100, str(e)[:180])
        sys.exit(1)
