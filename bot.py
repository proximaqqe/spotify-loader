import asyncio
import hashlib
import json
from importlib.metadata import version, PackageNotFoundError
from urllib.parse import quote, urlsplit
import unicodedata
import httpx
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
        'Не все записи доступны для скачивания. /free Исполнитель | Название — открытый архив. /diag — диагностика. /audius Исполнитель | Название — поиск в Audius.')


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


def normalized(value):
    return ' '.join(unicodedata.normalize('NFKC', str(value)).casefold().split())


def matching(value, expected):
    return any(normalized(x) == normalized(expected)
               for x in (value if isinstance(value, list) else [value]))


def open_license(value):
    if not isinstance(value, str):
        return False
    parsed = urlsplit(value)
    return (parsed.scheme in ('http', 'https') and parsed.hostname == 'creativecommons.org'
            and bool(re.fullmatch(r'/(?:licenses/(?:by|by-sa|by-nc|by-nc-sa|by-nd|by-nc-nd)/[1-4]\.0(?:/[a-z-]+)?|publicdomain/(?:zero|mark)/1\.0)/?', parsed.path)))


async def archive_find(artist, title, folder):
    # Only exact metadata matches, explicit open license, one public MP3.
    def literal(value):
        return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"') + '"'
    query = f'mediatype:audio AND creator:{literal(artist)} AND title:{literal(title)}'
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
        response = await client.get('https://archive.org/advancedsearch.php', params=[
            ('q', query), ('fl[]', 'identifier'), ('rows', '10'), ('output', 'json')])
        response.raise_for_status()
        for item in response.json().get('response', {}).get('docs', []):
            ident = item.get('identifier', '')
            if not re.fullmatch(r'[A-Za-z0-9._-]{1,160}', ident):
                continue
            response = await client.get('https://archive.org/metadata/' + quote(ident, safe=''))
            if response.status_code != 200:
                continue
            data = response.json()
            meta = data.get('metadata', {})
            license_url = meta.get('licenseurl')
            if (not matching(meta.get('creator'), artist) or not matching(meta.get('title'), title)
                    or not open_license(license_url)
                    or str(meta.get('access-restricted-item', '')).lower() == 'true'
                    or data.get('is_dark')):
                continue
            files = [f for f in data.get('files', []) if str(f.get('name', '')).lower().endswith('.mp3')
                     and str(f.get('private', '')).lower() != 'true'
                     and str(f.get('size', '')).isdigit() and 0 < int(f['size']) <= MAX_BYTES]
            # Multiple MP3s may be separate tracks on an album. Don't guess.
            if len(files) != 1:
                continue
            source = 'https://archive.org/details/' + quote(ident, safe='')
            url = 'https://archive.org/download/' + quote(ident, safe='') + '/' + quote(files[0]['name'], safe='')
            path = folder / 'archive.mp3'
            for _ in range(5):
                host = urlsplit(url).hostname or ''
                if urlsplit(url).scheme != 'https' or not (host == 'archive.org' or host.endswith('.archive.org')):
                    break
                async with client.stream('GET', url) as audio:
                    if audio.is_redirect:
                        url = str(audio.next_request.url)
                        continue
                    audio.raise_for_status()
                    if 'text/html' in audio.headers.get('content-type', '').lower():
                        break
                    total = 0
                    with path.open('wb') as out:
                        async for chunk in audio.aiter_bytes():
                            total += len(chunk)
                            if total > MAX_BYTES:
                                raise DownloadError('FILE_TOO_LARGE')
                            out.write(chunk)
                    if total and await valid_mp3(path):
                        return path, source, license_url
                    break
    return None


