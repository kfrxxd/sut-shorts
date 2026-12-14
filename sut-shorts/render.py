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
SCENE_MIN, SCENE_MAX = 1.1, 2.0                         # длина сцены, сек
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


def progress(stage, pct, msg='', meta=None, extra=None):
    """Сообщает приложению Newsroom, на каком этапе сборка (если её запустили из приложения)."""
    if not str(JOB.get('url', '')).startswith('https://') or not JOB.get('id'):
        return
    body = {'type': 'progress', 'job': JOB['id'], 'token': JOB.get('token'), 'stage': stage, 'pct': int(pct), 'msg': msg}
    if meta:
        body['meta'] = meta
    if extra:
        body.update(extra)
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
    prompt = ('Прочитай как популярный автор YouTube Shorts: быстро, энергично, с живой интонацией, '
              'с ударением на главных словах и цифрах, удивляйся неожиданным фактам, почти без пауз между фразами. Текст: ' + text)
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


def tighten_voice(path, words):
    """Как у топовых Shorts: убираем длинные паузы и чуть ускоряем речь (высота голоса не меняется).
    VOICE_GAP — максимальная пауза в секундах (по умолчанию 0.09), VOICE_SPEED — ускорение (по умолчанию 1.08)."""
    gap = float(env('VOICE_GAP', '0.09'))
    speed = float(env('VOICE_SPEED', '1.08'))
    rate = 24000
    raw = os.path.join(WORK, 'tight_in.f32')
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', path, '-ac', '1', '-ar', str(rate), '-f', 'f32le', raw], check=True)
    x = np.fromfile(raw, np.float32)
    hop = int(0.01 * rate)
    nfr = len(x) // hop
    if nfr < 10:
        return path, words
    e = np.sqrt((x[:nfr * hop].reshape(nfr, hop) ** 2).mean(1) + 1e-12)
    db = 20 * np.log10(e / (e.max() + 1e-9))
    loud = db > -38
    k = np.ones(3, bool)
    loud = np.convolve(loud, k, 'same') > 0                       # не режем тихие согласные
    keep = np.ones(nfr, bool)
    i = 0
    while i < nfr:
        if not loud[i]:
            j = i
            while j < nfr and not loud[j]:
                j += 1
            is_edge = i == 0 or j == nfr
            allow = int((0.04 if is_edge else gap) * 100)
            run = j - i
            if run > allow:
                a = i + allow // 2 if not (i == 0) else i
                keep[a:a + run - allow] = False
            i = j
        else:
            i += 1
    old_t = np.arange(nfr + 1) * 0.01
    new_t = np.concatenate([[0], np.cumsum(keep)]) * 0.01         # время после вырезания пауз
    segs, out = [], []
    i = 0
    while i < nfr:
        if keep[i]:
            j = i
            while j < nfr and keep[j]:
                j += 1
            segs.append((i * hop, j * hop))
            i = j
        else:
            i += 1
    fade = int(0.005 * rate)
    for a, b in segs:
        seg = x[a:b].copy()
        if len(seg) > 2 * fade:
            seg[:fade] *= np.linspace(0, 1, fade)
            seg[-fade:] *= np.linspace(1, 0, fade)
        out.append(seg)
    y = np.concatenate(out) if out else x
    tmp = os.path.join(WORK, 'tight_mid.f32')
    y.astype(np.float32).tofile(tmp)
    dst = os.path.join(WORK, 'voice_tight.wav')
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'f32le', '-ar', str(rate), '-ac', '1', '-i', tmp,
                    '-af', f'atempo={speed:.3f}', dst], check=True)

    def mp(t):
        return float(np.interp(t, old_t, new_t)) / speed
    new_words = [[mp(w[0]), max(mp(w[1]), mp(w[0]) + 0.05), w[2]] for w in words]
    log(f'голос: паузы убраны, {len(x) / rate:.1f} c → {len(y) / rate / speed:.1f} c')
    return dst, new_words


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
            try:
                audio, words = tighten_voice(audio, words)
            except Exception as e:
                log('tighten fail', e)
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
                   'exaggeration': float(env('CB_EXAGGERATION', '0.65')), 'cfg': float(env('CB_CFG', '0.35'))},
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
    if n >= 10:
        hosts.add(n // 2)                       # один «кадр-реакция» кота на весь экран в середине
    if n >= 5:
        hosts.add(n - 1)                        # финал — кот за студийным столом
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


def gemini_sources(topic):
    """Ищет через Gemini + Google 1–3 авторитетных источника по теме (для скрина источника в ролике)."""
    key = env('GEMINI_KEY')
    if not key:
        return []
    base = 'https://generativelanguage.googleapis.com/v1beta'
    for name in ['models/gemini-2.5-flash', 'models/gemini-2.0-flash']:
        try:
            r = http_json(f'{base}/{name}:generateContent?key={key}', {
                'contents': [{'parts': [{'text': 'Найди 1–2 авторитетных источника (научная статья, крупное СМИ, '
                                                 'энциклопедия) по теме и кратко перескажи: ' + topic}]}],
                'tools': [{'google_search': {}}],
            }, timeout=90)
            chunks = ((r.get('candidates') or [{}])[0].get('groundingMetadata') or {}).get('groundingChunks') or []
            urls = []
            for c in chunks:
                u = (c.get('web') or {}).get('uri')
                if not u:
                    continue
                try:                                    # ссылки приходят через переадресацию — раскрываем
                    req = urllib.request.Request(u, headers={'User-Agent': 'Mozilla/5.0'}, method='HEAD')
                    u = urllib.request.urlopen(req, timeout=15).geturl()
                except Exception:
                    pass
                if not re.search(r'youtube\.|youtu\.be|tiktok\.|vertexaisearch', u):
                    urls.append(u)
            if urls:
                return urls[:3]
        except Exception as e:
            log('gemini sources fail', name, e)
    return []


MEME_EXT = ('.mp4', '.mov', '.webm', '.gif', '.png', '.jpg', '.jpeg', '.webp', '.mp3', '.wav', '.ogg')


def meme_library():
    """assets/memes/: файлы вида <тег>_<что угодно>.<mp4|gif|png|jpg|mp3>. Тег — слово до первого «_» или цифры.
    Картинка/видео + одноимённый mp3 = мем со звуком; только mp3 = звуковой мем."""
    d = os.path.join(ASSETS, 'memes')
    lib = {}
    if not os.path.isdir(d):
        return lib
    files = sorted(os.listdir(d))
    stems = {}
    for f in files:
        st, ext = os.path.splitext(f)
        if ext.lower() in MEME_EXT:
            stems.setdefault(st, []).append(f)
    for st, fs in stems.items():
        tag = re.split(r'[_\d\s-]', st.lower(), 1)[0]
        if not tag:
            continue
        vis = next((f for f in fs if os.path.splitext(f)[1].lower() not in ('.mp3', '.wav', '.ogg')), None)
        snd = next((f for f in fs if os.path.splitext(f)[1].lower() in ('.mp3', '.wav', '.ogg')), None)
        lib.setdefault(tag, []).append({'vis': os.path.join(d, vis) if vis else None,
                                        'snd': os.path.join(d, snd) if snd else None, 'name': st})
    return lib


MEMES = {}


def ai_plan(script, scenes, p):
    scene_list = '\n'.join(f'{i + 1}. {s["text"]}' for i, s in enumerate(scenes))
    is_idea = str(p.get('link', '')).startswith('idea:')
    MEMES.update(meme_library())
    meme_rule = (f'''  meme — мемная вставка на ~1 секунду в 1–2 самых смешных или неожиданных моментах (провал, абсурд, вау-факт).
    Только из этого списка: {", ".join(sorted(MEMES))}. В остальных сценах пустая строка.
    НИКОГДА не ставь мемы, если новость про смерть, войну, катастрофу, болезнь или трагедию.
''' if MEMES else '')
    prompt = f"""Ты монтажёр-редактор YouTube Shorts канала «Суть без Воды» ({'объяснения тем' if is_idea else 'короткие новости'}: мир, наука, технологии, игры).
{'Тема' if is_idea else 'Новость'}: {p.get('title', '')}
Сценарий:
{script}

Сцены ролика (по порядку, каждая ~1–2 сек):
{scene_list}

Твоя задача — как у топовых Shorts: каждый кадр ТОЧНО иллюстрирует свою фразу, а не тему в целом.
Верни JSON строго такого вида:
{{"title": "...", "description": "...", "tags": ["..."], "mood": "...",
  "scenes": [{{"visual": "...", "query": "...", "type": "...", "callout": "", "react": "", "emotion": "", "highlight": [], "meme": ""}}]}}
Правила:
- title: цепляющее название на русском, до 70 символов, без лжи и капса, в конце " #shorts".
- description: 2–3 предложения на русском — суть и почему это важно. Без ссылок и хэштегов.
- tags: 12–15 тегов (русские и английские), без #.
- mood: calm | tense | upbeat | mystery — настроение фоновой музыки.
- scenes: ровно {len(scenes)} элементов, по одному на сцену.
  visual — что показать:
    video  — живое видео по смыслу фразы (по умолчанию, лучше всего держит внимание);
    person — фото конкретного человека, которого называют в этой фразе;
    place  — фото конкретного места/объекта (город, вулкан, завод, планета);
    number — фраза держится на цифре/факте: покажем крупную цифру поверх видео;
    source — фраза ссылается на источник («учёные выяснили», «сообщает ТАСС», «исследование в Nature»): покажем скрин источника.
      source — максимум в одной сцене.
  query — 2–4 АНГЛИЙСКИХ слова для поиска видео/фото именно к этой фразе (конкретно и визуально:
    «person grimacing bitter coffee», «Mars volcano Alba Mons», «factory explosion smoke»; для person — имя и фамилия).
  type — person | place | object | event | abstract.
  callout — 1–3 слова или число крупно на экране, ТОЛЬКО в 2–4 самых сильных моментах ролика
    (цифры, даты, «−120°», «в 3 раза», ключевое слово). В остальных сценах пустая строка.
  react — реакция кота в углу кадра в 2–3 сценах (удивительный факт, поворот, плохая новость), иначе пусто:
    wow (удивление) | shock (ужас) | think (вопрос, «хм») | serious (строго) | sad_ok (грустно) | hello (обращение к зрителю).
  emotion — то же самое значение, но для сцены целиком (используем, если сцена — кадр с котом).
{meme_rule}  highlight — 1–2 главных слова из ТЕКСТА этой сцены (точно как написаны), которые выделим жёлтым в субтитрах; можно пустой список.
"""
    return gemini(prompt)


EMOTIONS = ['wow', 'shock', 'think', 'serious', 'sad_ok', 'hello']


def pick_overlays(scenes, plan):
    """Из плана ИИ: цифры поверх кадра, реакции кота в углу, жёлтые слова в субтитрах."""
    reacts = 0
    for i, s in enumerate(scenes):
        pl = plan[i] if i < len(plan) else {}
        c = str(pl.get('callout') or '').strip()
        s['callout'] = c[:22] if c and not s['host'] else ''
        r = str(pl.get('react') or '').strip()
        if r in EMOTIONS and not s['host'] and i > 0 and reacts < 3:
            s['react'] = r
            reacts += 1
        s['highlight'] = [str(w).lower().strip(' .,!?«»"') for w in (pl.get('highlight') or []) if str(w).strip()][:2]
        mt = str(pl.get('meme') or '').strip().lower()
        if mt in MEMES and not s['host'] and i > 0 and sum(1 for x in scenes if x.get('meme')) < int(env('MEME_MAX', '2')):
            s['meme'] = random.choice(MEMES[mt])
            s['callout'] = s['react'] = ''                    # мем — главное событие сцены
    # без ИИ: цифры из текста как callout (не чаще чем через сцену)
    if not any(s.get('callout') for s in scenes):
        last = -3
        for i, s in enumerate(scenes):
            m = re.search(r'\d[\d\s.,]*\s*(%|°|раз[а]?|лет|млн|млрд|тыс\.?)?', s['text'])
            if m and i - last >= 2 and not s['host']:
                s['callout'] = m.group(0).strip()[:22]
                last = i


def pick_emotions(scenes, plan):
    """Эмоция кота для каждой сцены-ведущего: из ИИ или по ключевым словам."""
    hosts = [i for i, s in enumerate(scenes) if s['host']]
    for k, i in enumerate(hosts):
        s = scenes[i]
        if i == len(scenes) - 1:
            s['emotion'] = 'desk'                    # финал — кот за студийным столом с логотипом
            continue
        e = (plan[i].get('emotion') or plan[i].get('react') if i < len(plan) else None) or ''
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


SPACE_RE = re.compile(r'\b(mars|moon|lunar|space|nasa|planet|galaxy|nebula|rocket|astronaut|orbit|telescope|asteroid|'
                      r'comet|solar|jupiter|saturn|venus|mercury|iss|spacecraft|satellite|cosmos|universe|black hole)\b', re.I)


def nasa_media(query, k=3):
    """NASA: видео и фото (в основном общественное достояние)."""
    res = []
    try:
        r = http_json('https://images-api.nasa.gov/search?media_type=video&q=' + urllib.parse.quote(query[:90]))
        for it in (r.get('collection') or {}).get('items', [])[:k]:
            try:
                files = http_json(it['href'])
                mp4 = [f for f in files if str(f).lower().endswith('.mp4')]
                pick = next((f for t in ('~mobile', '~small', '~medium', '~preview') for f in mp4 if t in f), None)
                if pick:
                    res.append({'kind': 'video', 'url': pick.replace('http://', 'https://'), 'src': 'NASA'})
            except Exception:
                pass
        r = http_json('https://images-api.nasa.gov/search?media_type=image&q=' + urllib.parse.quote(query[:90]))
        for it in (r.get('collection') or {}).get('items', [])[:k]:
            href = ((it.get('links') or [{}])[0]).get('href', '')
            if href:
                res.append({'kind': 'image', 'url': href.replace('~thumb', '~medium').replace('http://', 'https://'), 'src': 'NASA'})
    except Exception as e:
        log('nasa fail', e)
    return res


def wikimedia_videos(query, k=2):
    """Wikimedia Commons: видео со свободной лицензией (берём облегчённую версию 480p)."""
    url = ('https://commons.wikimedia.org/w/api.php?action=query&format=json&generator=search&gsrnamespace=6'
           f'&gsrlimit={k}&gsrsearch={urllib.parse.quote(query + " filetype:video")}&prop=imageinfo&iiprop=url|size|mime')
    try:
        pages = (http_json(url).get('query') or {}).get('pages') or {}
    except Exception as e:
        log('wiki video fail', e)
        return []
    res = []
    for pg in pages.values():
        ii = (pg.get('imageinfo') or [{}])[0]
        u = ii.get('url', '')
        if u and str(ii.get('mime', '')).startswith(('video/', 'application/ogg')):
            name = u.split('/')[-1]
            trans = u.replace('/wikipedia/commons/', '/wikipedia/commons/transcoded/') + '/' + name + '.480p.vp9.webm'
            res.append({'kind': 'video', 'url': trans, 'src': 'Wikimedia Commons'})
    return res


def post_videos(link):
    """Видео из самого новостного поста (Telegram) или из статьи (og:video). Включается переменной REAL_FOOTAGE."""
    urls = []
    try:
        if 't.me/' in link:
            html = http(link + ('&' if '?' in link else '?') + 'embed=1&mode=tme', timeout=30).decode('utf-8', 'ignore')
            urls += re.findall(r'<video[^>]+src="([^"]+)"', html)
        else:
            html = http(link, headers={'User-Agent': 'Mozilla/5.0'}, timeout=30)[:400000].decode('utf-8', 'ignore')
            urls += re.findall(r'<meta[^>]+property=["\']og:video(?::secure_url|:url)?["\'][^>]+content=["\']([^"\']+\.mp4[^"\']*)', html)
    except Exception as e:
        log('post video fail', e)
    out = []
    for k, u in enumerate(urls[:2]):
        pth = download(u.replace('&amp;', '&'), os.path.join(WORK, f'post_video{k}.mp4'))
        if pth:
            out.append(pth)
    log('видео из поста:', len(out))
    return out


CLIP_UPDATE = {}


def bot_clips(after=0):
    """Твои клипы: видео, присланные боту за последние CLIP_HOURS часов (по умолчанию 6)."""
    if not env('TG_TOKEN'):
        return []
    hours = float(env('CLIP_HOURS', '6'))
    try:
        upd = tg('getUpdates', {'limit': 100}) or {}
    except Exception:
        return []
    chat = str(env('TG_CHAT_ID'))
    out = []
    for u in (upd.get('result') or []):
        m = u.get('message') or {}
        if str((m.get('chat') or {}).get('id')) != chat or time.time() - m.get('date', 0) > hours * 3600 \
                or m.get('date', 0) <= float(after or 0):         # уже были в прошлом ролике
            continue
        doc = m.get('document') or {}
        v = m.get('video') or m.get('video_note') or m.get('animation') or \
            (doc if str(doc.get('mime_type', '')).startswith('video') else None)
        if not v:
            continue
        CLIP_UPDATE['date'] = max(CLIP_UPDATE.get('date', 0), m.get('date', 0))
        try:
            info = tg('getFile', {'file_id': v['file_id']})
            path = info['result']['file_path']
            pth = download(f"https://api.telegram.org/file/bot{env('TG_TOKEN')}/{path}",
                           os.path.join(WORK, f"clip_{len(out)}.mp4"))
            if pth:
                out.append(pth)
        except Exception as e:
            log('clip fail (больше 20 МБ?)', e)
    log('твоих клипов:', len(out))
    return out


def app_materials(mats):
    """📎 Фото и видео, прикреплённые в приложении (лежат у бота в Telegram, берём по file_id)."""
    out = []
    for k, m in enumerate(mats or []):
        try:
            info = tg('getFile', {'file_id': m['id']})
            path = info['result']['file_path']
            ext = os.path.splitext(path)[1] or ('.mp4' if m.get('kind') == 'video' else '.jpg')
            pth = download(f"https://api.telegram.org/file/bot{env('TG_TOKEN')}/{path}",
                           os.path.join(WORK, f'mat_{k}{ext}'))
            if not pth:
                continue
            if m.get('kind') == 'image':
                if cv2.imread(pth) is not None:
                    out.append(('image', pth))
            else:
                out.append(('video', pth))
        except Exception as e:
            log('material fail', k, e)
    log('📎 материалов из приложения:', len(out))
    return out


def norm_video(src, dst, start=0.0, dur=8.0):
    """Приводим любое видео к лёгкому mp4 (без звука, высота до 1280) — быстрее монтаж, нет проблем с форматами."""
    try:
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-ss', f'{start:.2f}', '-t', f'{dur:.2f}', '-i', src, '-an',
                        '-vf', "scale='if(gt(ih,1280),-2,iw)':'if(gt(ih,1280),1280,ih)'", '-c:v', 'libx264',
                        '-preset', 'veryfast', '-crf', '20', '-pix_fmt', 'yuv420p', dst], check=True, timeout=180)
        return dst if os.path.getsize(dst) > 2000 else None
    except Exception as e:
        log('norm video fail', e)
        return None


