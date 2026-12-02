import os
import re
import sqlite3
from urllib.parse import quote
import requests
from flask import Flask, jsonify, request
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

# ==========================================
# CONFIGURATION (ከ bot.py ጋር ተመሳሳይ)
# ==========================================
DB_PATH = os.environ.get("DB_PATH", "habesha_games.db")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "6117418062"))

TELEBIRR_NUMBER = os.environ.get("TELEBIRR_NUMBER", "0935003385")
CBE_ACCOUNT = os.environ.get("CBE_ACCOUNT", "1000716855458")
RECEIVER_NAME = os.environ.get("RECEIVER_NAME", "Daniel Gebreslase")

MIN_DEPOSIT_ETB = 20.0
MIN_WITHDRAW_ETB = 50.0

INVALID_RECEIPT_MSG = (
    "በዚህ የዲፖዚት ደረሰኝ ምንም ልናገኝ አልቻልንም ድጋሚ ይሞክሩ ወይም ትክክለኛውን የደረሰኝ ቁጥር ያግቡ!"
)


# ==========================================
# DATABASE (ከ bot.py ጋር አንድ ዓይነት Schema)
# ==========================================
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


def get_or_create_user(user_id: int, username: str = "", first_name: str = "") -> float:
    with get_db() as conn:
        row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO users (user_id, username, first_name, balance) VALUES (?, ?, ?, 100.0)",
                (user_id, username or "", first_name or ""),
            )
            conn.commit()
            return 100.0
        return float(row["balance"])


def change_user_balance(user_id: int, delta: float) -> float:
    get_or_create_user(user_id)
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


def send_telegram_message(chat_id: int, text: str, reply_markup: dict | None = None) -> None:
    if not BOT_TOKEN or not chat_id:
        return
    payload = {
        "chat_id": chat_id,
        "text": text,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json=payload,
            timeout=10,
        )
    except Exception:
        pass


# ==========================================
# RECEIPT & ACCOUNT INCOMING VERIFICATION
# ==========================================
def extract_url(text: str) -> str | None:
    m = re.search(r"(https?://\S+)", text or "", re.IGNORECASE)
    if not m:
        return None
    return m.group(1).rstrip(".,);]}>\"'")


def extract_amounts_from_text(text: str) -> list[float]:
    found: list[float] = []
    for m in re.finditer(
        r"(?:ETB|Birr|ብር)?\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*(?:ETB|Birr|ብር)?",
        text or "",
        re.IGNORECASE,
    ):
        raw_num = m.group(1).replace(",", "")
        try:
            val = float(raw_num)
            if val > 0:
                found.append(val)
        except Exception:
            continue
    return found


def is_duplicate_proof(proof_text: str) -> bool:
    cleaned = (proof_text or "").strip()
    if not cleaned:
        return False
    url = extract_url(cleaned)
    txn_match = re.search(r"\b([A-Z0-9]{7,18})\b", cleaned)
    token = url or (txn_match.group(1) if txn_match else cleaned)

    with get_db() as conn:
        rows = conn.execute(
            "SELECT proof_text FROM deposits WHERE status IN ('pending', 'approved')"
        ).fetchall()
        for r in rows:
            existing = (r["proof_text"] or "").strip()
            if existing == cleaned or (token and token in existing):
                return True
    return False


