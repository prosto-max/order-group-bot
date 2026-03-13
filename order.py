import logging
import asyncio
import re
import json
import os
from datetime import datetime, timedelta
from collections import OrderedDict
from typing import Dict, Tuple, Optional, List, Set, Any
import atexit

from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import Message, ChatMember
from aiogram.enums import ParseMode, ChatMemberStatus

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# Имя файла для хранения данных
DATA_FILE = "test.json"

# Константы
MAX_EVENT_NAME_LENGTH = 100
MAX_CHAT_MEMBERS = 200000  # Максимальное количество участников в Telegram группе
SPECIAL_CHARS_PATTERN = r'[<>"\'&\/\\\[\]{}()@#$%^*+=|~`;:]'  # Запрещенные спецсимволы
DEFAULT_MAX_FUTURE_DAYS = 2  # По умолчанию можно создавать события за 2 дня вперед

# Глобальная настройка максимального количества дней для создания событий
# Ключ: chat_id, значение: количество дней
max_future_days_settings: Dict[int, int] = {}

# --- Структура данных в памяти ---
# {
#   chat_id: {
#     "chat_title": str,           # Название чата/беседы
#     "chat_type": str,           # Тип чата: "group", "supergroup", "channel"
#     "events": Dict[str, Dict],  # События чата
#     "member_users": Set[int],   # Авторизованные пользователи чата
#     "ping_denied_users": Set[int]  # Пользователи, запретившие пинг в чате
#     "max_future_days": int      # Максимальное количество дней для создания событий вперед
#   }
# }
chat_data: Dict[int, Dict] = {}

# Кэш участников чата для пинга
chat_members_cache: Dict[int, Dict[int, Tuple[str, str]]] = {}  # chat_id -> {user_id: (first_name, username)}
cache_last_updated: Dict[int, datetime] = {}

# --- Функции для работы с файлом ---
def save_data_to_file():
    """Сохранить все данные в файл."""
    try:
        # Подготавливаем данные для сохранения
        data_to_save = {}
        
        for chat_id, chat_info in chat_data.items():
            # Пропускаем личные чаты - не сохраняем их в файл
            if chat_id > 0:
                continue
                
            chat_save = {
                "chat_title": chat_info.get("chat_title", "Без названия"),
                "chat_type": chat_info.get("chat_type", "unknown"),
                "events": {},
                "member_users": list(chat_info.get("member_users", set())),
                "ping_denied_users": list(chat_info.get("ping_denied_users", set())),
                "max_future_days": chat_info.get("max_future_days", DEFAULT_MAX_FUTURE_DAYS)
            }
            
            # Сохраняем события чата
            events = chat_info.get("events", {})
            for event_name, event_data in events.items():
                # Конвертируем OrderedDict в список
                queue_list = []
                for user_id, (username, position, fixed) in event_data["queue"].items():
                    queue_list.append([user_id, username, position, fixed])
                
                # Создаем копию данных события
                saved_event = {
                    "queue": queue_list,
                    "creator_id": event_data.get("creator_id"),
                    "creator_username": event_data.get("creator_username"),
                    "creator_fullname": event_data.get("creator_fullname"),
                    "created_at": event_data.get("created_at").isoformat() if event_data.get("created_at") else None,
                    "max_participants": event_data.get("max_participants", len(chat_info.get("member_users", set())))
                }
                
                # Добавляем datetime если есть
                if event_data.get("datetime"):
                    saved_event["datetime"] = event_data["datetime"].isoformat()
                
                chat_save["events"][event_name] = saved_event
            
            data_to_save[str(chat_id)] = chat_save
        
        # Атомарное сохранение в файл
        temp_file = f"{DATA_FILE}.tmp"
        with open(temp_file, 'w', encoding='utf-8') as f:
            json.dump(data_to_save, f, ensure_ascii=False, indent=2)
        
        # Атомарная замена файла
        if os.path.exists(DATA_FILE):
            os.replace(temp_file, DATA_FILE)
        else:
            os.rename(temp_file, DATA_FILE)
        
        logger.info(f"Данные сохранены в файл {DATA_FILE}")
        return True
        
    except Exception as e:
        logger.error(f"Ошибка при сохранении данных: {e}")
        # Удаляем временный файл в случае ошибки
        if 'temp_file' in locals() and os.path.exists(temp_file):
            os.remove(temp_file)
        return False