def make_segments(clips, seg=2.4, max_total=10):
    """Режем живые клипы на короткие куски по ~2.4 c, чтобы расставить их по всему ролику."""
    out = []
    for c, path in enumerate(clips):
        d = audio_duration(path) or 0
        t = 0.15
        while t + 1.0 < d and len(out) < max_total:
            p = norm_video(path, os.path.join(WORK, f'seg_{c}_{int(t * 10)}.mp4'), t, seg + 0.3)
            if p:
                out.append(p)
            t += seg + 0.6
    return out


def take_screenshot(url, out):
    """Скриншот страницы (как на телефоне) через браузер Chromium."""
    try:
        try:
            import playwright  # noqa
        except ImportError:
            log('ставлю браузер для скриншотов…')
            subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', 'playwright'], check=True, timeout=300)
            subprocess.run([sys.executable, '-m', 'playwright', 'install', '--with-deps', 'chromium'],
                           check=True, timeout=600, capture_output=True)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            pg = b.new_page(viewport={'width': 430, 'height': 780}, device_scale_factor=2.5, locale='ru-RU',
                            user_agent='Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 '
                                       '(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1')
            pg.goto(url, timeout=35000, wait_until='domcontentloaded')
            pg.wait_for_timeout(2500)
            for txt in ['Принять', 'Согласен', 'Accept all', 'Accept', 'I agree', 'Agree', 'Allow all', 'Got it',
                        'Понятно', 'OK', 'Хорошо', 'Продолжить']:
                try:
                    pg.get_by_role('button', name=re.compile(txt, re.I)).first.click(timeout=700)
                    pg.wait_for_timeout(400)
                    break
                except Exception:
                    pass
            pg.screenshot(path=out)
            b.close()
        return os.path.exists(out)
    except Exception as e:
        log('screenshot fail', url[:80], e)
        return False


