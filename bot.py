import asyncio
import json
import os
import re
import sqlite3
from urllib.parse import quote

import requests
import urllib3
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

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = 9146261714
SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/habesha_win").strip()
DB_PATH = os.getenv("DB_PATH", "habesha_games.db")

WEBAPP_BASE_URL = os.getenv("WEBAPP_URL", "https://da12122929-dev.github.io/habesha-bingo/")
WEBAPP_VERSION = os.getenv("WEBAPP_VERSION", "20261208")
PAYMENT_SERVER_URL = os.getenv("PAYMENT_SERVER_URL", "").strip().rstrip("/")

GROUP_URL = os.getenv("GROUP_URL", "https://t.me/HabeshaBingoGroup").strip()

INITIAL_BALANCE = float(os.getenv("INITIAL_BALANCE", "150.0"))

STAKES = [10, 20, 50, 100]
BASE_WIN = {10: 18, 20: 36, 50: 90, 100: 180}

TELEBIRR_NUMBER = "0935003385"
CBE_ACCOUNT = "1000716855458"
RECEIVER_NAME = "Daniel Gebreslase"
MIN_DEPOSIT = 20
MIN_WITHDRAW = 50
WITHDRAW_FEE_PERCENT = 1.0  # 1% fee (e.g. 600 ብር -> 6 ብር fee, 594 ብር net)

INVALID_RECEIPT_MSG = (
    "በዚህ የዲፖዚት ደረሰኝ ምንም ልናገኝ አልቻልንም ድጋሚ ይሞክሩ ወይም ትክክለኛውን የደረሰኝ ቁጥር ያግቡ!"
)

VALID_RECEIVER_TOKENS = {
    RECEIVER_NAME.lower(),
    "daniel gebreslassie",
    TELEBIRR_NUMBER.lower(),
    "251935003385",
    "2519****3385",
    CBE_ACCOUNT.lower(),
}


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                balance REAL DEFAULT {INITIAL_BALANCE}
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
                fee REAL DEFAULT 0.0,
                net_amount REAL DEFAULT 0.0,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Migrate older databases if fee / net_amount columns are missing
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(withdrawals)").fetchall()]
        if "fee" not in cols:
            conn.execute("ALTER TABLE withdrawals ADD COLUMN fee REAL DEFAULT 0.0")
        if "net_amount" not in cols:
            conn.execute("ALTER TABLE withdrawals ADD COLUMN net_amount REAL DEFAULT 0.0")

        # Set existing 0 balance users to INITIAL_BALANCE for demo testing
        conn.execute(
            "UPDATE users SET balance = ? WHERE balance IS NULL OR balance <= 0",
            (INITIAL_BALANCE,),
        )
        conn.commit()


def ensure_user(user_id: int, username: str = "", first_name: str = "") -> float:
    with get_db() as conn:
        row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO users (user_id, username, first_name, balance) VALUES (?, ?, ?, ?)",
                (user_id, username or "", first_name or "", INITIAL_BALANCE),
            )
            conn.commit()
            return INITIAL_BALANCE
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
            "UPDATE users SET balance = MAX(0.0, ROUND(balance + ?, 2)) WHERE user_id = ?",
            (delta, user_id),
        )
        conn.commit()
        row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return float(row["balance"]) if row else 0.0


def fmt_amt(val: float) -> str:
    return f"{val:g}"


def calc_win(stake: int) -> int:
    return BASE_WIN.get(stake, int(stake * 1.8))


def calc_withdraw_fee(amount: float) -> tuple[float, float]:
    fee = round(amount * (WITHDRAW_FEE_PERCENT / 100.0), 2)
    net_amount = round(amount - fee, 2)
    return fee, net_amount


def extract_url(text: str) -> str | None:
    m = re.search(r"(https?://\S+)", text or "", re.IGNORECASE)
    if not m:
        return None
    return m.group(1).rstrip(".,);]}>\"'")


def extract_receipt_code(text: str) -> str | None:
    cleaned = (text or "").strip()
    url_code = re.search(r"/receipt/([A-Za-z0-9_-]{6,25})", cleaned, re.IGNORECASE)
    if url_code:
        return url_code.group(1).upper()
    txn_code = re.search(r"\b(DL[A-Z0-9]{6,15}|FT[A-Z0-9]{6,15}|[A-Z]{2,4}[0-9]{6,14})\b", cleaned)
    if txn_code:
        return txn_code.group(1).upper()
    return None


