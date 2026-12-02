import json
import os
import re
import sqlite3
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
ADMIN_ID = int(os.getenv("ADMIN_ID", "6117418062"))
DB_PATH = os.getenv("DB_PATH", "habesha_games.db")

WEBAPP_BASE_URL = os.getenv("WEBAPP_URL", "https://da12122929-dev.github.io/habesha-bingo/")
WEBAPP_VERSION = os.getenv("WEBAPP_VERSION", "20261201")
PAYMENT_SERVER_URL = os.getenv("PAYMENT_SERVER_URL", "").strip().rstrip("/")

STAKES = [10, 20, 50, 100]
BASE_WIN = {10: 18, 20: 36, 50: 90, 100: 180}

TELEBIRR_NUMBER = "0935003385"
CBE_ACCOUNT = "1000716855458"
RECEIVER_NAME = "Daniel Gebreslase"
MIN_DEPOSIT = 20
MIN_WITHDRAW = 50

INVALID_RECEIPT_MSG = (
    "በዚህ የዲፖዚት ደረሰኝ ምንም ልናገኝ አልቻልንም ድጋሚ ይሞክሩ ወይም ትክክለኛውን የደረሰኝ ቁጥር ያግቡ!"
)

RECEIVER_NAME_LOWER = RECEIVER_NAME.lower()
VALID_RECEIVER_TOKENS = {
    TELEBIRR_NUMBER.lower(),
    CBE_ACCOUNT.lower(),
    RECEIVER_NAME_LOWER,
}


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                balance REAL DEFAULT 100.0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS deposits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                method TEXT NOT NULL,
                amount REAL NOT NULL,
                proof_text TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS withdrawals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                method TEXT NOT NULL,
                account TEXT NOT NULL,
                amount REAL NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


def ensure_user(user_id: int, username: str = "", first_name: str = "") -> float:
    with get_db() as conn:
        row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO users (user_id, username, first_name, balance) VALUES (?, ?, ?, 100.0)",
                (user_id, username or "", first_name or ""),
            )
            conn.commit()
            return 100.0
        conn.execute(
            "UPDATE users SET username = ?, first_name = ? WHERE user_id = ?",
            (username or "", first_name or "", user_id),
        )
        conn.commit()
        return float(row["balance"])


def get_balance(user_id: int) -> float:
    with get_db() as conn:
        row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            return ensure_user(user_id)
        return float(row["balance"])


def change_balance(user_id: int, delta: float) -> float:
    ensure_user(user_id)
    with get_db() as conn:
        conn.execute(
            "UPDATE users SET balance = ROUND(balance + ?, 2) WHERE user_id = ?",
            (delta, user_id),
        )
        conn.commit()
        row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return float(row["balance"]) if row else 0.0


def fmt_amt(val: float) -> str:
    return f"{val:g}"


def calc_win(stake: int) -> int:
    return BASE_WIN.get(stake, int(stake * 1.8))


def extract_sms_amount(text: str) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:ብር|ETB|Birr)", text, re.IGNORECASE)
    if m:
        try:
            return float(m.group(1))
        except Exception:
            return None
    return None


def extract_receipt_code(text: str) -> str | None:
    cleaned = (text or "").strip()
    url_code = re.search(r"/receipt/([A-Za-z0-9_-]{6,25})", cleaned, re.IGNORECASE)
    if url_code:
        return url_code.group(1).upper()
    txn_code = re.search(r"\b(DL[A-Z0-9]{6,15}|FT[A-Z0-9]{6,15}|[A-Z]{2,4}[0-9]{6,14})\b", cleaned)
    if txn_code:
        return txn_code.group(1).upper()
    return None


def is_duplicate_proof(proof_text: str) -> bool:
    cleaned = (proof_text or "").strip()
    if not cleaned or cleaned.startswith("[PHOTO]"):
        return False

    code = extract_receipt_code(cleaned)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT proof_text FROM deposits WHERE status IN ('pending', 'approved')"
        ).fetchall()
        for r in rows:
            existing = (r["proof_text"] or "").strip()
            if existing == cleaned:
                return True
            if code:
                existing_code = extract_receipt_code(existing)
                if existing_code and existing_code == code:
                    return True
    return False


