"""Public Telegram gift-market alerts into five forum topics. No seller profiling."""
import argparse
import asyncio
import html
import logging
import os
import re
import sqlite3
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

CHAT_ID = -1006051447834
ROUTES = (
    (Decimal('10'), 'SWOP_LOW_TOKEN', 3, '0–10'),
    (Decimal('20'), 'SWOP_MEDIUM_TOKEN', 2, '10–20'),
    (Decimal('50'), 'SWOP_PREMIUM_TOKEN', 8, '20–50'),
    (Decimal('100'), 'SWOP_ELITE_TOKEN', 9, '50–100'),
    (None, 'SWOP_EXCLUSIVE_TOKEN', 10, '100+'),
)
NEWS_URL = 'https://t.me/swopkod'
LOG = logging.getLogger('swop')


def route(price):
    try:
        value = Decimal(str(price))
        if not value.is_finite() or value < 0:
            return None
    except (InvalidOperation, ValueError, TypeError):
        return None
    return next(row for row in ROUTES if row[0] is None or value < row[0])


def prices(gift):
    stars = gram = None
    for amount in getattr(gift, 'resell_amount', None) or []:
        kind = type(amount).__name__
        if kind == 'StarsTonAmount':
            gram = Decimal(amount.amount) / Decimal(10**9)
        elif kind == 'StarsAmount':
            stars = amount.amount
    return stars, gram


def format_gram(value):
    return format(value, 'f').rstrip('0').rstrip('.') if '.' in format(value, 'f') else format(value, 'f')


def market_card(gift, tz):
    slug = str(getattr(gift, 'slug', '') or '')
    if not re.fullmatch(r'[A-Za-z0-9_-]+', slug):
        return None
    stars, gram = prices(gift)
    if gram is None or route(gram) is None:
        return None
    model = backdrop = pattern = '—'
    rarity = ''
    for attr in getattr(gift, 'attributes', None) or []:
        kind = type(attr).__name__
        if kind == 'StarGiftAttributeModel':
            model = str(getattr(attr, 'name', '—'))
            obj = getattr(attr, 'rarity', None)
            permille = getattr(obj, 'permille', getattr(attr, 'rarity_permille', None))
            if permille is not None:
                rarity = f' ({Decimal(permille) / 10:g}%)'
        elif kind == 'StarGiftAttributeBackdrop':
            backdrop = str(getattr(attr, 'name', '—'))
        elif kind == 'StarGiftAttributePattern':
            pattern = str(getattr(attr, 'name', '—'))
    esc = html.escape
    url = f'https://t.me/nft/{slug}'
    title = esc(str(getattr(gift, 'title', 'Подарок') or 'Подарок'))
    num = esc(str(getattr(gift, 'num', '—')))
    cost = (f'{stars} ★ · ' if stars is not None else '') + f'{format_gram(gram)} GRAM'
    text = (
        '🎉 <b>Новый листинг</b>\n\n'
        f'🎁 <a href="{url}">{title} #{num}</a>\n'
        f'💰 <b>{cost}</b>\n\n'
        f'🧩 Модель: {esc(model + rarity)}\n'
        f'🎨 Фон: {esc(backdrop)} · Узор: {esc(pattern)}\n\n'
        f'🕒 {datetime.now(tz).strftime("%d.%m.%Y %H:%M:%S")}'
    )
    return slug, gram, text, url


def update_news(path):
    """Make a narrow, reversible edit; do not run legacy seller alerts."""
    path = Path(path)
    old = path.read_text(encoding='utf-8')
    start = old.find('    reviews_chat = (getattr(config, "reviews_chat_link"')
    end = old.find('    logger.info(f"Пользователь {chat_id} запустил бота (/start).")', start)
    task = '    broadcaster_task = asyncio.create_task(broadcaster_supervisor())'
    replacement = '''    chat_builder = InlineKeyboardBuilder()
    chat_builder.button(text="📢 Наш канал новостей", url="https://t.me/swopkod")
    await message.answer(
        "📢 <b>Наш канал новостей</b>",
        reply_markup=chat_builder.as_markup(),
        disable_web_page_preview=True,
    )
'''
    new_task = '    broadcaster_task = asyncio.create_task(stop_event.wait())  # Market alerts now run in swop_market.py'
    if start == -1 or end == -1 or old.count(task) != 1:
        if replacement in old and new_task in old:
            print('Обновление уже установлено.')
            return
        raise SystemExit('Структура bot.py отличается от присланной версии. Файл не изменён.')
    new = (old[:start] + replacement + old[end:]).replace(task, new_task, 1)
    compile(new, str(path), 'exec')
    backup = path.with_name(path.name + '.swop-backup')
    if not backup.exists():
        backup.write_text(old, encoding='utf-8')
    path.write_text(new, encoding='utf-8')
    print('bot.py обновлён: новости заменены, старая рассылка отключена. Резервная копия: ' + str(backup))