def extract_amounts(text: str) -> list[float]:
    amounts: list[float] = []
    for m in re.finditer(
        r"(?:ETB|Birr|ብር)?\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*(?:ETB|Birr|ብር)?",
        text or "",
        re.IGNORECASE,
    ):
        raw_num = m.group(1).replace(",", "")
        try:
            val = float(raw_num)
            if val > 0:
                amounts.append(val)
        except Exception:
            continue
    return amounts


def is_duplicate_proof(proof_text: str) -> bool:
    cleaned = (proof_text or "").strip()
    if not cleaned or cleaned.startswith("[PHOTO]"):
        return False

    code = extract_receipt_code(cleaned)
    url = extract_url(cleaned)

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
            if url and url in existing:
                return True
    return False


def _is_receiver_matched_in_page(page_text: str) -> bool:
    cleaned = re.sub(r"<[^>]+>", " ", page_text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    if not cleaned:
        return False

    m_party = re.search(r"credited party name\s*[:\-]?\s*([a-z0-9\s\*\._-]+)", cleaned)
    m_acc = re.search(r"credited party account no\s*[:\-]?\s*([a-z0-9\s\*\._-]+)", cleaned)
    if m_party or m_acc:
        party_str = m_party.group(1) if m_party else ""
        acc_str = m_acc.group(1) if m_acc else ""
        combined = f"{party_str} {acc_str}"
        return any(tok in combined for tok in VALID_RECEIVER_TOKENS)

    return any(tok in cleaned for tok in VALID_RECEIVER_TOKENS)


def _verify_link_sync(proof_text: str, expected_amount: float) -> tuple[bool, str]:
    cleaned = (proof_text or "").strip()
    if not cleaned:
        return False, INVALID_RECEIPT_MSG

    if is_duplicate_proof(cleaned):
        return (
            False,
            "ይህ የዲፖዚት ደረሰኝ ቀድሞ ጥቅም ላይ ውሏል! እባክዎ አዲስ ትክክለኛ ደረሰኝ ያስገቡ።",
        )

    url = extract_url(cleaned)
    if not url:
        return False, INVALID_RECEIPT_MSG

    try:
        with requests.Session() as sess:
            resp = sess.get(
                url,
                timeout=15,
                verify=False,
                headers={"User-Agent": "Mozilla/5.0"},
            )
        if resp.status_code != 200 or not resp.text:
            return False, INVALID_RECEIPT_MSG

        page_clean = re.sub(r"<[^>]+>", " ", resp.text)
        page_clean = re.sub(r"\s+", " ", page_clean).strip()

        if not _is_receiver_matched_in_page(resp.text):
            return False, INVALID_RECEIPT_MSG

        page_amounts = extract_amounts(page_clean)
        if not any(abs(a - expected_amount) <= 0.01 for a in page_amounts):
            return False, INVALID_RECEIPT_MSG

        return True, ""
    except Exception:
        return False, INVALID_RECEIPT_MSG


async def verify_receipt_link_auto(proof_text: str, expected_amount: float) -> tuple[bool, str]:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _verify_link_sync, proof_text, expected_amount)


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
            [KeyboardButton("Play Games 🎮", web_app=WebAppInfo(url=url))],
            [KeyboardButton("Deposit 💰"), KeyboardButton("Withdraw 💰")],
            [KeyboardButton("Balance 💰"), KeyboardButton("Join Group ↗️")],
            [KeyboardButton("Contact Us"), KeyboardButton("Refer & Earn 🎁")],
        ],
        resize_keyboard=True,
        is_persistent=True,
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
    if bal < amount or amount <= 0:
        context.user_data.pop("flow", None)
        await message_obj.reply_text(
            f"❌ **በቂ ባላንስ የለዎትም!**\n"
            f"💰 የተጠየቀ መጠን: **{fmt_amt(amount)} ብር**\n"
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
        f"💸 **የመውጣት ማረጋገጫ**\n\n"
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
        f"ሰላም {user.first_name}! ወደ **Habesha Bingo** እንኳን ደህና መጡ።\n\n"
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
    if bal < MIN_WITHDRAW:
        context.user_data.pop("flow", None)
        await update.message.reply_text(
            f"❌ **ለማውጣት በቂ ባላንስ የለዎትም!**\n\n"
            f"⚠️ ዝቅተኛው የመውጣት መጠን **{MIN_WITHDRAW} ብር** ነው\n"
            f"💳 የእርስዎ ባላንስ: **{fmt_amt(bal)} ብር**",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )
        return

    context.user_data["flow"] = {"type": "withdraw", "step": "choose_amount"}
    await update.message.reply_text(
        f"💸 **ማውጣት የፈለጉትን ብር ይምረጡ ወይም ከስር ይጻፉልን**\n\n"
        f"⚠️ **ዝቅተኛው የመውጣት መጠን {MIN_WITHDRAW} ብር ነው**",
        parse_mode="Markdown",
        reply_markup=withdraw_amount_keyboard(),
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = (update.message.text or "").strip()
    user = update.effective_user
    bal = ensure_user(user.id, user.username or "", user.first_name or "")
    flow = context.user_data.get("flow")

    if msg == "Balance 💰" or msg == "💰 Balance":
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
    elif "Join Group" in msg:
        context.user_data.pop("flow", None)
        await update.message.reply_text(
            f"👥 የጨዋታ ግሩፓችንን ይቀላቀሉ፦\n{GROUP_URL}",
            reply_markup=main_reply_menu(user.id),
        )
    elif "Contact Us" in msg:
        context.user_data.pop("flow", None)
        await update.message.reply_text(
            f"📞 Contact Us\n\n"
            f"🔗 እባክዎ ከታች ባለው ሊንክ ገብተው መልእክትዎን ይላኩ፦\n"
            f"{SUPPORT_URL}",
            reply_markup=main_reply_menu(user.id),
        )
    elif "Refer & Earn" in msg:
        context.user_data.pop("flow", None)
        bot_info = await context.bot.get_me()
        ref_link = f"https://t.me/{bot_info.username}?start={user.id}"
        await update.message.reply_text(
            f"🎁 **Refer & Earn**\n\n"
            f"የግል የመጋበዣ ሊንክዎ፦\n`{ref_link}`",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )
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

        if ftype == "support" and step == "admin_reply" and user.id == ADMIN_ID:
            target_uid = int(flow["target_uid"])
            context.user_data.pop("flow", None)
            try:
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=f"📩 **ከ Habesha Bingo Support የተላከ መልስ፦**\n\n{msg}",
                    parse_mode="Markdown",
                )
                await update.message.reply_text(
                    "✅ መልስዎ ለተጠቃሚው ተልኳል።",
                    reply_markup=main_reply_menu(user.id),
                )
            except Exception:
                await update.message.reply_text(
                    "⚠️ መልስ መላክ አልተቻለም።",
                    reply_markup=main_reply_menu(user.id),
                )
            return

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
            is_valid, err_msg = await verify_receipt_link_auto(msg, amt)

            if not is_valid:
                await update.message.reply_text(err_msg)
                return

            context.user_data.pop("flow", None)
            new_bal = change_balance(user.id, amt)

            with get_db() as conn:
                cur = conn.execute(
                    "INSERT INTO deposits (user_id, method, amount, proof_text, status) VALUES (?, ?, ?, ?, 'approved')",
                    (user.id, method, amt, msg),
                )
                dep_id = cur.lastrowid
                conn.commit()

            await update.message.reply_text(
                f"✅ ዲፖዚትዎ (**#{dep_id}**) በሊንኩ ተረጋግጦ በራስ-ሰር ጸድቋል!\n"
                f"💰 የተጨመረ ብር: **{fmt_amt(amt)} ብር**\n"
                f"💳 አዲስ ባላንስ: **{fmt_amt(new_bal)} ETB**",
                parse_mode="Markdown",
                reply_markup=main_reply_menu(user.id),
            )

            uname = f"@{user.username}" if user.username else "N/A"
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"✅ Auto-Approved Deposit #{dep_id}\n\n"
                    f"• User: {uname} ({user.id})\n"
                    f"• Method: {method}\n"
                    f"• Amount: {fmt_amt(amt)} ብር\n"
                    f"• New Balance: {fmt_amt(new_bal)} ETB\n\n"
                    f"Proof:\n{msg}"
                ),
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
                    f"⚠️ ዝቅተኛው የመውጣት መጠን **{MIN_WITHDRAW} ብር** ነው።",
                    parse_mode="Markdown",
                )
                return
            if bal < amt or amt <= 0:
                context.user_data.pop("flow", None)
                await update.message.reply_text(
                    f"❌ **በቂ ባላንስ የለዎትም!**\n"
                    f"💰 የተጠየቀ መጠን: **{fmt_amt(amt)} ብር**\n"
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
            "ከታች ያሉትን ቁልፎች ይጠቀሙ ወይም **Play Games 🎮** ይጫኑ።",
            parse_mode="Markdown",
            reply_markup=main_reply_menu(user.id),
        )


