import json
import os
from urllib.parse import quote
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
WEBAPP_BASE_URL = os.getenv("WEBAPP_URL", "https://da12122929-dev.github.io/habesha-bingo/")
WEBAPP_VERSION = os.getenv("WEBAPP_VERSION", "20261201")

STAKES = [10, 20, 50, 100]
BASE_WIN = {10: 18, 20: 36, 50: 90, 100: 180}

TELEBIRR_NUMBER = "0935003385"
CBE_ACCOUNT = "1000716855458"
RECEIVER_NAME = "Daniel Gebreslase"
MIN_DEPOSIT = 20

user_balances = {}


def get_balance(user_id: int) -> int:
    if user_id not in user_balances:
        user_balances[user_id] = 100
    return user_balances[user_id]


def calc_win(stake: int) -> int:
    return BASE_WIN.get(stake, int(stake * 1.8))


def build_webapp_url(user_id: int) -> str:
    bal = get_balance(user_id)
    base_url = WEBAPP_BASE_URL.rstrip("/") + "/"
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}bal={bal}&v={WEBAPP_VERSION}"


def main_reply_menu(user_id: int) -> ReplyKeyboardMarkup:
    url = build_webapp_url(user_id)
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("🎮 Open Habesha Games", web_app=WebAppInfo(url=url))],
            [KeyboardButton("🏆 Bingo Stakes & Win"), KeyboardButton("💰 Balance")],
            [KeyboardButton("💳 Deposit (20+ ETB)"), KeyboardButton("💸 Withdraw")],
        ],
        resize_keyboard=True,
    )


def payment_options_text(bal: int) -> str:
    return (
        f"💳 **የክፍያ አማራጮች (ዝቅተኛ {MIN_DEPOSIT} ETB)**\n"
        f"💰 የአሁኑ ባላንስ: **{bal} ETB**\n\n"
        f"📱 **Telebirr:** `{TELEBIRR_NUMBER}`\n"
        f"🏦 **CBE:** `{CBE_ACCOUNT}`\n"
        f"👤 **ስም:** {RECEIVER_NAME}\n\n"
        f"ገንዘብ ከላኩ በኋላ (ቢያንስ {MIN_DEPOSIT} ETB) የክፍያ ማረጋገጫ ኮድ (Transaction ID) ወይም Screenshot እዚህ ይላኩ።"
    )


def stakes_inline_keyboard() -> InlineKeyboardMarkup:
    rows = []
    for st in STAKES:
        win_amt = calc_win(st)
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"Bingo {st} · Win {win_amt} ETB",
                    callback_data=f"info_{st}",
                ),
            ]
        )
    return InlineKeyboardMarkup(rows)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    bal = get_balance(user.id)
    text = (
        f"ሰላም {user.first_name}! ወደ **Habesha Games** እንኳን ደህና መጡ።\n\n"
        f"💳 ባላንስ: **{bal} ETB**\n"
        f"🎲 ጨዋታዎች: **BINGO & GAMES**"
    )
    await update.message.reply_text(
        text,
        parse_mode="Markdown",
        reply_markup=main_reply_menu(user.id),
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = (update.message.text or "").strip()
    user = update.effective_user
    bal = get_balance(user.id)

    if msg == "💰 Balance":
        await update.message.reply_text(
            f"💳 የአሁኑ ባላንስ: **{bal} ETB**",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )
    elif "Deposit" in msg or "ዲፖዚት" in msg:
        await update.message.reply_text(
            payment_options_text(bal),
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )
    elif "Withdraw" in msg or "ማውጣት" in msg:
        await update.message.reply_text(
            f"💸 **ገንዘብ ማውጣት (Withdraw)**\n"
            f"💳 ባላንስ: **{bal} ETB**\n\n"
            f"የሚያወጡትን የብር መጠን እና የ **Telebirr** ወይም **CBE** ሂሳብ/ስልክ ቁጥር እዚህ ይላኩ።",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )
    elif "Stake" in msg or "Bingo" in msg or "Win" in msg:
        await update.message.reply_text(
            "🏆 **የ Bingo Stakes እና የ Win ሁኔታ:**",
            parse_mode="Markdown",
            reply_markup=stakes_inline_keyboard(),
        )
    else:
        await update.message.reply_text(
            "ከታች ያሉትን ቁልፎች ይጠቀሙ ወይም **Open Habesha Games** ይጫኑ።",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = query.data or ""

    if data.startswith("info_"):
        stake = int(data.split("_")[1])
        win_amt = calc_win(stake)
        await query.answer(
            f"Bingo {stake} · Win: {win_amt} ETB",
            show_alert=True,
        )


async def handle_webapp_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    raw = update.effective_message.web_app_data.data if update.effective_message.web_app_data else "{}"
    try:
        payload = json.loads(raw)
    except Exception:
        payload = {"raw": raw}

    action = payload.get("action", "")

    if action == "deposit_request":
        method = payload.get("method", "Telebirr")
        amount = payload.get("amount", MIN_DEPOSIT)
        try:
            amt_num = float(amount)
        except Exception:
            amt_num = MIN_DEPOSIT

        if amt_num < MIN_DEPOSIT:
            await update.message.reply_text(
                f"⚠️ የገንዘብ መጠን ቢያንስ **{MIN_DEPOSIT} ETB** መሆን አለበት።",
                parse_mode="Markdown",
                reply_markup=main_reply_menu(user.id),
            )
            return

        acc_line = (
            f"📱 **Telebirr:** `{TELEBIRR_NUMBER}`"
            if method == "Telebirr"
            else f"🏦 **CBE:** `{CBE_ACCOUNT}`"
        )
        await update.message.reply_text(
            f"✅ **የክፍያ ጥያቄ ተቀብለናል**\n\n"
            f"• መንገድ: **{method}**\n"
            f"• መጠን: **{amt_num:g} ETB**\n"
            f"• ተቀባይ ስም: **{RECEIVER_NAME}**\n"
            f"• {acc_line}\n\n"
            f"ገንዘቡን ከላኩ በኋላ የክፍያ ማረጋገጫ ኮድ (Transaction ID) ወይም Screenshot እዚህ ይላኩ።",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )
    elif action == "deposit":
        user_balances[user.id] = get_balance(user.id) + 100
        await update.message.reply_text(
            f"➕ 100 ETB ዲፖዚት ታክሏል። አዲስ ባላንስ: **{user_balances[user.id]} ETB**",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )
    else:
        await update.message.reply_text(
            f"📩 መረጃ ደርሷል: `{quote(str(action))}`",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )


def main() -> None:
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        print("❌ እባክህ በ Environment Variables ወይም በ bot.py ውስጥ BOT_TOKEN አስገባ!")
        return

    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, handle_webapp_data))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    print("✅ Habesha Games Bot በ 24/7 ላይ ተነስቷል...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
