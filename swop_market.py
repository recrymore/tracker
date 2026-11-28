"""Public Telegram gift-market alerts into five forum topics. No seller profiling."""
import argparse
import asyncio
import html
import json
import logging
import os
import random
import math
import re
import sqlite3
import unicodedata
from collections import Counter
from decimal import ROUND_HALF_UP
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from telethon.tl import types
from telethon import functions, errors
# Импортируем строгие проверки из твоего database.py
from database import verify_seller_name, has_gift_on_profile, normalize_seller_name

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

# Подключение к БД основного бота для чтения кэша
MAIN_DB = None
if os.path.exists('gifts_monitor.db'):
    try:
        MAIN_DB = sqlite3.connect('file:gifts_monitor.db?mode=ro', uri=True, check_same_thread=False)
        MAIN_DB.row_factory = sqlite3.Row
        LOG.info("Успешно подключено к gifts_monitor.db для чтения кэша продавцов.")
    except Exception as e:
        LOG.warning(f"Не удалось подключиться к gifts_monitor.db: {e}")


async def fetch_full_profile(client, user_id, user_obj=None):
    """Запрашивает полный профиль пользователя (уровень, NFT, Premium, profile_gifts)."""
    input_user = None
    if user_obj and getattr(user_obj, 'access_hash', None):
        input_user = types.InputUser(user_id=user_id, access_hash=user_obj.access_hash)
    if not input_user:
        try:
            input_user = await client.get_input_entity(user_id)
        except Exception:
            pass

    if not input_user:
        return None

    try:
        full_user = await client(functions.users.GetFullUserRequest(id=input_user))
        if not full_user.users:
            return None

        fu = full_user.full_user
        u = next((x for x in full_user.users if x.id == user_id), full_user.users[0])

        # Правильное извлечение уровня
        stars_rating = getattr(fu, 'stars_rating', None)
        level = getattr(stars_rating, 'level', None) if stars_rating else None

        nft_count = getattr(fu, 'stargifts_count', 0) or 0
        profile_gifts = []

        if nft_count > 0:
            try:
                input_peer = types.InputPeerUser(user_id=user_id, access_hash=input_user.access_hash)
                saved_res = await client(functions.payments.GetSavedStarGiftsRequest(
                    peer=input_peer, offset="", limit=15, exclude_unlimited=True
                ))
                for sg in getattr(saved_res, "gifts", []) or []:
                    g_inner = getattr(sg, "gift", None)
                    if not g_inner:
                        continue
                    is_unique = isinstance(g_inner, types.StarGiftUnique) or bool(getattr(g_inner, "slug", None))
                    if not is_unique:
                        continue
                    g_slug = (getattr(g_inner, "slug", "") or "").strip()
                    if not g_slug:
                        continue

                    p_stars = None
                    for amt in getattr(g_inner, "resell_amount", []) or []:
                        if isinstance(amt, types.StarsAmount):
                            p_stars = amt.amount
                            break

                    profile_gifts.append({
                        "slug": g_slug,
                        "num": getattr(g_inner, "num", None),
                        "title": (getattr(g_inner, "title", "") or "").strip(),
                        "on_sale": bool(p_stars and p_stars > 0)
                    })
            except Exception as e:
                LOG.debug(f"Ошибка получения profile_gifts для {user_id}: {e}")

        return {
            'username': getattr(u, 'username', None),
            'id': user_id,
            'seller_id': user_id,
            'first_name': getattr(u, 'first_name', ''),
            'last_name': getattr(u, 'last_name', ''),
            'level': level if level is not None else 1,
            'nft_count': nft_count,
            'premium': getattr(u, 'premium', False),
            'send_paid_messages_stars': getattr(fu, 'send_paid_messages_stars', 0) or 0,
            'profile_gifts': profile_gifts
        }
    except Exception as e:
        LOG.debug(f"Ошибка fetch_full_profile для {user_id}: {e}")

    if user_obj:
        return {
            'username': getattr(user_obj, 'username', None),
            'id': user_id,
            'seller_id': user_id,
            'first_name': getattr(user_obj, 'first_name', ''),
            'last_name': getattr(user_obj, 'last_name', ''),
            'level': 1,
            'nft_count': 0,
            'premium': getattr(user_obj, 'premium', False),
            'send_paid_messages_stars': 0,
            'profile_gifts': []
        }
    return None