async def handle_photo_proof(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    flow = context.user_data.get("flow")
    if not flow or flow.get("type") != "deposit" or flow.get("step") != "waiting_proof":
        return

    await update.message.reply_text(
        f"{INVALID_RECEIPT_MSG}\nእባክዎ የደረሰኝ Link ይላኩ።"
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = query.data or ""
    user = query.from_user

    if data.startswith("sup_r:"):
        if user.id != ADMIN_ID:
            await query.answer("Admin ብቻ ነው የሚችለው።", show_alert=True)
            return
        target_uid = int(data.split(":", 1)[1])
        context.user_data["flow"] = {
            "type": "support",
            "step": "admin_reply",
            "target_uid": target_uid,
        }
        await query.answer()
        await query.message.reply_text(
            f"✍️ ለተጠቃሚ `{target_uid}` የሚልኩትን መልስ ይጻፉ፦",
            parse_mode="Markdown",
        )
    elif data.startswith("info_"):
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
                f"⚠️ ዝቅተኛው የመውጣት መጠን **{MIN_WITHDRAW} ብር** ነው።",
                parse_mode="Markdown",
            )
            return
        if bal < amt or amt <= 0:
            context.user_data.pop("flow", None)
            await query.message.reply_text(
                f"❌ **በቂ ባላንስ የለዎትም!**\n"
                f"💰 የተጠየቀ መጠን: **{fmt_amt(amt)} ብር**\n"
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
        prev_bal = get_balance(user.id)
        if prev_bal < amt or amt <= 0:
            await query.edit_message_text(
                f"❌ **በቂ ባላንስ የለዎትም!**\n"
                f"💰 የተጠየቀ መጠን: **{fmt_amt(amt)} ብር**\n"
                f"💳 የእርስዎ ባላንስ: **{fmt_amt(prev_bal)} ብር**",
                parse_mode="Markdown",
            )
            return

        fee, net_amt = calc_withdraw_fee(amt)
        remaining_bal = change_balance(user.id, -amt)
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO withdrawals (user_id, method, account, amount, fee, net_amount, status) VALUES (?, ?, ?, ?, ?, ?, 'pending')",
                (user.id, method, account, amt, fee, net_amt),
            )
            wd_id = cur.lastrowid
            conn.commit()

        await query.edit_message_text(
            f"💸 **የመውጣት ማረጋገጫ**\n\n"
            f"💳 Payment Method: **{method}**\n"
            f"📱 Account Number: `{account}`\n"
            f"💰 Amount: **{fmt_amt(amt)} ብር**\n\n"
            f"✅ ተረጋግጧል",
            parse_mode="Markdown",
        )

        fee_label = f"{method.lower()} fee {fmt_amt(WITHDRAW_FEE_PERCENT)}%"
        cancel_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("❌ ሰርዝ", callback_data=f"wd_cancel:{wd_id}")]]
        )
        await query.message.reply_text(
            f"⏳ **Withdraw ጀምሮአል እባኮ ትንሽ ይጠብቁን!**\n\n"
            f"💸 የመውጣት ዝርዝር:\n"
            f"💵 የጠየቁት መጠን: **{fmt_amt(amt)} ብር**\n"
            f"💳 {fee_label}: **{fmt_amt(fee)} ብር**\n"
            f"📱 ወደ: `{account}`\n"
            f"💰 ቀሪ ሂሳብ: **{fmt_amt(remaining_bal)} ብር**\n\n"
            f"⏳ የመውጣት ጥያቄዎ በመጠባበቅ ላይ ነው።\n"
            f"እንደተፈቀደ ወዲያውኑ እናሳውቅዎታለን።",
            parse_mode="Markdown",
            reply_markup=cancel_kb,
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
                f"• የነበረው ባላንስ: {fmt_amt(prev_bal)} ብር\n"
                f"• የሚያወጣው ብር: {fmt_amt(amt)} ብር\n"
                f"• {fee_label}: {fmt_amt(fee)} ብር\n"
                f"• የሚላክለት (Net): {fmt_amt(net_amt)} ብር\n"
                f"• ቀሪ ሂሳብ: {fmt_amt(remaining_bal)} ብር\n"
                f"• Method: {method}\n"
                f"• Account: {account}\n\n"
                f"ብሩን ({fmt_amt(net_amt)} ብር) ወደ {method} አካውንቱ ({account}) ከላኩ በኋላ Approve Paid ይጫኑ።"
            ),
            reply_markup=admin_kb,
        )
    elif data.startswith("wd_cancel:"):
        wd_id = int(data.split(":", 1)[1])
        with get_db() as conn:
            row = conn.execute("SELECT * FROM withdrawals WHERE id = ?", (wd_id,)).fetchone()
            if not row:
                await query.answer("ጥያቄው አልተገኘም።", show_alert=True)
                return
            if int(row["user_id"]) != user.id:
                await query.answer("ይህ ጥያቄ የእርስዎ አይደለም።", show_alert=True)
                return
            if row["status"] != "pending":
                await query.answer("ይህ ጥያቄ ቀድሞ ተስተናግዷል ወይም ተሰርዟል።", show_alert=True)
                return
            amt = float(row["amount"])
            conn.execute("UPDATE withdrawals SET status = 'cancelled' WHERE id = ?", (wd_id,))
            conn.commit()

        new_bal = change_balance(user.id, amt)
        await query.answer("የመውጣት ጥያቄዎ ተሰርዟል።")
        await query.edit_message_text(
            f"❌ **የመውጣት ጥያቄዎ (#{wd_id}) ተሰርዟል።**\n"
            f"💰 **{fmt_amt(amt)} ብር** ወደ ሂሳብዎ ተመልሷል።\n"
            f"💳 አዲስ ቀሪ ሂሳብ: **{fmt_amt(new_bal)} ብር**",
            parse_mode="Markdown",
        )
        uname = f"@{user.username}" if user.username else "N/A"
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=f"❌ Withdrawal #{wd_id} ({fmt_amt(amt)} ብር) በተጠቃሚው {uname} ({user.id}) ተሰርዟል።",
        )
    elif data.startswith("adm_w:"):
        if user.id != ADMIN_ID:
            await query.answer("Admin ብቻ ነው የሚችለው።", show_alert=True)
            return
        _, action, wd_id_str = data.split(":", 2)
        wd_id = int(wd_id_str)
        with get_db() as conn:
            row = conn.execute("SELECT * FROM withdrawals WHERE id = ?", (wd_id,)).fetchone()
            if not row or row["status"] != "pending":
                await query.answer("ይህ ጥያቄ ቀድሞ ተስተናግዷል ወይም በተጠቃሚው ተሰርዟል።", show_alert=True)
                return
            target_uid = int(row["user_id"])
            amt = float(row["amount"])
            net_amt = float(row["net_amount"]) if row["net_amount"] else amt
            if action == "ok":
                conn.execute("UPDATE withdrawals SET status = 'approved' WHERE id = ?", (wd_id,))
                conn.commit()
                current_bal = get_balance(target_uid)
                await query.answer("Marked as paid.")
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=(
                        f"✅ **Withdraw ተሳክቷል!**\n\n"
                        f"💰 **{fmt_amt(net_amt)} ብር** ወደ አካውንትዎ ተላከ\n"
                        f"📊 ቀሪ ሂሳብ: **{fmt_amt(current_bal)} ብር**\n\n"
                        f"🎉 እናመሰግናለን!"
                    ),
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
                        f"💳 አዲስ ቀሪ ሂሳብ: **{fmt_amt(new_bal)} ብር**"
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
    if not BOT_TOKEN:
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