def screenshot_card(url, i):
    """Скрин источника «карточкой»: закруглённые углы, тень, размытый фон из него же."""
    png = os.path.join(WORK, f'shot{i}.png')
    if not take_screenshot(url, png):
        return None
    img = cv2.imread(png)
    if img is None:
        return None
    bg = cv2.GaussianBlur(cover(img, W, TOP_H), (0, 0), 28)
    bg = cv2.convertScaleAbs(bg, alpha=0.42)
    cw = int(W * 0.84)
    ch = int(img.shape[0] * cw / img.shape[1])
    card = cv2.resize(img, (cw, ch), interpolation=cv2.INTER_AREA)[:int(TOP_H * 0.92)]
    ch = card.shape[0]
    x, y = (W - cw) // 2, int(TOP_H * 0.05)
    mask = np.zeros((ch, cw), np.uint8)
    r = 34
    cv2.rectangle(mask, (r, 0), (cw - r, ch), 255, -1)
    cv2.rectangle(mask, (0, r), (cw, ch - r), 255, -1)
    for cx, cy in ((r, r), (cw - r, r), (r, ch - r), (cw - r, ch - r)):
        cv2.circle(mask, (cx, cy), r, 255, -1, cv2.LINE_AA)
    shadow = np.zeros((TOP_H, W), np.float32)
    shadow[y + 14:y + 14 + ch, x:x + cw] = mask[:max(0, min(ch, TOP_H - y - 14))].astype(np.float32) / 255 \
        if y + 14 + ch <= TOP_H else 0
    shadow = cv2.GaussianBlur(shadow, (0, 0), 18)[:, :, None]
    out = (bg.astype(np.float32) * (1 - shadow * 0.7)).astype(np.uint8)
    a = (mask.astype(np.float32) / 255)[:, :, None]
    roi = out[y:y + ch, x:x + cw].astype(np.float32)
    out[y:y + ch, x:x + cw] = (roi * (1 - a) + card.astype(np.float32) * a).astype(np.uint8)
    path = os.path.join(WORK, f'shotcard{i}.jpg')
    cv2.imwrite(path, out, [cv2.IMWRITE_JPEG_QUALITY, 92])
    return path


def domain(u):
    return re.sub(r'^www\.', '', urllib.parse.urlparse(u).netloc) or 'источник'


def find_visuals(scenes, plan, p):
    """Подбор кадра под КАЖДУЮ фразу: живые кадры → скрин источника → NASA/Википедия → сток-видео → фото."""
    used, cache = set(), {}
    article = p.get('image') or ''
    link = str(p.get('link', ''))
    progress('visuals', 46, 'Ищу живые кадры…')
    clips = bot_clips(p.get('clips_after', 0))
    if env('REAL_FOOTAGE').lower() in ('1', 'on', 'true', 'yes', 'да') and link.startswith('http'):
        clips = post_videos(link) + clips
    mats = app_materials(p.get('materials'))
    # свои материалы: фото — как есть, видео — кусками по ~2.4 с; потом клипы из бота и видео из поста
    own = []
    for kind, path in mats:
        if kind == 'image':
            own.append({'kind': 'image', 'path': path, 'src': 'свои кадры', 'ready': True})
        else:
            own += [{'kind': 'video', 'path': sp, 'src': 'свои кадры', 'ready': True}
                    for sp in make_segments([path], max_total=6)]
    own += [{'kind': 'video', 'path': sp, 'src': 'живые кадры', 'ready': True} for sp in make_segments(clips)]
    src_urls = []
    if link.startswith('http') and 'news.google' not in link:
        src_urls = [link]
    elif link.startswith('idea:'):
        src_urls = gemini_sources(p.get('title', ''))
    shot_done = False
    n_free = sum(1 for s in scenes if not s['host'])
    progress('visuals', 48, 'Подбираю кадры под каждую фразу…')
    for i, s in enumerate(scenes):
        if s['host']:
            continue
        pl = plan[i] if i < len(plan) else {}
        q = str(pl.get('query') or 'news')
        vis = str(pl.get('visual') or 'video')
        typ = str(pl.get('type') or 'event')
        pick = None
        if own and vis != 'source' and (i == 0 or i % 2 == 0 or len(own) > n_free // 2):
            pick = own.pop(0)
        elif vis == 'source' and src_urls and not shot_done:
            path = screenshot_card(src_urls[0], i)
            if path:
                pick = {'kind': 'image', 'path': path, 'src': domain(src_urls[0]), 'ready': True, 'card': True}
                shot_done = True
        if pick is None:
            key = (q, vis)
            if key not in cache:
                space = nasa_media(q) if SPACE_RE.search(q) else []
                if vis == 'person' or typ == 'person':
                    cands = wikimedia(q) + stock_photos(q) + stock_videos(q, 3)
                elif vis == 'place' or typ == 'place':
                    cands = space + wikimedia(q, 4) + stock_videos(q, 4) + wikimedia_videos(q) + stock_photos(q)
                else:
                    vids = [c for c in space if c['kind'] == 'video']
                    cands = vids + stock_videos(q, 6) + wikimedia_videos(q) + space + stock_photos(q) + wikimedia(q, 3)
                cache[key] = cands
            pick = next((c for c in cache[key] if c['url'] not in used), None)
            if pick is None and article and article not in used:
                pick = {'kind': 'image', 'url': article, 'src': 'статья'}
            if pick:
                used.add(pick['url'])
        s['visual'] = pick
        s['query'] = q
        s['vis_type'] = 'source' if (pick or {}).get('card') else vis
    # первая сцена: живые кадры > фото из самой новости > подобранное
    if article and not scenes[0]['host'] and not (scenes[0].get('visual') or {}).get('ready'):
        scenes[0]['visual'] = {'kind': 'image', 'url': article, 'src': 'статья'}
    # источник ещё не показан — ставим скрин во 2–3 сцену
    if src_urls and not shot_done and len(scenes) > 3:
        j = next((k for k in (2, 3, 1) if not scenes[k]['host'] and not (scenes[k].get('visual') or {}).get('ready')), None)
        if j is not None:
            path = screenshot_card(src_urls[0], j)
            if path:
                scenes[j]['visual'] = {'kind': 'image', 'path': path, 'src': domain(src_urls[0]), 'ready': True, 'card': True}
                scenes[j]['vis_type'] = 'source'
    # скачиваем
    progress('visuals', 52, 'Скачиваю кадры…')
    for i, s in enumerate(scenes):
        v = s.get('visual')
        if not v or v.get('ready'):
            continue
        if v['kind'] == 'video':
            raw = download(v['url'], os.path.join(WORK, f'scene{i}_raw'))
            path = norm_video(raw, os.path.join(WORK, f'scene{i}.mp4')) if raw else None
        else:
            path = download(v['url'], os.path.join(WORK, f'scene{i}.img'))
            if path and cv2.imread(path) is None:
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
    a = (wm[:, :, 3:4].astype(np.float32) / 255.0) * float(env('WM_OPACITY', '0.45'))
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
                            '-ac', '1', '-ar', str(SR), '-af', f'afade=t=in:d=0.8,afade=t=out:st={max(dur - 1.2, 0):.2f}:d=1.2,'
                            # освобождаем место под голос: убираем «бубнёж» и середину, где живёт речь
                            'highpass=f=45,equalizer=f=350:t=q:w=1.2:g=-3,equalizer=f=2500:t=q:w=1.4:g=-6,'
                            'acompressor=threshold=-20dB:ratio=2:attack=20:release=250,loudnorm=I=-20',
                            out], check=True)
            import wave
            with wave.open(out, 'rb') as w:
                return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    return None