def verify_receipt_details(proof_text: str, expected_amount: float) -> tuple[bool, str]:
    cleaned = (proof_text or "").strip()
    if not cleaned:
        return False, INVALID_RECEIPT_MSG

    sms_amt = extract_sms_amount(cleaned)
    if sms_amt is not None and abs(sms_amt - expected_amount) > 0.01:
        return False, INVALID_RECEIPT_MSG

    has_link = bool(re.search(r"https?://\S+", cleaned, re.IGNORECASE))
    has_code = bool(extract_receipt_code(cleaned)) or bool(re.search(r"[A-Za-z0-9]{6,22}", cleaned))
    if not has_link and not has_code:
        return False, INVALID_RECEIPT_MSG

    lower_msg = cleaned.lower()
    mentions_receiver_hint = any(
        k in lower_msg for k in ("ወደ ", "to ", "ለ ", "receiver", "account", "ቴሌብር", "cbe")
    )
    if mentions_receiver_hint and not any(tok in lower_msg for tok in VALID_RECEIVER_TOKENS):
        return False, INVALID_RECEIPT_MSG

    if is_duplicate_proof(cleaned):
        return (
            False,
            "ይህ የዲፖዚት ደረሰኝ ቀድሞ ጥቅም ላይ ውሏል! እባክዎ አዲስ ትክክለኛ ደረሰኝ ያስገቡ።",
        )

    return True, ""


def build_webapp_url(user_id: int) -> str:
    bal = get_balance(user_id)
    base_url = WEBAPP_BASE_URL.rstrip("/") + "/"
    sep = "&" if "?" in base_url else "?"
    api_part = f"&api={quote(PAYMENT_SERVER_URL, safe='')}" if PAYMENT_SERVER_URL else ""
    return f"{base_url}{sep}bal={fmt_amt(bal)}&uid={user_id}{api_part}&v={WEBAPP_VERSION}"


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


def deposit_method_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📱 Telebirr", callback_data="dep_m:Telebirr"),
                InlineKeyboardButton("🏦 CBE", callback_data="dep_m:CBE"),
            ]
        ]
    )


def deposit_amount_keyboard() -> InlineKeyboardMarkup:
    amounts = [20, 50, 100, 200, 500, 1000]
    row1 = [InlineKeyboardButton(f"{a} ብር", callback_data=f"dep_a:{a}") for a in amounts[:3]]
    row2 = [InlineKeyboardButton(f"{a} ብር", callback_data=f"dep_a:{a}") for a in amounts[3:]]
    return InlineKeyboardMarkup([row1, row2])


def withdraw_amount_keyboard() -> InlineKeyboardMarkup:
    amounts = [50, 100, 200, 500, 800, 1000]
    row1 = [InlineKeyboardButton(f"{a} ብር", callback_data=f"wd_a:{a}") for a in amounts[:3]]
    row2 = [InlineKeyboardButton(f"{a} ብር", callback_data=f"wd_a:{a}") for a in amounts[3:]]
    return InlineKeyboardMarkup([row1, row2])


def withdraw_method_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📱 Telebirr", callback_data="wd_m:Telebirr"),
                InlineKeyboardButton("🏦 CBE", callback_data="wd_m:CBE"),
            ]
        ]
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


async def send_deposit_account_box(
    message_obj,
    user_id: int,
    method: str,
    amount: float,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    context.user_data["flow"] = {
        "type": "deposit",
        "step": "waiting_proof",
        "method": method,
        "amount": amount,
    }
    if method == "Telebirr":
        acc = TELEBIRR_NUMBER
        channel_line = "⚠️ Warning: ለጊዜው ብር ማስገባት የሚችሉት ከቴሌብር ወደ ቴሌብር ብቻ ነው።"
        acc_line = f"ከስር ባለው የቴሌብር አካውንት **{fmt_amt(amount)} ብር** ያስገቡ፦\n\n`{acc}`\n\n**{RECEIVER_NAME}**"
    else:
        acc = CBE_ACCOUNT
        channel_line = "⚠️ Warning: ለጊዜው ብር ማስገባት የሚችሉት ከ CBE ወደ CBE ብቻ ነው።"
        acc_line = f"ከስር ባለው የ CBE አካውንት **{fmt_amt(amount)} ብር** ያስገቡ፦\n\n`{acc}`\n\n**{RECEIVER_NAME}**"

    text = (
        f"💰 **ዲፖዚት ተጀምሯል** 💰\n"
        f"{channel_line}\n"
        f"⚠️ Warning: የምትልኩት የገንዘብ መጠን እና እዚህ ላይ እንደሚሞላው የምታስገቡት የብር መጠን ተመሳሳይ መሆኑን እርግጠኛ ይሁኑ።\n\n"
        f"{acc_line}\n\n"
        f"ብሩን ስትልኩ የከፈላችሁበትን መረጃ የያዘ አጭር የጽሁፍ መልዕክት(sms) ከቴሌብር ይደርሳችኋል።\n\n"
        f"የደረሳችሁን አጭር የጽሁፍ መልዕክት(sms) ሙሉውን ወይም የደረሰኝ ቁጥር (Transaction Id) ወይም Link በማድረግ ከታች ባለው የቴሌግራም የጽሁፍ ማስገቢያው ላይ (paste) በማድረግ ይላኩት።"
    )
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"📋 Copy Account {acc} for {RECEIVER_NAME}", callback_data=f"copy:{acc}")]]
    )
    await message_obj.reply_text(text, parse_mode="Markdown", reply_markup=kb)