def verify_incoming_deposit(proof_text: str, expected_amount: float) -> tuple[bool, str, dict]:
    """
    ደረሰኙ ውስጥ ያለውን ሊንክ/መረጃ በመፈተሽ ብሩ ወደ ተቀባዩ አካውንት መግባቱን ያረጋግጣል።
    """
    cleaned = (proof_text or "").strip()
    if not cleaned:
        return False, INVALID_RECEIPT_MSG, {}

    if is_duplicate_proof(cleaned):
        return False, "ይህ የዲፖዚት ደረሰኝ ቀድሞ ጥቅም ላይ ውሏል! እባክዎ አዲስ ትክክለኛ ደረሰኝ ያስገቡ።", {}

    url = extract_url(cleaned)
    receiver_tokens = [
        RECEIVER_NAME.lower(),
        TELEBIRR_NUMBER.lower(),
        CBE_ACCOUNT.lower(),
    ]

    # የደረሰኝ ሊንክ ካለ በቀጥታ ከገጹ አምጥቶ መቀበሉን እና መጠኑን ማረጋገጥ
    if url:
        try:
            resp = requests.get(
                url,
                timeout=12,
                verify=False,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            if resp.status_code != 200 or not resp.text:
                return False, INVALID_RECEIPT_MSG, {}

            page_clean = re.sub(r"<[^>]+>", " ", resp.text)
            page_clean = re.sub(r"\s+", " ", page_clean).strip()
            page_lower = page_clean.lower()

            receiver_matched = any(tok in page_lower for tok in receiver_tokens if tok)
            if not receiver_matched:
                return False, INVALID_RECEIPT_MSG, {}

            page_amounts = extract_amounts_from_text(page_clean)
            amount_matched = any(abs(a - expected_amount) <= 0.01 for a in page_amounts)
            if not amount_matched:
                return False, INVALID_RECEIPT_MSG, {}

            return True, "", {"verified_via": "receipt_url", "url": url}
        except Exception:
            return False, INVALID_RECEIPT_MSG, {}

    # ሊንክ ከሌለ በጽሑፉ ውስጥ የተቀባይ መረጃ (ስም ወይም አካውንት) እና ትክክለኛ የብር መጠን መኖሩን መፈተሽ
    lower_msg = cleaned.lower()
    receiver_matched = any(tok in lower_msg for tok in receiver_tokens if tok)
    if not receiver_matched:
        return False, INVALID_RECEIPT_MSG, {}

    amounts = extract_amounts_from_text(cleaned)
    if amounts and not any(abs(a - expected_amount) <= 0.01 for a in amounts):
        return False, INVALID_RECEIPT_MSG, {}

    return True, "", {"verified_via": "text_check"}


# ==========================================
# ROUTES
# ==========================================
@app.get("/")
def home():
    return jsonify(
        {
            "ok": True,
            "service": "Habesha Games Manual P2P Payment Server",
            "payment_mode": "manual_p2p",
            "min_deposit": MIN_DEPOSIT_ETB,
            "min_withdraw": MIN_WITHDRAW_ETB,
            "accounts": {
                "Telebirr": {"number": TELEBIRR_NUMBER, "name": RECEIVER_NAME},
                "CBE": {"account": CBE_ACCOUNT, "name": RECEIVER_NAME},
            },
        }
    )


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.get("/api/payment-info")
def payment_info():
    return jsonify(
        {
            "ok": True,
            "min_deposit": MIN_DEPOSIT_ETB,
            "min_withdraw": MIN_WITHDRAW_ETB,
            "receiver_name": RECEIVER_NAME,
            "telebirr_number": TELEBIRR_NUMBER,
            "cbe_account": CBE_ACCOUNT,
        }
    )


@app.get("/api/balance/<int:user_id>")
def get_balance_by_path(user_id: int):
    bal = get_or_create_user(user_id)
    return jsonify({"ok": True, "user_id": user_id, "balance": bal})


@app.get("/api/balance")
def get_balance_by_query():
    user_id = request.args.get("user_id", type=int)
    if not user_id:
        return jsonify({"ok": False, "error": "user_id is required"}), 400
    bal = get_or_create_user(user_id)
    return jsonify({"ok": True, "user_id": user_id, "balance": bal})


@app.post("/api/verify-receipt")
def api_verify_receipt():
    data = request.get_json(silent=True) or {}
    proof_text = str(data.get("proof_text") or "").strip()
    try:
        amount = float(data.get("amount", 0))
    except Exception:
        amount = 0.0

    ok, err_msg, meta = verify_incoming_deposit(proof_text, amount)
    if not ok:
        return jsonify({"ok": False, "error": err_msg}), 400
    return jsonify({"ok": True, "verified": True, "meta": meta})


@app.post("/api/deposit/manual")
def submit_manual_deposit():
    data = request.get_json(silent=True) or {}
    try:
        user_id = int(data.get("user_id", 0))
    except Exception:
        user_id = 0

    method = str(data.get("method") or data.get("provider") or "Telebirr").strip()
    method = "CBE" if method.lower() == "cbe" else "Telebirr"

    proof_text = str(
        data.get("proof_text")
        or data.get("sms_or_tx_id")
        or data.get("tx_ref")
        or ""
    ).strip()

    try:
        amount = float(data.get("amount", 0))
    except Exception:
        amount = 0.0

    if user_id <= 0:
        return jsonify({"ok": False, "error": "user_id missing or invalid"}), 400
    if amount < MIN_DEPOSIT_ETB:
        return jsonify({"ok": False, "error": f"ዝቅተኛው Deposit {fmt_amt(MIN_DEPOSIT_ETB)} ETB ነው።"}), 400
    if not proof_text:
        return jsonify({"ok": False, "error": INVALID_RECEIPT_MSG}), 400

    ok, err_msg, meta = verify_incoming_deposit(proof_text, amount)
    if not ok:
        return jsonify({"ok": False, "error": err_msg}), 400

    get_or_create_user(user_id)

    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO deposits (user_id, method, amount, proof_text, status) VALUES (?, ?, ?, ?, 'pending')",
            (user_id, method, amount, proof_text),
        )
        dep_id = cur.lastrowid
        conn.commit()

    admin_kb = {
        "inline_keyboard": [
            [
                {"text": "✅ Approve (+Balance)", "callback_data": f"adm_d:ok:{dep_id}"},
                {"text": "❌ Reject", "callback_data": f"adm_d:no:{dep_id}"},
            ]
        ]
    }
    send_telegram_message(
        ADMIN_ID,
        (
            f"💰 አዲስ Deposit ማስረጃ #{dep_id} (Web App)\n\n"
            f"• User ID: {user_id}\n"
            f"• Method: {method}\n"
            f"• Amount: {fmt_amt(amount)} ብር\n"
            f"• Check: {meta.get('verified_via', 'checked')}\n\n"
            f"SMS / Txn ID / Link:\n{proof_text}"
        ),
        reply_markup=admin_kb,
    )

    return jsonify(
        {
            "ok": True,
            "deposit_id": dep_id,
            "status": "pending",
            "method": method,
            "amount": amount,
            "message": "የክፍያ ማስረጃዎ ተልኳል። Admin ሲያረጋግጥ ባላንስዎ ይጨምራል።",
        }
    )