# ---------------------------------------------------------------- звуковой дизайн (как у топовых Shorts)
def _band_noise(dur, f_from, f_to, width=0.8, seed=0, env_peak=0.7):
    """Шум, «прокатывающийся» по частотам (основа для свистов и вжухов). Синтез через спектр — быстро."""
    n = int(dur * SR)
    rng = np.random.default_rng(seed)
    win, hop = 1024, 256
    frames = max(1 + (n - win) // hop, 2)
    freqs = np.fft.rfftfreq(win, 1 / SR)
    lf = np.log2(np.maximum(freqs, 20))
    out = np.zeros(frames * hop + win, np.float32)
    w = np.hanning(win).astype(np.float32)
    for k in range(frames):
        t = k / (frames - 1)
        fc = math.exp(math.log(f_from) + (math.log(f_to) - math.log(f_from)) * t)
        mag = np.exp(-0.5 * ((lf - math.log2(fc)) / width) ** 2)
        spec = mag * np.exp(1j * rng.uniform(0, 2 * np.pi, len(freqs)))
        out[k * hop:k * hop + win] += np.fft.irfft(spec, win).astype(np.float32) * w
    out = out[:n]
    t = np.linspace(0, 1, n, dtype=np.float32)
    a = np.where(t < env_peak, (t / env_peak) ** 2, ((1 - t) / (1 - env_peak)) ** 1.5)
    out *= a
    return out / (np.abs(out).max() + 1e-9)


def sfx_swish(seed=0, dur=0.22):
    """Короткий резкий «свист» на склейку."""
    up = seed % 2 == 0
    return _band_noise(dur, 1500 if up else 6000, 7000 if up else 1800, 0.55, seed, 0.75) * 0.9


def sfx_whoosh2(dur=0.6, seed=1):
    """Плотный «вжух» с низом — вход и выход ролика."""
    hi = _band_noise(dur, 400, 5000, 0.9, seed, 0.8)
    lo = _band_noise(dur, 80, 400, 0.7, seed + 50, 0.8)
    x = hi * 0.8 + lo * 0.6
    return x / (np.abs(x).max() + 1e-9)


def sfx_hit():
    """Удар «бум» с хлопком — хук и поворот."""
    n = int(0.9 * SR)
    t = np.arange(n) / SR
    f = 70 * np.exp(-t * 6) + 42
    sub = np.sin(2 * math.pi * np.cumsum(f) / SR) * np.exp(-t * 4.5)
    crack = _band_noise(0.12, 2500, 900, 1.2, 9, 0.05)
    x = sub.astype(np.float32)
    x[:len(crack)] += crack * 0.55
    return x / (np.abs(x).max() + 1e-9)


def sfx_riser(dur=1.1, seed=4):
    """Нарастание перед поворотом."""
    n = int(dur * SR)
    t = np.arange(n) / SR
    tone = np.sin(2 * math.pi * np.cumsum(220 * 2 ** (2 * t / dur)) / SR) * (t / dur) ** 2 * 0.35
    x = _band_noise(dur, 300, 6000, 0.7, seed, 0.97) * 0.8 + tone.astype(np.float32)
    return x / (np.abs(x).max() + 1e-9)


def sfx_click():
    """Щелчок мыши — появление скрина источника."""
    n = int(0.06 * SR)
    t = np.arange(n) / SR
    x = np.random.default_rng(5).standard_normal(n) * np.exp(-t * 260)
    x += np.sin(2 * math.pi * 3200 * t) * np.exp(-t * 180) * 0.6
    x2 = np.zeros(int(0.11 * SR), np.float32)
    x2[:n] += x * 0.6
    x2[int(0.05 * SR):int(0.05 * SR) + n] += x
    return x2 / (np.abs(x2).max() + 1e-9)


def sfx_shutter():
    """Затвор фотоаппарата — фото человека."""
    a = sfx_click()
    x = np.zeros(int(0.07 * SR) + len(a), np.float32)
    x[:len(a)] += a
    x[int(0.07 * SR):int(0.07 * SR) + len(a)] += a * 0.8
    return x / (np.abs(x).max() + 1e-9)


def sfx_ding(f0=1568):
    """Звонкий «дзынь» — цифра на экране."""
    n = int(0.8 * SR)
    t = np.arange(n) / SR
    x = sum(np.sin(2 * math.pi * f0 * m * t) * np.exp(-t * d) * g
            for m, d, g in [(1, 5, 1), (2.76, 9, .35), (5.4, 14, .15)])
    x *= np.minimum(1, t / 0.002)
    return (x / np.abs(x).max()).astype(np.float32)


def sfx_pop2():
    """Мягкий «поп» — выпрыгивание плашки."""
    n = int(0.14 * SR)
    t = np.arange(n) / SR
    f = 1400 * np.exp(-t * 40) + 300
    x = np.sin(2 * math.pi * np.cumsum(f) / SR) * np.exp(-t * 30)
    return (x / np.abs(x).max()).astype(np.float32)


def sfx_boing():
    """Мультяшный «боинг» — реакция кота."""
    n = int(0.45 * SR)
    t = np.arange(n) / SR
    f = 330 + 120 * np.sin(2 * math.pi * 14 * t) * np.exp(-t * 4) + 200 * np.exp(-t * 10)
    x = np.sin(2 * math.pi * np.cumsum(f) / SR) * np.exp(-t * 6) * np.minimum(1, t / 0.004)
    return (x / np.abs(x).max()).astype(np.float32)


SFX_CACHE = {}


def load_sfx(role):
    """Готовые звуки из assets/sfx/: файлы, имя которых начинается с роли (whoosh1.mp3, whoosh_fast.wav …).
    Возвращает список (звук, позиция пика в секундах). Нет файлов — пустой список (звук просто не ставим)."""
    if role in SFX_CACHE:
        return SFX_CACHE[role]
    out = []
    d = os.path.join(ASSETS, 'sfx')
    files = sorted(f for f in (os.listdir(d) if os.path.isdir(d) else [])
                   if f.lower().startswith(role) and f.lower().endswith(('.mp3', '.wav', '.ogg', '.m4a')))
    for k, f in enumerate(files[:6]):
        try:
            raw = os.path.join(WORK, f'sfx_{role}_{k}.f32')
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', os.path.join(d, f), '-t', '4', '-ac', '1', '-ar', str(SR),
                            '-af', 'silenceremove=start_periods=1:start_threshold=-50dB,afade=t=out:st=3.6:d=0.4',
                            '-f', 'f32le', raw], check=True)
            x = np.fromfile(raw, np.float32)
            if len(x) < 200:
                continue
            x /= (np.abs(x).max() + 1e-9)
            e = np.convolve(np.abs(x), np.ones(480, np.float32) / 480, 'same')
            out.append((x, float(np.argmax(e)) / SR))
        except Exception as ex:
            log('sfx fail', f, ex)
    if not out and env('SFX_SYNTH') == '1':                       # запасной вариант — встроенные звуки
        synth = {'whoosh': [sfx_swish(k) for k in range(3)], 'impact': [sfx_hit()], 'pop': [sfx_pop2()],
                 'ding': [sfx_ding()], 'click': [sfx_click()], 'shutter': [sfx_shutter()], 'riser': [sfx_riser()],
                 'cartoon': [sfx_boing()]}.get(role, [])
        out = [(x, float(np.argmax(np.abs(x))) / SR) for x in synth]
    log(f'звуки {role}:', len(out))
    SFX_CACHE[role] = out
    return out


TWIST_RE = re.compile(r'^(но|однако|а теперь|и вот|самое (странное|интересное|главное)|представь|при этом)\b|поворот', re.I)


def duck(voice, n):
    """Огибающая голоса: музыка чуть тише под голосом, но не пропадает (как у референсов)."""
    v = np.zeros(n, np.float32)
    v[:min(len(voice), n)] = np.abs(voice[:n])
    win = int(0.05 * SR)
    e = np.convolve(v, np.ones(win, np.float32) / win, mode='same')
    e = np.convolve(e, np.ones(int(0.3 * SR), np.float32) / int(0.3 * SR), mode='same')
    talk = np.clip(e / (e.max() * 0.25 + 1e-6), 0, 1)
    return 1 - float(env('DUCK', '0.35')) * talk