async def send_withdraw_confirm_box(
    message_obj,
    user_id: int,
    amount: float,
    method: str,
    account: str,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    bal = get_balance(user_id)
    if bal < amount:
        context.user_data.pop("flow", None)
        await message_obj.reply_text(
            f"❌ **Insufficient balance. Required: {fmt_amt(amount)} ብር**\n"
            f"💳 የእርስዎ ባላንስ: **{fmt_amt(bal)} ብር**",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user_id),
        )
        return

    context.user_data["flow"] = {
        "type": "withdraw",
        "step": "confirm",
        "amount": amount,
        "method": method,
        "account": account,
    }
    text = (
        f"💸 **የመውጣት መረጃ ማጠቃለያ**\n\n"
        f"💳 Payment Method: **{method}**\n"
        f"📱 Account Number: `{account}`\n"
        f"💰 Amount: **{fmt_amt(amount)} ብር**\n\n"
        f"**Confirm Withdrawal?**"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Yes", callback_data="wd_c:yes"),
                InlineKeyboardButton("❌ No", callback_data="wd_c:no"),
            ]
        ]
    )
    await message_obj.reply_text(text, parse_mode="Markdown", reply_markup=kb)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    bal = ensure_user(user.id, user.username or "", user.first_name or "")
    context.user_data.pop("flow", None)
    text = (
        f"ሰላም {user.first_name}! ወደ **Habesha Games** እንኳን ደህና መጡ።\n\n"
        f"💳 ባላንስ: **{fmt_amt(bal)} ETB**\n"
        f"🎲 ጨዋታዎች: **BINGO & GAMES**"
    )
    await update.message.reply_text(
        text,
        parse_mode="Markdown",
        reply_markup=main_reply_menu(user.id),
    )


