import asyncio
import hashlib
import logging
import os
import re
import secrets
import signal
import tempfile
from pathlib import Path

from telegram import Update
from telegram.constants import ChatAction, ChatType
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)
log = logging.getLogger('music-bot')
TRACK = re.compile(r'https://open\.spotify\.com/(?:intl-[a-zA-Z-]+/)?track/([A-Za-z0-9]{22})(?:[/?#]|\s|$)')
OWNER_ID = int(os.getenv('OWNER_ID', '0') or '0')
MAX_BYTES = 49_000_000
busy = asyncio.Lock()


def track_url(text: str) -> str | None:
    match = TRACK.search(text)
    return f'https://open.spotify.com/track/{match[1]}' if match else None


def is_owner(update: Update) -> bool:
    return bool(OWNER_ID and update.effective_user and update.effective_user.id == OWNER_ID
                and update.effective_chat and update.effective_chat.type == ChatType.PRIVATE)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.type != ChatType.PRIVATE:
        return
    if not OWNER_ID:
        await update.message.reply_text(
            f'Бот запущен! Твой Telegram ID: {update.effective_user.id}\n'
            'В Render добавь переменную OWNER_ID с этим числом. До этого скачивание отключено.')
    elif is_owner(update):
        await update.message.reply_text('🎵 Пришли ссылку на отдельный трек Spotify. '
            'Используй только записи, которые тебе разрешено скачивать. /help — справка.')
    else:
        await update.message.reply_text('🔒 Бот предназначен для владельца.')


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await start(update, context)
        return
    await update.message.reply_text('Пришли ссылку вида https://open.spotify.com/track/...\n'
        'Поддерживаются отдельные треки, один за раз. Файлы до 49 МБ. '
        'Spotify используется для метаданных, аудио ищется отдельно. '
        'Не все записи доступны для скачивания.')


async def download(url: str, folder: Path) -> Path:
    env = {k: v for k, v in os.environ.items() if k not in {'BOT_TOKEN', 'WEBHOOK_SECRET', 'OWNER_ID'}}
    proc = await asyncio.create_subprocess_exec(
        'spotdl', 'download', url, '--format', 'mp3', '--bitrate', '128k',
        '--output', str(folder / '{artists} - {title}.{output-ext}'),
        '--headless', '--threads', '1',
        cwd=folder, env=env, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
    )
    try:
        await asyncio.wait_for(proc.wait(), timeout=240)
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f'spotDL exit status {proc.returncode}')
    files = sorted(folder.rglob('*.mp3'))
    if len(files) != 1 or not files[0].stat().st_size:
        raise RuntimeError('Expected exactly one nonempty MP3')
    return files[0]


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not is_owner(update):
        await start(update, context)
        return
    url = track_url(msg.text or '')
    if not url:
        await msg.reply_text('Нужна ссылка на один трек Spotify: open.spotify.com/track/...')
        return
    if busy.locked():
        await msg.reply_text('Уже обрабатываю другой трек. Попробуй после его завершения.')
        return
    async with busy:
        await msg.reply_text('🔎 Ищу аудиозапись…')
        try:
            with tempfile.TemporaryDirectory(prefix='music-') as tmp:
                path = await download(url, Path(tmp))
                if path.stat().st_size > MAX_BYTES:
                    await msg.reply_text('Файл слишком большой для отправки через Telegram.')
                    return
                await context.bot.send_chat_action(msg.chat_id, ChatAction.UPLOAD_DOCUMENT)
                with path.open('rb') as audio:
                    await msg.reply_audio(audio=audio, filename=path.name, write_timeout=120,
                                          read_timeout=120, connect_timeout=30)
        except asyncio.TimeoutError:
            log.warning('Download timed out')
            await msg.reply_text('⌛ Истекло время обработки. Попробуй другой трек.')
        except Exception as exc:
            log.warning('Track processing failed: %s', type(exc).__name__)
            await msg.reply_text('Не удалось получить или отправить MP3. '
                'Запись может быть недоступна, либо источник блокирует запросы сервера.')


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error('Telegram handler error: %s', type(context.error).__name__)


def main():
    token = os.environ['BOT_TOKEN']
    base_url = os.environ['RENDER_EXTERNAL_URL'].rstrip('/')
    configured_secret = os.getenv('WEBHOOK_SECRET')
    secret = hashlib.sha256(configured_secret.encode()).hexdigest() if configured_secret else secrets.token_urlsafe(32)
    port = int(os.getenv('PORT', '10000'))
    app = Application.builder().token(token).concurrent_updates(4).build()
    app.add_handler(CommandHandler('start', start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler('help', help_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(on_error)
    app.run_webhook(listen='0.0.0.0', port=port, url_path='telegram',
                    webhook_url=f'{base_url}/telegram', secret_token=secret,
                    allowed_updates=['message'], bootstrap_retries=3)


if __name__ == '__main__':
    main()