async def monitor(test=False):
    from dotenv import load_dotenv
    from aiogram import Bot
    from aiogram.enums import ParseMode
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, LinkPreviewOptions
    from aiogram.exceptions import TelegramRetryAfter
    from telethon import TelegramClient, functions, errors
    import yaml

    load_dotenv()
    missing = [r[1] for r in ROUTES if not os.getenv(r[1], '').strip()]
    if not test:
        missing += [n for n in ('TELEGRAM_API_ID','TELEGRAM_API_HASH') if not os.getenv(n, '').strip()]
    if missing:
        raise SystemExit('Не заданы секреты: ' + ', '.join(missing))
    tokens = [os.environ[r[1]].strip() for r in ROUTES]
    if len(set(tokens)) != 5:
        raise SystemExit('Нужны пять разных токенов.')
    bots = {}
    client = None
    db = None
    try:
        for row, token in zip(ROUTES, tokens):
            sender = Bot(token=token)
            bots[row[1]] = sender
            info = await sender.get_me()
            LOG.info('%s: @%s, тема %s', row[1], info.username, row[2])
        if test:
            for _, name, thread, label in ROUTES:
                await bots[name].send_message(CHAT_ID, f'✅ SWOP: тест темы {label} GRAM', message_thread_id=thread)
                await asyncio.sleep(1.2)
            print('Все пять тестовых сообщений отправлены.')
            return
        cfg = {}
        if Path('config.yaml').exists():
            cfg = yaml.safe_load(Path('config.yaml').read_text(encoding='utf-8')) or {}
        filters = [str(c).lower().strip() for c in cfg.get('collections', []) if str(c).strip()]
        tz = ZoneInfo(cfg.get('timezone', 'Europe/Kyiv'))
        pause = max(2.0, float(os.getenv('SWOP_SCAN_DELAY', '3')))
        # One authenticated account only; respect server flood waits.
        client = TelegramClient(os.getenv('TELEGRAM_SESSION_1', 'userbot'), int(os.environ['TELEGRAM_API_ID']), os.environ['TELEGRAM_API_HASH'], flood_sleep_threshold=0)
        await client.connect()
        if not await client.is_user_authorized():
            raise SystemExit('Сессия userbot не авторизована. Используйте собственную авторизованную сессию.')
        db = sqlite3.connect('swop_public_seen.sqlite3')
        db.execute('CREATE TABLE IF NOT EXISTS seen (slug TEXT NOT NULL, price TEXT NOT NULL, PRIMARY KEY(slug, price))')
        db.execute('CREATE TABLE IF NOT EXISTS initialized (collection TEXT PRIMARY KEY)')
        db.commit()
        async def request(call):
            while True:
                try:
                    return await client(call)
                except errors.FloodWaitError as exc:
                    LOG.warning('Telegram требует паузу %s сек.', exc.seconds)
                    await asyncio.sleep(exc.seconds + 1)
        while True:
            catalog = await request(functions.payments.GetStarGiftsRequest(hash=0))
            ids = [g.id for g in getattr(catalog, 'gifts', []) if getattr(g, 'availability_resale', None) and (not filters or any(f == str(g.id) or f in str(getattr(g,'title','')).lower() for f in filters))]
            if not ids:
                LOG.warning('Нет доступных коллекций. Повтор через 60 секунд.')
                await asyncio.sleep(60)
                continue
            LOG.info('Коллекций для сканирования: %s', len(ids))
            for cid in ids:
                try:
                    response = await request(functions.payments.GetResaleStarGiftsRequest(gift_id=cid, offset='', limit=100))
                    first = not db.execute('SELECT 1 FROM initialized WHERE collection=?', (str(cid),)).fetchone()
                    for gift in getattr(response, 'gifts', []) or []:
                        card = market_card(gift, tz)
                        if card is None:
                            continue
                        slug, gram, text, url = card
                        key = (slug, format_gram(gram))
                        if db.execute('SELECT 1 FROM seen WHERE slug=? AND price=?', key).fetchone():
                            continue
                        if not first:
                            _, name, thread, label = route(gram)
                            keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='🔗 Открыть на маркете', url=url)]])
                            while True:
                                try:
                                    await bots[name].send_message(CHAT_ID, text, message_thread_id=thread, parse_mode=ParseMode.HTML, reply_markup=keyboard, link_preview_options=LinkPreviewOptions(is_disabled=False, url=url, prefer_large_media=True))
                                    break
                                except TelegramRetryAfter as exc:
                                    await asyncio.sleep(exc.retry_after + 1)
                            LOG.info('%s: %s GRAM → %s', slug, format_gram(gram), label)
                            await asyncio.sleep(3.2)
                        db.execute('INSERT OR IGNORE INTO seen VALUES (?,?)', key)
                        db.commit()
                    if first:
                        db.execute('INSERT OR IGNORE INTO initialized VALUES (?)', (str(cid),))
                        db.commit()
                except errors.SessionRevokedError:
                    raise SystemExit('Сессия Telegram отозвана. Мониторинг остановлен.')
                except Exception as exc:
                    LOG.warning('Коллекция %s: ошибка %s; повтор в следующем цикле.', cid, type(exc).__name__)
                await asyncio.sleep(pause)
    finally:
        if db is not None:
            db.close()
        if client is not None:
            await client.disconnect()
        await asyncio.gather(*(b.session.close() for b in bots.values()), return_exceptions=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--test', action='store_true', help='Отправить по одному тестовому сообщению в каждую тему')
    p.add_argument('--news', metavar='BOT_PY', help='Обновить новостную кнопку и отключить старую рассылку')
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [SWOP] %(message)s')
    if args.news:
        update_news(args.news)
    else:
        try:
            asyncio.run(monitor(args.test))
        except KeyboardInterrupt:
            print('SWOP остановлен.')
        except Exception as exc:
            raise SystemExit('Ошибка запуска: ' + type(exc).__name__) from None

if __name__ == '__main__':
    main()