def load_data_from_file():
    """Загрузить данные из файла."""
    global chat_data, max_future_days_settings
    
    # Проверяем существует ли файл
    if not os.path.exists(DATA_FILE):
        logger.info(f"Файл {DATA_FILE} не существует, создаем пустые данные")
        return False
    
    try:
        with open(DATA_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        
        # Очищаем текущие данные перед загрузкой
        chat_data.clear()
        max_future_days_settings.clear()
        
        # Загружаем данные для каждого чата
        for chat_id_str, chat_info in data.items():
            try:
                chat_id = int(chat_id_str)
            except ValueError:
                logger.error(f"Некорректный chat_id в файле: {chat_id_str}")
                continue
            
            # Пропускаем личные чаты (положительные ID)
            if chat_id > 0:
                logger.warning(f"Пропущен личный чат {chat_id} при загрузке из файла")
                continue
            
            # Инициализируем структуру для чата
            chat_data[chat_id] = {
                "chat_title": chat_info.get("chat_title", "Без названия"),
                "chat_type": chat_info.get("chat_type", "unknown"),
                "events": {},
                "member_users": set(),
                "ping_denied_users": set(),
                "max_future_days": chat_info.get("max_future_days", DEFAULT_MAX_FUTURE_DAYS)
            }
            
            # Сохраняем настройку max_future_days в глобальный словарь
            max_future_days_settings[chat_id] = chat_info.get("max_future_days", DEFAULT_MAX_FUTURE_DAYS)
            
            # Загружаем авторизованных пользователей
            chat_data[chat_id]["member_users"] = set(chat_info.get("member_users", []))
            
            # Загружаем пользователей, запретивших пинг
            chat_data[chat_id]["ping_denied_users"] = set(chat_info.get("ping_denied_users", []))
            
            # Загружаем события
            events = chat_info.get("events", {})
            for event_name, event_data in events.items():
                # Восстанавливаем очередь
                queue = OrderedDict()
                for item in event_data.get("queue", []):
                    if len(item) >= 4:  # 4 элемента: user_id, username, position, fixed
                        user_id, username, position, fixed = item[0], item[1], item[2], item[3]
                        queue[user_id] = (username, position, fixed)
                    elif len(item) >= 3:  # Для совместимости со старым форматом
                        user_id, username, position = item[0], item[1], item[2]
                        queue[user_id] = (username, position, False)
                
                # Восстанавливаем событие
                restored_event = {
                    "queue": queue,
                    "creator_id": event_data.get("creator_id"),
                    "creator_username": event_data.get("creator_username", ""),
                    "creator_fullname": event_data.get("creator_fullname", ""),
                    "created_at": datetime.fromisoformat(event_data["created_at"]) if event_data.get("created_at") else None,
                    "max_participants": event_data.get("max_participants", len(chat_data[chat_id]["member_users"]))
                }
                
                # Восстанавливаем datetime если есть
                if event_data.get("datetime"):
                    restored_event["datetime"] = datetime.fromisoformat(event_data["datetime"])
                
                chat_data[chat_id]["events"][event_name] = restored_event
        
        logger.info(f"Данные загружены из файла {DATA_FILE}")
        logger.info(f"Загружено групповых чатов: {len(chat_data)}")
        
        # Логируем статистику по чатам
        for chat_id, chat_info in chat_data.items():
            chat_title = chat_info.get("chat_title", "Без названия")
            chat_type = chat_info.get("chat_type", "unknown")
            events_count = len(chat_info.get("events", {}))
            members_count = len(chat_info.get("member_users", set()))
            ping_denied_count = len(chat_info.get("ping_denied_users", set()))
            max_future_days = chat_info.get("max_future_days", DEFAULT_MAX_FUTURE_DAYS)
            logger.info(f"Чат {chat_id} ({chat_title}, {chat_type}): {events_count} событий, {members_count} участников, {ping_denied_count} запретили пинг, макс. дней: {max_future_days}")
        
        return True
        
    except json.JSONDecodeError as e:
        logger.error(f"Ошибка парсинга JSON в файле {DATA_FILE}: {e}")
        print(f"⚠️ Файл {DATA_FILE} содержит некорректный JSON. Будут использованы пустые данные.")
        return False
    except Exception as e:
        logger.error(f"Ошибка при загрузке данных: {e}")
        print(f"⚠️ Ошибка при загрузке данных из {DATA_FILE}: {e}")
        return False

async def bring_data_from_file(message: Message):
    """Команда для принудительной перезагрузки данных из файла."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    await message.reply("🔄 Перезагружаю данные из файла...")
    
    # Загружаем данные из файла, полностью заменяя текущие
    success = load_data_from_file()
    
    if success:
        # Получаем данные текущего чата
        chat_info = chat_data.get(chat_id, {})
        chat_title = chat_info.get("chat_title", "Без названия")
        events_count = len(chat_info.get("events", {}))
        members_count = len(chat_info.get("member_users", set()))
        ping_denied_count = len(chat_info.get("ping_denied_users", set()))
        max_future_days = chat_info.get("max_future_days", DEFAULT_MAX_FUTURE_DAYS)
        
        await message.reply(
            f"✅ Данные успешно перезагружены!\n"
            f"💬 Чат: {chat_title}\n"
            f"📊 Событий в этом чате: {events_count}\n"
            f"👥 Авторизованных пользователей: {members_count}\n"
            f"🚫 Запретили пинг: {ping_denied_count}\n"
            f"📅 Макс. дней для создания событий: {max_future_days}\n"
            f"💬 Всего групповых чатов в базе: {len(chat_data)}"
        )
    else:
        await message.reply(
            f"❌ Не удалось загрузить данные из файла.\n"
            f"💾 Текущие данные сохранены."
        )

# --- Вспомогательные функции ---
def validate_event_name(event_name: str) -> Tuple[bool, str]:
    """Проверка названия события на валидность."""
    # Проверка длины
    if len(event_name) > MAX_EVENT_NAME_LENGTH:
        return False, f"Название слишком длинное. Максимум {MAX_EVENT_NAME_LENGTH} символов."
    
    # Проверка на пустое название
    if not event_name.strip():
        return False, "Название события не может быть пустым."
    
    # Проверка на запрещенные спецсимволы
    if re.search(SPECIAL_CHARS_PATTERN, event_name):
        return False, "Название события содержит запрещенные символы (<, >, \", ', &, /, \\, [], {}, (), @, #, $, %, ^, *, +, =, |, ~, `, ;, :)."
    
    # Проверка на HTML-теги
    html_pattern = r'<[^>]+>'
    if re.search(html_pattern, event_name):
        return False, "Название события содержит HTML-теги."
    
    return True, ""

def get_chat_info(chat_id: int, chat_title: str = "Без названия", chat_type: str = "unknown") -> Dict:
    """Получить или создать информацию о чате."""
    if chat_id not in chat_data:
        chat_data[chat_id] = {
            "chat_title": chat_title,
            "chat_type": chat_type,
            "events": {},
            "member_users": set(),
            "ping_denied_users": set(),
            "max_future_days": DEFAULT_MAX_FUTURE_DAYS
        }
        # Сохраняем в глобальный словарь
        max_future_days_settings[chat_id] = DEFAULT_MAX_FUTURE_DAYS
    return chat_data[chat_id]

def get_max_future_days(chat_id: int) -> int:
    """Получить максимальное количество дней для создания событий вперед."""
    return max_future_days_settings.get(chat_id, DEFAULT_MAX_FUTURE_DAYS)

async def check_user_authorization(message: Message) -> bool:
    """Проверить, авторизован ли пользователь в этом чате."""
    chat_id = message.chat.id
    
    # Проверяем, что это групповой чат
    if chat_id > 0:  # Личный чат (user_id > 0)
        await message.reply(
            "❌ Этот бот работает только в группах и супергруппах!\n\n"
            "🤖 Что делать:\n"
            "1. Добавьте меня в группу или супергруппу\n"
            "2. Дайте мне права администратора для корректной работы\n"
            "3. Используйте команду /start в группе для авторизации\n\n"
            "📋 Основные возможности бота:\n"
            "• Создание очередей/событий\n"
            "• Регистрация участников\n"
            "• Управление очередями\n"
            "• Пинг участников\n"
            "• Фиксированные позиции"
        )
        return False
    
    chat_info = get_chat_info(chat_id, message.chat.title or "Без названия", message.chat.type)
    user_id = message.from_user.id
    member_users = chat_info.get("member_users", set())
    
    if user_id not in member_users:
        await message.reply(
            "❌ Вы не авторизованы для использования этого бота.\n"
            "Используйте команду /start для авторизации."
        )
        return False
    return True

async def get_chat_member_count(bot: Bot, chat_id: int) -> int:
    """Получить количество участников в чате."""
    try:
        chat_info = get_chat_info(chat_id)
        return len(chat_info.get("member_users", set()))
    except Exception as e:
        logger.error(f"Ошибка при получении количества участников чата: {e}")
        return 0

def cleanup_old_events(chat_id: int):
    """Очистка старых событий (старше суток после даты проведения) в конкретном чате."""
    now = datetime.now()
    to_delete = []
    
    chat_info = get_chat_info(chat_id)
    events = chat_info.get("events", {})
    
    for event_name, event_data in events.items():
        event_datetime = event_data.get("datetime")
        if event_datetime:
            # Проверяем, прошли ли сутки после события
            if now > event_datetime + timedelta(days=1):
                to_delete.append(event_name)
    
    # Удаляем старые события
    for event_name in to_delete:
        del events[event_name]
        logger.info(f"Удалено старое событие в чате {chat_id}: {event_name}")
    
    # Сохраняем изменения
    if to_delete:
        save_data_to_file()
    
    return len(to_delete)

async def update_chat_members_cache(bot: Bot, chat_id: int):
    """Обновить кэш участников чата для пинга."""
    try:
        chat_info = get_chat_info(chat_id)
        member_users_set = chat_info.get("member_users", set())
        
        # Получаем информацию о всех авторизованных пользователях в чате
        chat_members_cache[chat_id] = {}
        
        for user_id in member_users_set:
            try:
                chat_member = await bot.get_chat_member(chat_id, user_id)
                user = chat_member.user
                if not user.is_bot:
                    full_name = user.first_name or ""
                    if user.last_name:
                        full_name += f" {user.last_name}"
                    username = user.username or ""
                    chat_members_cache[chat_id][user_id] = (full_name, username)
            except Exception as e:
                # Пользователь не в чате или нет прав для получения информации
                logger.debug(f"Пользователь {user_id} не найден в чате {chat_id}: {e}")
        
        cache_last_updated[chat_id] = datetime.now()
        logger.info(f"Обновлен кэш участников для чата {chat_id}: {len(chat_members_cache[chat_id])} участников")
        
    except Exception as e:
        logger.error(f"Ошибка при обновлении кэша участников чата: {e}")

async def send_ping_to_member_users(bot: Bot, message: Message):
    """Пинг всех авторизованных пользователей (member_users), кто есть в чате."""
    chat_id = message.chat.id
    
    # Обновляем кэш участников чата
    await update_chat_members_cache(bot, chat_id)
    
    if chat_id not in chat_members_cache or not chat_members_cache[chat_id]:
        await message.reply("❌ Не удалось получить список участников чата.")
        return
    
    # Получаем информацию о чате
    chat_info = get_chat_info(chat_id)
    ping_denied_users = chat_info.get("ping_denied_users", set())
    
    # Получаем всех участников из кэша
    members = chat_members_cache[chat_id]
    
    # Формируем пинг для каждого пользователя
    mentions = []
    ping_count = 0
    skipped_count = 0
    
    for user_id, (full_name, username) in members.items():
        # Проверяем, запретил ли пользователь пинг
        if user_id in ping_denied_users:
            skipped_count += 1
            continue
        
        # Пингуем всех, кто не запретил пинг
        ping_count += 1
        
        # Используем буквенные имена вместо цифровых ID
        if username:
            mentions.append(f"@{username}")
        elif full_name:
            # Если есть полное имя - используем его
            # Убираем лишние пробелы и обрезаем слишком длинные имена
            clean_name = full_name.strip()
            if len(clean_name) > 30:
                clean_name = clean_name[:27] + "..."
            mentions.append(f"[{clean_name}](tg://user?id={user_id})")
        else:
            # Если нет ни username ни full_name - используем "Участник" без цифрового ID
            mentions.append("👤 Участник")
    
    if not mentions:
        await message.reply("❌ Нет участников для пинга (все запретили пинг или нет участников в чате).")
        return
    
    # Формируем сообщение с пингом
    ping_message = "🔔 Пинг всех авторизованных участников:\n\n"
    
    # Разбиваем на группы по 10 для лучшего форматирования
    for i in range(0, len(mentions), 10):
        group = mentions[i:i+10]
        ping_message += " • " + "\n • ".join(group)
        if i + 10 < len(mentions):
            ping_message += "\n"
    
    if len(mentions) > 50:
        ping_message += f"\n\n... и еще {len(mentions) - 50} участников"
    
    # Добавляем статистику
    ping_message += f"\n\n📊 Пингнуто: {ping_count} участников"
    if skipped_count > 0:
        ping_message += f"\n🚫 Пропущено (запретили пинг): {skipped_count}"
    
    # Добавляем инициатора пинга
    initiator = message.from_user
    initiator_name = initiator.username or (initiator.first_name or "")
    if initiator.last_name:
        initiator_name += f" {initiator.last_name}"
    
    if not initiator_name:
        initiator_name = "пользователь"
    
    ping_message += f"\n👤 Пинг от: {initiator_name}"
    
    try:
        await message.reply(ping_message, parse_mode=ParseMode.MARKDOWN, disable_web_page_preview=True)
    except Exception as e:
        logger.error(f"Ошибка при отправке пинга: {e}")
        # Пробуем отправить без форматирования
        try:
            plain_text = "🔔 Пинг всех авторизованных участников:\n\n"
            for i in range(0, min(len(mentions), 30)):
                mention = mentions[i]
                # Убираем форматирование Markdown
                if mention.startswith("[") and "](" in mention:
                    # Извлекаем имя из [Имя](ссылка)
                    name = mention.split(']')[0][1:]
                    plain_text += f"• {name}\n"
                elif mention.startswith("@"):
                    plain_text += f"• {mention}\n"
                else:
                    plain_text += f"• {mention}\n"
            
            if len(mentions) > 30:
                plain_text += f"\n... и еще {len(mentions) - 30} участников"
            
            await message.reply(plain_text)
        except Exception as e2:
            logger.error(f"Ошибка при отправке простого пинга: {e2}")
            await message.reply("❌ Не удалось отправить пинг. Возможно, слишком много участников.")

async def send_ping_to_event_members(bot: Bot, event_data: Dict, message: Message, event_name: str):
    """Пинг участников конкретного события."""
    event = event_data["queue"]
    
    if not event:
        await message.reply(f"❌ В событии '{event_name}' нет участников для пинга.")
        return
    
    chat_id = message.chat.id
    
    # Обновляем кэш участников чата
    await update_chat_members_cache(bot, chat_id)
    
    # Получаем информацию о чате
    chat_info = get_chat_info(chat_id)
    ping_denied_users = chat_info.get("ping_denied_users", set())
    
    # Собираем упоминания всех участников события
    mentions = []
    ping_count = 0
    skipped_count = 0
    
    for user_id, (username, _, _) in event.items():
        # Проверяем, запретил ли пользователь пинг
        if user_id in ping_denied_users:
            skipped_count += 1
            continue
        
        # Проверяем, авторизован ли пользователь в этом чате
        member_users = chat_info.get("member_users", set())
        if user_id not in member_users:
            continue
        
        ping_count += 1
        
        # Проверяем, есть ли пользователь в чате (в кэше)
        if chat_id in chat_members_cache and user_id in chat_members_cache[chat_id]:
            full_name, current_username = chat_members_cache[chat_id][user_id]
            
            # Используем буквенные имена
            if current_username:
                mentions.append(f"@{current_username}")
            elif full_name:
                # Убираем лишние пробелы и обрезаем слишком длинные имена
                clean_name = full_name.strip()
                if len(clean_name) > 30:
                    clean_name = clean_name[:27] + "..."
                mentions.append(f"[{clean_name}](tg://user?id={user_id})")
            else:
                # Если нет ни username ни full_name - используем "Участник" без цифрового ID
                mentions.append("👤 Участник")
        else:
            # Если нет в кэше, используем старые данные
            if username:
                mentions.append(f"@{username}")
            else:
                mentions.append("👤 Участник")
    
    if not mentions:
        reason = "нет участников, которые разрешили пинг" if skipped_count > 0 else "нет участников в чате"
        await message.reply(f"❌ В событии '{event_name}' {reason}.")
        return
    
    # Формируем сообщение с пингами
    ping_message = f"🔔 Пинг участников события \"{event_name}\":\n\n"
    
    # Разбиваем на группы для лучшего форматирования
    for i in range(0, len(mentions), 10):
        group = mentions[i:i+10]
        ping_message += " • " + "\n • ".join(group)
        if i + 10 < len(mentions):
            ping_message += "\n"
    
    # Добавляем статистику
    ping_message += f"\n\n📊 Пингнуто: {ping_count} участников"
    if skipped_count > 0:
        ping_message += f"\n🚫 Пропущено (запретили пинг): {skipped_count}"
    
    # Добавляем инициатора пинга
    initiator = message.from_user
    initiator_name = initiator.username or (initiator.first_name or "")
    if initiator.last_name:
        initiator_name += f" {initiator.last_name}"
    
    if not initiator_name:
        initiator_name = "пользователь"
    
    ping_message += f"\n👤 Пинг от: {initiator_name}"
    
    try:
        await message.reply(ping_message, parse_mode=ParseMode.MARKDOWN, disable_web_page_preview=True)
    except Exception as e:
        logger.error(f"Ошибка при отправке пинга события: {e}")
        # Пробуем отправить без форматирования
        try:
            plain_text = f"🔔 Пинг участников события '{event_name}':\n\n"
            for mention in mentions:
                # Убираем форматирование Markdown
                if mention.startswith("[") and "](" in mention:
                    # Извлекаем имя из [Имя](ссылка)
                    name = mention.split(']')[0][1:]
                    plain_text += f"• {name}\n"
                elif mention.startswith("@"):
                    plain_text += f"• {mention}\n"
                else:
                    plain_text += f"• {mention}\n"
            
            await message.reply(plain_text)
        except Exception as e2:
            logger.error(f"Ошибка при отправке простого пинга события: {e2}")
            await message.reply("❌ Не удалось отправить пинг. Возможно, у некоторых участников нет юзернеймов.")

def parse_datetime(date_str: str, time_str: str) -> Optional[datetime]:
    """Парсинг даты и времени из строк."""
    try:
        date_formats = ["%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y.%m.%d", "%Y/%m/%d", "%Y-%m-%d"]
        time_formats = ["%H:%M", "%H.%M"]
        
        parsed_date = None
        parsed_time = None
        
        for date_format in date_formats:
            try:
                parsed_date = datetime.strptime(date_str, date_format)
                break
            except ValueError:
                continue
        
        for time_format in time_formats:
            try:
                time_obj = datetime.strptime(time_str, time_format)
                parsed_time = time_obj.time()
                break
            except ValueError:
                continue
        
        if parsed_date and parsed_time:
            return datetime.combine(parsed_date.date(), parsed_time)
        return None
    except Exception:
        return None

def get_event(chat_id: int, event_name: str) -> Optional[Dict]:
    """Получить событие по имени (регистронезависимо) в конкретном чате."""
    chat_info = get_chat_info(chat_id)
    events = chat_info.get("events", {})
    
    event_name_lower = event_name.lower()
    for name, event_data in events.items():
        if name.lower() == event_name_lower:
            return event_data
    return None

def get_next_available_position(event_data: Dict) -> int:
    """Получить следующий свободный номер (начиная с 1)."""
    event = event_data["queue"]
    if not event:
        return 1
    
    # Находим максимальную занятую позицию
    max_position = max(pos for _, pos, _ in event.values()) if event else 0
    
    # Ищем свободную позицию от 1 до max_position+1
    positions = {pos for _, pos, _ in event.values()}
    
    # Проверяем позиции от 1 до максимальной+1
    for i in range(1, max_position + 2):
        if i not in positions:
            return i
    
    return max_position + 1

def is_position_available(event_data: Dict, position: int) -> bool:
    """Проверить, свободна ли позиция."""
    event = event_data["queue"]
    if position < 1:
        return False
    max_participants = event_data.get("max_participants", 0)
    if max_participants > 0 and position > max_participants:
        return False
    positions = {pos for _, pos, _ in event.values()}
    return position not in positions

def format_event_list(chat_id: int, event_name: str, event_data: Dict) -> str:
    """Форматировать список участников события."""
    event = event_data["queue"]
    event_datetime = event_data.get("datetime")
    
    # Получаем текущее количество авторизованных пользователей в чате
    chat_info = get_chat_info(chat_id)
    member_users_count = len(chat_info.get("member_users", set()))
    max_participants = event_data.get("max_participants", member_users_count)
    
    if not event:
        lines = [f"🎯 Событие: \"{event_name}\" пока пусто."]
    else:
        lines = [f"📋 Событие: \"{event_name}\""]
    
    if event_datetime:
        lines.append(f"📅 Дата и время: {event_datetime.strftime('%d.%m.%Y %H:%M')}")
    
    lines.append(f"👥 Участников: {len(event)}/{max_participants}")
    
    if event:
        lines.append("📝 Список участников:")
        sorted_items = sorted(event.items(), key=lambda x: x[1][1])
        
        for user_id, (username, position, fixed) in sorted_items:
            mention = f"@{username}" if username else f"Пользователь"
            fixed_mark = " 🔒" if fixed else ""
            lines.append(f"{position}. {mention}{fixed_mark}")
    
    return "\n".join(lines)

# --- Обработчики команд ---
async def event_command(message: Message):
    """Обработчик команды /event."""
    chat_id = message.chat.id
    
    # Проверяем, что это групповой чат
    if chat_id > 0:
        await message.reply("❌ Этот бот работает только в группах и супергруппах!")
        return
    
    # Проверяем авторизацию пользователя
    if not await check_user_authorization(message):
        return
    
    # Очищаем старые события перед каждой командой
    cleaned = cleanup_old_events(chat_id)
    if cleaned > 0:
        logger.info(f"Очищено {cleaned} старых событий в чате {chat_id}")
    
    # Убираем возможный префикс бота
    text = message.text or ""
    if '@' in text:
        text = text.split('@')[0].strip()
    
    # Разбиваем команду на части
    parts = text.split()
    if len(parts) < 2:
        await help_command(message)
        return
    
    subcommand = parts[1].lower()
    
    # Обработка подкоманд без аргументов
    if subcommand in ["help", "list", "debug", "ping", "ping+", "ping-", "bring", "deadline"] and len(parts) == 2:
        if subcommand == "help":
            await help_command(message)
        elif subcommand == "list":
            await event_list_all(message)
        elif subcommand == "debug":
            await debug_events(message)
        elif subcommand == "ping":
            await event_ping_all(message)
        elif subcommand == "ping+":
            await event_ping_allow(message)
        elif subcommand == "ping-":
            await event_ping_deny(message)
        elif subcommand == "bring":
            await bring_data_from_file(message)
        elif subcommand == "deadline":
            await event_deadline_show(message)
        return
    
    # Для команды fix может быть без аргументов для отображения статуса
    if subcommand == "fix" and len(parts) == 2:
        await message.reply("❌ Укажите название события для фиксации позиции.\nИспользуйте: /event fix <название_события>")
        return
    
    # Для команды deadline с аргументом
    if subcommand == "deadline" and len(parts) >= 3:
        await event_deadline_set(message, parts[2])
        return
    
    # Для остальных команд нужны дополнительные аргументы
    if len(parts) < 3:
        await message.reply(
            f"❌ Неправильный формат команды.\n"
            f"Используйте: /event {subcommand} <название_события>"
        )
        return
    
    event_name = " ".join(parts[2:])
    
    if subcommand == "create":
        await event_create(message, event_name)
    elif subcommand == "reg":
        await event_register(message, event_name)
    elif subcommand == "pass":
        await event_pass(message, event_name)
    elif subcommand == "next":
        await event_next(message, event_name)
    elif subcommand == "list":
        await event_list_single(message, event_name)
    elif subcommand == "show":
        await event_show(message, event_name)
    elif subcommand == "drop":
        await event_drop(message, event_name)
    elif subcommand == "ping":
        await event_ping_single(message, event_name)
    elif subcommand == "fix":
        await event_fix_position(message, event_name)
    else:
        await message.reply("❌ Неизвестная подкоманда. Используйте /event help для списка команд.")

async def event_deadline_show(message: Message):
    """Показать текущие настройки дедлайна."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    max_future_days = get_max_future_days(chat_id)
    
    await message.reply(
        f"📅 Настройки создания событий:\n"
        f"• Текущий лимит: {max_future_days} дней вперед\n"
        f"• По умолчанию: {DEFAULT_MAX_FUTURE_DAYS} дней\n\n"
        f"Чтобы изменить лимит, используйте:\n"
        f"/event deadline X\n"
        f"где X - количество дней (от 1 до 365)\n\n"
        f"Пример: /event deadline 7 - можно создавать события за 7 дней вперед"
    )

async def event_deadline_set(message: Message, days_str: str):
    """Установить количество дней для создания событий вперед."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    try:
        days = int(days_str)
        
        # Проверяем валидность значения
        if days < 1:
            await message.reply("❌ Количество дней должно быть положительным числом.")
            return
        
        if days > 365:
            await message.reply("❌ Максимальное количество дней: 365.")
            return
        
        # Обновляем настройки
        chat_info = get_chat_info(chat_id)
        chat_info["max_future_days"] = days
        max_future_days_settings[chat_id] = days
        
        # Сохраняем изменения
        save_data_to_file()
        
        await message.reply(
            f"✅ Настройки обновлены!\n"
            f"Теперь можно создавать события за {days} дней вперед.\n\n"
            f"📅 Примеры допустимых дат:\n"
            f"• Сегодня: {datetime.now().strftime('%d.%m.%Y')}\n"
            f"• Максимум: {(datetime.now() + timedelta(days=days)).strftime('%d.%m.%Y')}"
        )
        
    except ValueError:
        await message.reply("❌ Неверный формат числа. Укажите целое число дней.")
    except Exception as e:
        logger.error(f"Ошибка при установке дедлайна: {e}")
        await message.reply("❌ Произошла ошибка при обновлении настроек.")

async def event_fix_position(message: Message, event_name: str):
    """Фиксация/разфиксация позиции пользователя в очереди."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    user_id = message.from_user.id
    
    event_data = get_event(chat_id, event_name)
    
    if not event_data:
        await message.reply(f"❌ Событие '{event_name}' не найдено.")
        return
    
    event = event_data["queue"]
    
    if user_id not in event:
        await message.reply(f"❌ Вы не зарегистрированы в событии '{event_name}'.")
        return
    
    # Получаем текущий статус фиксации
    username, position, current_fixed = event[user_id]
    new_fixed = not current_fixed
    
    # Обновляем статус фиксации
    event[user_id] = (username, position, new_fixed)
    
    # Сохраняем изменения
    save_data_to_file()
    
    if new_fixed:
        await message.reply(
            f"✅ Ваша позиция {position} в событии '{event_name}' теперь зафиксирована 🔒!\n"
            f"📝 Теперь другие участники не смогут поменяться с вами местами командой /event next."
        )
    else:
        await message.reply(
            f"✅ Ваша позиция {position} в событии '{event_name}' теперь разфиксирована!\n"
            f"📝 Теперь другие участники смогут поменяться с вами местами командой /event next."
        )

async def event_ping_allow(message: Message):
    """Разрешить пинговать себя командой /event ping."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    user_id = message.from_user.id
    
    # Убираем из запрещенных (если там есть)
    chat_info = get_chat_info(chat_id)
    ping_denied_users = chat_info.get("ping_denied_users", set())
    
    if user_id in ping_denied_users:
        ping_denied_users.remove(user_id)
    
    # Сохраняем изменения
    save_data_to_file()
    
    await message.reply(
        "✅ Вы разрешили пинговать себя командой /event ping.\n"
        "Теперь вы будете получать уведомления при массовом пийнге."
    )

async def event_ping_deny(message: Message):
    """Запретить пинговать себя командой /event ping."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    user_id = message.from_user.id
    
    # Добавляем в запрещенные
    chat_info = get_chat_info(chat_id)
    ping_denied_users = chat_info.get("ping_denied_users", set())
    ping_denied_users.add(user_id)
    
    # Сохраняем изменения
    save_data_to_file()
    
    await message.reply(
        "✅ Вы запретили пинговать себя командой /event ping.\n"
        "Теперь вы не будете получать уведомления при массовом пийнге."
    )

async def event_ping_all(message: Message):
    """Пинг всех авторизованных пользователей (member_users), кто есть в чате."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    # Проверяем, что команда используется в группе/чате
    if message.chat.type in ["private", "channel"]:
        await message.reply("❌ Эта команда работает только в группах и супергруппах.")
        return
    
    await send_ping_to_member_users(message.bot, message)

async def event_ping_single(message: Message, event_name: str):
    """Пинг участников конкретного события."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    event_data = get_event(chat_id, event_name)
    
    if not event_data:
        await message.reply(f"❌ Событие '{event_name}' не найдено.")
        return
    
    await send_ping_to_event_members(message.bot, event_data, message, event_name)

async def event_create(message: Message, args: str):
    """Создание события с датой и временем."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    user = message.from_user
    user_id = user.id
    
    # Парсим аргументы: название + дата + время
    pattern = r'^(.*?)\s+(\d{1,2}[./-]\d{1,2}[./-]\d{4})\s+(\d{1,2}[:.]\d{2})$'
    match = re.match(pattern, args.strip())
    
    if not match:
        await message.reply(
            "❌ Неправильный формат команды.\n"
            "Используйте: /event create <название> <дата> <время>\n"
            "Пример: /event create сдача практики по сетям 25.12.2025 19:30\n"
            "Форматы даты: 25.12.2025, 25/12/2025, 25-12-2025\n"
            "Формат времени: 19:30 или 19.30"
        )
        return
    
    event_name, date_str, time_str = match.groups()
    event_name = event_name.strip()
    
    # Валидация названия события
    is_valid, error_msg = validate_event_name(event_name)
    if not is_valid:
        await message.reply(f"❌ {error_msg}")
        return
    
    # Парсим дату и время
    event_datetime = parse_datetime(date_str, time_str)
    if not event_datetime:
        await message.reply(
            "❌ Неверный формат даты или времени.\n"
            "Проверьте правильность ввода."
        )
        return
    
    # Получаем максимальное количество дней для этого чата
    max_future_days = get_max_future_days(chat_id)
    
    # Проверяем, что событие не создается более чем за max_future_days вперед
    now = datetime.now()
    max_future_datetime = now + timedelta(days=max_future_days)
    
    if event_datetime > max_future_datetime:
        await message.reply(
            f"❌ Нельзя создать событие более чем за {max_future_days} дней вперед.\n"
            f"Максимальная дата: {max_future_datetime.strftime('%d.%m.%Y %H:%M')}\n\n"
            f"Используйте /event deadline чтобы изменить лимит."
        )
        return
    
    # Разрешаем создание событий за 12 часов до текущей даты
    min_past_datetime = now - timedelta(hours=12)
    
    if event_datetime < min_past_datetime:
        await message.reply(
            f"❌ Нельзя создать событие более чем за 12 часов до текущего времени.\n"
            f"Минимальная дата: {min_past_datetime.strftime('%d.%m.%Y %H:%M')}"
        )
        return
    
    # Проверяем, существует ли уже событие
    if get_event(chat_id, event_name):
        await message.reply(f"❌ Событие '{event_name}' уже существует.")
        return
    
    # Получаем информацию о чате
    chat_info = get_chat_info(chat_id, message.chat.title or "Без названия", message.chat.type)
    
    # Устанавливаем лимит участников равным количеству авторизованных пользователей
    max_participants = len(chat_info.get("member_users", set()))
    
    # Создаем информацию о создателе
    creator_fullname = user.first_name or ""
    if user.last_name:
        creator_fullname += f" {user.last_name}"
    
    # Создаем новое событие
    events = chat_info.get("events", {})
    events[event_name] = {
        "queue": OrderedDict(),
        "datetime": event_datetime,
        "creator_id": user_id,
        "creator_username": user.username or "",
        "creator_fullname": creator_fullname,
        "created_at": now,
        "max_participants": max_participants
    }
    
    # Сохраняем изменения
    save_data_to_file()
    
    await message.reply(
        f"✅ Событие '{event_name}' успешно создано!\n"
        f"👤 Создатель: @{user.username if user.username else creator_fullname}\n"
        f"📅 Дата и время: {event_datetime.strftime('%d.%m.%Y %H:%M')}\n"
        f"👥 Максимум участников: {max_participants} (по количеству авторизованных пользователей в этом чате)\n"
        f"Для регистрации используйте: /event reg {event_name}\n"
        f"⚠️ Событие будет автоматически удалено через сутки после указанной даты"
    )

async def event_register(message: Message, args: str):
    """Регистрация на событие с возможностью указать номер и фиксацию."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    user = message.from_user
    user_id = user.id
    username = user.username
    
    # Парсим аргументы: название + (опционально) номер
    parts = args.strip().split()
    if not parts:
        await message.reply("❌ Укажите название события.")
        return
    
    # Проверяем, указан ли номер
    requested_position = None
    fix_participant = False
    if len(parts) > 1:
        # Проверяем последний аргумент
        last_arg = parts[-1].lower()
        
        if last_arg == "fix":
            fix_participant = True
            parts = parts[:-1]  # Убираем "fix" из аргументов
            
            # Проверяем, есть ли номер перед "fix"
            if len(parts) > 1 and parts[-1].isdigit():
                requested_position = int(parts[-1])
                event_name = " ".join(parts[:-1])
            else:
                event_name = " ".join(parts)
        elif parts[-1].isdigit():
            requested_position = int(parts[-1])
            event_name = " ".join(parts[:-1])
        else:
            event_name = " ".join(parts)
    else:
        event_name = " ".join(parts)
    
    logger.info(f"Регистрация на '{event_name}' в чате {chat_id} для {user_id}, запрошенная позиция: {requested_position}, фиксация: {fix_participant}")
    
    event_data = get_event(chat_id, event_name)
    
    if not event_data:
        # Попробуем найти событие без учета регистра
        chat_info = get_chat_info(chat_id)
        events = chat_info.get("events", {})
        
        original_name = None
        for name in events:
            if name.lower() == event_name.lower():
                original_name = name
                break
        
        if original_name:
            event_data = events[original_name]
            event_name = original_name
        else:
            await message.reply(f"❌ Событие '{event_name}' не найдено.")
            return
    
    event = event_data["queue"]
    
    # Получаем текущее количество авторизованных пользователей в чате
    chat_info = get_chat_info(chat_id)
    member_users_count = len(chat_info.get("member_users", set()))
    
    # Обновляем max_participants если изменилось количество авторизованных пользователей
    if event_data.get("max_participants", 0) != member_users_count:
        event_data["max_participants"] = member_users_count
        logger.info(f"Обновлен max_participants для события '{event_name}' в чате {chat_id}: {member_users_count}")
    
    max_participants = event_data.get("max_participants", member_users_count)
    
    # Проверяем, не достигнут ли лимит участников
    if len(event) >= max_participants:
        await message.reply(
            f"❌ Невозможно зарегистрироваться на событие '{event_name}'.\n"
            f"Достигнут лимит участников: {max_participants}"
        )
        return
    
    # Проверяем, не зарегистрирован ли уже пользователь
    if user_id in event:
        current_position = event[user_id][1]
        current_fixed = event[user_id][2]
        fixed_text = " 🔒" if current_fixed else ""
        
        # Если пользователь хочет изменить фиксацию
        if fix_participant != current_fixed:
            event[user_id] = (username, current_position, fix_participant)
            save_data_to_file()
            
            if fix_participant:
                await message.reply(
                    f"✅ Вы теперь фиксированный участник в событии '{event_name}' под номером {current_position}.\n"
                    f"📝 Теперь другие участники будут перепрыгивать через вас командой /event next."
                )
            else:
                await message.reply(
                    f"✅ Вы теперь обычный участник в событии '{event_name}' под номером {current_position}.\n"
                    f"📝 Теперь другие участники могут поменяться с вами местами командой /event next."
                )
            return
        
        await message.reply(
            f"⚠️ Вы уже зарегистрированы в событии '{event_name}' "
            f"под номером {current_position}{fixed_text}."
        )
        return
    
    # Определяем позицию для регистрации
    if requested_position is not None:
        if requested_position < 1:
            await message.reply("❌ Номер позиции должен быть положительным числом.")
            return
        
        # Проверяем, не превышает ли запрошенная позиция максимум
        if max_participants > 0 and requested_position > max_participants:
            await message.reply(
                f"❌ Запрошенная позиция {requested_position} превышает максимально допустимую.\n"
                f"Максимальная позиция для этого события: {max_participants}"
            )
            return
        
        if not is_position_available(event_data, requested_position):
            # Находим ближайшую свободную позицию, но не превышающую максимум
            for i in range(requested_position, max_participants + 1 if max_participants > 0 else requested_position + 100):
                if is_position_available(event_data, i):
                    requested_position = i
                    break
            else:
                # Если все позиции до максимума заняты, находим первую свободную
                for i in range(1, max_participants + 1 if max_participants > 0 else 1000):
                    if is_position_available(event_data, i):
                        requested_position = i
                        break
                else:
                    await message.reply(
                        f"❌ Не удалось найти свободную позицию.\n"
                        f"Максимальная позиция для этого события: {max_participants if max_participants > 0 else 'не ограничена'}"
                    )
                    return
            
            await message.reply(
                f"⚠️ Запрошенная позиция занята. Регистрирую вас на позицию {requested_position}."
            )
    else:
        # Если номер не указан - на следующую свободную, но не превышая максимум
        requested_position = get_next_available_position(event_data)
        if max_participants > 0 and requested_position > max_participants:
            # Ищем первую свободную позицию в пределах максимума
            for i in range(1, max_participants + 1):
                if is_position_available(event_data, i):
                    requested_position = i
                    break
            else:
                await message.reply(
                    f"❌ Не удалось найти свободную позицию в пределах лимита.\n"
                    f"Максимальная позиция для этого события: {max_participants}"
                )
                return
    
    # Проверяем окончательную позицию
    if max_participants > 0 and requested_position > max_participants:
        await message.reply(
            f"❌ Не удалось найти свободную позицию в пределах лимита.\n"
            f"Максимальная позиция для этого события: {max_participants}"
        )
        return
    
    # Регистрируем пользователя
    event[user_id] = (username, requested_position, fix_participant)
    
    # Сохраняем изменения
    save_data_to_file()
    
    fixed_text = " 🔒" if fix_participant else ""
    reply_text = f"✅ Вы успешно зарегистрированы на событие '{event_name}' под номером {requested_position}{fixed_text}."
    
    if fix_participant:
        reply_text += f"\n📝 Вы фиксированный участник. Другие будут перепрыгивать через вас командой /event next."
    
    if event_data.get("datetime"):
        reply_text += f"\n📅 Дата и время: {event_data['datetime'].strftime('%d.%m.%Y %H:%M')}"
    
    reply_text += f"\n👥 Мест занято: {len(event)}/{max_participants if max_participants > 0 else '∞'}"
    
    await message.reply(reply_text)

async def event_pass(message: Message, event_name: str):
    """Выход из очереди события."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    user_id = message.from_user.id
    
    event_data = get_event(chat_id, event_name)
    
    if not event_data:
        await message.reply(f"❌ Событие '{event_name}' не найдено.")
        return
    
    event = event_data["queue"]
    
    if user_id not in event:
        await message.reply(f"❌ Вы не зарегистрированы в событии '{event_name}'.")
        return
    
    # Удаляем пользователя из события БЕЗ изменения позиций других участников
    removed_position = event[user_id][1]
    removed_fixed = event[user_id][2]
    del event[user_id]
    
    # НЕ перенумеровываем оставшихся участников - оставляем их позиции как есть
    
    # Сохраняем изменения
    save_data_to_file()
    
    fixed_text = " (фиксированный)" if removed_fixed else ""
    await message.reply(
        f"✅ Вы успешно вышли из события '{event_name}'.\n"
        f"📝 Бывшая позиция: {removed_position}{fixed_text}\n"
        f"👤 Позиция {removed_position} теперь свободна."
    )

async def event_next(message: Message, event_name: str):
    """Сдвинуть себя на позицию ниже в очереди, перепрыгивая через фиксированных участников."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    user_id = message.from_user.id
    
    event_data = get_event(chat_id, event_name)
    
    if not event_data:
        await message.reply(f"❌ Событие '{event_name}' не найдено.")
        return
    
    event = event_data["queue"]
    
    # Получаем текущее количество авторизованных пользователей в чате
    chat_info = get_chat_info(chat_id)
    member_users_count = len(chat_info.get("member_users", set()))
    
    # Обновляем max_participants если изменилось количество авторизованных пользователей
    if event_data.get("max_participants", 0) != member_users_count:
        event_data["max_participants"] = member_users_count
        logger.info(f"Обновлен max_participants для события '{event_name}' в чате {chat_id}: {member_users_count}")
    
    max_participants = event_data.get("max_participants", member_users_count)
    
    if user_id not in event:
        await message.reply(f"❌ Вы не зарегистрированы в событии '{event_name}'.")
        return
    
    # Получаем текущую позицию пользователя
    current_pos = event[user_id][1]
    current_fixed = event[user_id][2]
    
    # Начинаем поиск следующей доступной позиции
    target_pos = current_pos + 1
    jumped_over_fixed = False
    fixed_users_jumped = 0
    
    # Ищем следующую доступную позицию, перепрыгивая через фиксированных
    # Используем ограничение по максимальной позиции или ищем до разумного предела
    max_search_pos = max_participants if max_participants > 0 else current_pos + 100
    
    while target_pos <= max_search_pos:
        # Проверяем, свободна ли позиция
        if is_position_available(event_data, target_pos):
            # Позиция свободна - перемещаем пользователя
            event[user_id] = (event[user_id][0], target_pos, current_fixed)
            
            if jumped_over_fixed:
                await message.reply(
                    f"🔄 Вы переместились с позиции {current_pos} на позицию {target_pos}.\n"
                    f"✅ Перепрыгнули через {fixed_users_jumped} фиксированных участников 🔒."
                )
            else:
                await message.reply(
                    f"🔄 Вы переместились с позиции {current_pos} на позицию {target_pos}.\n"
                    f"✅ Позиция {target_pos} была свободна."
                )
            save_data_to_file()
            return
        else:
            # Позиция занята - проверяем, кто ее занимает
            target_user_id = None
            for uid, (_, pos, _) in event.items():
                if pos == target_pos:
                    target_user_id = uid
                    break
            
            if target_user_id:
                # Проверяем, фиксированный ли участник на этой позиции
                target_fixed = event[target_user_id][2]
                
                if not target_fixed:
                    # Если участник не фиксированный - меняемся с ним местами
                    event[user_id], event[target_user_id] = (event[user_id][0], target_pos, current_fixed), (event[target_user_id][0], current_pos, target_fixed)
                    
                    target_username = event[target_user_id][0]
                    
                    if jumped_over_fixed:
                        await message.reply(
                            f"🔄 Вы поменялись местами с @{target_username if target_username else 'участником ниже'}.\n"
                            f"📊 Перепрыгнули через {fixed_users_jumped} фиксированных участников 🔒.\n"
                            f"✅ Ваша новая позиция: {target_pos}"
                        )
                    else:
                        await message.reply(
                            f"🔄 Вы поменялись местами с @{target_username if target_username else 'участником ниже'}.\n"
                            f"✅ Ваша новая позиция: {target_pos}"
                        )
                    save_data_to_file()
                    return
                else:
                    # Участник фиксированный - перепрыгиваем через него
                    jumped_over_fixed = True
                    fixed_users_jumped += 1
                    target_pos += 1  # Пробуем следующую позицию
            else:
                # Не нашли пользователя на этой позиции (что-то пошло не так)
                target_pos += 1
    
    # Если дошли до конца и не нашли свободной позиции
    await message.reply(
        f"❌ Не удалось найти свободную позицию после позиции {current_pos}.\n"
        f"Максимальная позиция для поиска: {max_search_pos}\n"
        f"Вы остаетесь на позиции {current_pos}."
    )

async def event_list_all(message: Message):
    """Показать список всех мероприятий в текущем чате."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    # Очищаем старые события
    cleanup_old_events(chat_id)
    
    chat_info = get_chat_info(chat_id)
    events = chat_info.get("events", {})
    
    if not events:
        await message.reply("📭 В этом чате событий пока нет.")
        return
    
    lines = ["📊 Все события в этом чате:"]
    for name, event_data in events.items():
        participants_count = len(event_data["queue"])
        
        # Получаем текущее количество авторизованных пользователей в чате
        member_users_count = len(chat_info.get("member_users", set()))
        max_participants = event_data.get("max_participants", member_users_count)
        
        datetime_str = ""
        if event_data.get("datetime"):
            datetime_str = f" - {event_data['datetime'].strftime('%d.%m.%Y %H:%M')}"
        
        creator_name = f"@{event_data.get('creator_username', '')}" if event_data.get('creator_username') else event_data.get('creator_fullname', 'Создатель')
        lines.append(f"• \"{name}\" ({participants_count}/{max_participants if max_participants > 0 else '∞'} участников){datetime_str}\n  👤 Создал: {creator_name}")
    
    await message.reply("\n".join(lines))

async def event_list_single(message: Message, event_name: str):
    """Показать конкретное мероприятие с фиксированными участниками."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    event_data = get_event(chat_id, event_name)
    
    if not event_data:
        await message.reply(f"❌ Событие '{event_name}' не найдено в этом чате.")
        return
    
    event = event_data["queue"]
    event_datetime = event_data.get("datetime")
    
    # Получаем текущее количество авторизованных пользователей в чате
    chat_info = get_chat_info(chat_id)
    member_users_count = len(chat_info.get("member_users", set()))
    max_participants = event_data.get("max_participants", member_users_count)
    
    if not event:
        lines = [f"🎯 Событие: \"{event_name}\" пока пусто."]
    else:
        lines = [f"📋 Событие: \"{event_name}\""]
    
    if event_datetime:
        lines.append(f"📅 Дата и время: {event_datetime.strftime('%d.%m.%Y %H:%M')}")
    
    lines.append(f"👥 Участников: {len(event)}/{max_participants if max_participants > 0 else '∞'}")
    
    if event:
        lines.append("📝 Список участников:")
        sorted_items = sorted(event.items(), key=lambda x: x[1][1])
        
        for user_id, (username, position, fixed) in sorted_items:
            mention = f"@{username}" if username else f"Пользователь"
            fixed_mark = " 🔒" if fixed else ""
            lines.append(f"{position}. {mention}{fixed_mark}")
    
    await message.reply("\n".join(lines))

async def event_show(message: Message, event_name: str):
    """Показать участников события с упоминаниями."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    event_data = get_event(chat_id, event_name)
    
    if not event_data:
        await message.reply(f"❌ Событие '{event_name}' не найдено в этом чате.")
        return
    
    event = event_data["queue"]
    
    # Получаем текущее количество авторизованных пользователей в чате
    chat_info = get_chat_info(chat_id)
    member_users_count = len(chat_info.get("member_users", set()))
    max_participants = event_data.get("max_participants", member_users_count)
    
    if not event:
        await message.reply(f"🎯 Событие '{event_name}' пока пусто.")
        return
    
    # Собираем упоминания в порядке очереди
    mentions = []
    sorted_items = sorted(event.items(), key=lambda x: x[1][1])
    
    for user_id, (username, position, fixed) in sorted_items:
        fixed_mark = " 🔒" if fixed else ""
        if username:
            mentions.append(f"{position}. @{username}{fixed_mark}")
        else:
            mentions.append(f"{position}. 👤 Участник{fixed_mark}")
    
    creator_name = f"@{event_data.get('creator_username', '')}" if event_data.get('creator_username') else event_data.get('creator_fullname', 'Создатель')
    event_info = f"📋 Событие: \"{event_name}\"\n👤 Создатель: {creator_name}\n👥 Участников: {len(event)}/{max_participants if max_participants > 0 else '∞'}\n📝 Список:\n"
    
    await message.reply(event_info + "\n".join(mentions))

async def event_drop(message: Message, event_name: str):
    """Удалить событие."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    user_id = message.from_user.id
    
    event_data = get_event(chat_id, event_name)
    
    if not event_data:
        await message.reply(f"❌ Событие '{event_name}' не найдено в этом чате.")
        return
    
    # Проверяем, является ли пользователь создателем
    creator_id = event_data.get("creator_id")
    if creator_id and creator_id != user_id:
        await message.reply("❌ Вы не можете удалить это событие, так как не являетесь его создателем.")
        return
    
    # Удаляем событие
    chat_info = get_chat_info(chat_id)
    events = chat_info.get("events", {})
    
    # Находим оригинальное имя (с учетом регистра)
    original_name = None
    for name in events:
        if name.lower() == event_name.lower():
            original_name = name
            break
    
    if original_name:
        del events[original_name]
        
        # Сохраняем изменения
        save_data_to_file()
        
        await message.reply(f"✅ Событие '{original_name}' удалено из этого чата.")
    else:
        await message.reply("❌ Ошибка при удалении события.")

async def debug_events(message: Message):
    """Отладка - показать все события с деталями (без цифровых ID)."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    # Очищаем старые события
    cleaned = cleanup_old_events(chat_id)
    if cleaned > 0:
        logger.info(f"Очищено {cleaned} старых событий в чате {chat_id} перед отладкой")
    
    chat_info = get_chat_info(chat_id)
    chat_title = chat_info.get("chat_title", "Без названия")
    chat_type = chat_info.get("chat_type", "unknown")
    events = chat_info.get("events", {})
    member_users = chat_info.get("member_users", set())
    ping_denied_users = chat_info.get("ping_denied_users", set())
    max_future_days = chat_info.get("max_future_days", DEFAULT_MAX_FUTURE_DAYS)
    
    if not events:
        await message.reply("В этом чате нет событий")
        return
    
    lines = ["🔧 Отладка - все события в этом чате:"]
    lines.append(f"💬 Чат: {chat_title} ({chat_type}, ID: {chat_id})")
    
    for event_name, event_data in events.items():
        lines.append(f"\n\"{event_name}\":")
        
        # Информация о создателе
        creator_username = event_data.get("creator_username")
        creator_fullname = event_data.get("creator_fullname", "")
        if creator_username:
            creator_display = f"@{creator_username}"
        elif creator_fullname:
            creator_display = creator_fullname
        else:
            creator_display = "Неизвестно"
        lines.append(f"  👤 Создатель: {creator_display}")
        
        if event_data.get("datetime"):
            event_time = event_data['datetime']
            now = datetime.now()
            time_diff = event_time - now
            hours = int(time_diff.total_seconds() // 3600)
            minutes = int((time_diff.total_seconds() % 3600) // 60)
            time_str = f"{event_time.strftime('%d.%m.%Y %H:%M')}"
            if time_diff.total_seconds() > 0:
                time_str += f" (через {hours}ч {minutes}м)"
            else:
                time_str += f" (прошло {abs(hours)}ч {abs(minutes)}м назад)"
            lines.append(f"  📅 {time_str}")
        
        member_users_count = len(member_users)
        max_participants = event_data.get("max_participants", member_users_count)
        lines.append(f"  👥 Лимит участников: {max_participants if max_participants > 0 else '∞'} (авторизованных: {member_users_count})")
        
        event = event_data["queue"]
        if event:
            sorted_items = sorted(event.items(), key=lambda x: x[1][1])
            for user_id, (username, position, fixed) in sorted_items:
                mention = f"@{username}" if username else "Участник"
                fixed_mark = " 🔒" if fixed else ""
                lines.append(f"    {position}. {mention}{fixed_mark}")
        else:
            lines.append("  🎯 Пусто")
    
    # Добавляем информацию о настройках пинга
    lines.append(f"\n🔔 Настройки пинга в этом чате:")
    lines.append(f"  Авторизованных пользователей: {len(member_users)}")
    lines.append(f"  Запретили пинг: {len(ping_denied_users)} пользователей")
    
    # Добавляем информацию о настройках дедлайна
    lines.append(f"\n📅 Настройки создания событий:")
    lines.append(f"  Макс. дней вперед: {max_future_days} (по умолчанию: {DEFAULT_MAX_FUTURE_DAYS})")
    
    # Добавляем информацию о файле данных
    file_exists = os.path.exists(DATA_FILE)
    file_size = os.path.getsize(DATA_FILE) if file_exists else 0
    lines.append(f"\n💾 Файл данных:")
    lines.append(f"  Имя файла: {DATA_FILE}")
    lines.append(f"  Файл существует: {'✅ Да' if file_exists else '❌ Нет'}")
    if file_exists:
        lines.append(f"  Размер файла: {file_size} байт")
        lines.append(f"  Всего групповых чатов в базе: {len(chat_data)}")
    
    # Добавляем информацию о кэше участников
    if chat_id in chat_members_cache:
        cache_time = cache_last_updated.get(chat_id, datetime.min)
        cache_age = (datetime.now() - cache_time).total_seconds()
        lines.append(f"\n🗂️ Кэш участников этого чата:")
        lines.append(f"  В кэше: {len(chat_members_cache[chat_id])} участников")
        lines.append(f"  Обновлен: {int(cache_age // 60)} мин {int(cache_age % 60)} сек назад")
    
    await message.reply("\n".join(lines))

async def help_command(message: Message):
    """Показать справку по командам."""
    chat_id = message.chat.id
    
    if not await check_user_authorization(message):
        return
    
    # Первая часть справки (основные команды)
    help_text_part1 = f"""
🤖 <b>Бот управления событиями</b>

<b>Важная информация:</b>
• Этот бот работает только в группах и супергруппах
• Доступ к боту имеют только авторизованные пользователи
• Чтобы стать авторизованным, используйте команду /start в группе
• Каждая группа имеет свои отдельные события и настройки
• События созданные в одной группе не видны в других группах
• Максимальное количество участников в событии равно количеству авторизованных пользователей в этой группе
• Лимит участников автоматически обновляется при изменении количества авторизованных пользователей
• Запрещены спецсимволы в названиях событий: &lt;, &gt;, &quot;, &apos;, &amp;, /, \\, [], {{}}, (), @, #, $, %, ^, *, +, =, |, ~, `, ;, :

<b>Основные команды:</b>

📌 <b>Создание событий:</b>
<code>/event create название дата время</code> - создать новое событие
• Форматы даты: 25.12.2025, 25/12/2025, 25-12-2025
• Формат времени: 19:30 или 19.30
• Пример: <code>/event create сдача практики по сетям 25.12.2025 19:30</code>
• Нельзя создать событие более чем за {DEFAULT_MAX_FUTURE_DAYS} дней вперед (по умолчанию)
• Можно создать событие за 12 часов до текущего времени
• Максимальная длина названия: {MAX_EVENT_NAME_LENGTH} символов
• Лимит участников равен количеству авторизованных пользователей в этой группе
• Запрещены спецсимволы в названии события

📋 <b>Работа с событиями:</b>
<code>/event reg название [номер] [fix]</code> - зарегистрироваться на событие
• Если номер не указан - займет первую свободную позицию
• Если номер занят - займет ближайшую свободную
• Добавьте <code>fix</code> в конце, чтобы стать фиксированным участником
• Номер позиции не может превышать лимит участников события
• Примеры: 
  <code>/event reg сдача практики по сетям 3</code>
  <code>/event reg сдача практики по сетям 3 fix</code>
  <code>/event reg сдача практики по сетям fix</code>

<code>/event pass название</code> - выйти из очереди события
• После выхода позиция становится свободной
• Позиции других участников НЕ изменяются

<code>/event next название</code> - сдвинуться на позицию ниже в очереди, перепрыгивая через фиксированных
<code>/event show название</code> - показать участников с упоминаниями
<code>/event drop название</code> - удалить событие (только для создателя)
<code>/event fix название</code> - фиксировать/разфиксировать свою позицию в очереди
"""
    
    # Вторая часть справки (остальные команды)
    help_text_part2 = f"""
🔔 <b>Настройки пинга:</b>
<code>/event ping+</code> - разрешить пинговать себя (по умолчанию разрешено всем)
<code>/event ping-</code> - запретить пинговать себя

🔔 <b>Пинг участников:</b>
<code>/event ping</code> - пинг всех авторизованных участников (кто есть в беседе, кроме запретивших)
<code>/event ping название</code> - пинг участников конкретного события

📅 <b>Настройки дедлайна:</b>
<code>/event deadline</code> - показать текущие настройки
<code>/event deadline X</code> - установить количество дней для создания событий вперед (1-365)
• По умолчанию: {DEFAULT_MAX_FUTURE_DAYS} дней
• Пример: <code>/event deadline 7</code> - можно создавать события за 7 дней вперед

📊 <b>Просмотр событий:</b>
<code>/event list</code> - показать все события в этой группе
<code>/event list название</code> - показать конкретное событие (с фиксированными участниками 🔒)
<code>/event debug</code> - отладочная информация (без ID)

💾 <b>Управление данными:</b>
<code>/event bring</code> - перезагрузить данные из файла (полная замена)

<b>Фиксированные позиции:</b>
• Каждый участник может зафиксировать свою позицию командой <code>/event fix название</code>
• Фиксированных участников (🔒) команда <code>/event next</code> перепрыгивает
• Чтобы стать фиксированным при регистрации: <code>/event reg название fix</code>
• Чтобы изменить статус фиксации после регистрации: <code>/event fix название</code>

<b>Ограничения:</b>
• Название события: макс. {MAX_EVENT_NAME_LENGTH} символов
• Запрещены спецсимволы в названиях событий
• Лимит участников: равен количеству авторизованных пользователей в этой группе
• <code>/event next</code>: перепрыгивает через фиксированных участников
• Регистрация: позиции ограничены лимитом участников события

<b>Примечания:</b>
• Только авторизованные пользователи могут использовать бота
• Название события может содержать пробелы
• Регистрация на занятый номер автоматически переназначается
• При выходе из очереди (pass) позиции других участников НЕ изменяются
• События автоматически удаляются через 24 часа после указанной даты
• По умолчанию все участники могут получать пинг
• Чтобы отключить пинг, используйте <code>/event ping-</code>
• Все данные сохраняются в файл {DATA_FILE}
• <code>/event ping</code> пингует только авторизованных пользователей этой группы
• Каждая группа имеет отдельные события и настройки
• Бот не работает в личных чатах!
"""
    
    try:
        # Отправляем первую часть
        await message.reply(help_text_part1, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        
        # Отправляем вторую часть
        await message.reply(help_text_part2, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        
    except Exception as e:
        logger.error(f"Ошибка при отправке справки: {e}")
        # Если ошибка связана с HTML-форматированием, отправляем простой текст
        simple_text_part1 = f"""🤖 Бот управления событиями

Основные команды (часть 1/2):

/event create название дата время - создать событие
/event reg название [номер] [fix] - зарегистрироваться
/event pass название - выйти из очереди
/event next название - сдвинуться вниз
/event show название - показать участников
/event drop название - удалить событие
/event fix название - зафиксировать позицию"""
        
        simple_text_part2 = f"""Основные команды (часть 2/2):

/event ping - пинг всех
/event ping название - пинг события
/event ping+ - разрешить пинг
/event ping- - запретить пинг
/event deadline - настройки дедлайна
/event list - список событий
/event debug - отладка
/event bring - перезагрузить данные

Полную справку см. в документации бота."""
        
        try:
            await message.reply(simple_text_part1)
            await message.reply(simple_text_part2)
        except Exception as e2:
            logger.error(f"Ошибка при отправке простой справки: {e2}")
            await message.reply("❌ Не удалось отправить справку. Слишком длинное сообщение.")

async def start_command(message: Message):
    """Обработчик команды /start - добавляет пользователя в авторизованные для этого чата."""
    chat_id = message.chat.id
    user = message.from_user
    user_id = user.id
    
    # Проверяем, что это групповой чат
    if chat_id > 0:
        await message.reply(
            "❌ Этот бот работает только в группах и супергруппах!\n\n"
            "🤖 Что делать:\n"
            "1. Добавьте меня в группу или супергруппу\n"
            "2. Дайте мне права администратора для корректной работы\n"
            "3. Используйте команду /start в группе для авторизации\n\n"
            "📋 Основные возможности бота:\n"
            "• Создание очередей/событий\n"
            "• Регистрация участников\n"
            "• Управление очередями\n"
            "• Пинг участников\n"
            "• Фиксированные позиции"
        )
        return
    
    # Получаем информацию о чате
    chat_info = get_chat_info(chat_id, message.chat.title or "Без названия", message.chat.type)
    member_users = chat_info.get("member_users", set())
    
    if user_id in member_users:
        await message.reply(
            f"👋 Вы уже авторизованы в этой группе, {user.first_name or 'пользователь'}!\n"
            f"Используйте /event help для списка команд."
        )
        return
    
    # Добавляем пользователя в авторизованные для этого чата
    member_users.add(user_id)
    
    # Сохраняем изменения
    save_data_to_file()
    
    # Получаем информацию о пользователе для приветствия
    user_name = user.first_name or ""
    if user.last_name:
        user_name += f" {user.last_name}"
    
    if not user_name:
        user_name = "пользователь"
    
    await message.reply(
        f"✅ Добро пожаловать, {user_name}!\n"
        f"Вы успешно авторизованы в этой группе.\n\n"
        f"📋 Теперь вы можете использовать все команды бота в этой группе.\n"
        f"Для начала используйте /event help для списка команд.\n\n"
        f"🔔 Важная информация:\n"
        f"• Теперь вы можете регистрироваться на события в этой группе\n"
        f"• Лимит участников в событиях равен количеству авторизованных пользователей в этой группе\n"
        f"• По умолчанию вы можете получать пинг от других участников этой группы\n"
        f"• Используйте /event ping- если хотите отключить пинг в этой группе\n"
        f"• Запрещены спецсимволы в названиях событий\n"
        f"• По умолчанию можно создавать события за {DEFAULT_MAX_FUTURE_DAYS} дней вперед\n"
        f"• Используйте /event deadline чтобы изменить этот лимит\n\n"
        f"📊 Статистика этой группы:\n"
        f"• Название группы: {chat_info.get('chat_title', 'Без названия')}\n"
        f"• Авторизованных пользователей: {len(member_users)}\n"
        f"• Событий в этой группе: {len(chat_info.get('events', {}))}"
    )

# --- Основная функция ---
async def main():
    """Запуск бота."""
    # Вставьте ваш токен от BotFather
    TOKEN = "your token"
    
    # Загружаем данные из файла
    print(f"🔍 Загружаем данные из файла {DATA_FILE}...")
    success = load_data_from_file()
    if not success:
        print(f"⚠️ Не удалось загрузить данные из {DATA_FILE}. Используем пустые данные.")
        print(f"📝 Будет создан новый файл при сохранении.")
    
    # Регистрируем сохранение данных при завершении
    atexit.register(save_data_to_file)
    
    # Создаем экземпляры бота и диспетчера
    bot = Bot(token=TOKEN)
    dp = Dispatcher()
    
    # Регистрируем обработчики команд
    dp.message.register(start_command, Command("start"))
    dp.message.register(event_command, Command("event"))
    dp.message.register(help_command, Command("help"))  # Оставляем для совместимости
    
    # Запускаем бота
    print("🤖 Бот запущен...")
    print(f"💬 Загружено групповых чатов: {len(chat_data)}")
    
    # Статистика по всем чатам
    total_events = 0
    total_members = 0
    for chat_id, chat_info in chat_data.items():
        chat_title = chat_info.get("chat_title", "Без названия")
        chat_type = chat_info.get("chat_type", "unknown")
        events_count = len(chat_info.get("events", {}))
        members_count = len(chat_info.get("member_users", set()))
        max_future_days = chat_info.get("max_future_days", DEFAULT_MAX_FUTURE_DAYS)
        total_events += events_count
        total_members += members_count
        if events_count > 0 or members_count > 0:
            print(f"  Группа {chat_title} (ID: {chat_id}, {chat_type}): {events_count} событий, {members_count} участников, макс. дней: {max_future_days}")
    
    print(f"📊 Всего событий: {total_events}")
    print(f"👥 Всего авторизованных пользователей: {total_members}")
    print(f"📝 Максимальная длина названия: {MAX_EVENT_NAME_LENGTH} символов")
    print(f"🚫 Запрещенные символы в названиях: {SPECIAL_CHARS_PATTERN}")
    print(f"📅 Дефолтный дедлайн: {DEFAULT_MAX_FUTURE_DAYS} дней вперед")
    print(f"👥 Лимит участников: равен количеству авторизованных пользователей в каждой группе")
    print(f"🔒 Фиксированные позиции: активны (команда next перепрыгивает через фиксированных)")
    print(f"💾 Сохранение данных: только для групповых чатов")
    print(f"🚫 Личные чаты: блокируются с сообщением об ошибке")
    print(f"👤 Пинг без цифровых ID: исправлен для пользователей без username")
    print("💾 Атомарное сохранение данных активировано")
    print("🔄 Автоматическая очистка старых событий активирована")
    print("🔐 Доступ только для авторизованных пользователей в каждой группе")
    print("💬 Разделение по группам: активное (каждая группа имеет свои события)")
    print("🔄 Автообновление лимита участников: активное при регистрации/перемещении")
    print("🗂️ Кэш участников чата: активирован (только авторизованные пользователи)")
    print("🔄 Команда pass: удаляет пользователя без изменения позиций других участников")
    print("🛡️ Защита от создания событий в прошлом: активирована (за 12 часов)")
    print("⏰ Можно создавать события за 12 часов до текущего времени")
    
    try:
        await dp.start_polling(bot)
    except Exception as e:
        logger.error(f"Ошибка при запуске бота: {e}")
        print(f"❌ Ошибка при запуске бота: {e}")
    finally:
        # Сохраняем данные при завершении
        print("\n💾 Сохраняем данные перед завершением...")
        save_data_to_file()

if __name__ == "__main__":
    asyncio.run(main())







    