async def resolve_seller(client, gift, users_map):
    """Каскадный резолвер продавца (как в userbot.py)."""
    slug = str(getattr(gift, 'slug', '') or '')
    owner_name = (getattr(gift, 'owner_name', '') or '').strip()
    num = getattr(gift, 'num', None)
    title = getattr(gift, 'title', '')

    def check_candidate(info, uid):
        if not info:
            return None
        if owner_name and not verify_seller_name(owner_name, info):
            return None
        p_gifts = info.get("profile_gifts") or []
        if not has_gift_on_profile(p_gifts, slug=slug, num=num, title=title, require_exact=False):
            return None
        return info, uid

    # 1. База
    if slug and MAIN_DB:
        try:
            row = MAIN_DB.execute("SELECT data FROM gift_registry WHERE slug=?", (slug,)).fetchone()
            if row and row['data']:
                data = json.loads(row['data'])
                if not owner_name or verify_seller_name(owner_name, data):
                    return data, data.get('seller_id') or data.get('id')
        except Exception:
            pass

    # 2. Прямой owner_id
    owner_id = getattr(getattr(gift, 'owner_id', None), 'user_id', None)
    if owner_id:
        info = await fetch_full_profile(client, owner_id, users_map.get(owner_id))
        res = check_candidate(info, owner_id)
        if res:
            return res

    # 3. OriginalDetails (если owner_id скрыт)
    if not owner_id:
        for attr in getattr(gift, "attributes", []):
            if type(attr).__name__ == "StarGiftAttributeOriginalDetails" or hasattr(attr, "recipient_id"):
                rec_peer = getattr(attr, "recipient_id", None)
                if rec_peer:
                    owner_id = getattr(rec_peer, "user_id", None)
                break
        if owner_id:
            info = await fetch_full_profile(client, owner_id, users_map.get(owner_id))
            res = check_candidate(info, owner_id)
            if res:
                return res

    # 4. Поиск в users_map
    if owner_name:
        for u in users_map.values():
            if verify_seller_name(owner_name, u):
                info = await fetch_full_profile(client, u.id, u)
                res = check_candidate(info, u.id)
                if res:
                    return res

    # 5. ResolveUsername
    if owner_name and re.match(r'^[a-zA-Z0-9_]{4,32}$', owner_name):
        try:
            res = await client(functions.contacts.ResolveUsernameRequest(username=owner_name))
            if res and getattr(res, 'users', None):
                for u in res.users:
                    if verify_seller_name(owner_name, u):
                        info = await fetch_full_profile(client, u.id, u)
                        check_res = check_candidate(info, u.id)
                        if check_res:
                            return check_res
        except Exception:
            pass

    # 6. GetUniqueStarGiftRequest
    if slug:
        try:
            card_res = await client(functions.payments.GetUniqueStarGiftRequest(slug=slug))
            if hasattr(card_res, 'users'):
                for u in card_res.users:
                    if verify_seller_name(owner_name, u):
                        info = await fetch_full_profile(client, u.id, u)
                        check_res = check_candidate(info, u.id)
                        if check_res:
                            return check_res

            peer = getattr(getattr(card_res, 'gift', card_res), 'owner_id', None)
            c_uid = getattr(peer, 'user_id', None) if peer else None
            if c_uid:
                u = next((x for x in getattr(card_res, 'users', []) if x.id == c_uid), None)
                info = await fetch_full_profile(client, c_uid, u)
                check_res = check_candidate(info, c_uid)
                if check_res:
                    return check_res
        except Exception as e:
            LOG.debug(f"Ошибка GetUniqueStarGiftRequest для {slug}: {e}")

    # 7. Глобальный поиск
    if owner_name:
        try:
            search_res = await client(functions.contacts.SearchRequest(q=owner_name, limit=5, broadcasts=False, bots=False))
            for u in getattr(search_res, 'users', []):
                if verify_seller_name(owner_name, u):
                    info = await fetch_full_profile(client, u.id, u)
                    check_res = check_candidate(info, u.id)
                    if check_res:
                        return check_res
        except Exception:
            pass

    return None, None


def shuffled_ids(collections):
    ids = list(collections)
    random.shuffle(ids)
    return ids


def log_delay():
    raw = os.getenv('SWOP_LOG_DELAY', '4')
    try:
        delay = float(raw)
        if not math.isfinite(delay) or delay < 0:
            raise ValueError
    except (ValueError, OverflowError):
        raise SystemExit('SWOP_LOG_DELAY: укажите неотрицательное число секунд.') from None
    return max(3.2, delay)


