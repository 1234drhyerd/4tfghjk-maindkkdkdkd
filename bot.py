import os
import logging
import threading
import asyncio
from http.server import HTTPServer, BaseHTTPRequestHandler

import aiohttp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError

# ============================================================
#  КОНФИГУРАЦИЯ (Environment Variables на Render)
# ============================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
TG_API_ID = int(os.getenv("TG_API_ID", "0") or 0)
TG_API_HASH = os.getenv("TG_API_HASH", "")

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL_NAME = os.getenv("OPENROUTER_MODEL", "meta-llama/llama-3.1-8b-instruct:free")

# ============================================================
#  ЛОГИРОВАНИЕ
# ============================================================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ============================================================
#  ХРАНИЛИЩЕ
# ============================================================
users_db = {}       # user_id -> {accounts, ai_prompt, ai_active, selected}
login_state = {}    # user_id -> {step, phone, client, phone_code_hash}

# ============================================================
#  KEEP-ALIVE СЕРВЕР (для Render + UptimeRobot)
# ============================================================
class KeepAliveHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_keep_alive_server():
    port = int(os.getenv("PORT", "8080"))
    server = HTTPServer(("0.0.0.0", port), KeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Keep-alive server started on port %s", port)


# ============================================================
#  OPENROUTER AI
# ============================================================
async def call_openrouter(system_prompt: str, user_message: str) -> str:
    if not OPENROUTER_API_KEY:
        return "⚠️ Не задан OPENROUTER_API_KEY."

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://render.com",
        "X-Title": "Telegram Account Manager Bot",
    }
    payload = {
        "model": MODEL_NAME,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ],
    }

    try:
        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(OPENROUTER_URL, headers=headers, json=payload) as resp:
                data = await resp.json()
                if resp.status == 200:
                    return data["choices"][0]["message"]["content"]
                err = data.get("error", {})
                err_msg = err.get("message", str(data))
                logger.error("OpenRouter HTTP %s | model=%s | %s", resp.status, MODEL_NAME, err_msg)
                return f"❌ Ошибка API ({resp.status}): {err_msg}"
    except asyncio.TimeoutError:
        return "⏱ Таймаут запроса к OpenRouter."
    except Exception as e:
        logger.exception("OpenRouter connection error")
        return f"Ошибка соединения: {e}"