async def valid_mp3(path):
    proc = await asyncio.create_subprocess_exec(
        'ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_entries',
        'stream=codec_name', '-of', 'default=nw=1:nk=1', str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=12)
        return proc.returncode == 0 and out.strip() == b'mp3'
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def spotify_metadata(url, folder):
    path = folder / 'metadata.spotdl'
    env = {k: v for k, v in os.environ.items() if k not in {'BOT_TOKEN', 'WEBHOOK_SECRET', 'OWNER_ID'}}
    proc = await asyncio.create_subprocess_exec(
        'spotdl', 'save', url, '--save-file', str(path), '--headless',
        cwd=folder, env=env, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
    try:
        await asyncio.wait_for(proc.wait(), timeout=35)
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
    if proc.returncode or not path.is_file() or path.stat().st_size > 1_000_000:
        return None
    data = json.loads(path.read_text(encoding='utf-8'))
    if isinstance(data, dict):
        data = data.get('songs', [])
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        return None
    song = data[0]
    artist, title = song.get('artist'), song.get('name')
    if not artist and isinstance(song.get('artists'), list) and song['artists']:
        artist = song['artists'][0]
    if isinstance(artist, str) and isinstance(title, str) and 0 < len(artist) <= 150 and 0 < len(title) <= 150:
        return artist, title
    return None


async def send_archive(msg, artist, title, folder):
    match = await asyncio.wait_for(archive_find(artist, title, folder), timeout=55)
    if not match:
        return False
    path, source, license_url = match
    with path.open('rb') as audio:
        await msg.reply_audio(audio=audio, filename='track.mp3', performer=artist, title=title,
                              caption=f'Источник: {source}\nЛицензия: {license_url}',
                              write_timeout=120, read_timeout=120)
    log.info('Licensed archive MP3 delivered')
    return True


async def free_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    msg = update.message
    parts = ' '.join(context.args).split('|', 1)
    if len(parts) != 2 or not all(0 < len(x.strip()) <= 150 for x in parts):
        await msg.reply_text('Формат: /free Исполнитель | Название')
        return
    if busy.locked():
        await msg.reply_text('Уже выполняется обработка.')
        return
    async with busy:
        try:
            with tempfile.TemporaryDirectory(prefix='free-') as tmp:
                if not await send_archive(msg, parts[0].strip(), parts[1].strip(), Path(tmp)):
                    await msg.reply_text('В открытом архиве не найден точный одиночный MP3 с указанной лицензией.')
        except Exception as exc:
            log.warning('Archive search failed: %s', type(exc).__name__)
            await msg.reply_text('Открытый архив временно недоступен или файл не прошёл проверку.')


async def diag_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    lines = []
    for package in ('spotdl', 'yt-dlp', 'python-telegram-bot'):
        try:
            lines.append(f'{package}: {version(package)}')
        except PackageNotFoundError:
            lines.append(f'{package}: не установлен')
    endpoints = {'Spotify': 'https://open.spotify.com/', 'YouTube Music': 'https://music.youtube.com/',
                 'SoundCloud': 'https://soundcloud.com/', 'Bandcamp': 'https://bandcamp.com/',
                 'Internet Archive': 'https://archive.org/', 'Audius API': 'https://api.audius.co/v1/tracks/search?query=test&limit=1&app_name=SpotifyLoader'}
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
        async def probe(label, url):
            try:
                async with client.stream('GET', url) as result:
                    return f'{label}: HTTP {result.status_code}'
            except httpx.HTTPError as exc:
                return f'{label}: {type(exc).__name__}'
        lines.extend(await asyncio.gather(*(probe(k, v) for k, v in endpoints.items())))
    await update.message.reply_text('\n'.join(lines) + '\nHTTP-ответ главной страницы не гарантирует скачивание трека.')


def audius_matches(tracks, artist, title):
    matches = []
    for track in tracks:
        if not isinstance(track, dict):
            continue
        user = track.get('user') or {}
        if not isinstance(user, dict):
            continue
        if not matching(track.get('title'), title) or not any(
                matching(user.get(key), artist) for key in ('name', 'handle')):
            continue
        permalink = track.get('permalink')
        if not isinstance(permalink, str) or not re.fullmatch(r'/[A-Za-z0-9._~%\-]+/[A-Za-z0-9._~%\-]+', permalink):
            continue
        downloadable = (track.get('downloadable') is True or track.get('is_downloadable') is True)
        gated = bool(track.get('download_conditions') or track.get('is_download_gated')
                     or track.get('is_stream_gated') or track.get('stream_conditions')
                     or track.get('is_purchaseable') or track.get('is_purchasable'))
        matches.append((f'https://audius.co{permalink}', downloadable, gated))
    return list(dict.fromkeys(matches))


async def audius_search(artist, title):
    async with httpx.AsyncClient(timeout=12, follow_redirects=False, trust_env=False) as client:
        response = await client.get('https://api.audius.co/v1/tracks/search',
                                    params={'query': f'{artist} {title}', 'limit': 30,
                                            'app_name': 'SpotifyLoader'})
        response.raise_for_status()
        data = response.json().get('data')
        if not isinstance(data, list):
            raise ValueError('Unexpected Audius response')
        return audius_matches(data, artist, title)


async def show_audius(msg, artist, title):
    results = await asyncio.wait_for(audius_search(artist, title), timeout=18)
    log.info('Audius search: exact_matches=%s', len(results))
    if not results:
        await msg.reply_text('Audius: точное совпадение исполнителя и названия не найдено.')
        return False
    lines = ['Audius: найдены совпадения.']
    for url, downloadable, gated in results[:5]:
        if downloadable and not gated:
            status = 'API отмечает скачивание как доступное. Проверь условия на странице трека.'
        elif gated:
            status = 'Есть условия доступа; скачивание не автоматизировано.'
        else:
            status = 'Разрешение скачивания не подтверждено.'
        lines.append(f'{status}\n{url}')
    await msg.reply_text('\n\n'.join(lines), disable_web_page_preview=True)
    return True


async def audius_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    msg = update.message
    parts = ' '.join(context.args).split('|', 1)
    if len(parts) != 2 or not all(0 < len(x.strip()) <= 150 for x in parts):
        await msg.reply_text('Формат: /audius Исполнитель | Название')
        return
    if busy.locked():
        await msg.reply_text('Уже выполняется обработка.')
        return
    async with busy:
        try:
            await show_audius(msg, parts[0].strip(), parts[1].strip())
        except Exception as exc:
            log.warning('Audius search failed: %s', type(exc).__name__)
            await msg.reply_text('Audius: не удалось выполнить запрос к каталогу.')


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
                folder = Path(tmp)
                try:
                    path = await download(url, folder)
                except DownloadError as original:
                    meta = None
                    try:
                        meta = await spotify_metadata(url, folder)
                    except Exception as exc:
                        log.warning('Spotify metadata fallback failed: %s', type(exc).__name__)
                    if meta:
                        try:
                            if await send_archive(msg, *meta, folder):
                                return
                            log.info('Open archive fallback: no exact licensed MP3')
                        except Exception as exc:
                            log.warning('Open archive fallback failed: %s', type(exc).__name__)
                        try:
                            if await show_audius(msg, *meta):
                                return
                        except Exception as exc:
                            log.warning('Audius fallback failed: %s', type(exc).__name__)
                    else:
                        await msg.reply_text('Не удалось получить название и исполнителя. Для поиска в Audius используй /audius Исполнитель | Название.')
                    raise original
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
    app.add_handler(CommandHandler('free', free_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler('diag', diag_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler('audius', audius_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(on_error)
    app.run_webhook(listen='0.0.0.0', port=port, url_path='telegram',
                    webhook_url=f'{base_url}/telegram', secret_token=secret,
                    allowed_updates=['message'], bootstrap_retries=3)


if __name__ == '__main__':
    main()