@app.post("/api/withdraw/request")
def request_withdrawal():
    data = request.get_json(silent=True) or {}
    try:
        user_id = int(data.get("user_id", 0))
    except Exception:
        user_id = 0

    method = str(data.get("method") or data.get("provider") or "Telebirr").strip()
    method = "CBE" if method.lower() == "cbe" else "Telebirr"
    account = str(data.get("account") or "").strip()

    try:
        amount = float(data.get("amount", 0))
    except Exception:
        amount = 0.0

    if user_id <= 0:
        return jsonify({"ok": False, "error": "user_id missing or invalid"}), 400
    if amount < MIN_WITHDRAW_ETB:
        return jsonify({"ok": False, "error": f"ዝቅተኛው Withdraw {fmt_amt(MIN_WITHDRAW_ETB)} ETB ነው።"}), 400
    if len(account) < 5:
        return jsonify({"ok": False, "error": "ትክክለኛ የአካውንት/ስልክ ቁጥር ያስገቡ።"}), 400

    bal = get_or_create_user(user_id)
    if bal < amount:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": f"Insufficient balance. Required: {fmt_amt(amount)} ETB",
                    "balance": bal,
                }
            ),
            400,
        )

    new_bal = change_user_balance(user_id, -amount)

    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO withdrawals (user_id, method, account, amount, status) VALUES (?, ?, ?, ?, 'pending')",
            (user_id, method, account, amount),
        )
        wd_id = cur.lastrowid
        conn.commit()

    admin_kb = {
        "inline_keyboard": [
            [
                {"text": "✅ Approve Paid", "callback_data": f"adm_w:ok:{wd_id}"},
                {"text": "❌ Reject & Refund", "callback_data": f"adm_w:no:{wd_id}"},
            ]
        ]
    }
    send_telegram_message(
        ADMIN_ID,
        (
            f"💸 አዲስ Withdrawal ጥያቄ #{wd_id} (Web App)\n\n"
            f"• User ID: {user_id}\n"
            f"• Method: {method}\n"
            f"• Account: {account}\n"
            f"• Amount: {fmt_amt(amount)} ብር"
        ),
        reply_markup=admin_kb,
    )

    return jsonify(
        {
            "ok": True,
            "withdrawal_id": wd_id,
            "status": "pending",
            "balance": new_bal,
            "message": "የማውጣት ጥያቄዎ ተልኳል።",
        }
    )


@app.post("/api/game/adjust-balance")
def adjust_game_balance():
    data = request.get_json(silent=True) or {}
    try:
        user_id = int(data.get("user_id", 0))
        delta = float(data.get("delta", 0))
    except Exception:
        return jsonify({"ok": False, "error": "Invalid user_id or delta"}), 400

    if user_id <= 0:
        return jsonify({"ok": False, "error": "user_id is required"}), 400

    bal = get_or_create_user(user_id)
    if delta < 0 and bal < abs(delta):
        return jsonify({"ok": False, "error": "Insufficient balance", "balance": bal}), 400

    new_bal = change_user_balance(user_id, delta)
    return jsonify({"ok": True, "user_id": user_id, "balance": new_bal})


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