def build_audio(voice_path, total, scenes):
    """Голос + музыка + звуковые акценты на каждом событии кадра."""
    vwav = os.path.join(WORK, 'voice_fx.wav')
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', voice_path, '-af', voice_fx(), '-ac', '1', '-ar', str(SR),
                    vwav], check=True)
    import wave
    with wave.open(vwav, 'rb') as w:
        voice = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    n = int((total + 0.2) * SR)
    mix = np.zeros(n, np.float32)
    mix[:min(len(voice), n)] += voice[:n]
    music = np.zeros(n, np.float32)
    fx = np.zeros(n, np.float32)
    # музыка: громче, чем раньше, и не «проваливается» под голосом
    bg_mode = env('BG', 'auto')
    if bg_mode != 'none':
        bed = load_bg_music(n / SR, MUSIC_MOOD.get('mood')) if bg_mode in ('auto', 'file') else None
        if bed is None and bg_mode != 'file':
            bed = make_bed(n / SR)
        if bed is not None:
            bed = np.pad(bed, (0, max(0, n - len(bed))))[:n]
            music += bed * duck(voice, n) * float(env('BG_LEVEL', '0.42'))
    lvl = float(env('SFX_LEVEL', '1.0'))
    if lvl <= 0:
        return vwav

    def add(sound, at, gain):
        i = int(max(at, 0) * SR)
        j = min(i + len(sound), n)
        if j > i:
            fx[i:j] += sound[:j - i] * gain * lvl

    def load_wav(path, start=0.0):
        try:
            with wave.open(path, 'rb') as w:
                x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
            return x[int(start * SR):]
        except Exception:
            return None

    counter = {}

    def put(role, at, gain, peak_at=False):
        """Ставит звук роли; peak_at=True — так, чтобы самый громкий момент пришёлся ровно на `at` (склейка)."""
        lib = load_sfx(role)
        if not lib:
            return False
        k = counter.get(role, 0)
        counter[role] = k + 1
        x, pk = lib[k % len(lib)]
        add(x, at - pk if peak_at else at, gain)
        return True

    # вход: звук перехода + удар на хук
    tin, tout = TR.get('in'), TR.get('out')
    snd = load_wav(tin.sound, tin.snd_from) if tin else None
    if snd is not None:
        add(snd, 0.0, float(env('TR_VOLUME', '0.6')))
    else:
        put('whoosh', 0.0, 0.35)
    put('impact', 0.0, 0.40)
    twist_done = False
    for k, s in enumerate(scenes):
        st = s['start']
        if k > 0:
            if not twist_done and TWIST_RE.search(s['text'].strip()):   # поворот: нарастание и удар
                for x, pk in load_sfx('riser')[:1]:
                    add(x, st - pk, 0.22)
                put('impact', st, 0.40)
                twist_done = True
            else:
                put('whoosh', st, float(env('WHOOSH_LEVEL', '0.22')), peak_at=True)   # «вжух» на каждой склейке
        vt = s.get('vis_type')
        if vt == 'source':
            put('click', st + 0.10, 0.40)
        elif vt == 'person':
            put('shutter', st + 0.02, 0.30)
        if s.get('callout'):
            put('pop', st + 0.12, 0.35)
            if re.search(r'\d', s['callout']):
                put('ding', st + 0.14, 0.18)
        if s.get('meme') and s.get('meme_snd') is not None:      # звук мема
            add(s['meme_snd'], st, float(env('MEME_LEVEL', '0.55')))
    snd = load_wav(tout.sound) if tout else None
    if snd is not None:
        add(snd, total - tout.dur, float(env('TR_VOLUME', '0.6')))
    else:
        put('whoosh', total - OUTRO_T, 0.35, peak_at=True)
    voice_only = mix.copy()
    mix += music + fx
    peak = np.abs(mix).max()
    k = 0.98 / peak if peak > 0.98 else 1.0

    def save(arr, name):
        path = os.path.join(WORK, name)
        with wave.open(path, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes((np.clip(arr * k, -1, 1) * 32767).astype(np.int16).tobytes())
        return path
    # отдельные дорожки — для своего монтажа (в том же соотношении громкости, что в ролике)
    save(voice_only, 'stem_voice.wav')
    save(music, 'stem_music.wav')
    save(fx, 'stem_sfx.wav')
    return save(mix, 'mix.wav')


# ---------------------------------------------------------------- субтитры
def ass_time(t):
    t = max(t, 0)
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = t % 60
    return f'{h}:{m:02d}:{s:05.2f}'


def make_ass(words, path, total, scenes=None):
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Word,Montserrat ExtraBold,116,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,8,3,5,40,40,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    hl = []                                                   # (начало, конец, {слова}) по сценам
    for sc in scenes or []:
        if sc.get('highlight'):
            hl.append((sc['start'] - 0.05, sc['end'] + 0.05, set(sc['highlight'])))
    lines = []
    for i, (s, e, w) in enumerate(words):
        nxt = words[i + 1][0] if i + 1 < len(words) else min(e + 0.6, total)
        end = max(nxt, s + 0.12)
        txt = w.replace('{', '').replace('}', '')
        color = r'\c&HFFE24F&' if re.search(r'\d', txt) else ''       # числа — фирменным голубым
        key = txt.lower().strip(' .,!?«»"—:;')
        if key and any(a <= s <= b and any(key == h or (len(h) > 4 and key.startswith(h[:-1])) for h in ws)
                       for a, b, ws in hl):
            color = r'\c&H0000E6FF&'                                    # главные слова — жёлтым
        lines.append(f'Dialogue: 0,{ass_time(s)},{ass_time(end)},Word,,0,0,0,,'
                     f'{{\\pos({W // 2},{SUB_Y})\\fscx118\\fscy118\\t(0,90,\\fscx100\\fscy100){color}}}{txt}')
    with open(path, 'w', encoding='utf-8') as f:
        f.write(head + '\n'.join(lines) + '\n')


# ---------------------------------------------------------------- наложения
def _ease_back(t):
    """0→1 с небольшим перелётом (эффект «выпрыгивания»)."""
    t = min(max(t, 0.0), 1.0)
    c = 1.70158
    return 1 + (c + 1) * (t - 1) ** 3 + c * (t - 1) ** 2


def overlay_rgba(dst, rgba, x, y, alpha=1.0):
    """Кладём RGBA-картинку на кадр (с обрезкой по краям)."""
    h, w = rgba.shape[:2]
    H0, W0 = dst.shape[:2]
    x0, y0, x1, y1 = max(x, 0), max(y, 0), min(x + w, W0), min(y + h, H0)
    if x1 <= x0 or y1 <= y0:
        return
    src = rgba[y0 - y:y1 - y, x0 - x:x1 - x]
    a = cv2.multiply(src[:, :, 3], np.array([alpha]), dtype=cv2.CV_8U) if alpha < 1 else src[:, :, 3]
    a3 = cv2.merge([a, a, a])
    roi = dst[y0:y1, x0:x1]
    fg = cv2.multiply(src[:, :, :3], a3, scale=1 / 255)
    bg = cv2.multiply(roi, 255 - a3, scale=1 / 255)
    dst[y0:y1, x0:x1] = cv2.add(fg, bg)


def callout_image(text):
    """Крупная плашка с цифрой/фактом: жёлтый текст, чёрная обводка, тёмная полупрозрачная подложка."""
    from PIL import Image, ImageDraw, ImageFont
    font_path = os.path.join(FONTS, 'Montserrat-ExtraBold.ttf')
    text = text.upper()
    size = 150 if len(text) <= 6 else 118 if len(text) <= 11 else 92
    font = ImageFont.truetype(font_path, size)
    pad_x, pad_y = 44, 26
    tmp = ImageDraw.Draw(Image.new('RGBA', (10, 10)))
    l, t, r, b = tmp.textbbox((0, 0), text, font=font, stroke_width=8)
    tw, th = r - l, b - t
    tw = min(tw, W - 120)
    img = Image.new('RGBA', (tw + pad_x * 2, th + pad_y * 2), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, img.width - 1, img.height - 1], radius=36, fill=(10, 14, 24, 185))
    d.text((pad_x - l, pad_y - t), text, font=font, fill=(255, 230, 0, 255), stroke_width=8, stroke_fill=(0, 0, 0, 255))
    arr = np.array(img)                                   # RGBA → BGRA для OpenCV
    return np.ascontiguousarray(arr[:, :, [2, 1, 0, 3]])


class CalloutOverlay:
    """Цифра/факт выпрыгивает в центре верхней картинки и держится до конца сцены."""
    DELAY = 0.12

    def __init__(self, text):
        self.img = callout_image(text)

    def apply(self, frame, t_local, dur):
        t = t_local - self.DELAY
        if t < 0:
            return
        k = _ease_back(t / 0.28)
        fade = 1.0 if dur - t_local > 0.12 else max(0.0, (dur - t_local) / 0.12)
        s = max(0.05, 0.4 + 0.6 * k)
        h, w = self.img.shape[:2]
        im = cv2.resize(self.img, (max(int(w * s), 2), max(int(h * s), 2)), interpolation=cv2.INTER_LINEAR)
        x = (W - im.shape[1]) // 2
        y = int(TOP_H * 0.70) - im.shape[0] // 2
        overlay_rgba(frame, im, x, y, min(1.0, t / 0.08) * fade)


