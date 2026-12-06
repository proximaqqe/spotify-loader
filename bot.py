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


class DownloadError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def classify_download_error(output: str) -> str:
    text = output.lower()
    if any(x in text for x in ('unrecognized arguments', 'invalid choice', 'no such option')):
        return 'CLI_ARGUMENTS'
    if any(x in text for x in ('429', 'too many requests', 'rate limit')):
        return 'RATE_LIMIT'
    if any(x in text for x in ('sign in to confirm', 'not a bot', 'http error 403', 'forbidden')):
        return 'SOURCE_ACCESS_DENIED'
    if any(x in text for x in ('invalid_client', 'invalid client', 'invalid_grant', 'spotifyexception', '401 client error', 'unauthorized')):
        return 'METADATA_AUTH_OR_API'
    if any(x in text for x in ('no matches', 'no results', 'no song matches', 'could not find', 'no matching')):
        return 'NO_MATCH'
    if any(x in text for x in ('ffmpeg not found', 'ffmpeg is not installed', 'ffprobe not found', 'postprocessing:')):
        return 'AUDIO_PROCESSING'
    if any(x in text for x in ('connectionerror', 'connection refused', 'network is unreachable', 'timed out', 'timeout')):
        return 'NETWORK'
    if any(x in text for x in ('permissionerror', 'permission denied', 'no space left')):
        return 'FILESYSTEM'
    if any(x in text for x in ('deno not found', 'no supported javascript runtime', 'javascript runtime could not be found')):
        return 'JS_RUNTIME'
    if 'audioprovidererror' in text or 'yt-dlp download error' in text:
        return 'AUDIO_PROVIDER'
    return 'UNKNOWN'


async def download(url: str, folder: Path) -> Path:
    env = {k: v for k, v in os.environ.items() if k not in {'BOT_TOKEN', 'WEBHOOK_SECRET', 'OWNER_ID'}}
    # Keep subprocess output only in the temporary directory. Never log raw output:
    # third-party tools can print credentials or URLs with sensitive parameters.
    diagnostic_path = folder / 'download.log'
    with diagnostic_path.open('wb') as diagnostic:
        proc = await asyncio.create_subprocess_exec(
            'spotdl', 'download', url, '--format', 'mp3', '--bitrate', '128k',
            '--output', str(folder / '{artists} - {title}.{output-ext}'),
            '--headless', '--threads', '1',
            '--audio', 'youtube-music', 'youtube', 'soundcloud', 'bandcamp',
            cwd=folder, env=env, stdout=diagnostic,
            stderr=asyncio.subprocess.STDOUT, start_new_session=True,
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
    files = sorted(folder.rglob('*.mp3'))
    if proc.returncode != 0 or len(files) != 1 or not files[0].stat().st_size:
        with diagnostic_path.open('rb') as diagnostic:
            diagnostic.seek(max(0, diagnostic_path.stat().st_size - 128_000))
            output = diagnostic.read().decode('utf-8', errors='replace')
        category = classify_download_error(output)
        exception_names = sorted(set(re.findall(r'\b[A-Za-z][A-Za-z0-9]*(?:Error|Exception)\b', output)))[:8]
        log.warning('spotDL diagnostics: category=%s exit=%s mp3_count=%s errors=%s',
                    category, proc.returncode, len(files), ','.join(exception_names) or '-')
        raise DownloadError(category)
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
        except DownloadError as exc:
            if exc.code == 'AUDIO_PROVIDER':
                await msg.reply_text('Источник не предоставил аудиофайл. Код: AUDIO_PROVIDER. '
                    'Попробуй другую запись, доступную для разрешённого скачивания. /test — проверка MP3 и Telegram.')
            else:
                await msg.reply_text(f'Не удалось получить MP3. Код диагностики: {exc.code}.')
        except asyncio.TimeoutError:
            log.warning('Download timed out')
            await msg.reply_text('⌛ Истекло время обработки. Попробуй другой трек.')
        except Exception as exc:
            log.warning('Track processing failed: %s', type(exc).__name__)
            await msg.reply_text('Не удалось получить или отправить MP3. '
                'Запись может быть недоступна, либо источник блокирует запросы сервера.')


async def test_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await start(update, context)
        return
    msg = update.message
    if busy.locked():
        await msg.reply_text('Уже выполняется обработка. Попробуй позже.')
        return
    async with busy:
        try:
            with tempfile.TemporaryDirectory(prefix='music-test-') as tmp:
                path = Path(tmp) / 'test.mp3'
                proc = await asyncio.create_subprocess_exec(
                    'ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi',
                    '-i', 'sine=frequency=440:duration=2', '-c:a', 'libmp3lame',
                    '-b:a', '128k', str(path),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=20)
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                if proc.returncode or not path.is_file() or not path.stat().st_size:
                    raise RuntimeError('Test MP3 generation failed')
                with path.open('rb') as audio:
                    await msg.reply_audio(audio=audio, filename='test.mp3', title='Тест MP3 (440 Гц)',
                                          write_timeout=30, read_timeout=30)
                await msg.reply_text('✅ FFmpeg и отправка MP3 через Telegram работают. Музыкальные источники этим тестом не проверяются.')
                log.info('Local MP3 smoke test passed')
        except Exception as exc:
            log.warning('Local MP3 smoke test failed: %s', type(exc).__name__)
            await msg.reply_text('Тест MP3 не пройден. Проверь логи сервера.')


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
    app.add_handler(CommandHandler('test', test_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(on_error)
    app.run_webhook(listen='0.0.0.0', port=port, url_path='telegram',
                    webhook_url=f'{base_url}/telegram', secret_token=secret,
                    allowed_updates=['message'], bootstrap_retries=3)


if __name__ == '__main__':
    main()
