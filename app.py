#!/usr/bin/env python3
"""
Multi BM Suite — Ultimate Server Bot
Modes:  🏢 BM   |   📱 Add Account
"""
import asyncio
import atexit
import json
import logging
import os
import re
import sqlite3
import sys
import time
import html
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv
from playwright.async_api import async_playwright
from telegram import (Update, InlineKeyboardButton, InlineKeyboardMarkup,
                      ReplyKeyboardMarkup, KeyboardButton)
from telegram.error import NetworkError, RetryAfter
from telegram.ext import (Application, CommandHandler, ContextTypes,
                          MessageHandler, filters, CallbackQueryHandler)

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")

BOT_TOKEN         = os.getenv("BOT_TOKEN", "").strip()
ADMIN_CHAT_ID     = int(os.getenv("ADMIN_CHAT_ID", os.getenv("ALLOWED_CHAT_ID", "0")).strip())
DEFAULT_BM_TARGET = int(os.getenv("DEFAULT_BM_TARGET", "5"))
DEFAULT_PREFIX    = os.getenv("DEFAULT_PREFIX", "JK Store")
HEADLESS          = os.getenv("HEADLESS", "true").lower() == "true"
VERIFY_BM_STATUS  = os.getenv("VERIFY_BM_STATUS", "true").lower() == "true"
AD_ACCOUNT_TARGET = int(os.getenv("AD_ACCOUNT_TARGET", "3"))   # max per BM

DB_FILE   = BASE / "store.db"
LOCK_FILE = BASE / "bot.lock"
LOG_FILE  = BASE / "bot.log"

log = logging.getLogger("multi_bm")
log.setLevel(logging.INFO)
_fh = RotatingFileHandler(LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=1, encoding="utf-8")
_fh.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
log.addHandler(_fh)
if sys.stdout.isatty():
    _sh = logging.StreamHandler(sys.stdout)
    _sh.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%H:%M:%S"))
    log.addHandler(_sh)

# ═══════════════════════════════════════════════════════════════════════
# Lock / DB
# ═══════════════════════════════════════════════════════════════════════
def acquire_lock():
    if LOCK_FILE.exists():
        try:
            pid = int(LOCK_FILE.read_text().strip())
            os.kill(pid, 0)
            print(f"⚠️ Another instance is running (PID {pid}). Exiting.")
            sys.exit(1)
        except (ValueError, ProcessLookupError, OSError):
            LOCK_FILE.unlink(missing_ok=True)
    LOCK_FILE.write_text(str(os.getpid()))

def release_lock():
    LOCK_FILE.unlink(missing_ok=True)