class ReactionOverlay:
    """Кот с эмоцией выглядывает снизу-слева верхней картинки на ~1.3 с."""
    LIFE = 1.35

    def __init__(self, cat):
        th = int(TOP_H * 0.40)
        self.img = cv2.resize(cat, (int(cat.shape[1] * th / cat.shape[0]), th), interpolation=cv2.INTER_AREA)

    def apply(self, frame, t_local):
        if t_local > self.LIFE:
            return
        h, w = self.img.shape[:2]
        if t_local < 0.3:
            off = 1 - _ease_back(t_local / 0.3)              # выпрыгивает снизу
        elif t_local > self.LIFE - 0.25:
            off = ((t_local - (self.LIFE - 0.25)) / 0.25) ** 2  # уходит вниз
        else:
            off = 0.0
        y = TOP_H - 70 - h + int(off * (h + 70) * 1.05)
        top = frame[:TOP_H]
        overlay_rgba(top, self.img, 24, y)


class MemeOverlay:
    """Мем закрывает верхнюю картинку на ~1 с в начале сцены (видео/гиф/картинка), потом сцена идёт дальше."""

    def __init__(self, m, scene_dur):
        self.frames = []
        self.dur = 0.0
        vis = m.get('vis')
        if vis and os.path.splitext(vis)[1].lower() in ('.png', '.jpg', '.jpeg', '.webp'):
            img = cv2.imread(vis)
            if img is not None:
                self.frames = [cover(img, W, TOP_H)]
                self.dur = min(1.0, scene_dur)
        elif vis:
            tmp = norm_video(vis, os.path.join(WORK, 'meme_' + re.sub(r'\W', '', m['name'])[:20] + '.mp4'),
                             0, float(env('MEME_SEC', '1.4')))
            cap = cv2.VideoCapture(tmp) if tmp else None
            fps = (cap.get(cv2.CAP_PROP_FPS) or FPS) if cap else FPS
            while cap is not None:
                ok, fr = cap.read()
                if not ok:
                    break
                self.frames.append(cover(fr, W, TOP_H))
            if cap is not None:
                cap.release()
            self.fps = fps
            self.dur = min(len(self.frames) / max(fps, 1), scene_dur)
        self.still = len(self.frames) == 1

    def frame(self, t_local):
        if not self.frames or t_local >= self.dur:
            return None
        if self.still:
            s = 1.0 + 0.08 * t_local / max(self.dur, 0.1)
            M = cv2.getRotationMatrix2D((W / 2, TOP_H / 2), 0, s)
            return cv2.warpAffine(self.frames[0], M, (W, TOP_H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
        return self.frames[min(int(t_local * self.fps), len(self.frames) - 1)]


def meme_sound(m, dur):
    """Звук мема: отдельный mp3 или дорожка из самого видео (обрезаем по длине мема)."""
    src = m.get('snd') or m.get('vis')
    if not src or os.path.splitext(src)[1].lower() in ('.png', '.jpg', '.jpeg', '.webp', '.gif'):
        return None
    raw = os.path.join(WORK, 'meme_snd.f32')
    lim = 3.0 if m.get('snd') else dur
    r = subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', src, '-vn', '-t', f'{lim:.2f}', '-ac', '1', '-ar', str(SR),
                        '-af', f'afade=t=out:st={max(lim - 0.15, 0):.2f}:d=0.15', '-f', 'f32le', raw])
    if r.returncode != 0 or not os.path.exists(raw):
        return None
    x = np.fromfile(raw, np.float32)
    return x / (np.abs(x).max() + 1e-9) if len(x) > 100 else None


def punch_in(img, t_local):
    """Лёгкий «удар» камеры на каждой склейке: 1.07 → 1.0 за 0.18 с."""
    if t_local >= 0.18:
        return img
    k = t_local / 0.18
    s = 1.07 - 0.07 * (1 - (1 - k) ** 2)
    M = cv2.getRotationMatrix2D((W / 2, TOP_H / 2), 0, s)
    return cv2.warpAffine(img, M, (W, TOP_H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)


# ---------------------------------------------------------------- сборка
def render(scenes, words, audio, total, out_path):
    host_img = cv2.imread(os.path.join(ASSETS, 'host.jpg'))
    if host_img is None:
        raise RuntimeError('нет файла assets/host.jpg — загрузи папку assets в репозиторий')
    hh = host_img.shape[0]
    host_crop = host_img[int(hh * 0.15):int(hh * 0.80)]       # кот + стол + логотип
    studio = make_studio(host_img)
    wm = load_watermark()
    frost = Frost()
    ass = os.path.join(WORK, 'subs.ass')
    make_ass(words, ass, total, scenes)
    for s in scenes:                                          # мемы готовим до звука — нужна их длина
        if s.get('meme'):
            try:
                s['meme_obj'] = MemeOverlay(s['meme'], s['end'] - s['start'])
                s['meme_snd'] = meme_sound(s['meme'], max(s['meme_obj'].dur, 0.8))
                log('мем:', s['meme']['name'], f"{s['meme_obj'].dur:.1f} c")
            except Exception as e:
                log('meme fail', e)
                s['meme'] = None
    mix = build_audio(audio, total, scenes)

    vf = f"subtitles={ass}:fontsdir={FONTS}"
    cmd = ['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', f'{W}x{H}', '-r', str(FPS),
           '-i', '-', '-i', mix, '-vf', vf, '-af', 'alimiter=limit=0.95,loudnorm=I=-14:TP=-1.5:LRA=11', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
           '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-t', f'{total:.3f}', '-movflags', '+faststart', out_path]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    clean_path = os.path.join(WORK, 'clean.mp4')                # чистое видео без субтитров и наложений — для своего монтажа
    clean = subprocess.Popen(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', f'{W}x{H}',
                              '-r', str(FPS), '-i', '-', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '21',
                              '-pix_fmt', 'yuv420p', clean_path], stdin=subprocess.PIPE)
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
        call = react = None
        try:
            if s.get('callout'):
                call = CalloutOverlay(s['callout'])
            if s.get('react'):
                rc = load_cat(s['react'])
                react = ReactionOverlay(rc) if rc is not None else None
        except Exception as e:
            log('overlay fail', i, e)
        t0 = frame_no / FPS
        sdur = n / FPS
        base = blend_wm(src.bg.copy(), wm)
        progress('render', 55 + 38 * i / max(len(scenes), 1), f'Монтаж: сцена {i + 1} из {len(scenes)}')
        for k in range(n):
            fr = base.copy()
            top = src.frame(k)
            tl = k / FPS
            if i > 0:
                top = punch_in(top, tl)
            fr[:TOP_H] = top
            clean.stdin.write(fr.tobytes())
            mo = s.get('meme_obj')
            mf = mo.frame(tl) if mo else None
            if mf is not None:
                fr[:TOP_H] = mf
            if react:
                react.apply(fr, tl)
            if call:
                call.apply(fr, tl, sdur)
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
    clean.stdin.close()
    clean.wait()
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
    gem = {'Puck': 'бодрый, молодой', 'Fenrir': 'возбуждённый, быстрый', 'Sadachbia': 'живой, яркий',
           'Achird': 'дружелюбный', 'Zubenelgenubi': 'разговорный', 'Laomedeia': 'женский, бодрый'}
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


def srt_time(t):
    ms = int(round(max(t, 0) * 1000))
    return f'{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}'


def rgba_canvas(img, x, y):
    """Кладём BGRA-картинку на прозрачный кадр 1080×1920 — в любом редакторе встанет на место без настроек."""
    can = np.zeros((H, W, 4), np.uint8)
    h, w = img.shape[:2]
    if img.shape[2] == 3:
        img = np.dstack([img, np.full((h, w), 255, np.uint8)])
    x0, y0, x1, y1 = max(x, 0), max(y, 0), min(x + w, W), min(y + h, H)
    if x1 > x0 and y1 > y0:
        can[y0:y1, x0:x1] = img[y0 - y:y1 - y, x0 - x:x1 - x]
    return can


def subtitle_pngs(ass, words, total, folder):
    """Каждое слово титров — прозрачная PNG во весь кадр (точно как в ролике). Одним проходом ffmpeg."""
    os.makedirs(folder, exist_ok=True)
    picks = [int(round((a + 0.12) * FPS)) for a, b, w in words]
    if not picks:
        return []
    sel = '+'.join(f'eq(n\\,{n})' for n in picks)
    r = subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                        f'color=c=black@0.0:s={W}x{H}:r={FPS}:d={total + 0.5:.2f},format=rgba',
                        '-vf', f"subtitles={ass}:fontsdir={FONTS}:alpha=1,select='{sel}'",
                        '-fps_mode', 'passthrough', os.path.join(folder, '%03d.png')], capture_output=True, text=True)
    if r.returncode != 0:
        log('titry png fail', r.stderr[-300:])
        return []
    out = sorted(f for f in os.listdir(folder) if f.endswith('.png'))
    return [os.path.join(folder, f) for f in out]