# ============================================================
#  БОТ
# ============================================================
class AccountManagerBot:
    def __init__(self):
        self.app = Application.builder().token(BOT_TOKEN).build()
        self._register_handlers()
        start_keep_alive_server()

    def _get_user(self, user_id: int) -> dict:
        if user_id not in users_db:
            users_db[user_id] = {
                "accounts": {},
                "ai_prompt": "Ты полезный ассистент. Отвечай кратко и по делу.",
                "ai_active": False,
                "selected": None,
            }
        return users_db[user_id]

    def _register_handlers(self):
        self.app.add_handler(CommandHandler("start", self.start))
        self.app.add_handler(CommandHandler("login", self.login_start))
        self.app.add_handler(CommandHandler("cancel", self.cancel_login))
        self.app.add_handler(CommandHandler("accounts", self.list_accounts))
        self.app.add_handler(CommandHandler("select", self.select_account))
        self.app.add_handler(CommandHandler("me", self.me_info))
        self.app.add_handler(CommandHandler("status", self.account_status))
        self.app.add_handler(CommandHandler("clear", self.clear_dialogs))
        self.app.add_handler(CommandHandler("2fa", self.set_2fa))
        self.app.add_handler(CommandHandler("ai_on", self.ai_on))
        self.app.add_handler(CommandHandler("ai_off", self.ai_off))
        self.app.add_handler(CommandHandler("set_prompt", self.set_prompt))
        self.app.add_handler(CallbackQueryHandler(self.button_callback))
        self.app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self.message_handler)
        )

    # ---------- /start ----------
    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = self._get_user(update.effective_user.id)
        keyboard = [
            [InlineKeyboardButton("🔐 Войти в аккаунт", callback_data="login")],
            [
                InlineKeyboardButton("🤖 AI Вкл", callback_data="ai_on"),
                InlineKeyboardButton("AI Выкл", callback_data="ai_off"),
            ],
            [InlineKeyboardButton("📋 Мои аккаунты", callback_data="accounts")],
        ]
        status = "✅ активен" if user["ai_active"] else "❌ выключен"
        await update.message.reply_text(
            "👋 <b>Менеджер аккаунтов Telegram</b>\n\n"
            f"Аккаунтов: <b>{len(user['accounts'])}</b>\n"
            f"AI-менеджер: <b>{status}</b>\n"
            f"Выбранный аккаунт: <b>{user['selected'] or '—'}</b>\n\n"
            "Как добавить аккаунт: нажмите <b>🔐 Войти в аккаунт</b> или /login.\n"
            "Бот попросит номер → код → пароль 2FA (если установлен).",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="HTML",
        )

    # ---------- /login ----------
    async def login_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user_id = update.effective_user.id
        if user_id in login_state:
            await update.message.reply_text(
                "⚠️ Уже идёт процесс входа. Отправьте /cancel чтобы отменить."
            )
            return
        if not TG_API_ID or not TG_API_HASH:
            await update.message.reply_text(
                "❌ Не заданы TG_API_ID / TG_API_HASH в переменных окружения Render."
            )
            return
        login_state[user_id] = {"step": "phone"}
        await update.message.reply_text(
            "📱 Введите номер телефона в формате <code>+79991234567</code>\n"
            "(/cancel чтобы отменить)",
            parse_mode="HTML",
        )

    # ---------- /cancel ----------
    async def cancel_login(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user_id = update.effective_user.id
        state = login_state.pop(user_id, None)
        if state and state.get("client"):
            try:
                await state["client"].disconnect()
            except Exception:
                pass
        await update.message.reply_text("❌ Вход отменён.")

    # ---------- главный обработчик сообщений ----------
    async def message_handler(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user_id = update.effective_user.id
        text = (update.message.text or "").strip()

        # Приоритет — активный процесс входа
        if user_id in login_state:
            state = login_state[user_id]
            if state["step"] == "phone":
                await self._login_phone(update, context, text)
                return
            if state["step"] == "code":
                await self._login_code(update, context, text)
                return
            if state["step"] == "2fa":
                await self._login_2fa(update, context, text)
                return

        # Иначе — обычное общение с AI
        user = self._get_user(user_id)
        if user["ai_active"]:
            thinking = await update.message.reply_text("…")
            answer = await call_openrouter(user["ai_prompt"], text)
            try:
                await thinking.edit_text(answer)
            except Exception:
                await update.message.reply_text(answer)

    # ---------- шаг 1: телефон ----------
    async def _login_phone(self, update: Update, context: ContextTypes.DEFAULT_TYPE, phone: str):
        user_id = update.effective_user.id
        phone = phone.replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
        if not phone.startswith("+"):
            phone = "+" + phone

        client = TelegramClient(StringSession(), TG_API_ID, TG_API_HASH)
        try:
            await client.connect()
            sent = await client.send_code_request(phone)
            login_state[user_id] = {
                "step": "code",
                "phone": phone,
                "client": client,
                "phone_code_hash": sent.phone_code_hash,
            }
            await update.message.reply_text(
                f"📨 Код отправлен на <b>{phone}</b>.\n\n"
                "Введите код из Telegram (или SMS):\n"
                "(/cancel чтобы отменить)",
                parse_mode="HTML",
            )
        except Exception as e:
            try:
                await client.disconnect()
            except Exception:
                pass
            login_state.pop(user_id, None)
            await update.message.reply_text(f"❌ Ошибка отправки кода: {e}")

    # ---------- шаг 2: код ----------
    async def _login_code(self, update: Update, context: ContextTypes.DEFAULT_TYPE, code: str):
        user_id = update.effective_user.id
        state = login_state[user_id]
        client = state["client"]
        code = code.replace(" ", "").replace("-", "")

        try:
            await client.sign_in(
                phone=state["phone"],
                code=code,
                phone_code_hash=state["phone_code_hash"],
            )
        except SessionPasswordNeededError:
            state["step"] = "2fa"
            await update.message.reply_text(
                "🔐 Введите пароль двухфакторной аутентификации:\n"
                "(/cancel чтобы отменить)"
            )
            return
        except Exception as e:
            await update.message.reply_text(f"❌ Ошибка входа: {e}\nПопробуйте ввести код ещё раз.")
            return

        await self._finish_login(update, context, client, state["phone"])

    # ---------- шаг 3: 2FA ----------
    async def _login_2fa(self, update: Update, context: ContextTypes.DEFAULT_TYPE, password: str):
        user_id = update.effective_user.id
        state = login_state[user_id]
        client = state["client"]
        try:
            await client.sign_in(password=password)
        except Exception as e:
            await update.message.reply_text(f"❌ Неверный пароль: {e}\nПопробуйте ещё раз.")
            return

        await self._finish_login(update, context, client, state["phone"])

    # ---------- финал входа ----------
    async def _finish_login(self, update, context, client, phone):
        user_id = update.effective_user.id
        try:
            me = await client.get_me()
            session_str = client.session.save()
            user = self._get_user(user_id)
            user["accounts"][phone] = {"session": session_str}
            if user["selected"] is None:
                user["selected"] = phone
            await update.message.reply_text(
                f"✅ <b>Успешный вход!</b>\n\n"
                f"👤 {me.first_name or ''} {me.last_name or ''}\n"
                f"🆔 <code>{me.id}</code>\n"
                f"📞 {phone}\n"
                f"🔗 @{me.username or '—'}\n\n"
                "Аккаунт сохранён.\n"
                "Команды: /accounts, /me " + phone + ", /status " + phone,
                parse_mode="HTML",
            )
        except Exception as e:
            await update.message.reply_text(f"⚠️ Ошибка сохранения: {e}")
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
            login_state.pop(user_id, None)

    # ---------- /accounts ----------
    async def list_accounts(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = self._get_user(update.effective_user.id)
        if not user["accounts"]:
            await update.message.reply_text("Нет аккаунтов. Используйте /login.")
            return
        lines = [f"{'⭐' if p == user['selected'] else '•'} {p}" for p in user["accounts"]]
        await update.message.reply_text("Аккаунты:\n" + "\n".join(lines))

    # ---------- /select ----------
    async def select_account(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await update.message.reply_text("Использование: /select <phone>")
            return
        phone = context.args[0]
        user = self._get_user(update.effective_user.id)
        if phone not in user["accounts"]:
            await update.message.reply_text("Аккаунт не найден.")
            return
        user["selected"] = phone
        await update.message.reply_text(f"⭐ Выбран аккаунт {phone}.")

    # ---------- /me ----------
    async def me_info(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await update.message.reply_text("Использование: /me <phone>")
            return
        phone = context.args[0]
        user = self._get_user(update.effective_user.id)
        acc = user["accounts"].get(phone)
        if not acc:
            await update.message.reply_text("Аккаунт не найден.")
            return
        try:
            client = TelegramClient(StringSession(acc["session"]), TG_API_ID, TG_API_HASH)
            await client.connect()
            if not await client.is_user_authorized():
                await update.message.reply_text("❌ Сессия не авторизована. Войдите заново через /login.")
                await client.disconnect()
                return
            me = await client.get_me()
            await update.message.reply_text(
                f"👤 <b>{me.first_name or ''} {me.last_name or ''}</b>\n"
                f"ID: <code>{me.id}</code>\n"
                f"Username: @{me.username or '—'}\n"
                f"Phone: {me.phone or phone}",
                parse_mode="HTML",
            )
            await client.disconnect()
        except Exception as e:
            await update.message.reply_text(f"Ошибка: {e}")

    # ---------- /status ----------
    async def account_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await update.message.reply_text("Использование: /status <phone>")
            return
        phone = context.args[0]
        user = self._get_user(update.effective_user.id)
        acc = user["accounts"].get(phone)
        if not acc:
            await update.message.reply_text("Аккаунт не найден.")
            return
        try:
            client = TelegramClient(StringSession(acc["session"]), TG_API_ID, TG_API_HASH)
            await client.connect()
            if not await client.is_user_authorized():
                await update.message.reply_text("❌ Сессия не авторизована.")
                await client.disconnect()
                return
            spambot = await client.get_entity("SpamBot")
            await client.send_message(spambot, "/start")
            await asyncio.sleep(3)
            msgs = await client.get_messages(spambot, limit=1)
            text = msgs[0].text if msgs else "Нет ответа от SpamBot."
            await update.message.reply_text(f"📋 Статус {phone}:\n\n{text}")
            await client.disconnect()
        except Exception as e:
            await update.message.reply_text(f"Ошибка проверки: {e}")

    # ---------- /clear ----------
    async def clear_dialogs(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await update.message.reply_text("Использование: /clear <phone>")
            return
        phone = context.args[0]
        user = self._get_user(update.effective_user.id)
        acc = user["accounts"].get(phone)
        if not acc:
            await update.message.reply_text("Аккаунт не найден.")
            return
        try:
            client = TelegramClient(StringSession(acc["session"]), TG_API_ID, TG_API_HASH)
            await client.connect()
            if not await client.is_user_authorized():
                await update.message.reply_text("❌ Сессия не авторизована.")
                await client.disconnect()
                return
            await client.delete_dialogs()
            await update.message.reply_text(f"🧹 Переписки {phone} очищены.")
            await client.disconnect()
        except Exception as e:
            await update.message.reply_text(f"Ошибка очистки: {e}")

    # ---------- /2fa ----------
    async def set_2fa(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if len(context.args) < 2:
            await update.message.reply_text("Использование: /2fa <phone> <password>")
            return
        phone = context.args[0]
        password = " ".join(context.args[1:])
        user = self._get_user(update.effective_user.id)
        acc = user["accounts"].get(phone)
        if not acc:
            await update.message.reply_text("Аккаунт не найден.")
            return
        try:
            client = TelegramClient(StringSession(acc["session"]), TG_API_ID, TG_API_HASH)
            await client.connect()
            if not await client.is_user_authorized():
                await update.message.reply_text("❌ Сессия не авторизована.")
                await client.disconnect()
                return
            await client.edit_2fa(new_password=password)
            await update.message.reply_text(f"🔐 2FA для {phone} установлен.")
            await client.disconnect()
        except Exception as e:
            await update.message.reply_text(f"Ошибка установки 2FA: {e}")

    # ---------- AI ----------
    async def ai_on(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = self._get_user(update.effective_user.id)
        user["ai_active"] = True
        await update.message.reply_text("🤖 AI-менеджер включён.")

    async def ai_off(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = self._get_user(update.effective_user.id)
        user["ai_active"] = False
        await update.message.reply_text("AI-менеджер выключен.")

    async def set_prompt(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = self._get_user(update.effective_user.id)
        prompt = " ".join(context.args)
        if not prompt:
            await update.message.reply_text("Использование: /set_prompt <текст>")
            return
        user["ai_prompt"] = prompt
        await update.message.reply_text(f"✅ Промпт обновлён:\n{prompt}")

    # ---------- кнопки ----------
    async def button_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        await query.answer()
        user_id = query.from_user.id
        user = self._get_user(user_id)

        if query.data == "login":
            await query.edit_message_text(
                "📱 Отправьте номер телефона командой /login и введите его в чат."
            )
            # Автоматически запускаем флоу
            if user_id not in login_state and TG_API_ID and TG_API_HASH:
                login_state[user_id] = {"step": "phone"}
                await query.message.reply_text(
                    "📱 Введите номер телефона в формате <code>+79991234567</code>:",
                    parse_mode="HTML",
                )
        elif query.data == "ai_on":
            user["ai_active"] = True
            await query.edit_message_text("🤖 AI-менеджер включён.")
        elif query.data == "ai_off":
            user["ai_active"] = False
            await query.edit_message_text("AI-менеджер выключен.")
        elif query.data == "accounts":
            if not user["accounts"]:
                await query.edit_message_text("Нет аккаунтов. Используйте /login.")
            else:
                lines = [f"{'⭐' if p == user['selected'] else '•'} {p}" for p in user["accounts"]]
                await query.edit_message_text("Аккаунты:\n" + "\n".join(lines))

    # ---------- запуск ----------
    def run(self):
        logger.info("Бот запущен. Модель: %s", MODEL_NAME)
        self.app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    if not BOT_TOKEN:
        raise SystemExit("❌ Не задан BOT_TOKEN")
    if not TG_API_ID or not TG_API_HASH:
        logger.warning("⚠️ TG_API_ID / TG_API_HASH не заданы — вход в аккаунты не работает.")
    if not OPENROUTER_API_KEY:
        logger.warning("⚠️ OPENROUTER_API_KEY не задан — AI не работает.")

    bot = AccountManagerBot()
    bot.run()