def db_init():
    c = sqlite3.connect(DB_FILE, check_same_thread=False, timeout=30)
    try:
        cols = [r[1] for r in c.execute("PRAGMA table_info(cookies)").fetchall()]
        if cols:
            if "batch_id"   not in cols: c.execute("ALTER TABLE cookies ADD COLUMN batch_id TEXT")
            if "error"      not in cols: c.execute("ALTER TABLE cookies ADD COLUMN error TEXT DEFAULT ''")
            if "bms_json"   not in cols: c.execute("ALTER TABLE cookies ADD COLUMN bms_json TEXT DEFAULT '[]'")
            if "verify_json"not in cols: c.execute("ALTER TABLE cookies ADD COLUMN verify_json TEXT DEFAULT '[]'")
            if "mode"       not in cols: c.execute("ALTER TABLE cookies ADD COLUMN mode TEXT DEFAULT 'bm'")
            c.commit()
        ucols = [r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()]
        if ucols and "mode" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN mode TEXT DEFAULT 'bm'")
            c.commit()
    except Exception as e:
        log.error(f"Migration check: {e}")

    c.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        chat_id INTEGER PRIMARY KEY, username TEXT, is_approved INTEGER DEFAULT 0,
        expires_at REAL DEFAULT 0, last_active REAL DEFAULT 0, mode TEXT DEFAULT 'bm'
    );
    CREATE TABLE IF NOT EXISTS cookies (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, batch_id TEXT,
        raw TEXT, status TEXT DEFAULT 'pending', created INTEGER DEFAULT 0,
        bms_json TEXT DEFAULT '[]', verify_json TEXT DEFAULT '[]', updated_at REAL DEFAULT 0,
        error TEXT DEFAULT '', mode TEXT DEFAULT 'bm'
    );
    CREATE TABLE IF NOT EXISTS bms (
        id INTEGER PRIMARY KEY AUTOINCREMENT, cookie_id INTEGER, user_id INTEGER,
        bm_id TEXT, name TEXT, status TEXT DEFAULT 'good', created_at REAL DEFAULT 0
    );
    """)
    c.execute("UPDATE cookies SET status='pending' WHERE status='processing'")
    c.commit(); c.close()

def db():
    c = sqlite3.connect(DB_FILE, check_same_thread=False, timeout=30)
    c.row_factory = sqlite3.Row
    return c

# ═══════════════════════════════════════════════════════════════════════
# User helpers
# ═══════════════════════════════════════════════════════════════════════
def update_user_activity(user_id):
    c = db()
    try: c.execute("UPDATE users SET last_active=? WHERE chat_id=?", (time.time(), user_id)); c.commit()
    finally: c.close()

def get_user(user_id):
    c = db()
    try: return c.execute("SELECT * FROM users WHERE chat_id=?", (user_id,)).fetchone()
    finally: c.close()

def is_authorized(user_id):
    if user_id == ADMIN_CHAT_ID: return True
    u = get_user(user_id)
    if not u or not u["is_approved"] or time.time() > u["expires_at"]: return False
    update_user_activity(user_id); return True

def set_user_mode(user_id, mode):
    c = db()
    try:
        c.execute("UPDATE users SET mode=? WHERE chat_id=?", (mode, user_id)); c.commit()
    finally: c.close()

def get_user_mode(user_id):
    c = db()
    try:
        r = c.execute("SELECT mode FROM users WHERE chat_id=?", (user_id,)).fetchone()
        return (r["mode"] if r and r["mode"] else "bm")
    finally: c.close()

# ═══════════════════════════════════════════════════════════════════════
# Cookie helpers
# ═══════════════════════════════════════════════════════════════════════
def parse_cookie_string(raw):
    cookies = {}
    for k, v in re.findall(r'([a-zA-Z0-9_\-]+)=([^;\s]+)', raw):
        cookies[k.strip()] = v.strip()
    return [{"name": k, "value": v} for k, v in cookies.items()]

def add_cookies(user_id, raw_lines, batch_id, mode="bm"):
    c = db()
    try:
        for raw in raw_lines:
            raw = raw.strip()
            if not raw or "c_user=" not in raw or "xs=" not in raw: continue
            c.execute("INSERT INTO cookies(user_id, batch_id, raw, updated_at, mode) VALUES(?,?,?,?,?)",
                      (user_id, batch_id, raw, time.time(), mode))
        c.commit()
    finally: c.close()

def update_cookie(cid, **fields):
    if not fields: return
    fields["updated_at"] = time.time()
    sets = ", ".join(f"{k}=?" for k in fields)
    c = db()
    try:
        c.execute(f"UPDATE cookies SET {sets} WHERE id=?", list(fields.values()) + [cid]); c.commit()
    finally: c.close()

def add_bm_row(cookie_id, user_id, bm_id, name, status):
    c = db()
    try:
        c.execute("INSERT INTO bms(cookie_id, user_id, bm_id, name, status, created_at) VALUES(?,?,?,?,?,?)",
                  (cookie_id, user_id, bm_id, name, status, time.time()))
        c.commit()
    finally: c.close()

# ═══════════════════════════════════════════════════════════════════════
# BM creation JS  (BM mode - Fixed with random suffix)
# ═══════════════════════════════════════════════════════════════════════
CREATE_BM_JS = r"""
async ({ count, prefix }) => {
    if (!document.body) return { error: "no_body" };
    let fb_dtsg = (document.querySelector('input[name="fb_dtsg"]') || {}).value;
    if (!fb_dtsg) fb_dtsg = window.fb_dtsg;
    if (!fb_dtsg && window.DTSGInitialData) fb_dtsg = window.DTSGInitialData.token;
    if (!fb_dtsg) { try { fb_dtsg = require("DTSGInitialData").token; } catch(e){} }
    if (!fb_dtsg) return { error: "no_dtsg_token" };

    const created = [];
    for (let i = 1; i <= count; i++) {
        // নামের শেষে র‍্যান্ডম নাম্বার যোগ করা হলো ডুপ্লিকেট এরর এড়াতে
        const brand = `${prefix} ${Math.floor(Math.random() * 9000) + 1000}`;
        const email = `${Math.random().toString(36).substring(2)}@mailto.plus`;
        try {
            const r = await fetch("https://business.facebook.com/business/create_account", {
                method: "POST",
                body: "brand_name=" + encodeURIComponent(brand) + "&first_name=JK&last_name=Store" +
                      "&email=" + encodeURIComponent(email) + "&timezone_id=17&business_category=OTHER&is_b2b=false&__a=1" +
                      "&fb_dtsg=" + encodeURIComponent(fb_dtsg),
                headers: {"Content-Type": "application/x-www-form-urlencoded"}, credentials: "include"
            });
            const txt = await r.text();
            let ok = false, bid = "unknown";
            try {
                const clean = txt.replace('for (;;);', '');
                const j = JSON.parse(clean);
                if (!j.error && !(j.payload && j.payload.error)) {
                    ok = true;
                    const m = clean.match(/"business_id"\s*:\s*"(\d+)"/i) || clean.match(/"id"\s*:\s*"(\d{10,20})"/i);
                    if (m) bid = m[1];
                }
            } catch (e) {
                if (txt.includes('"__ar":1') && !/error|limit|restrict|blocked/i.test(txt)) {
                    ok = true;
                    const m = txt.match(/"business_id"\s*:\s*"(\d+)"/i) || txt.match(/"id"\s*:\s*"(\d{10,20})"/i);
                    if (m) bid = m[1];
                }
            }
            if (ok) {
                created.push({ name: brand, id: bid });
            } else {
                return { created, stopped: "limit_or_block", snippet: txt.substring(0, 300) };
            }
        } catch (e) { 
            return { created, stopped: "exception: " + String(e) }; 
        }
        // ফেসবুক যাতে রেট লিমিট না করে সেজন্য অপেক্ষা বাড়ানো হলো
        if (i < count) await new Promise(r => setTimeout(r, 1500));
    }
    return { created };
}
"""

# ═══════════════════════════════════════════════════════════════════════
# Ad-account creation JS (EXACT LOGIC FROM YOUR BOOKMARKLET)
# ═══════════════════════════════════════════════════════════════════════
AD_ACCOUNT_JS = r"""
async ({ bmId, count, name }) => {
    if (!document.body) return { error: "no_body" };
    
    let tk, bid;
    try {
        tk = require("WebApiApplication").getAccessToken();
        bid = require("BusinessUnifiedNavigationContext").businessID || bmId;
    } catch(e) {
        return { error: "Cannot get token or BM ID. Facebook internal API not ready yet." };
    }

    if (!tk) return { error: "No Access Token Found" };

    const created = [];
    let limitHit = false;
    let lastError = "";

    for (let i = 1; i <= count; i++) {
        let ok = false, aid = "unknown", limit = false;
        
        try {
            const res = await fetch(`https://graph.facebook.com/v17.0/${bid}/adaccount?access_token=${tk}`, {
                method: "POST",
                credentials: "include",
                headers: {
                    "Content-Type": "application/x-www-form-urlencoded"
                },
                body: `currency=USD&end_advertiser=${bid}&media_agency=UNFOUND&method=post&name=${encodeURIComponent(name)} ${i}&partner=UNFOUND&timezone_id=17`
            });
            
            const data = await res.json();

            if (data.account_id) {
                ok = true;
                aid = data.account_id;
            } else {
                const msg = data.error ? data.error.message : "Unknown API error";
                lastError = msg;
                if (/exceeded|limit|blocked/i.test(msg)) {
                    limit = true;
                }
            }
        } catch(e) {
            lastError = "Fetch: " + e.message;
        }

        if (ok) created.push({ name: name + " " + i, id: aid });
        if (limit) { limitHit = true; break; }
        if (!ok) break;
        
        if (i < count) await new Promise(r => setTimeout(r, 3000));
    }

    return { created, limit_hit: limitHit, last_error: lastError };
}
"""

# ═══════════════════════════════════════════════════════════════════════
# Extract BM IDs
# ═══════════════════════════════════════════════════════════════════════
EXTRACT_BMS_JS = r"""
() => {
    const ids = new Set();
    document.querySelectorAll('a[href*="business_id="]').forEach(a => {
        try {
            const u = new URL(a.href);
            const bid = u.searchParams.get('business_id');
            if (bid && /^\d{10,20}$/.test(bid)) ids.add(bid);
        } catch(e) {}
    });
    const html = document.documentElement.outerHTML;
    const matches = html.matchAll(/business_id[=:"'](\d{10,20})/gi);
    for (const m of matches) ids.add(m[1]);
    return Array.from(ids);
}
"""

# ═══════════════════════════════════════════════════════════════════════
# BM Verification
# ═══════════════════════════════════════════════════════════════════════
RESTRICT_PATTERNS = [
    'business has been restricted', 'this business account has been disabled',
    'your account has been disabled', 'your business account has been disabled',
    'restricted from using', 'account is restricted', 'account restricted',
    'we restricted your business', 'your business was restricted',
    'business manager has been restricted', 'business manager is restricted',
    'business account is restricted', 'this business is restricted',
    'your business is restricted', 'business has been disabled',
    "you can't use this feature right now", 'temporarily blocked', 'action blocked'
]

async def verify_one_bm(page, bm_id):
    try:
        await page.goto(f"https://business.facebook.com/latest/home?business_id={bm_id}",
                        wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(0.5)
        u = page.url.lower()
        if re.search(r"/(restricted|disabled|challenge)\b", u) or "accountquality" in u:
            return "restricted"
        js = r"""
        (async () => {
            const pats = %s;
            for (let i = 0; i < 4; i++) {
                const t = (document.body?.innerText || '').toLowerCase();
                for (const p of pats) if (t.includes(p)) return 'restricted';
                if (t.length > 500 && i > 1) return 'good';
                await new Promise(r => setTimeout(r, 200));
            }
            return 'good';
        })()
        """ % json.dumps(RESTRICT_PATTERNS)
        try: return await page.evaluate(js)
        except Exception: return "good"
    except Exception:
        return "good"

# ═══════════════════════════════════════════════════════════════════════
# Processor — BM mode
# ═══════════════════════════════════════════════════════════════════════
async def process_cookie(cookie_id, user_id, raw):
    result = {"cookie_id": cookie_id, "created": 0, "bms": [], "verify": [], "error": ""}

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=HEADLESS, args=[
            "--disable-blink-features=AutomationControlled", "--no-sandbox",
            "--disable-dev-shm-usage", "--mute-audio", "--blink-settings=imagesEnabled=false"
        ])
        try:
            ctx = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                viewport={"width": 1024, "height": 768})
            cookies = parse_cookie_string(raw)
            cookie_objs = [{"name": c["name"], "value": c["value"], "domain": d,
                            "path": "/", "secure": True, "httpOnly": False, "sameSite": "None"}
                           for c in cookies for d in [".facebook.com", "business.facebook.com"]]
            await ctx.add_cookies(cookie_objs)
            page = await ctx.new_page()

            try:
                await page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(0.5)
                if "login" in page.url.lower() or "checkpoint" in page.url.lower():
                    result["error"] = "login_failed"; return result
            except Exception as e:
                result["error"] = f"login_nav: {e}"; return result

            try:
                await page.goto("https://business.facebook.com/latest/billing_hub/payment_set",
                                wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(1.5)
            except Exception as e:
                result["error"] = f"billing_nav: {e}"; return result

            try:
                cr = await page.evaluate(CREATE_BM_JS,
                                         {"count": DEFAULT_BM_TARGET, "prefix": DEFAULT_PREFIX})
            except Exception as e:
                result["error"] = f"create_exc: {e}"; return result

            if not isinstance(cr, dict) or "error" in cr:
                result["error"] = f"create_err: {cr}"; return result

            bms = cr.get("created", [])
            result["created"] = len(bms)
            result["bms"] = bms

            if VERIFY_BM_STATUS and bms:
                for bm in bms:
                    if not bm.get("id") or bm["id"] == "unknown":
                        result["verify"].append({"id": "?", "status": "good", "note": "no_id"}); continue
                    v = await verify_one_bm(page, bm["id"])
                    result["verify"].append({"id": bm["id"], "status": v, "note": ""})
                    await asyncio.sleep(0.2)
        finally:
            try: await browser.close()
            except: pass
    return result

# ═══════════════════════════════════════════════════════════════════════
# Processor — Ad Account mode
# ═══════════════════════════════════════════════════════════════════════
async def process_ad_account_cookie(cookie_id, user_id, raw):
    result = {
        "cookie_id": cookie_id, "mode": "ad_account",
        "bm_count": 0, "total_ad_accounts": 0,
        "bms": [], "error": ""
    }

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=HEADLESS, args=[
            "--disable-blink-features=AutomationControlled", "--no-sandbox",
            "--disable-dev-shm-usage", "--mute-audio", "--blink-settings=imagesEnabled=false"
        ])
        try:
            ctx = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                viewport={"width": 1024, "height": 768})
            cookies = parse_cookie_string(raw)
            cookie_objs = [{"name": c["name"], "value": c["value"], "domain": d,
                            "path": "/", "secure": True, "httpOnly": False, "sameSite": "None"}
                           for c in cookies for d in [".facebook.com", "business.facebook.com"]]
            await ctx.add_cookies(cookie_objs)

            page = await ctx.new_page()

            # ---- login ----
            try:
                await page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(0.5)
                if "login" in page.url.lower() or "checkpoint" in page.url.lower():
                    result["error"] = "login_failed"; return result
            except Exception as e:
                result["error"] = f"login_nav: {e}"; return result

            # ---- go to settings page & wait for BMs to render ----
            try:
                await page.goto("https://business.facebook.com/settings/",
                                wait_until="networkidle", timeout=60000)
                await asyncio.sleep(2)
                
                log.info(f"[cookie {cookie_id}] Waiting for BM list to render...")
                try:
                    await page.wait_for_selector('div[role="main"] a[href*="business_id="]', timeout=15000)
                except Exception:
                    log.info(f"[cookie {cookie_id}] Timeout waiting for BM cards, trying to extract anyway...")
                
                await asyncio.sleep(3)
            except Exception as e:
                result["error"] = f"settings_nav: {e}"; return result

            # ---- extract BM ids ----
            try:
                bm_ids = await page.evaluate(EXTRACT_BMS_JS)
            except Exception as e:
                result["error"] = f"extract_exc: {e}"; return result

            if not bm_ids:
                result["error"] = "no_bms_found"; return result

            result["bm_count"] = len(bm_ids)
            log.info(f"[cookie {cookie_id}] found {len(bm_ids)} BM(s)")

            # ---- process each BM in its own NEW TAB ----
            for bm_id in bm_ids:
                bm_result = {"bm_id": bm_id, "created": [], "limit_hit": False, "error": ""}
                tab = None
                try:
                    tab = await ctx.new_page()
                    url = f"https://business.facebook.com/latest/settings/ad_accounts?business_id={bm_id}"
                    log.info(f"[cookie {cookie_id}] Opening tab for BM {bm_id}")
                    
                    await tab.goto(url, wait_until="networkidle", timeout=60000)
                    
                    log.info(f"[cookie {cookie_id}] Waiting 7 seconds for JS modules to load...")
                    await asyncio.sleep(7)

                    log.info(f"[cookie {cookie_id}] Running Ad Account Script for BM {bm_id}")
                    js_result = await tab.evaluate(AD_ACCOUNT_JS, {
                        "bmId": bm_id,
                        "count": AD_ACCOUNT_TARGET,
                        "name": "JK Store",
                    })

                    if isinstance(js_result, dict):
                        if js_result.get("error"):
                            bm_result["error"] = js_result["error"]
                        else:
                            bm_result["created"]   = js_result.get("created", [])
                            bm_result["limit_hit"] = bool(js_result.get("limit_hit"))
                            if js_result.get("last_error") and not bm_result["created"]:
                                bm_result["error"] = str(js_result["last_error"])[:200]
                except Exception as e:
                    bm_result["error"] = f"tab: {str(e)[:180]}"
                finally:
                    if tab:
                        try: await tab.close()
                        except: pass

                result["bms"].append(bm_result)
                result["total_ad_accounts"] += len(bm_result["created"])
                log.info(f"[cookie {cookie_id}] BM {bm_id}: "
                         f"{len(bm_result['created'])} ad(s) "
                         f"{'[LIMIT]' if bm_result['limit_hit'] else ''}")

        except Exception as e:
            result["error"] = f"crash: {e}"
        finally:
            try: await browser.close()
            except: pass
    return result

# ═══════════════════════════════════════════════════════════════════════
# Cleanup loop
# ═══════════════════════════════════════════════════════════════════════
async def cleanup_loop():
    while True:
        await asyncio.sleep(600)
        try:
            c = db()
            for u in c.execute("SELECT chat_id FROM users WHERE expires_at < ? AND chat_id != ?",
                               (time.time(), ADMIN_CHAT_ID)).fetchall():
                c.execute("DELETE FROM users WHERE chat_id=?", (u["chat_id"],))
            c.commit()
            c.execute("VACUUM")
            c.close()
        except Exception as e:
            log.error(f"Cleanup error: {e}")

# ═══════════════════════════════════════════════════════════════════════
# Smooth progress animation
# ═══════════════════════════════════════════════════════════════════════
async def animate_progress(update_msg, total_cookies, state, mode="bm"):
    current_pct = 5
    label = "BMs" if mode == "bm" else "Ad Accounts"
    try:
        await update_msg.edit_text(
            f"⚙️ Processing {total_cookies} Cookies ({label} mode)...\n\n"
            f"[□□□□□□□□□□] {current_pct}%\n\n⏳ Booting browsers...")
    except: pass
    await asyncio.sleep(2)

    while state["done"] < total_cookies:
        done = state["done"]
        target_pct = int((done / total_cookies) * 100)
        max_pct    = int(((done + 1) / total_cookies) * 100) - 1 if done < total_cookies else 100

        if current_pct < target_pct:
            current_pct = target_pct
        elif current_pct < max_pct:
            current_pct += 2
        if current_pct > 99: current_pct = 99

        bar = f"[{'■'*(current_pct//10)}{'□'*(10-(current_pct//10))}] {current_pct}%"
        status_text = "⏳ Processing accounts..." if done else "⏳ Checking logins..."

        try:
            await update_msg.edit_text(
                f"⚙️ Processing {total_cookies} Cookies ({label} mode)...\n\n"
                f"{bar}\n\n✅ Finished {done}/{total_cookies}\n{status_text}")
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except Exception:
            pass
        await asyncio.sleep(4)

# ═══════════════════════════════════════════════════════════════════════
# Batch runner
# ═══════════════════════════════════════════════════════════════════════
async def run_batch(app: Application, user_id: int, batch_id: str,
                    total_cookies: int, update_msg, mode="bm"):
    c = db()
    rows = c.execute("SELECT id, raw FROM cookies WHERE status='pending' AND user_id=? AND batch_id=?",
                     (user_id, batch_id)).fetchall()
    c.close()

    progress_state = {"done": 0}
    progress_lock  = asyncio.Lock()

    async def wrap_process(row):
        cid, raw = row["id"], row["raw"]
        update_cookie(cid, status="processing", mode=mode)
        try:
            if mode == "bm":
                result = await process_cookie(cid, user_id, raw)
            else:
                result = await process_ad_account_cookie(cid, user_id, raw)
        except Exception as e:
            result = {"cookie_id": cid, "created": 0, "bms": [], "verify": [],
                      "error": f"crash: {e}", "total_ad_accounts": 0, "bm_count": 0}

        if result.get("error"):
            update_cookie(cid, status="failed", error=result["error"][:300], mode=mode)
        else:
            if mode == "bm":
                restricted = [v for v in result.get("verify", []) if v.get("status") == "restricted"]
                status = "restricted" if restricted else "done"
                update_cookie(cid, status=status,
                              created=result["created"],
                              bms_json=json.dumps(result["bms"]),
                              verify_json=json.dumps(result["verify"]),
                              error="", mode=mode)
                for i, bm in enumerate(result["bms"]):
                    v = result["verify"][i] if i < len(result["verify"]) else {"status": "good"}
                    add_bm_row(cid, user_id, bm.get("id", "?"), bm.get("name", "?"),
                               v.get("status", "good"))
            else:
                update_cookie(cid, status="done",
                              created=result["total_ad_accounts"],
                              bms_json=json.dumps(result["bms"]),
                              verify_json="[]",
                              error="", mode=mode)

        async with progress_lock:
            progress_state["done"] += 1

    anim_task = asyncio.create_task(animate_progress(update_msg, total_cookies, progress_state, mode))
    tasks = [wrap_process(r) for r in rows]
    await asyncio.gather(*tasks)
    anim_task.cancel()
    progress_state["done"] = total_cookies

    try:
        await update_msg.edit_text(
            f"⚙️ Processing {total_cookies} Cookies ({'BMs' if mode=='bm' else 'Ad Accounts'} mode)...\n\n"
            f"[■■■■■■■■■■] 100%\n\n🏁 All cookies processed. Generating results...")
    except: pass

    if mode == "bm":
        await send_final_results(app, user_id, batch_id)
    else:
        await send_final_results_ad(app, user_id, batch_id)

    # ── auto wipe ──
    try:
        c = db()
        c.execute("DELETE FROM cookies WHERE user_id=? AND batch_id=?", (user_id, batch_id))
        c.execute("DELETE FROM bms WHERE user_id=?", (user_id,))
        c.commit(); c.close()
        log.info(f"Auto-wiped all work data for user {user_id}, batch {batch_id}")
    except Exception as e:
        log.error(f"Failed to auto-wipe data: {e}")

# ═══════════════════════════════════════════════════════════════════════
# Final results — BM mode
# ═══════════════════════════════════════════════════════════════════════
async def send_final_results(app: Application, user_id: int, batch_id: str):
    try:
        c = db()
        rows_2bm = c.execute("SELECT raw FROM cookies WHERE user_id=? AND batch_id=? AND created=2 AND status='done'", (user_id, batch_id)).fetchall()
        rows_5bm = c.execute("SELECT raw FROM cookies WHERE user_id=? AND batch_id=? AND created=5 AND status='done'", (user_id, batch_id)).fetchall()
        rows_other = c.execute("SELECT raw, created FROM cookies WHERE user_id=? AND batch_id=? AND created NOT IN (2,5) AND created > 0 AND status='done'", (user_id, batch_id)).fetchall()
        rows_zero = c.execute("SELECT raw FROM cookies WHERE user_id=? AND batch_id=? AND created=0 AND status='done'", (user_id, batch_id)).fetchall()
        rows_restrict = c.execute("SELECT raw FROM cookies WHERE user_id=? AND batch_id=? AND status='restricted'", (user_id, batch_id)).fetchall()
        rows_login = c.execute("SELECT raw FROM cookies WHERE user_id=? AND batch_id=? AND status='failed' AND error LIKE '%login_failed%'", (user_id, batch_id)).fetchall()
        rows_fail = c.execute("SELECT raw FROM cookies WHERE user_id=? AND batch_id=? AND status='failed' AND error NOT LIKE '%login_failed%'", (user_id, batch_id)).fetchall()
        c.close()

        def fmt(rows): return "\n\n".join([html.escape(r["raw"]) for r in rows])
        parts = []
        if rows_2bm:     parts.append(f"📌 <b>2 BMs Created ({len(rows_2bm)} Cookies):</b>\n<code>{fmt(rows_2bm)}</code>")
        if rows_5bm:     parts.append(f"📌 <b>5 BMs Created ({len(rows_5bm)} Cookies):</b>\n<code>{fmt(rows_5bm)}</code>")
        if rows_other:
            other = "".join([f"({r['created']} BM) <code>{html.escape(r['raw'])}</code>\n\n" for r in rows_other])
            parts.append(f"📌 <b>Other Counts ({len(rows_other)} Cookies):</b>\n{other}")
        if rows_zero:    parts.append(f"⚠️ <b>0 BMs Created / Limit Reached ({len(rows_zero)} Cookies):</b>\n<code>{fmt(rows_zero)}</code>")
        if rows_restrict:parts.append(f"🚫 <b>Restricted Cookies ({len(rows_restrict)}):</b>\n<code>{fmt(rows_restrict)}</code>")
        if rows_login:   parts.append(f"🔒 <b>Login Failed ({len(rows_login)}):</b>\n<code>{fmt(rows_login)}</code>")
        if rows_fail:    parts.append(f"❌ <b>Other Errors ({len(rows_fail)}):</b>\n<code>{fmt(rows_fail)}</code>")

        total = (len(rows_2bm)+len(rows_5bm)+len(rows_other)+len(rows_zero)
                 +len(rows_restrict)+len(rows_login)+len(rows_fail))
        header = f"✅ <b>SUCCESS!</b>\nProcessed {total} cookie(s).\n\n"
        if not parts:
            await app.bot.send_message(user_id, header + "No results to show."); return

        current = header
        for p in parts:
            if len(p) > 4000:
                await app.bot.send_message(user_id, p[:4000], parse_mode="HTML"); p = p[4000:]
            if len(current) + len(p) > 3800:
                await app.bot.send_message(user_id, current, parse_mode="HTML"); current = p + "\n\n"
            else:
                current += p + "\n\n"
        if current: await app.bot.send_message(user_id, current, parse_mode="HTML")
    except Exception as e:
        log.error(f"Error sending final results: {e}")
        try: await app.bot.send_message(user_id, f"❌ Error generating results: {e}")
        except: pass

# ═══════════════════════════════════════════════════════════════════════
# Final results — Ad Account mode
# ═══════════════════════════════════════════════════════════════════════
async def send_final_results_ad(app: Application, user_id: int, batch_id: str):
    try:
        c = db()
        rows = c.execute("SELECT * FROM cookies WHERE user_id=? AND batch_id=?",
                         (user_id, batch_id)).fetchall()
        c.close()

        done = [r for r in rows if r["status"] == "done"]
        restricted = [r for r in rows if r["status"] == "restricted"]
        failed = [r for r in rows if r["status"] == "failed"]

        total_bms = 0
        total_ads = 0
        limit_hits = 0
        per_cookie_lines = []

        for r in done:
            try: bms = json.loads(r["bms_json"] or "[]")
            except: bms = []
            if not bms: continue

            line = f"\n🍪 <b>Cookie #{r['id']}</b> — {len(bms)} BM(s)"
            sub = ""
            for bm in bms:
                total_bms += 1
                ads = bm.get("created", [])
                total_ads += len(ads)
                flag = ""
                if bm.get("limit_hit"):
                    limit_hits += 1
                    flag = " ⛔ <i>limit_or_block</i>"
                err = f" — <i>{html.escape(bm['error'])}</i>" if bm.get("error") else ""
                sub += f"\n   • BM <code>{bm['bm_id']}</code>: <b>{len(ads)}</b> ad(s){flag}{err}"
                for a in ads:
                    sub += f"\n      → <code>{a.get('id','?')}</code> <i>{html.escape(a.get('name',''))}</i>"
            per_cookie_lines.append(line + sub)

        header = (
            "✅ <b>SUCCESS! (Ad Account Mode)</b>\n\n"
            f"🧾 Cookies processed: <b>{len(done)}</b>\n"
            f"🏢 BMs scanned: <b>{total_bms}</b>\n"
            f"📁 Ad Accounts created: <b>{total_ads}</b>\n"
            f"⛔ BM(s) hit limit: <b>{limit_hits}</b>\n"
        )
        if restricted: header += f"🚫 Restricted cookies: <b>{len(restricted)}</b>\n"
        if failed:     header += f"❌ Failed cookies: <b>{len(failed)}</b>\n"

        chunks = [header]
        for line in per_cookie_lines:
            if len(chunks[-1]) + len(line) > 3800:
                chunks.append("")
            chunks[-1] += line

        if failed:
            f = "\n\n❌ <b>Failed cookies:</b>\n"
            for r in failed:
                f += f"• #{r['id']} — <i>{html.escape((r['error'] or '')[:120])}</i>\n"
            if len(chunks[-1]) + len(f) > 3800:
                chunks.append("")
            chunks[-1] += f

        for ch in chunks:
            if ch.strip():
                await app.bot.send_message(user_id, ch, parse_mode="HTML")
    except Exception as e:
        log.error(f"Error sending ad-account results: {e}")
        try: await app.bot.send_message(user_id, f"❌ Error generating results: {e}")
        except: pass

# ═══════════════════════════════════════════════════════════════════════
# UI & Menus
# ═══════════════════════════════════════════════════════════════════════
def get_admin_inline_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👥 User List", callback_data="admin_users"),
         InlineKeyboardButton("📊 Stats", callback_data="admin_stats")],
        [InlineKeyboardButton("📢 Broadcast Message", callback_data="admin_broadcast"),
         InlineKeyboardButton("➕ Add User", callback_data="admin_add_help")],
    ])

ADMIN_REPLY_KB = ReplyKeyboardMarkup(
    [[KeyboardButton("🏢 BM"), KeyboardButton("📱 Add Account")],
     [KeyboardButton("👑 Control Panel"), KeyboardButton("📊 Bot Stats")],
     [KeyboardButton("🧹 Clear My Data")]],
    resize_keyboard=True, is_persistent=True
)

USER_REPLY_KB = ReplyKeyboardMarkup(
    [[KeyboardButton("🏢 BM"), KeyboardButton("📱 Add Account")],
     [KeyboardButton("📊 Check Status"), KeyboardButton("📞 Contact Admin")]],
    resize_keyboard=True, is_persistent=True
)

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id  = update.effective_user.id
    username = update.effective_user.username or str(user_id)

    if user_id == ADMIN_CHAT_ID:
        await update.message.reply_html("👑 <b>Welcome Admin!</b>\nSelect mode:", reply_markup=ADMIN_REPLY_KB)
        return

    u = get_user(user_id)
    if not u:
        c = db()
        c.execute("INSERT INTO users (chat_id, username, last_active, mode) VALUES (?,?,?, 'bm')",
                  (user_id, username, time.time()))
        c.commit(); c.close()

        kb = [[InlineKeyboardButton("✅ Approve", callback_data=f"app_{user_id}"),
               InlineKeyboardButton("❌ Reject",  callback_data=f"rej_{user_id}")]]
        await context.bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=f"🔔 <b>New User Request!</b>\n\n👤 @{username}\n🆔 <code>{user_id}</code>",
            reply_markup=InlineKeyboardMarkup(kb), parse_mode="HTML")
        await update.message.reply_text("⏳ Wait for admin approval.",
                                        reply_markup=ReplyKeyboardMarkup([[]], resize_keyboard=True))
        return

    if not u["is_approved"]:
        await update.message.reply_text("⏳ Access not approved yet.",
                                        reply_markup=ReplyKeyboardMarkup([[]], resize_keyboard=True))
    elif time.time() > u["expires_at"]:
        await update.message.reply_text("❌ Subscription expired.",
                                        reply_markup=ReplyKeyboardMarkup([[]], resize_keyboard=True))
    else:
        exp = time.strftime('%d-%b-%Y %I:%M %p', time.localtime(u["expires_at"]))
        mode = u["mode"] or "bm"
        await update.message.reply_html(
            f"✅ <b>Welcome!</b>\n\nExpires: <code>{exp}</code>\n"
            f"Current mode: <b>{'🏢 BM' if mode=='bm' else '📱 Add Account'}</b>\n\n"
            f"👇 Pick a mode, then send your cookies.",
            reply_markup=USER_REPLY_KB)

async def handle_admin_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.from_user.id != ADMIN_CHAT_ID: return
    await query.answer()
    data = query.data

    if data.startswith("app_"):
        uid = int(data.split("_")[1])
        context.user_data[f"awaiting_days_{uid}"] = True
        await query.message.edit_text(f"🆔 How many days of access for user <code>{uid}</code>?")
    elif data.startswith("rej_"):
        uid = int(data.split("_")[1])
        c = db(); c.execute("DELETE FROM users WHERE chat_id=?", (uid,)); c.commit(); c.close()
        await query.message.edit_text("❌ User rejected.")
    elif data == "admin_users":
        c = db(); rows = c.execute("SELECT * FROM users WHERE chat_id != ?", (ADMIN_CHAT_ID,)).fetchall(); c.close()
        if not rows:
            return await query.message.edit_text("No users found.", reply_markup=get_admin_inline_menu())
        txt = "👥 <b>User List</b>\n\n"
        for r in rows:
            status = "🟢 Active" if r["is_approved"] and time.time() <= r["expires_at"] else "🔴 Inactive"
            exp = time.strftime('%d-%b-%Y', time.localtime(r["expires_at"])) if r["expires_at"] > 0 else "N/A"
            mode = "🏢 BM" if (r["mode"] or "bm") == "bm" else "📱 Add"
            txt += f"👤 @{r['username']} | <code>{r['chat_id']}</code>\nStatus: {status} | Exp: {exp} | Mode: {mode}\n\n"
        await query.message.edit_text(txt, parse_mode="HTML", reply_markup=get_admin_inline_menu())
    elif data == "admin_broadcast":
        context.user_data["awaiting_broadcast"] = True
        await query.message.edit_text("📢 Type the message for ALL users (/cancel to abort):")
    elif data == "admin_add_help":
        await query.message.edit_text("Use: <code>/add 123456789 30</code>", parse_mode="HTML",
                                      reply_markup=get_admin_inline_menu())
    elif data == "admin_stats":
        c = db()
        total  = c.execute("SELECT COUNT(*) FROM cookies").fetchone()[0]
        done   = c.execute("SELECT COUNT(*) FROM cookies WHERE status='done'").fetchone()[0]
        restr  = c.execute("SELECT COUNT(*) FROM cookies WHERE status='restricted'").fetchone()[0]
        fail   = c.execute("SELECT COUNT(*) FROM cookies WHERE status='failed'").fetchone()[0]
        c.close()
        await query.message.edit_text(
            f"📊 <b>Bot Stats</b>\n\n🔹 Total: {total}\n✅ Done: {done}\n"
            f"⚠️ Restricted: {restr}\n❌ Failed: {fail}",
            parse_mode="HTML", reply_markup=get_admin_inline_menu())
    elif data.startswith("reply_"):
        uid = int(data.split("_")[1])
        context.user_data[f"awaiting_reply_{uid}"] = True
        await query.message.edit_text(f"💬 Type your reply for user <code>{uid}</code>:")

async def cmd_add_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_CHAT_ID: return
    args = context.args
    if len(args) != 2:
        return await update.message.reply_text("Use: /add <chat_id> <days>")
    try:
        uid, days = int(args[0]), int(args[1])
        expires = time.time() + (days * 24 * 3600)
        c = db()
        c.execute("INSERT INTO users (chat_id, is_approved, expires_at, mode) VALUES (?, 1, ?, 'bm') "
                  "ON CONFLICT(chat_id) DO UPDATE SET is_approved=1, expires_at=?",
                  (uid, expires, expires))
        c.commit(); c.close()
        await update.message.reply_text(f"✅ Approved {days} days.")
        try: await context.bot.send_message(uid, f"🎉 Access granted for {days} days!",
                                            reply_markup=USER_REPLY_KB)
        except: pass
    except ValueError:
        await update.message.reply_text("Use numbers.")

async def handle_text_inputs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text    = update.message.text.strip()

    # ── UNIVERSAL MODE SELECTION ──
    if is_authorized(user_id):
        if text in ("🏢 BM", "/mode_bm"):
            set_user_mode(user_id, "bm")
            return await update.message.reply_text(
                "✅ <b>BM mode selected</b>\n\nSend your cookies to start BM creation.",
                parse_mode="HTML", reply_markup=ADMIN_REPLY_KB if user_id == ADMIN_CHAT_ID else USER_REPLY_KB)
                
        if text in ("📱 Add Account", "📁 Ad Account", "/mode_ad"):
            set_user_mode(user_id, "ad_account")
            return await update.message.reply_text(
                "✅ <b>Add Account mode selected</b>\n\nSend your cookies. The bot will:\n"
                "1️⃣ Login\n2️⃣ Open https://business.facebook.com/settings/\n"
                "3️⃣ Extract all BMs\n4️⃣ Open each BM in a new tab\n"
                f"5️⃣ Create up to {AD_ACCOUNT_TARGET} ad account(s) per BM (name: <code>JK Store</code>)",
                parse_mode="HTML", reply_markup=ADMIN_REPLY_KB if user_id == ADMIN_CHAT_ID else USER_REPLY_KB)

    # ───── ADMIN ─────
    if user_id == ADMIN_CHAT_ID:
        if context.user_data.get("awaiting_broadcast"):
            del context.user_data["awaiting_broadcast"]
            if text == "/cancel": return await update.message.reply_text("Cancelled.")
            c = db(); rows = c.execute("SELECT chat_id FROM users").fetchall(); c.close()
            ok = 0
            for r in rows:
                try:
                    await context.bot.send_message(r["chat_id"], f"📢 <b>Admin:</b>\n\n{text}",
                                                   parse_mode="HTML"); ok += 1
                except: pass
            return await update.message.reply_text(f"✅ Sent to {ok} users.")

        key = next((k for k in context.user_data if k.startswith("awaiting_reply_")), None)
        if key:
            uid = int(key.split("_")[-1]); del context.user_data[key]
            try:
                await context.bot.send_message(uid, f"👑 <b>Admin:</b>\n\n{text}",
                                               parse_mode="HTML", reply_markup=USER_REPLY_KB)
                await update.message.reply_text("✅ Reply sent.")
            except: await update.message.reply_text("❌ Failed.")
            return

        key = next((k for k in context.user_data if k.startswith("awaiting_days_")), None)
        if key:
            uid = int(key.split("_")[-1])
            try:
                days = int(text); exp = time.time() + days * 86400
                c = db(); c.execute("UPDATE users SET is_approved=1, expires_at=? WHERE chat_id=?",
                                    (exp, uid)); c.commit(); c.close()
                del context.user_data[key]
                await update.message.reply_text(f"✅ Approved {days} days.")
                try: await context.bot.send_message(uid, f"🎉 Access granted for {days} days!",
                                                    reply_markup=USER_REPLY_KB)
                except: pass
            except: await update.message.reply_text("⚠️ Send numbers only.")
            return

        if text == "👑 Control Panel":
            return await update.message.reply_html("👑 <b>ADMIN PANEL</b>", reply_markup=get_admin_inline_menu())
        elif text == "📊 Bot Stats":
            c = db()
            total  = c.execute("SELECT COUNT(*) FROM cookies").fetchone()[0]
            done   = c.execute("SELECT COUNT(*) FROM cookies WHERE status='done'").fetchone()[0]
            restr  = c.execute("SELECT COUNT(*) FROM cookies WHERE status='restricted'").fetchone()[0]
            fail   = c.execute("SELECT COUNT(*) FROM cookies WHERE status='failed'").fetchone()[0]
            c.close()
            return await update.message.reply_html(
                f"📊 <b>Stats</b>\nTotal: {total}\nDone: {done}\nRestricted: {restr}\nFailed: {fail}")
        elif text == "🧹 Clear My Data":
            c = db()
            c.execute("DELETE FROM cookies WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM bms WHERE user_id=?", (user_id,))
            c.commit(); c.close()
            return await update.message.reply_text("🧹 Cleared.")

    # ───── USER STATUS / CONTACT ─────
    if text == "📊 Check Status" and is_authorized(user_id):
        c = db()
        total = c.execute("SELECT COUNT(*) FROM cookies WHERE user_id=?", (user_id,)).fetchone()[0]
        done  = c.execute("SELECT COUNT(*) FROM cookies WHERE user_id=? AND status='done'", (user_id,)).fetchone()[0]
        restr = c.execute("SELECT COUNT(*) FROM cookies WHERE user_id=? AND status='restricted'", (user_id,)).fetchone()[0]
        fail  = c.execute("SELECT COUNT(*) FROM cookies WHERE user_id=? AND status='failed'", (user_id,)).fetchone()[0]
        c.close()
        mode = get_user_mode(user_id)
        return await update.message.reply_html(
            f"📊 <b>Status</b>\nMode: <b>{'🏢 BM' if mode=='bm' else '📱 Add Account'}</b>\n"
            f"Active Total: {total}\nDone: {done}\nRestricted: {restr}\nFailed: {fail}")

    if text == "📞 Contact Admin" and is_authorized(user_id):
        context.user_data["awaiting_contact"] = True
        return await update.message.reply_text("💬 Type your message (/cancel to abort):")

    if context.user_data.get("awaiting_contact") and is_authorized(user_id):
        del context.user_data["awaiting_contact"]
        if text == "/cancel": return await update.message.reply_text("Cancelled.")
        username = update.effective_user.username or user_id
        kb = [[InlineKeyboardButton("💬 Reply", callback_data=f"reply_{user_id}")]]
        await context.bot.send_message(ADMIN_CHAT_ID, f"📩 <b>From @{username}:</b>\n\n{text}",
                                       parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))
        return await update.message.reply_text("✅ Sent to Admin.")

    # ───── COOKIE INPUT ─────
    if not is_authorized(user_id):
        return await update.message.reply_text("⏳ Not authorized.")

    lines = [l.strip() for l in text.splitlines() if l.strip()]
    valid = [l for l in lines if "c_user=" in l and "xs=" in l]
    if not valid:
        return await update.message.reply_text("❌ No valid cookies found.")

    mode = get_user_mode(user_id)
    batch_id = str(int(time.time()))
    add_cookies(user_id, valid, batch_id, mode=mode)

    label = "BMs" if mode == "bm" else "Ad Accounts"
    msg = await update.message.reply_text(
        f"⚙️ Starting queue ({label} mode)...\n\n[□□□□□□□□□□] 0%")

    asyncio.create_task(run_batch(context.application, user_id, batch_id,
                                  len(valid), msg, mode))

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error(f"Error: {context.error}")
    if isinstance(context.error, NetworkError): return
    if isinstance(update, Update) and update.effective_message:
        try: await update.effective_message.reply_text(f"❌ Error: {str(context.error)}")
        except: pass

def main():
    if not BOT_TOKEN or not ADMIN_CHAT_ID:
        sys.exit("❌ Missing .env (BOT_TOKEN / ADMIN_CHAT_ID)")
    acquire_lock(); atexit.register(release_lock); db_init()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("add", cmd_add_user))
    app.add_handler(CallbackQueryHandler(handle_admin_callbacks))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_inputs))
    app.add_error_handler(error_handler)

    async def post_init(application: Application):
        asyncio.create_task(cleanup_loop())
    app.post_init = post_init
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

if __name__ == "__main__":
    main()