def write_mlt(path, tracks, total):
    """Проект Shotcut (.mlt): открывается двойным щелчком, всё на своих дорожках."""
    from xml.sax.saxutils import escape as xe
    fr = lambda t: int(round(t * FPS))
    tot = fr(total)
    out = ['<?xml version="1.0" encoding="utf-8"?>',
           '<mlt LC_NUMERIC="C" version="7.0.0" title="Суть без Воды" producer="main_bin">',
           f'<profile description="1080x1920 {FPS}fps" width="{W}" height="{H}" progressive="1" sample_aspect_num="1" '
           f'sample_aspect_den="1" display_aspect_num="9" display_aspect_den="16" frame_rate_num="{FPS}" '
           f'frame_rate_den="1" colorspace="709"/>',
           '<playlist id="main_bin"><property name="xml_retain">1</property></playlist>',
           f'<producer id="black" in="0" out="{tot - 1}"><property name="length">{tot}</property>'
           '<property name="resource">0</property><property name="mlt_service">color</property>'
           '<property name="mlt_image_format">rgba</property></producer>',
           f'<playlist id="background"><entry producer="black" in="0" out="{tot - 1}"/></playlist>']
    pid = 0
    pl_ids = []
    for ti, (name, kind, items) in enumerate(tracks):
        body = []
        pos = 0
        for it in sorted(items, key=lambda x: x['start']):
            st, n = fr(it['start']), max(fr(it['start'] + it['dur']) - fr(it['start']), 1)
            if st < pos:
                st = pos
            if st > pos:
                body.append(f'<blank length="{st - pos}"/>')
            res = xe(it['rel'])
            pid += 1
            img = it['rel'].lower().endswith('.png')
            src_len = n if img else max(fr(it.get('src_dur', it['dur'])), n)
            out.append(f'<producer id="p{pid}" in="0" out="{src_len - 1}"><property name="length">{src_len}</property>'
                       f'<property name="resource">{res}</property>'
                       f'<property name="mlt_service">{"qimage" if img else "avformat-novalidate"}</property>'
                       f'<property name="shotcut:caption">{xe(os.path.basename(it["rel"]))}</property></producer>')
            body.append(f'<entry producer="p{pid}" in="0" out="{n - 1}"/>')
            pos = st + n
        tag = 'audio' if kind.startswith('audio') else 'video'
        out.append(f'<playlist id="pl{ti}"><property name="shotcut:{tag}">1</property>'
                   f'<property name="shotcut:name">{xe(name)}</property>' + ''.join(body) + '</playlist>')
        pl_ids.append((f'pl{ti}', kind))
    hide = {'audio': ' hide="video"', 'audio_off': ' hide="both"', 'video': ' hide="audio"', 'av': ''}
    trk = ['<track producer="background"/>'] + [f'<track producer="{i}"{hide.get(k, "")}/>' for i, k in pl_ids]
    trans = []
    for n, (i, k) in enumerate(pl_ids, start=1):
        if k != 'video':
            trans.append(f'<transition><property name="a_track">0</property><property name="b_track">{n}</property>'
                         '<property name="mlt_service">mix</property><property name="always_active">1</property>'
                         '<property name="sum">1</property></transition>')
        if k in ('video', 'av'):
            trans.append(f'<transition><property name="a_track">0</property><property name="b_track">{n}</property>'
                         '<property name="version">0.1</property><property name="mlt_service">frei0r.cairoblend</property>'
                         '<property name="always_active">1</property><property name="disable">0</property></transition>')
    out.append(f'<tractor id="tractor0" title="Shotcut" in="0" out="{tot - 1}"><property name="shotcut">1</property>'
               + ''.join(trk) + ''.join(trans) + '</tractor>')
    out.append('</mlt>')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(out))


def write_otio(root, tracks, total):
    """Тот же монтаж для Premiere Pro / DaVinci Resolve (.xml) и OpenTimelineIO (.otio)."""
    try:
        import opentimelineio as otio
    except ImportError:
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', 'opentimelineio', 'otio-fcp-adapter'], check=False)
        import opentimelineio as otio
    rt = lambda t: otio.opentime.RationalTime(round(t * FPS), FPS)
    tl = otio.schema.Timeline(name='Суть без Воды')
    tl.global_start_time = rt(0)
    expanded = []
    for name, kind, items in tracks:
        if kind == 'av':
            expanded += [(name, 'video', items), (name + ' (звук)', 'audio', items)]
        else:
            expanded.append((name, kind, items))
    for name, kind, items in expanded:
        tr = otio.schema.Track(name=name, kind=otio.schema.TrackKind.Audio if kind.startswith('audio') else otio.schema.TrackKind.Video)
        tr.enabled = kind != 'audio_off'
        pos = 0.0
        for it in sorted(items, key=lambda x: x['start']):
            st = max(it['start'], pos)
            if st - pos >= 1 / FPS:
                tr.append(otio.schema.Gap(source_range=otio.opentime.TimeRange(rt(0), rt(st - pos))))
            dur = it['dur']
            ref = otio.schema.ExternalReference(target_url=it['rel'],
                                                available_range=otio.opentime.TimeRange(rt(0), rt(max(it.get('src_dur', dur), dur))))
            tr.append(otio.schema.Clip(name=os.path.basename(it['rel']), media_reference=ref,
                                       source_range=otio.opentime.TimeRange(rt(0), rt(dur))))
            pos = st + round(dur * FPS) / FPS
        tl.tracks.append(tr)
    otio.adapters.write_to_file(tl, os.path.join(root, 'proekt.otio'))
    # для Premiere / DaVinci пути лучше полные — подставляются при распаковке не могут, поэтому оставляем
    # относительные: редактор попросит показать папку один раз
    try:
        xp = os.path.join(root, 'proekt_premiere_davinci.xml')
        otio.adapters.write_to_file(tl, xp, adapter_name='fcp_xml')
        x = open(xp, encoding='utf-8').read()                   # размер кадра 1080×1920 (вертикаль), иначе будет 16:9
        fmt = (f'<format><samplecharacteristics><rate><timebase>{FPS}</timebase><ntsc>FALSE</ntsc></rate>'
               f'<width>{W}</width><height>{H}</height><pixelaspectratio>square</pixelaspectratio>'
               '<fielddominance>none</fielddominance></samplecharacteristics></format>')
        x = x.replace('<format/>', fmt, 1)
        open(xp, 'w', encoding='utf-8').write(x)
        import xml.etree.ElementTree as ET
        tree = ET.parse(xp)
        # DaVinci/Premiere: у звуковых клипов должен быть указан канал, иначе они беззвучные
        for aud in tree.getroot().iter('audio'):
            for clip in aud.iter('clipitem'):
                if clip.find('sourcetrack') is None:
                    stx = ET.SubElement(clip, 'sourcetrack')
                    ET.SubElement(stx, 'mediatype').text = 'audio'
                    ET.SubElement(stx, 'trackindex').text = '1'
                for fmed in clip.iter('media'):
                    fa = fmed.find('audio')
                    if fa is not None and len(fa) == 0:
                        sc = ET.SubElement(fa, 'samplecharacteristics')
                        ET.SubElement(sc, 'depth').text = '16'
                        ET.SubElement(sc, 'samplerate').text = str(SR)
                        ET.SubElement(fa, 'channelcount').text = '1'
        tree.write(xp, encoding='utf-8', xml_declaration=True)
        if any(k == 'audio_off' for _, k, _ in tracks):      # звук слоёв выключен — играет готовый ролик
            tree = ET.parse(xp)
            for tr in tree.getroot().iter('track'):
                names = [n.text or '' for n in tr.iter('name')]
                if any(n.endswith('.wav') for n in names):
                    en = tr.find('enabled')
                    if en is None:
                        en = ET.Element('enabled')
                        tr.append(en)
                    en.text = 'FALSE'
            tree.write(xp, encoding='utf-8', xml_declaration=True)
    except Exception as e:
        log('fcp xml fail', e)