async def withdraw_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    bal = ensure_user(user.id, user.username or "", user.first_name or "")
    context.user_data["flow"] = {"type": "withdraw", "step": "choose_amount"}
    await update.message.reply_text(
        f"💸 **ማውጣት የፈለጉትን ብር ይምረጡ ወይም ከስር ይጻፉ**\n\n"
        f"⚠️ **ዝቅተኛው የማውጣት መጠን {MIN_WITHDRAW} ብር ነው**\n"
        f"💳 የአሁን ባላንስ: **{fmt_amt(bal)} ብር**",
        parse_mode="Markdown",
        reply_markup=withdraw_amount_keyboard(),
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = (update.message.text or "").strip()
    user = update.effective_user
    bal = ensure_user(user.id, user.username or "", user.first_name or "")
    flow = context.user_data.get("flow")

    if msg == "💰 Balance":
        context.user_data.pop("flow", None)
        await update.message.reply_text(
            f"💳 የአሁኑ ባላንስ: **{fmt_amt(bal)} ETB**",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )
    elif "Deposit" in msg or "ዲፖዚት" in msg:
        context.user_data["flow"] = {"type": "deposit", "step": "choose_method"}
        await update.message.reply_text(
            f"💳 **የማስገቢያ መንገድ ይምረጡ**\n"
            f"💰 የአሁኑ ባላንስ: **{fmt_amt(bal)} ETB**",
            parse_mode="Markdown",
            reply_markup=deposit_method_keyboard(),
        )
    elif "Withdraw" in msg or "ማውጣት" in msg:
        await withdraw_cmd(update, context)
    elif "Stake" in msg or "Bingo" in msg or "Win" in msg:
        context.user_data.pop("flow", None)
        await update.message.reply_text(
            "🏆 **የ Bingo Stakes እና የ Win ሁኔታ:**",
            parse_mode="Markdown",
            reply_markup=stakes_inline_keyboard(),
        )
    elif flow:
        ftype = flow.get("type")
        step = flow.get("step")

        if ftype == "deposit" and step == "choose_amount":
            match = re.search(r"(\d+(?:\.\d+)?)", msg)
            if not match:
                await update.message.reply_text(
                    f"⚠️ እባክዎ ትክክለኛ የብር መጠን ያስገቡ (ቢያንስ **{MIN_DEPOSIT} ETB**)።",
                    parse_mode="Markdown",
                )
                return
            amt = float(match.group(1))
            if amt < MIN_DEPOSIT:
                await update.message.reply_text(
                    f"⚠️ የገንዘብ መጠን ቢያንስ **{MIN_DEPOSIT} ETB** መሆን አለበት።",
                    parse_mode="Markdown",
                )
                return
            await send_deposit_account_box(
                update.message, user.id, flow.get("method", "Telebirr"), amt, context
            )
            return

        if ftype == "deposit" and step == "waiting_proof":
            method = flow.get("method", "Telebirr")
            amt = float(flow.get("amount", MIN_DEPOSIT))
            is_valid, err_msg = verify_receipt_details(msg, amt)

            if not is_valid:
                await update.message.reply_text(err_msg)
                return

            context.user_data.pop("flow", None)

            with get_db() as conn:
                cur = conn.execute(
                    "INSERT INTO deposits (user_id, method, amount, proof_text, status) VALUES (?, ?, ?, ?, 'pending')",
                    (user.id, method, amt, msg),
                )
                dep_id = cur.lastrowid
                conn.commit()

            await update.message.reply_text(
                f"✅ የክፍያ ማስረጃዎ (**#{dep_id}**) ደርሶናል።\n"
                f"ሲረጋገጥ **{fmt_amt(amt)} ብር** ወደ ባላንስዎ ይገባል።",
                parse_mode="Markdown",
                reply_markup=main_reply_menu(user.id),
            )

            admin_kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ Approve (+Balance)", callback_data=f"adm_d:ok:{dep_id}"),
                        InlineKeyboardButton("❌ Reject", callback_data=f"adm_d:no:{dep_id}"),
                    ]
                ]
            )
            uname = f"@{user.username}" if user.username else "N/A"
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"💰 አዲስ Deposit ማስረጃ #{dep_id}\n\n"
                    f"• User: {uname} ({user.id})\n"
                    f"• Method: {method}\n"
                    f"• Claimed Amount: {fmt_amt(amt)} ብር\n\n"
                    f"SMS / Txn ID / Link:\n{msg}"
                ),
                reply_markup=admin_kb,
            )
            return

        if ftype == "withdraw" and step == "choose_amount":
            match = re.search(r"(\d+(?:\.\d+)?)", msg)
            if not match:
                await update.message.reply_text(
                    f"⚠️ እባክዎ የብር መጠን ይምረጡ ወይም ያስገቡ (ቢያንስ **{MIN_WITHDRAW} ብር**)።",
                    parse_mode="Markdown",
                )
                return
            amt = float(match.group(1))
            if amt < MIN_WITHDRAW:
                await update.message.reply_text(
                    f"⚠️ ዝቅተኛው የማውጣት መጠን **{MIN_WITHDRAW} ብር** ነው።",
                    parse_mode="Markdown",
                )
                return
            if bal < amt:
                context.user_data.pop("flow", None)
                await update.message.reply_text(
                    f"❌ **Insufficient balance. Required: {fmt_amt(amt)} ብር**\n"
                    f"💳 የእርስዎ ባላንስ: **{fmt_amt(bal)} ብር**",
                    parse_mode="Markdown",
                    reply_markup=main_reply_menu(user.id),
                )
                return
            context.user_data["flow"] = {
                "type": "withdraw",
                "step": "choose_method",
                "amount": amt,
            }
            await update.message.reply_text(
                f"💵 የተመረጠው መጠን: **{fmt_amt(amt)} ብር**\n"
                f"💳 ብሩ የሚላክበትን መንገድ ይምረጡ:",
                parse_mode="Markdown",
                reply_markup=withdraw_method_keyboard(),
            )
            return

        if ftype == "withdraw" and step == "enter_account":
            if len(msg) < 5:
                await update.message.reply_text(
                    "⚠️ እባክዎ ትክክለኛ የ Telebirr ስልክ ወይም የ CBE አካውንት ቁጥር ያስገቡ።"
                )
                return
            await send_withdraw_confirm_box(
                update.message,
                user.id,
                float(flow["amount"]),
                flow["method"],
                msg,
                context,
            )
            return

    else:
        await update.message.reply_text(
            "ከታች ያሉትን ቁልፎች ይጠቀሙ ወይም **Open Habesha Games** ይጫኑ።",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )


async def handle_photo_proof(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    flow = context.user_data.get("flow")
    if not flow or flow.get("type") != "deposit" or flow.get("step") != "waiting_proof":
        return

    method = flow.get("method", "Telebirr")
    amt = float(flow.get("amount", MIN_DEPOSIT))
    context.user_data.pop("flow", None)
    caption = (update.message.caption or "").strip() or "Screenshot attached"
    photo_id = update.message.photo[-1].file_id

    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO deposits (user_id, method, amount, proof_text, status) VALUES (?, ?, ?, ?, 'pending')",
            (user.id, method, amt, f"[PHOTO] {caption}"),
        )
        dep_id = cur.lastrowid
        conn.commit()

    await update.message.reply_text(
        f"✅ የ Screenshot ማስረጃዎ (**#{dep_id}**) ደርሶናል።\n"
        f"ሲረጋገጥ **{fmt_amt(amt)} ብር** ወደ ባላንስዎ ይገባል።",
        parse_mode="Markdown",
        reply_markup=main_reply_menu(user.id),
    )

    admin_kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Approve (+Balance)", callback_data=f"adm_d:ok:{dep_id}"),
                InlineKeyboardButton("❌ Reject", callback_data=f"adm_d:no:{dep_id}"),
            ]
        ]
    )
    uname = f"@{user.username}" if user.username else "N/A"
    await context.bot.send_photo(
        chat_id=ADMIN_ID,
        photo=photo_id,
        caption=(
            f"💰 አዲስ Deposit Screenshot #{dep_id}\n"
            f"• User: {uname} ({user.id})\n"
            f"• Method: {method}\n"
            f"• Claimed Amount: {fmt_amt(amt)} ብር\n"
            f"• Note: {caption}"
        ),
        reply_markup=admin_kb,
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = query.data or ""
    user = query.from_user

    if data.startswith("info_"):
        stake = int(data.split("_")[1])
        win_amt = calc_win(stake)
        await query.answer(
            f"Bingo {stake} · Win: {win_amt} ETB",
            show_alert=True,
        )
    elif data.startswith("copy:"):
        acc = data.split(":", 1)[1]
        await query.answer(
            f"Account: {acc}\nቁጥሩን አንድ ጊዜ ተጭነው Copy ያድርጉ።",
            show_alert=True,
        )
    elif data.startswith("dep_m:"):
        method = data.split(":", 1)[1]
        context.user_data["flow"] = {"type": "deposit", "step": "choose_amount", "method": method}
        await query.answer()
        await query.edit_message_text(
            f"✅ የተመረጠው መንገድ: **{method}**\n\n"
            f"💰 ማስገባት የፈለጉትን ብር ይምረጡ ወይም ከስር ይጻፉ (ቢያንስ **{MIN_DEPOSIT} ETB**):",
            parse_mode="Markdown",
            reply_markup=deposit_amount_keyboard(),
        )
    elif data.startswith("dep_a:"):
        amt = float(data.split(":", 1)[1])
        method = (context.user_data.get("flow") or {}).get("method", "Telebirr")
        await query.answer()
        await send_deposit_account_box(query.message, user.id, method, amt, context)
    elif data.startswith("wd_a:"):
        amt = float(data.split(":", 1)[1])
        bal = ensure_user(user.id, user.username or "", user.first_name or "")
        await query.answer()
        if amt < MIN_WITHDRAW:
            await query.message.reply_text(
                f"⚠️ ዝቅተኛው የማውጣት መጠን **{MIN_WITHDRAW} ብር** ነው።",
                parse_mode="Markdown",
            )
            return
        if bal < amt:
            context.user_data.pop("flow", None)
            await query.message.reply_text(
                f"❌ **Insufficient balance. Required: {fmt_amt(amt)} ብር**\n"
                f"💳 የእርስዎ ባላንስ: **{fmt_amt(bal)} ብር**",
                parse_mode="Markdown",
                reply_markup=main_reply_menu(user.id),
            )
            return
        context.user_data["flow"] = {
            "type": "withdraw",
            "step": "choose_method",
            "amount": amt,
        }
        await query.message.reply_text(
            f"💵 የተመረጠው መጠን: **{fmt_amt(amt)} ብር**\n"
            f"💳 ብሩ የሚላክበትን መንገድ ይምረጡ:",
            parse_mode="Markdown",
            reply_markup=withdraw_method_keyboard(),
        )
    elif data.startswith("wd_m:"):
        method = data.split(":", 1)[1]
        flow = context.user_data.get("flow") or {}
        if "amount" not in flow:
            await query.answer("እባክዎ መጀመሪያ የብር መጠን ይምረጡ።", show_alert=True)
            return
        context.user_data["flow"] = {
            "type": "withdraw",
            "step": "enter_account",
            "amount": flow["amount"],
            "method": method,
        }
        await query.answer()
        acc_hint = (
            "የ **Telebirr** ስልክ ቁጥርዎን (ለምሳሌ `09...`)"
            if method == "Telebirr"
            else "የ **CBE** አካውንት ቁጥርዎን (ለምሳሌ `1000...`)"
        )
        await query.message.reply_text(
            f"💳 Payment Method: **{method}**\n"
            f"📱 እባክዎ {acc_hint} ያስገቡ:",
            parse_mode="Markdown",
        )
    elif data.startswith("wd_c:"):
        choice = data.split(":", 1)[1]
        flow = context.user_data.pop("flow", None)
        await query.answer()
        if not flow or flow.get("step") != "confirm":
            await query.edit_message_text("የማውጣት ጥያቄው አብቅቷል።")
            return
        if choice == "no":
            await query.edit_message_text("❌ የማውጣት ጥያቄው ተሰርዟል።")
            return

        amt = float(flow["amount"])
        method = flow["method"]
        account = flow["account"]
        bal = get_balance(user.id)
        if bal < amt:
            await query.edit_message_text(
                f"❌ **Insufficient balance. Required: {fmt_amt(amt)} ብር**\n"
                f"💳 የእርስዎ ባላንስ: **{fmt_amt(bal)} ብር**",
                parse_mode="Markdown",
            )
            return

        change_balance(user.id, -amt)
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO withdrawals (user_id, method, account, amount, status) VALUES (?, ?, ?, ?, 'pending')",
                (user.id, method, account, amt),
            )
            wd_id = cur.lastrowid
            conn.commit()

        await query.edit_message_text(
            f"⏳ የማውጣት ጥያቄዎ (**#{wd_id}**) በ **{fmt_amt(amt)} ብር** ተልኳል።\n"
            f"ሲጸድቅ ወደ **{method}** (`{account}`) ይላክልዎታል።",
            parse_mode="Markdown",
        )

        admin_kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Approve Paid", callback_data=f"adm_w:ok:{wd_id}"),
                    InlineKeyboardButton("❌ Reject & Refund", callback_data=f"adm_w:no:{wd_id}"),
                ]
            ]
        )
        uname = f"@{user.username}" if user.username else "N/A"
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=(
                f"💸 አዲስ Withdrawal ጥያቄ #{wd_id}\n\n"
                f"• User: {uname} ({user.id})\n"
                f"• Method: {method}\n"
                f"• Account: {account}\n"
                f"• Amount: {fmt_amt(amt)} ብር"
            ),
            reply_markup=admin_kb,
        )
    elif data.startswith("adm_d:"):
        if user.id != ADMIN_ID:
            await query.answer("Admin ብቻ ነው የሚችለው።", show_alert=True)
            return
        _, action, dep_id_str = data.split(":", 2)
        dep_id = int(dep_id_str)
        with get_db() as conn:
            row = conn.execute("SELECT * FROM deposits WHERE id = ?", (dep_id,)).fetchone()
            if not row or row["status"] != "pending":
                await query.answer("ይህ ጥያቄ ቀድሞ ተስተናግዷል።", show_alert=True)
                return
            target_uid = int(row["user_id"])
            amt = float(row["amount"])
            if action == "ok":
                conn.execute("UPDATE deposits SET status = 'approved' WHERE id = ?", (dep_id,))
                conn.commit()
                new_bal = change_balance(target_uid, amt)
                await query.answer("Approved! Balance added.")
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=(
                        f"✅ የ **{fmt_amt(amt)} ብር** Deposit (#{dep_id}) ጸድቋል!\n"
                        f"💳 አዲስ ባላንስ: **{fmt_amt(new_bal)} ETB**"
                    ),
                    parse_mode="Markdown",
                    reply_markup=main_reply_menu(target_uid),
                )
                status_note = "\n\n✅ APPROVED"
            else:
                conn.execute("UPDATE deposits SET status = 'rejected' WHERE id = ?", (dep_id,))
                conn.commit()
                await query.answer("Rejected.")
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=f"❌ የ **{fmt_amt(amt)} ብር** Deposit (#{dep_id}) ተቀባይነት አላገኘም።",
                    parse_mode="Markdown",
                )
                status_note = "\n\n❌ REJECTED"
        if query.message.text:
            await query.edit_message_text(query.message.text + status_note)
        elif query.message.caption:
            await query.edit_message_caption(query.message.caption + status_note)
    elif data.startswith("adm_w:"):
        if user.id != ADMIN_ID:
            await query.answer("Admin ብቻ ነው የሚችለው።", show_alert=True)
            return
        _, action, wd_id_str = data.split(":", 2)
        wd_id = int(wd_id_str)
        with get_db() as conn:
            row = conn.execute("SELECT * FROM withdrawals WHERE id = ?", (wd_id,)).fetchone()
            if not row or row["status"] != "pending":
                await query.answer("ይህ ጥያቄ ቀድሞ ተስተናግዷል።", show_alert=True)
                return
            target_uid = int(row["user_id"])
            amt = float(row["amount"])
            if action == "ok":
                conn.execute("UPDATE withdrawals SET status = 'approved' WHERE id = ?", (wd_id,))
                conn.commit()
                await query.answer("Marked as paid.")
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=f"✅ የ **{fmt_amt(amt)} ብር** Withdrawal (#{wd_id}) ተልኳል/ጸድቋል።",
                    parse_mode="Markdown",
                )
                status_note = "\n\n✅ PAID & APPROVED"
            else:
                conn.execute("UPDATE withdrawals SET status = 'rejected' WHERE id = ?", (wd_id,))
                conn.commit()
                new_bal = change_balance(target_uid, amt)
                await query.answer("Rejected & refunded.")
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=(
                        f"❌ የ **{fmt_amt(amt)} ብር** Withdrawal (#{wd_id}) ስላልተሳካ ብሩ ወደ ባላንስዎ ተመልሷል።\n"
                        f"💳 አዲስ ባላንስ: **{fmt_amt(new_bal)} ETB**"
                    ),
                    parse_mode="Markdown",
                )
                status_note = "\n\n❌ REJECTED & REFUNDED"
        if query.message.text:
            await query.edit_message_text(query.message.text + status_note)


async def handle_webapp_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    ensure_user(user.id, user.username or "", user.first_name or "")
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
            amt_num = float(MIN_DEPOSIT)

        if amt_num < MIN_DEPOSIT:
            await update.message.reply_text(
                f"⚠️ የገንዘብ መጠን ቢያንስ **{MIN_DEPOSIT} ETB** መሆን አለበት።",
                parse_mode="Markdown",
                reply_markup=main_reply_menu(user.id),
            )
            return

        await send_deposit_account_box(update.message, user.id, method, amt_num, context)
    elif action == "deposit":
        new_bal = change_balance(user.id, 100.0)
        await update.message.reply_text(
            f"➕ 100 ETB ዲፖዚት ታክሏል። አዲስ ባላንስ: **{fmt_amt(new_bal)} ETB**",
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

    init_db()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("withdraw", withdraw_cmd))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, handle_webapp_data))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo_proof))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    print("✅ Habesha Games Bot በ 24/7 ላይ ተነስቷል...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
