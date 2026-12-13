# Суть без Воды — автосборка Shorts

Приложение Newsroom отправляет сценарий сюда, GitHub собирает вертикальный ролик
(озвучка, картинки по сценам, субтитры по одному слову, ведущий-кот, водяной знак)
и присылает готовый MP4 с названием, описанием и тегами в Telegram-бот.

## Секреты (Settings → Secrets and variables → Actions)
- `TG_TOKEN` — токен бота от @BotFather
- `TG_CHAT_ID` — твой chat id (его показывает Apps Script, функция `showChatId`)
- `PEXELS_KEY` — бесплатный ключ https://www.pexels.com/api/
- `GEMINI_KEY` — бесплатный ключ https://aistudio.google.com/apikey

## Файлы
- `render.py` — вся сборка
- `assets/host.jpg` — ведущий, `assets/watermark.png` — водяной знак (можно заменить своими)
- `fonts/` — шрифт Montserrat (лицензия OFL)

Ручной запуск для проверки: Actions → «Собрать Shorts» → Run workflow → вставь текст.