def make_project(scenes, words, total, meta, final=None):
    """📦 Проект для любого редактора: все дорожки уже разложены (видео, мемы, цифры, кот, титры, голос, музыка, звуки).
    Shotcut — proekt_shotcut.mlt, Premiere / DaVinci — proekt_premiere_davinci.xml. Всё в ishodniki.zip."""
    progress('upload', 93, 'Собираю проект для монтажа…')
    root = os.path.join(WORK, 'project')
    shutil.rmtree(root, ignore_errors=True)
    for d in ('1_scenes', '2_audio', '3_overlays', '4_originals', '5_titry'):
        os.makedirs(os.path.join(root, d), exist_ok=True)
    clean = os.path.join(WORK, 'clean.mp4')
    V1, V2, V3, V4, V5, A = [], [], [], [], [], []
    lines = ['Сцены по порядку (начало — конец, текст, что в кадре):', '']
    for i, s in enumerate(scenes):
        dur = s['end'] - s['start']
        name = f"{i + 1:02d}_{s['start']:05.2f}-{s['end']:05.2f}.mp4"
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-ss', f"{s['start']:.3f}", '-i', clean,
                        '-t', f"{dur:.3f}", '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23', '-an',
                        os.path.join(root, '1_scenes', name)], check=False)
        V1.append({'start': s['start'], 'dur': dur, 'rel': f'1_scenes/{name}'})
        v = s.get('visual') or {}
        extra = [x for x in (f"цифра «{s['callout']}»" if s.get('callout') else '',
                             f"кот {s['react']}" if s.get('react') else '',
                             f"мем {(s.get('meme') or {}).get('name')}" if s.get('meme') else '') if x]
        lines.append(f"{name}  {s['text']}  [{v.get('src') or ('кот' if s['host'] or s.get('emotion') else '—')}]"
                     + (f"  + {', '.join(extra)}" if extra else ''))
        if v.get('path') and os.path.exists(v['path']):
            ext = os.path.splitext(v['path'])[1] or '.jpg'
            shutil.copy(v['path'], os.path.join(root, '4_originals', f'{i + 1:02d}{ext}'))
        mo = s.get('meme_obj')
        if mo is not None and mo.dur > 0:                       # мем — отдельный клип во весь кадр
            mp = os.path.join(root, '3_overlays', f'{i + 1:02d}_mem.mp4')
            nfr = max(int(round(mo.dur * FPS)), 1)
            bgf = mo.frame(0)
            pr = subprocess.Popen(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', f'{W}x{H}',
                                   '-r', str(FPS), '-i', '-', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
                                   '-pix_fmt', 'yuv420p', mp], stdin=subprocess.PIPE)
            bottom = cv2.GaussianBlur(cover(bgf, W, H - TOP_H), (0, 0), 25) if bgf is not None else None
            for k in range(nfr):
                f = mo.frame(k / FPS)
                if f is None:
                    break
                full = np.zeros((H, W, 3), np.uint8)
                full[:TOP_H] = f
                if bottom is not None:
                    full[TOP_H:] = bottom
                pr.stdin.write(full.tobytes())
            pr.stdin.close()
            pr.wait()
            V2.append({'start': s['start'], 'dur': nfr / FPS, 'rel': f'3_overlays/{i + 1:02d}_mem.mp4'})
        if s.get('callout'):
            im = callout_image(s['callout'])
            rel = f"3_overlays/{i + 1:02d}_cifra.png"
            cv2.imwrite(os.path.join(root, rel),
                        rgba_canvas(im, (W - im.shape[1]) // 2, int(TOP_H * 0.70) - im.shape[0] // 2))
            V3.append({'start': s['start'] + 0.12, 'dur': max(dur - 0.12, 0.2), 'rel': rel})
        if s.get('react'):
            cat = load_cat(s['react'])
            if cat is not None:
                th = int(TOP_H * 0.40)
                cat = cv2.resize(cat, (int(cat.shape[1] * th / cat.shape[0]), th), interpolation=cv2.INTER_AREA)
                rel = f"3_overlays/{i + 1:02d}_kot_{s['react']}.png"
                cv2.imwrite(os.path.join(root, rel), rgba_canvas(cat, 24, TOP_H - 70 - th))
                V4.append({'start': s['start'], 'dur': min(ReactionOverlay.LIFE, dur), 'rel': rel})
    # титры: каждое слово — PNG
    pngs = subtitle_pngs(os.path.join(WORK, 'subs.ass'), words, total, os.path.join(root, '5_titry'))
    for k, (a, b, w) in enumerate(words[:len(pngs)]):
        nxt = words[k + 1][0] if k + 1 < len(words) else min(b + 0.6, total)
        V5.append({'start': a, 'dur': max(nxt - a, 0.12), 'rel': '5_titry/' + os.path.basename(pngs[k])})
    for src, dst, nm in (('stem_voice.wav', 'golos.wav', 'Голос'), ('stem_music.wav', 'muzyka.wav', 'Музыка'),
                         ('stem_sfx.wav', 'zvuki.wav', 'Звуки')):
        if os.path.exists(os.path.join(WORK, src)):
            shutil.copy(os.path.join(WORK, src), os.path.join(root, '2_audio', dst))
            A.append((nm, [{'start': 0, 'dur': total, 'rel': f'2_audio/{dst}'}]))
    with open(os.path.join(root, 'titry.srt'), 'w', encoding='utf-8') as f:
        for k, (a, b, w) in enumerate(words):
            f.write(f'{k + 1}\n{srt_time(a)} --> {srt_time(max(b, a + 0.08))}\n{w}\n\n')
    tracks = [('V1 Сцены', 'video', V1), ('V2 Мемы', 'video', V2), ('V3 Кот', 'video', V4),
              ('V4 Цифры', 'video', V3), ('V5 Титры', 'video', V5)]
    has_final = bool(final and os.path.exists(final))
    if has_final:                                             # сверху — весь готовый ролик (видео + звук)
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', final, '-c:v', 'libx264', '-preset', 'veryfast',
                        '-crf', '23', '-c:a', 'aac', '-b:a', '160k', os.path.join(root, '0_gotovyj_rolik.mp4')], check=False)
        tracks.append(('V6 Готовый ролик', 'av', [{'start': 0, 'dur': total, 'rel': '0_gotovyj_rolik.mp4'}]))
    # дорожки звука по отдельности выключены, пока сверху играет готовый ролик (иначе звук задвоится)
    tracks += [(f'A{k + 1} {nm}', 'audio_off' if has_final else 'audio', it) for k, (nm, it) in enumerate(A)]
    write_mlt(os.path.join(root, 'proekt_shotcut.mlt'), tracks, total)
    try:
        write_otio(root, tracks, total)
    except Exception as e:
        log('otio fail', e)
    with open(os.path.join(root, 'KAK_OTKRYT.txt'), 'w', encoding='utf-8') as f:
        f.write('\n'.join([
            'Это готовый проект ролика: всё уже разложено по дорожкам, как в самом ролике.',
            '',
            'СНАЧАЛА распакуй архив целиком в отдельную папку (не открывай файлы прямо из zip).',
            '',
            'Shotcut (бесплатный, лёгкий): открой proekt_shotcut.mlt.',
            'DaVinci Resolve: File → Import → Timeline → proekt_premiere_davinci.xml (если спросит файлы — укажи эту папку).',
            'Premiere Pro: File → Import → proekt_premiere_davinci.xml (если спросит файлы — Locate, укажи эту папку).',
            'CapCut проекты из других программ не открывает: там перетащи файлы вручную (сцены из 1_scenes по порядку,',
            '  звук из 2_audio с 0:00, титры — Текст → Импорт субтитров → titry.srt).',
            '',
            'Сверху лежит ГОТОВЫЙ РОЛИК целиком (V6, со звуком) — можно сразу резать и добавлять своё поверх.',
            'Под ним — тот же ролик по слоям: V1 сцены · V2 мемы · V3 кот · V4 цифры · V5 титры (каждое слово — картинка),',
            '  A1 голос · A2 музыка · A3 звуки. Звук слоёв выключен, чтобы не задваивался.',
            'Хочешь править по слоям: выключи дорожку V6 (глаз/динамик) и включи звук A1–A3.',
            'Любую сцену можно заменить: оригиналы картинок и видео — в 4_originals.',
            '', f"Название: {meta['title']}", f"Описание: {meta['description']}", f"Теги: {', '.join(meta['tags'])}",
            '', *lines]))
    zpath = os.path.join(OUT, 'ishodniki.zip')
    shutil.make_archive(zpath[:-4], 'zip', root)
    log('проект:', os.path.getsize(zpath) // 1024, 'КБ')
    return zpath


def send_project(zpath):
    """Архив проекта кладём «на полку» бота: загружаем в Telegram и сразу удаляем сообщение — файл остаётся
    на серверах Telegram по file_id. Кнопка «Экспорт монтажа» в приложении потом присылает его в чат.
    Больше 50 МБ — остаётся ссылка на GitHub → Artifacts."""
    if not zpath or not os.path.exists(zpath):
        return {}
    run = f"{env('GITHUB_SERVER_URL', 'https://github.com')}/{env('GITHUB_REPOSITORY')}/actions/runs/{env('GITHUB_RUN_ID')}"
    if os.path.getsize(zpath) < 49 * 1024 * 1024:
        r = tg('sendDocument', {'chat_id': env('TG_CHAT_ID'), 'disable_notification': 'true',
                                'caption': 'Проект для монтажа'}, {'document': zpath}) or {}
        if r.get('ok'):
            msg = r['result']
            tg('deleteMessage', {'chat_id': env('TG_CHAT_ID'), 'message_id': msg['message_id']})
            return {'project_id': (msg.get('document') or {}).get('file_id', '')}
    return {'project_url': run}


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
    pick_overlays(scenes, plan)
    m = str((ai or {}).get('mood', '')).lower()
    MUSIC_MOOD['mood'] = m if m in MOOD else None

    out_path = os.path.join(OUT, 'short.mp4')
    progress('render', 55, 'Монтирую видео…')
    render(scenes, words, audio, total, out_path)
    meta = build_meta(ai, p, scenes)
    with open(os.path.join(OUT, 'meta.json'), 'w', encoding='utf-8') as f:
        json.dump({'meta': meta, 'scenes': [{k: v for k, v in s.items() if k not in ('visual', 'meme', 'meme_obj', 'meme_snd')}
                                            | {'visual': (s.get('visual') or {}).get('url'),
                                               'meme': (s.get('meme') or {}).get('name')} for s in scenes]},
                  f, ensure_ascii=False, indent=1, default=str)
    log('готово:', out_path, os.path.getsize(out_path) // 1024, 'КБ')
    try:
        project = make_project(scenes, words, total, meta, out_path)
    except Exception as e:
        log('project fail', e)
        project = None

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
        shelf = send_project(project)
    else:
        shelf = {}
    progress('done', 100, 'Готово — видео в Telegram',
             {'title': meta['title'], 'description': meta['description'], 'tags': ', '.join(meta['tags'])},
             {'clips_t': CLIP_UPDATE.get('date', 0), **shelf})


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        traceback.print_exc()
        run = f"{env('GITHUB_SERVER_URL', 'https://github.com')}/{env('GITHUB_REPOSITORY')}/actions/runs/{env('GITHUB_RUN_ID')}"
        tg_text(f"❌ Shorts не собрался: {esc(e)}\n<a href=\"{run}\">Подробнее</a>")
        progress('error', 100, str(e)[:180])
        sys.exit(1)
