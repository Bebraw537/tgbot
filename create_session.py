"""
Одноразовый скрипт: создаёт файл-сессию Telethon для твоего личного Telegram-аккаунта.
Запускается один раз вручную, спросит номер телефона и код из Telegram (и пароль 2FA,
если он включён). После успешного входа создастся файл checker.session — его дальше
использует bot.py для точной проверки занятости юзернеймов через MTProto
(functions.account.CheckUsernameRequest — тот же метод, которым сам Telegram-клиент
проверяет ник, когда ты меняешь его в настройках).

Запуск:
    pip install telethon
    python3 create_session.py
"""

import asyncio
from telethon import TelegramClient

# Вставь сюда свои api_id и api_hash с https://my.telegram.org/apps
API_ID = 34997351
API_HASH = "7643fbeb9e18cd8fc8a2fb032953ed4a"

SESSION_NAME = "checker"  # создаст файл checker.session рядом со скриптом


async def main():
    client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
    await client.start()  # спросит номер телефона, код из Telegram, пароль 2FA если есть
    me = await client.get_me()
    print(f"✅ Успешный вход как {me.first_name} (@{me.username}, ID: {me.id})")
    print(f"Файл сессии создан: {SESSION_NAME}.session — положи его рядом с bot.py")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
