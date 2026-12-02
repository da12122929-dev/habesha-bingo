import os
import uuid
import sqlite3
import requests
from flask import Flask, request, jsonify

app = Flask(__name__)

DB_PATH = "habesha_games.db"
CHAPA_SECRET_KEY = os.environ.get("CHAPA_SECRET_KEY", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "")
MIN_DEPOSIT_ETB = 20


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            balance INTEGER NOT NULL DEFAULT 0,
            telebirr_phone TEXT DEFAULT '',
            cbe_account TEXT DEFAULT ''
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS payments (
            tx_ref TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            amount INTEGER NOT NULL,
            provider TEXT NOT NULL,
            account TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        )
    """)
    conn.commit()
    conn.close()


def get_or_create_user(user_id: str):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT user_id, balance, telebirr_phone, cbe_account FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    if not row:
        cur.execute("INSERT INTO users (user_id, balance) VALUES (?, 0)", (user_id,))
        conn.commit()
        row = (user_id, 0, "", "")
    conn.close()
    return {
        "user_id": row[0],
        "balance": row[1],
        "telebirr_phone": row[2],
        "cbe_account": row[3],
    }


def credit_user_balance_once(tx_ref: str):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT user_id, amount, status FROM payments WHERE tx_ref = ?", (tx_ref,))
    pay = cur.fetchone()
    if not pay:
        conn.close()
        return None, False

    user_id, amount, status = pay
    if status == "paid":
        cur.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
        bal_row = cur.fetchone()
        conn.close()
        return (bal_row[0] if bal_row else 0), False

    cur.execute("UPDATE payments SET status = 'paid' WHERE tx_ref = ?", (tx_ref,))
    cur.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
    cur.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
    new_bal = cur.fetchone()[0]
    conn.commit()
    conn.close()
    return new_bal, True


def notify_telegram_user(user_id: str, text: str):
    if not BOT_TOKEN:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": user_id, "text": text},
            timeout=10,
        )
    except Exception:
        pass


@app.route("/", methods=["GET"])
def home():
    return jsonify({"ok": True, "service": "Habesha Games Payment Server"})


@app.route("/api/balance/<user_id>", methods=["GET"])
def get_balance(user_id):
    user = get_or_create_user(str(user_id).strip())
    return jsonify({"ok": True, "balance": user["balance"]})


@app.route("/api/deposit/init", methods=["POST"])
def init_deposit():
    data = request.get_json(force=True) or {}
    user_id = str(data.get("user_id", "")).strip()
    provider = str(data.get("provider", "Telebirr")).strip()
    account = str(data.get("account", "")).strip()

    try:
        amount = int(round(float(data.get("amount", 0))))
    except Exception:
        amount = 0

    if not user_id:
        return jsonify({"ok": False, "error": "user_id missing"}), 400
    if amount < MIN_DEPOSIT_ETB:
        return jsonify({"ok": False, "error": f"ዝቅተኛው Deposit {MIN_DEPOSIT_ETB} ETB ነው።"}), 400
    if not CHAPA_SECRET_KEY:
        return jsonify({"ok": False, "error": "CHAPA_SECRET_KEY በ Server ላይ አልተዋቀረም።"}), 400

    tx_ref = f"HG-{uuid.uuid4().hex[:12].upper()}"

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO payments (tx_ref, user_id, amount, provider, account, status) VALUES (?, ?, ?, ?, ?, 'pending')",
        (tx_ref, user_id, amount, provider, account),
    )
    conn.commit()
    conn.close()

    payload = {
        "amount": str(amount),
        "currency": "ETB",
        "tx_ref": tx_ref,
        "callback_url": f"{PUBLIC_BASE_URL}/api/webhook/payment",
        "return_url": f"{PUBLIC_BASE_URL}/api/deposit/verify/{tx_ref}",
        "customization": {
            "title": "Habesha Games",
            "description": f"{provider} Deposit ({amount} ETB)",
        },
    }
    if provider == "Telebirr" and account.startswith(("09", "07", "+251", "251")):
        payload["phone_number"] = account

    headers = {
        "Authorization": f"Bearer {CHAPA_SECRET_KEY}",
        "Content-Type": "application/json",
    }

    try:
        resp = requests.post(
            "https://api.chapa.co/v1/transaction/initialize",
            json=payload,
            headers=headers,
            timeout=20,
        )
        res_json = resp.json()
    except Exception as e:
        return jsonify({"ok": False, "error": f"Gateway connection error: {e}"}), 502

    if resp.status_code != 200 or res_json.get("status") != "success":
        return jsonify({"ok": False, "error": res_json.get("message", "Failed to start payment")}), 400

    return jsonify({
        "ok": True,
        "tx_ref": tx_ref,
        "checkout_url": res_json["data"]["checkout_url"],
        "amount": amount,
        "provider": provider,
    })


@app.route("/api/webhook/payment", methods=["POST", "GET"])
def payment_webhook():
    data = request.get_json(silent=True) or request.values.to_dict() or {}
    tx_ref = str(data.get("tx_ref") or data.get("trx_ref") or "").strip()
    if not tx_ref:
        return jsonify({"ok": False}), 400

    headers = {"Authorization": f"Bearer {CHAPA_SECRET_KEY}"}
    try:
        v_resp = requests.get(f"https://api.chapa.co/v1/transaction/verify/{tx_ref}", headers=headers, timeout=20)
        v_json = v_resp.json()
    except Exception:
        return jsonify({"ok": False}), 502

    chapa_status = (v_json.get("data") or {}).get("status")
    if v_json.get("status") == "success" and chapa_status == "success":
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT user_id, amount, provider FROM payments WHERE tx_ref = ?", (tx_ref,))
        row = cur.fetchone()
        conn.close()

        new_bal, credited = credit_user_balance_once(tx_ref)
        if credited and row:
            uid, amt, prov = row
            notify_telegram_user(
                uid,
                f"✅ {prov} ክፍያ ተሳክቷል! +{amt} ETB ወደ Habesha Games ባላንስዎ ገብቷል።\n💳 አዲስ ባላንስ: {new_bal} ETB",
            )
        return jsonify({"ok": True, "balance": new_bal})

    return jsonify({"ok": False, "status": chapa_status}), 400


@app.route("/api/deposit/verify/<tx_ref>", methods=["GET"])
def verify_deposit_status(tx_ref):
    headers = {"Authorization": f"Bearer {CHAPA_SECRET_KEY}"}
    try:
        v_resp = requests.get(f"https://api.chapa.co/v1/transaction/verify/{tx_ref}", headers=headers, timeout=15)
        v_json = v_resp.json()
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502

    chapa_status = (v_json.get("data") or {}).get("status")
    if v_json.get("status") == "success" and chapa_status == "success":
        new_bal, _ = credit_user_balance_once(tx_ref)
        return jsonify({"ok": True, "paid": True, "balance": new_bal})

    return jsonify({"ok": True, "paid": False, "status": chapa_status})


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)