def route(price):
    try:
        value = Decimal(str(price))
        if not value.is_finite() or value < 0:
            return None
    except (InvalidOperation, ValueError, TypeError):
        return None
    return next(row for row in ROUTES if row[0] is None or value < row[0])


def onchain(gift):
    return any(bool(getattr(gift, key, None)) for key in ('gift_address', 'owner_address', 'host_id'))


def positive(value):
    try:
        d = Decimal(str(value))
        return d if d.is_finite() and d > 0 else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def prices(gift):
    stars = gram = None
    for amount in getattr(gift, 'resell_amount', None) or []:
        kind = type(amount).__name__
        v = positive(getattr(amount, 'amount', None))
        if v is None:
            continue
        if kind == 'StarsTonAmount':
            gram = v / Decimal(10**9)
        elif kind == 'StarsAmount':
            stars = v
    return stars, gram


def stars_rate(config):
    sell = positive(config.get('stars_usd_sell_rate_x1000'))
    ton = positive(config.get('ton_usd_rate'))
    return sell / Decimal(100000) / ton if sell and ton else None


def json_tl(value):
    kind = type(value).__name__
    if kind == 'JsonObject':
        return {x.key: json_tl(x.value) for x in value.value}
    if kind == 'JsonArray':
        return [json_tl(x) for x in value.value]
    return getattr(value, 'value', None)


def market_price(gift, rate):
    stars, direct = prices(gift)
    gram = direct if direct is not None else (stars * rate if stars is not None and rate is not None else None)
    return stars, gram, direct is None and gram is not None


def stable_key(gift):
    stars, direct = prices(gift)
    return f"S:{stars if stars is not None else '-'}|G:{direct if direct is not None else '-'}"


def format_gram(value):
    return format(value, 'f').rstrip('0').rstrip('.') if '.' in format(value, 'f') else format(value, 'f')


def collection_floor(gifts, rate):
    values = []
    for gift in gifts:
        if onchain(gift):
            continue
        stars, gram, estimated = market_price(gift, rate)
        if gram is None:
            if stars is not None:
                return None
            continue
        values.append((gram, estimated))
    return min(values, key=lambda item: (item[0], item[1])) if values else None


def market_card(gift, tz, rate=None, seller_info=None, floor=None, owner_name=""):
    if onchain(gift):
        return None
    slug = str(getattr(gift, 'slug', '') or '')
    if not re.fullmatch(r'[A-Za-z0-9_-]+', slug):
        return None
    stars, gram, estimated = market_price(gift, rate)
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
                rarity = f'{Decimal(permille) / 10:g}%'
        elif kind == 'StarGiftAttributeBackdrop':
            backdrop = str(getattr(attr, 'name', '—'))
        elif kind == 'StarGiftAttributePattern':
            pattern = str(getattr(attr, 'name', '—'))
    
    esc = html.escape
    url = f'https://t.me/nft/{slug}'
    title = esc(str(getattr(gift, 'title', 'Подарок') or 'Подарок'))
    num = esc(str(getattr(gift, 'num', '—')))
    shown = gram.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP) if estimated else gram
    
    price_parts = []
    if stars is not None:
        price_parts.append(f'{stars} ★')
    price_parts.append(f'{format_gram(shown)} GRAM')
    price_line = f'💰 <b>{" · ".join(price_parts)}</b>'
    
    text = f"🎉 <b>Новый листинг</b>\n\n🎁 <a href=\"{url}\">{title} #{num}</a>\n{price_line}\n"
    
    if floor:
        f_gram, f_estimated = floor
        f_shown = f_gram.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP) if f_estimated else f_gram
        text += f"📊 Флор коллекции: <b>{'≈ ' if f_estimated else ''}{format_gram(f_shown)} GRAM</b>\n"
        
    text += "\n"
    
    model_str = f"{esc(model)} ({esc(rarity)})" if rarity else esc(model)
    text += f"🧩 Модель: {model_str}\n"
    text += f"🎨 Фон: {esc(backdrop)} · Узор: {esc(pattern)}\n\n"
    
    if seller_info:
        username = seller_info.get('username')
        owner_id = seller_info.get('id') or seller_info.get('seller_id')
        if username:
            clean_user = esc(username.lstrip("@"))
            seller_line = f"👤 <a href=\"https://t.me/{clean_user}\">@{clean_user}</a> · <code>{owner_id}</code>\n"
        else:
            seller_line = f"👤 <a href=\"tg://user?id={owner_id}\">профиль</a> · <code>{owner_id}</code>\n"
            
        level_str = str(seller_info.get('level', 1) or 1)
        nft_count = seller_info.get('nft_count', seller_info.get('nft_gifts_count', 0)) or 0
        nft_line = f"🎁 NFT у продавца: {nft_count}\n"
        
        paid_msgs = seller_info.get('send_paid_messages_stars', 0) or 0
        messages_str = "бесплатно" if not paid_msgs else f"{paid_msgs} ★"
        
        premium_status = "с Premium" if seller_info.get('premium') else "без Premium"
        
        text += f"{seller_line}"
        text += f"📊 Уровень: {level_str}\n"
        text += f"{nft_line}"
        text += f"💬 Сообщения: {messages_str}\n"
        text += f"⭐ {premium_status}\n\n"
    elif owner_name:
        text += f"👤 <b>{esc(owner_name)}</b>\n\n"
        
    text += f"🕓 {datetime.now(tz).strftime('%d.%m.%Y %H:%M:%S')}"
    
    return slug, gram, text, url, seller_info


