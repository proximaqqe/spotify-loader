import asyncio
import hashlib
import logging
import os
import re
import secrets
import signal
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatType
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
for logger in ('httpx', 'httpcore'):
    logging.getLogger(logger).setLevel(logging.WARNING)
log = logging.getLogger('track-loader')
OWNER_ID = int(os.getenv('OWNER_ID', '0') or '0')
MAX_BYTES = 49_000_000
VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{11}')
busy = asyncio.Lock()


def video_id(text):
    try:
        u = urlsplit(text.strip())
        if u.scheme != 'https' or u.username or u.password or u.port is not None:
            return None
        host = u.hostname
        if host == 'youtu.be':
            candidate = u.path.removeprefix('/')
        elif host in ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com'):
            if u.path == '/watch':
                values = parse_qs(u.query).get('v', [])
                candidate = values[0] if len(values) == 1 else ''
            elif u.path.startswith(('/shorts/', '/live/')):
                candidate = u.path.split('/')[-1]
            else:
                return None
        else:
            return None
        return candidate if VIDEO_ID.fullmatch(candidate) else None
    except (ValueError, AttributeError):
        return None


def is_owner(update):
    return bool(OWNER_ID and update.effective_user and update.effective_user.id == OWNER_ID
                and update.effective_chat and update.effective_chat.type == ChatType.PRIVATE)


class DownloadError(RuntimeError):
    pass


def classify(output):
    text = output.lower()
    if any(x in text for x in ('sign in', 'not a bot', 'http error 403', 'forbidden', 'login required')):
        return 'ACCESS_DENIED'
    if any(x in text for x in ('429', 'too many requests')):
        return 'RATE_LIMIT'
    if any(x in text for x in ('unavailable', 'private video', 'age-restricted', 'members-only')):
        return 'VIDEO_UNAVAILABLE'
    if any(x in text for x in ('ffmpeg not found', 'postprocessing:', 'ffprobe not found')):
        return 'CONVERSION_FAILED'
    if any(x in text for x in ('duration', 'larger than max', 'max-filesize')):
        return 'SIZE_OR_DURATION_LIMIT'
    if any(x in text for x in ('timed out', 'network is unreachable', 'connection refused')):
        return 'NETWORK'
    return 'DOWNLOAD_FAILED'


async def download(ident, folder):
    if not VIDEO_ID.fullmatch(ident):
        raise DownloadError('INVALID_URL')
    diagnostic_path = folder / 'download.log'
    # Do not expose Telegram credentials or other application secrets to subprocesses.
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'TZ', 'SSL_CERT_FILE', 'SSL_CERT_DIR') if k in os.environ}
    with diagnostic_path.open('wb') as diagnostic:
        proc = await asyncio.create_subprocess_exec(
            'yt-dlp', '--ignore-config', '--no-playlist', '--no-progress',
            '--no-cache-dir', '--socket-timeout', '15', '--retries', '1',
            '--fragment-retries', '1', '--max-filesize', '45M',
            '--match-filter', 'duration <= 1800 & !is_live',
            '-f', 'bestaudio', '-x', '--audio-format', 'mp3', '--audio-quality', '128K',
            '--embed-metadata', '-o', str(folder / '%(title).100B [%(id)s].%(ext)s'),
            '--', f'https://www.youtube.com/watch?v={ident}',
            cwd=folder, env=env, stdout=diagnostic, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True)
        try:
            await asyncio.wait_for(proc.wait(), timeout=180)
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await proc.wait()
    files = list(folder.glob('*.mp3'))
    if proc.returncode or len(files) != 1 or not files[0].stat().st_size:
        with diagnostic_path.open('rb') as diagnostic:
            diagnostic.seek(max(0, diagnostic_path.stat().st_size - 64000))
            category = classify(diagnostic.read().decode('utf-8', 'replace'))
        log.warning('YouTube download category=%s exit=%s mp3_count=%s', category, proc.returncode, len(files))
        raise DownloadError(category)
    if files[0].stat().st_size > MAX_BYTES:
        raise DownloadError('SIZE_OR_DURATION_LIMIT')
    return files[0]


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.type != ChatType.PRIVATE:
        return
    if not OWNER_ID:
        await update.message.reply_text(f'Твой Telegram ID: {update.effective_user.id}. Установи OWNER_ID в Render.')
    elif not is_owner(update):
        await update.message.reply_text('Бот доступен только владельцу.')
    else:
        await update.message.reply_text('🎵 Track Loader\nПришли прямую ссылку YouTube или YouTube Shorts. '
            'Бот подготовит MP3 для видео, которые ты вправе скачивать. До 30 минут и 49 МБ.')


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await start(update, context)
        return
    msg = update.message
    ident = video_id(msg.text or '')
    if not ident:
        await msg.reply_text('Пришли прямую HTTPS-ссылку на одно видео YouTube.')
        return
    if busy.locked():
        await msg.reply_text('Уже обрабатываю видео. Попробуй позже.')
        return
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton('Скачать MP3 — есть разрешение', callback_data=f'get:{ident}')],
                                     [InlineKeyboardButton('Отмена', callback_data='cancel')]])
    await msg.reply_text('Подтверди, что это твоё видео или его скачивание разрешено правообладателем и площадкой.',
                         reply_markup=keyboard)


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_owner(update):
        await query.answer()
        return
    if query.data == 'cancel':
        await query.answer()
        await query.edit_message_text('Отменено.')
        return
    ident = (query.data or '').removeprefix('get:')
    if not VIDEO_ID.fullmatch(ident):
        await query.answer()
        return
    if busy.locked():
        await query.answer('Уже обрабатываю видео.', show_alert=True)
        return
    async with busy:
        await query.answer()
        await query.edit_message_text('🎵 Получаю аудио и преобразую в MP3…')
        msg = query.message
        try:
            with tempfile.TemporaryDirectory(prefix='track-') as tmp:
                path = await download(ident, Path(tmp))
                with path.open('rb') as audio:
                    await msg.reply_audio(audio=audio, filename=path.name, write_timeout=120,
                                          read_timeout=120, connect_timeout=30)
                log.info('MP3 delivered')
        except DownloadError as exc:
            await msg.reply_text(f'Не удалось получить MP3. Код: {exc}.')
        except asyncio.TimeoutError:
            await msg.reply_text('Истекло время обработки.')
        except Exception as exc:
            log.warning('Track processing failed: %s', type(exc).__name__)
            await msg.reply_text('Не удалось обработать или отправить файл.')


async def on_error(update, context):
    log.error('Telegram handler error: %s', type(context.error).__name__)


def main():
    token = os.environ['BOT_TOKEN']
    base_url = os.environ['RENDER_EXTERNAL_URL'].rstrip('/')
    configured = os.getenv('WEBHOOK_SECRET')
    secret = hashlib.sha256(configured.encode()).hexdigest() if configured else secrets.token_urlsafe(32)
    app = Application.builder().token(token).concurrent_updates(4).build()
    app.add_handler(CommandHandler('start', start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler('help', start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(confirm, pattern=r'^(?:get:[A-Za-z0-9_-]{11}|cancel)$'))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(on_error)
    app.run_webhook(listen='0.0.0.0', port=int(os.getenv('PORT','10000')), url_path='telegram',
                    webhook_url=f'{base_url}/telegram', secret_token=secret,
                    allowed_updates=['message', 'callback_query'], bootstrap_retries=3)


if __name__ == '__main__':
    main()