def update_news(path):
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
    from telethon import TelegramClient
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
        if cfg.get('collections'):
            LOG.info('Список collections в config.yaml игнорируется: мониторинг всех коллекций.')
        tz = ZoneInfo(cfg.get('timezone', 'Europe/Kyiv'))
        pause = max(2.0, float(os.getenv('SWOP_SCAN_DELAY', '3')))
        send_pause = log_delay()
        LOG.info('SWOP V4: случайный порядок коллекций, пауза после лога %s сек.', send_pause)
        
        client = TelegramClient(os.getenv('TELEGRAM_SESSION_1', 'userbot'), int(os.environ['TELEGRAM_API_ID']), os.environ['TELEGRAM_API_HASH'], flood_sleep_threshold=0)
        await client.connect()
        if not await client.is_user_authorized():
            raise SystemExit('Сессия userbot не авторизована. Используйте собственную авторизованную сессию.')
        db = sqlite3.connect('swop_public_seen_v2.sqlite3')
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
                    
        async def fetch_floor(cid, rate):
            offset = ''
            for _ in range(3):
                await asyncio.sleep(pause)
                result = await request(functions.payments.GetResaleStarGiftsRequest(
                    gift_id=cid, offset=offset, limit=100, sort_by_price=True))
                gifts = getattr(result, 'gifts', []) or []
                if rate is None and any(not onchain(g) and prices(g)[0] is not None and prices(g)[1] is None for g in gifts):
                    return None
                floor = collection_floor(gifts, rate)
                if floor is not None:
                    return floor
                next_offset = getattr(result, 'next_offset', None)
                if not next_offset or next_offset == offset:
                    break
                offset = next_offset
            return None

        rate = None
        cycle = 0
        resolved_cache = {}
        
        while True:
            cycle += 1
            resolved_cache.clear()
            
            try:
                app = await request(functions.help.GetAppConfigRequest(hash=0))
                data = json_tl(getattr(app, 'config', None))
                new_rate = stars_rate(data) if isinstance(data, dict) else None
                if new_rate is not None:
                    rate = new_rate
                    LOG.info('Курс Telegram: 1 ★ ≈ %s GRAM', rate.quantize(Decimal('0.000001')))
                else:
                    LOG.warning('Курс Stars не получен; используется предыдущий, если доступен.')
            except Exception as exc:
                LOG.warning('Курс Stars: %s; используется предыдущий, если доступен.', type(exc).__name__)
                
            catalog = await request(functions.payments.GetStarGiftsRequest(hash=0))
            collections = {g.id: str(getattr(g, 'title', None) or g.id) for g in getattr(catalog, 'gifts', []) if getattr(g, 'availability_resale', None)}
            ids = shuffled_ids(collections)
            if not ids:
                LOG.warning('Нет доступных коллекций. Повтор через 60 секунд.')
                await asyncio.sleep(60)
                continue
            LOG.info('Коллекций для сканирования: %s', len(ids))
            totals = Counter()
            
            for index, cid in enumerate(ids, 1):
                stats = Counter()
                try:
                    response = await request(functions.payments.GetResaleStarGiftsRequest(gift_id=cid, offset='', limit=100))
                    first = not db.execute('SELECT 1 FROM initialized WHERE collection=?', (str(cid),)).fetchone()
                    
                    users_map = {u.id: u for u in getattr(response, 'users', []) if hasattr(u, 'id')}
                    
                    floor = None
                    floor_checked = False
                    
                    for gift in getattr(response, 'gifts', []) or []:
                        stats['received'] += 1
                        if onchain(gift):
                            stats['onchain'] += 1
                            continue
                            
                        slug = str(getattr(gift, 'slug', '') or '')
                        if not re.fullmatch(r'[A-Za-z0-9_-]+', slug):
                            stats['no_price_or_invalid'] += 1
                            continue
                            
                        stars, gram, estimated = market_price(gift, rate)
                        if gram is None or route(gram) is None:
                            stats['no_price_or_invalid'] += 1
                            continue
                            
                        key = (slug, stable_key(gift))
                        
                        if first:
                            db.execute('INSERT OR IGNORE INTO seen VALUES (?,?)', key)
                            continue
                            
                        if db.execute('SELECT 1 FROM seen WHERE slug=? AND price=?', key).fetchone():
                            continue
                            
                        if not floor_checked:
                            floor = await fetch_floor(cid, rate)
                            floor_checked = True
                        if floor is None:
                            stats['no_floor'] += 1
                            continue
                            
                        owner_name = (getattr(gift, 'owner_name', '') or '').strip()
                        if slug in resolved_cache:
                            seller_info, owner_id = resolved_cache[slug]
                        else:
                            seller_info, owner_id = await resolve_seller(client, gift, users_map)
                            resolved_cache[slug] = (seller_info, owner_id)

                        nft_c = seller_info.get('nft_count', seller_info.get('nft_gifts_count', 0)) if seller_info else 0
                        if isinstance(nft_c, int) and nft_c > 5:
                            stats['nft_gt_5'] += 1
                            db.execute('INSERT OR IGNORE INTO seen VALUES (?,?)', key)
                            db.commit()
                            continue

                        card = market_card(gift, tz, rate, seller_info, floor, owner_name)
                        if card is None:
                            stats['no_price_or_invalid'] += 1
                            continue
                            
                        stats['eligible'] += 1
                        slug, gram, text, url, _ = card
                        _, name, thread, label = route(floor[0])
                        
                        buttons = []
                        if seller_info and (seller_info.get('username') or seller_info.get('id') or seller_info.get('seller_id')):
                            username = seller_info.get('username')
                            s_id = seller_info.get('id') or seller_info.get('seller_id')
                            dm_url = f'https://t.me/{username}' if username else f'tg://user?id={s_id}'
                            buttons.append([InlineKeyboardButton(text='✉️ Написать продавцу', url=dm_url)])
                            
                        buttons.append([InlineKeyboardButton(text='🔗 Открыть на маркете', url=url)])
                        keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
                        
                        while True:
                            try:
                                await bots[name].send_message(
                                    CHAT_ID, text, 
                                    message_thread_id=thread, 
                                    parse_mode=ParseMode.HTML, 
                                    reply_markup=keyboard, 
                                    link_preview_options=LinkPreviewOptions(is_disabled=False, url=url, prefer_large_media=True)
                                )
                                break
                            except TelegramRetryAfter as exc:
                                await asyncio.sleep(exc.retry_after + 1)
                        stats['sent'] += 1
                        LOG.info('%s: цена=%s GRAM, флор=%s GRAM → %s', slug, format_gram(gram), format_gram(floor[0]), label)
                        
                        db.execute('INSERT OR IGNORE INTO seen VALUES (?,?)', key)
                        db.commit()
                        await asyncio.sleep(send_pause)
                        
                    if first and rate is not None:
                        db.execute('INSERT OR IGNORE INTO initialized VALUES (?)', (str(cid),))
                        db.commit()
                        
                except errors.SessionRevokedError:
                    raise SystemExit('Сессия Telegram отозвана. Мониторинг остановлен.')
                except Exception as exc:
                    LOG.warning('Коллекция %s: ошибка %s; повтор в следующем цикле.', cid, type(exc).__name__)
                    
                totals.update(stats)
                LOG.info('[%s/%s] %s | получено=%s, onchain=%s, nft_gt_5=%s, без цены/некорр.=%s, подходят=%s, без флора=%s, отправлено=%s', index, len(ids), collections[cid], stats['received'], stats['onchain'], stats['nft_gt_5'], stats['no_price_or_invalid'], stats['eligible'], stats['no_floor'], stats['sent'])
                await asyncio.sleep(pause)
                
            LOG.info('Обход %s завершён: %s', cycle, dict(totals))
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
