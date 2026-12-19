import asyncio
import base64
import collections
import json
import os
import re
import signal
import sys
import time
import aiohttp
from aiohttp import web

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
API_BASE = f"https://api.telegram.org/bot{TOKEN}"
APP_DIR = os.environ.get("APP_DIR", "/data/app")
PAYLOAD_DIR = os.environ.get("PAYLOAD_DIR", "/opt/payload")
ALLOWED = {x.strip() for x in os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if x.strip()}
STATE_GH_TOKEN = os.environ.get("STATE_GH_TOKEN", "").strip()
STATE_GH_REPO = os.environ.get("STATE_GH_REPO", "cutexora/glory-bot-state").strip()
STATE_GH_BRANCH = os.environ.get("STATE_GH_BRANCH", "main").strip()
KEEPALIVE_URL = os.environ.get("KEEPALIVE_URL", "").strip()
if not KEEPALIVE_URL:
    _render_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if _render_url:
        KEEPALIVE_URL = _render_url + "/health"
GH_API = "https://api.github.com"
STATE_FILES = ("accounts.json", "accounts.txt", "token_cache.json", "devices.json", "clan_state.json", "codexgojo.json")

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
REGIONS = [
    ("IND", "India"), ("BR", "Brazil"), ("USA", "United States"), ("ID", "Indonesia"),
    ("TH", "Thailand"), ("VN", "Vietnam"), ("ME", "Middle East"), ("SG", "Singapore"),
    ("PK", "Pakistan"), ("BD", "Bangladesh"), ("EUROPE", "Europe"), ("RU", "Russia"),
    ("NA", "North America"), ("SAC", "South America"), ("TW", "Taiwan"), ("ALL", "ALL SERVERS"),
]

HTTP = None
LOG_BUF = collections.deque(maxlen=500)
ACTIVE = {"proc": None, "kind": None, "chat": None, "starting": False}
STATE = {}
STATE_LOCK = asyncio.Lock()
STATE_SHA = None
STATE_LAST = None


def clean(s):
    s = ANSI_RE.sub("", str(s)).replace("\r", "")
    return s.rstrip()


def allowed(chat_id):
    return not ALLOWED or str(chat_id) in ALLOWED


def child_env():
    env = dict(os.environ)
    env.pop("TELEGRAM_BOT_TOKEN", None)
    env.pop("STATE_GH_TOKEN", None)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def seed_files():
    os.makedirs(APP_DIR, exist_ok=True)
    if not os.path.isdir(PAYLOAD_DIR):
        return
    for name in os.listdir(PAYLOAD_DIR):
        src = os.path.join(PAYLOAD_DIR, name)
        dst = os.path.join(APP_DIR, name)
        if os.path.isfile(src) and not os.path.exists(dst):
            with open(src, "rb") as rf, open(dst, "wb") as wf:
                wf.write(rf.read())


def state_headers():
    return {
        "Authorization": f"token {STATE_GH_TOKEN}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "codexgojo-render-bot",
    }


async def restore_state():
    global STATE_SHA, STATE_LAST
    if not STATE_GH_TOKEN or not STATE_GH_REPO:
        return
    os.makedirs(APP_DIR, exist_ok=True)
    url = f"{GH_API}/repos/{STATE_GH_REPO}/contents/state.json"
    try:
        async with HTTP.get(url, params={"ref": STATE_GH_BRANCH}, headers=state_headers()) as r:
            if r.status == 404:
                print("[state] no saved state yet", flush=True)
                return
            if r.status != 200:
                print(f"[state] restore HTTP {r.status}", flush=True)
                return
            j = await r.json()
        STATE_SHA = j.get("sha")
        raw = None
        if j.get("content"):
            raw = base64.b64decode(j["content"])
        elif j.get("download_url"):
            async with HTTP.get(j["download_url"], headers=state_headers()) as r:
                if r.status == 200:
                    raw = await r.read()
        if not raw:
            return
        bundle = json.loads(raw.decode("utf-8"))
        restored = 0
        for name in STATE_FILES:
            if name not in bundle:
                continue
            data = base64.b64decode(bundle[name])
            dst = os.path.join(APP_DIR, name)
            with open(dst + ".restore", "wb") as f:
                f.write(data)
            os.replace(dst + ".restore", dst)
            restored += 1
        STATE_LAST = json.dumps({k: bundle[k] for k in STATE_FILES if k in bundle}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        print(f"[state] restored {restored} file(s)", flush=True)
    except Exception as e:
        print(f"[state] restore failed: {e}", flush=True)


async def backup_state(force=False):
    global STATE_SHA, STATE_LAST
    if not STATE_GH_TOKEN or not STATE_GH_REPO or HTTP is None:
        return
    async with STATE_LOCK:
        try:
            bundle = {}
            for name in STATE_FILES:
                p = os.path.join(APP_DIR, name)
                if os.path.isfile(p):
                    with open(p, "rb") as f:
                        bundle[name] = base64.b64encode(f.read()).decode("ascii")
            raw = json.dumps(bundle, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            if not force and raw == STATE_LAST:
                return
            content = base64.b64encode(raw.encode("utf-8")).decode("ascii")
            url = f"{GH_API}/repos/{STATE_GH_REPO}/contents/state.json"
            for attempt in range(3):
                payload = {"message": "Sync CODEXGOJO state", "content": content, "branch": STATE_GH_BRANCH}
                if STATE_SHA:
                    payload["sha"] = STATE_SHA
                async with HTTP.put(url, headers=state_headers(), json=payload) as r:
                    if r.status in (200, 201):
                        j = await r.json()
                        STATE_SHA = (j.get("content") or {}).get("sha") or STATE_SHA
                        STATE_LAST = raw
                        print(f"[state] backed up {len(bundle)} file(s)", flush=True)
                        return
                    body = (await r.read()).decode("utf-8", errors="replace")[:160]
                    print(f"[state] backup HTTP {r.status}: {body}", flush=True)
                    if r.status not in (404, 409, 422):
                        return
                async with HTTP.get(url, params={"ref": STATE_GH_BRANCH}, headers=state_headers()) as r:
                    if r.status == 200:
                        j = await r.json()
                        STATE_SHA = j.get("sha")
                    else:
                        STATE_SHA = None
        except Exception as e:
            print(f"[state] backup failed: {e}", flush=True)


async def state_sync_loop():
    while True:
        await asyncio.sleep(15)
        await backup_state()


async def keepalive_loop():
    if not KEEPALIVE_URL:
        print("[keepalive] disabled (no KEEPALIVE_URL / RENDER_EXTERNAL_URL)", flush=True)
        return
    print(f"[keepalive] target {KEEPALIVE_URL}", flush=True)
    await asyncio.sleep(60)
    while True:
        try:
            async with HTTP.get(KEEPALIVE_URL, timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status >= 400:
                    print(f"[keepalive] HTTP {r.status}", flush=True)
        except Exception as e:
            print(f"[keepalive] {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(240)


async def health(request):
    return web.Response(text="ok")


async def root(request):
    return web.Response(text="CODEXGOJO bot online")


async def start_web():
    app = web.Application()
    app.router.add_get("/", root)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    port = int(os.environ.get("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"[web] listening on 0.0.0.0:{port}", flush=True)
    return runner


async def tg(method, payload=None, params=None):
    if HTTP is None:
        return {"ok": False, "description": "no http session"}
    try:
        if params is not None:
            async with HTTP.get(f"{API_BASE}/{method}", params=params) as r:
                return await r.json()
        async with HTTP.post(f"{API_BASE}/{method}", json=payload or {}) as r:
            return await r.json()
    except Exception as e:
        print(f"[tg:{method}] {e}", flush=True)
        return {"ok": False, "description": str(e)}


async def send_message(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text[:4090], "disable_web_page_preview": True}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    res = await tg("sendMessage", payload)
    if not res.get("ok"):
        print(f"[sendMessage] {res.get('description')}", flush=True)
    return res


async def send_long(chat_id, text, reply_markup=None):
    text = text or "(no output)"
    chunks = []
    while len(text) > 3800:
        cut = text.rfind("\n", 0, 3800)
        if cut < 1000:
            cut = 3800
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    chunks.append(text)
    for i, chunk in enumerate(chunks):
        await send_message(chat_id, chunk, reply_markup if i == len(chunks) - 1 else None)


def main_menu():
    return {"inline_keyboard": [
        [{"text": "⚡ Generate IDs", "callback_data": "menu:gen"}, {"text": "🛡 Join Guild", "callback_data": "menu:guild"}],
        [{"text": "▶️ Start Match", "callback_data": "menu:start"}, {"text": "🚀 Auto Start", "callback_data": "menu:auto"}],
        [{"text": "📊 Status", "callback_data": "menu:status"}, {"text": "📜 Logs", "callback_data": "menu:logs"}],
        [{"text": "✂️ Delete All", "callback_data": "menu:del"}, {"text": "⏹ Stop", "callback_data": "menu:stop"}],
    ]}


def region_menu():
    btns = [{"text": f"{code}", "callback_data": f"reg:{code}"} for code, _ in REGIONS]
    rows = [btns[i:i + 4] for i in range(0, len(btns), 4)]
    rows.append([{"text": "⬅️ Back", "callback_data": "menu"}])
    return {"inline_keyboard": rows}


def is_busy():
    if ACTIVE.get("starting"):
        return True
    p = ACTIVE.get("proc")
    return p is not None and p.returncode is None


def read_accounts():
    try:
        with open(os.path.join(APP_DIR, "accounts.json"), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return list(data.values())
    except Exception:
        pass
    return []


def read_cache_count():
    try:
        with open(os.path.join(APP_DIR, "token_cache.json"), encoding="utf-8") as f:
            data = json.load(f)
        return len(data) if isinstance(data, (dict, list)) else 0
    except Exception:
        return 0


async def pump(proc):
    try:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            text = clean(line.decode("utf-8", errors="replace"))
            if text:
                LOG_BUF.append(text)
    except Exception as e:
        LOG_BUF.append(f"[read error] {e}")


async def spawn_proc(args, script=None, keep_stdin=False):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, *args,
        cwd=APP_DIR,
        stdin=asyncio.subprocess.PIPE if (script is not None or keep_stdin) else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=child_env(),
    )
    if script is not None:
        proc.stdin.write(script.encode())
        await proc.stdin.drain()
        if not keep_stdin:
            try:
                proc.stdin.close()
            except Exception:
                pass
    return proc


async def run_scripted(chat_id, label, script, timeout=1800):
    if is_busy():
        await send_message(chat_id, f"⚠️ Already running: {ACTIVE.get('kind')}. Pehle Stop karo.")
        return
    ACTIVE.update(proc=None, kind=label, chat=chat_id, starting=True)
    LOG_BUF.clear()
    await send_message(chat_id, f"⏳ {label} start ho raha hai...")
    try:
        proc = await spawn_proc(["app.pyc"], script=script)
    except Exception as e:
        ACTIVE.update(kind=None, chat=None, starting=False)
        await send_message(chat_id, f"❌ start failed: {e}")
        return
    ACTIVE.update(proc=proc, kind=label, chat=chat_id, starting=False)
    try:
        await asyncio.wait_for(pump(proc), timeout=timeout)
        rc = await proc.wait()
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        rc = -9
        LOG_BUF.append(f"[timeout after {timeout}s]")
    except Exception as e:
        LOG_BUF.append(f"[error] {e}")
        rc = -1
    finally:
        if ACTIVE.get("proc") is proc:
            ACTIVE.update(proc=None, kind=None, chat=None, starting=False)
    await backup_state()
    tail = "\n".join(list(LOG_BUF)[-90:])
    if not tail:
        tail = "(no output)"
    await send_long(chat_id, f"🏁 {label} finished (exit {rc})\n\n{tail}", main_menu())


async def watch_long(proc, chat_id, label):
    try:
        await pump(proc)
        rc = await proc.wait()
    except Exception as e:
        rc = -1
        LOG_BUF.append(f"[error] {e}")
    finally:
        if ACTIVE.get("proc") is proc:
            ACTIVE.update(proc=None, kind=None, chat=None)
    await backup_state()
    tail = "\n".join(list(LOG_BUF)[-80:])
    await send_long(chat_id, f"🏁 {label} stopped/finished (exit {rc})\n\n{tail}", main_menu())


async def start_long(chat_id, kind):
    if is_busy():
        await send_message(chat_id, f"⚠️ Already running: {ACTIVE.get('kind')}. Pehle Stop karo.")
        return
    LOG_BUF.clear()
    label = "Start Match" if kind == "start" else "Auto Start"
    ACTIVE.update(proc=None, kind=label, chat=chat_id, starting=True)
    try:
        if kind == "start":
            proc = await spawn_proc(["app.pyc"], script="3\n", keep_stdin=True)
        else:
            proc = await spawn_proc(["app.pyc", "--auto-start"])
    except Exception as e:
        ACTIVE.update(kind=None, chat=None, starting=False)
        await send_message(chat_id, f"❌ start failed: {e}")
        return
    ACTIVE.update(proc=proc, kind=label, chat=chat_id, starting=False)
    await send_message(chat_id, f"▶️ {label} chalu ho gaya. /status ya /logs dekho; rokne ke liye Stop dabao.", main_menu())
    asyncio.create_task(watch_long(proc, chat_id, label))


async def stop_active(chat_id):
    proc = ACTIVE.get("proc")
    if proc is None or proc.returncode is not None:
        await send_message(chat_id, "Koi process nahi chal raha.", main_menu())
        return
    try:
        proc.send_signal(signal.SIGINT)
    except Exception:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=8)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
    await send_message(chat_id, "⏹ Stop signal bhej diya.", main_menu())


async def handle_command(chat_id, text):
    cmd = text.split()[0].split("@")[0].lower()
    if cmd in ("/start", "/menu"):
        STATE.pop(chat_id, None)
        accs = len(read_accounts())
        await send_message(chat_id, f"CODEXGOJO Control Bot\nSaved IDs: {accs}\nMenu se choose karo:", main_menu())
    elif cmd == "/status":
        await show_status(chat_id)
    elif cmd == "/logs":
        await show_logs(chat_id)
    elif cmd == "/stop":
        await stop_active(chat_id)
    elif cmd == "/gen":
        parts = text.split()
        if len(parts) >= 3 and parts[1].upper() in {c for c, _ in REGIONS} and parts[2].isdigit():
            count = min(40, max(1, int(parts[2])))
            asyncio.create_task(run_scripted(chat_id, f"Generate {parts[1].upper()} x{count}", f"1\n{parts[1].upper()}\n{count}\n\n"))
        else:
            await send_message(chat_id, "Use: /gen IND 4")
    elif cmd == "/guild":
        parts = text.split()
        if len(parts) >= 2 and parts[1].isdigit():
            asyncio.create_task(run_scripted(chat_id, f"Join Guild {parts[1]}", f"2\n{parts[1]}\n\n"))
        else:
            await send_message(chat_id, "Use: /guild <clan_id>")
    else:
        await send_message(chat_id, "Command samajh nahi aaya. /menu kholo.", main_menu())


async def show_status(chat_id):
    proc = ACTIVE.get("proc")
    running = "haan" if (proc is not None and proc.returncode is None) else "nahi"
    kind = ACTIVE.get("kind") or "-"
    accs = len(read_accounts())
    cache = read_cache_count()
    text = (
        "📊 CODEXGOJO STATUS\n"
        f"Running: {running} ({kind})\n"
        f"Saved IDs: {accs}\n"
        f"Token cache entries: {cache}\n"
        f"App dir: {APP_DIR}"
    )
    await send_message(chat_id, text, main_menu())


async def show_logs(chat_id):
    tail = "\n".join(list(LOG_BUF)[-80:])
    await send_long(chat_id, "📜 LOGS\n\n" + (tail or "(no logs yet)"), main_menu())


async def handle_callback(chat_id, data):
    if data == "menu":
        STATE.pop(chat_id, None)
        await send_message(chat_id, "Main menu:", main_menu())
    elif data == "menu:gen":
        STATE.pop(chat_id, None)
        await send_message(chat_id, "Region select karo:", region_menu())
    elif data.startswith("reg:"):
        code = data.split(":", 1)[1]
        STATE[chat_id] = {"action": "gen_count", "region": code}
        await send_message(chat_id, f"Region: {code}\nKitne IDs? 1–40 bhejo (default 4):")
    elif data == "menu:guild":
        STATE[chat_id] = {"action": "guild_clan"}
        await send_message(chat_id, "Guild / Clan ID (digits) bhejo:")
    elif data == "menu:start":
        await start_long(chat_id, "start")
    elif data == "menu:auto":
        await start_long(chat_id, "auto")
    elif data == "menu:status":
        await show_status(chat_id)
    elif data == "menu:logs":
        await show_logs(chat_id)
    elif data == "menu:del":
        await send_message(chat_id, "Pakka sab saved IDs delete karne hain?", {"inline_keyboard": [
            [{"text": "✅ Haan, Delete All", "callback_data": "del:yes"}],
            [{"text": "❌ Cancel", "callback_data": "menu"}],
        ]})
    elif data == "del:yes":
        asyncio.create_task(run_scripted(chat_id, "Delete All IDs", "4\nall\nY\n\n"))
    elif data == "menu:stop":
        await stop_active(chat_id)


async def handle_text(chat_id, text):
    text = text.strip()
    if not text:
        return
    if text.startswith("/"):
        await handle_command(chat_id, text)
        return
    st = STATE.get(chat_id)
    if st and st.get("action") == "gen_count":
        count = int(text) if text.isdigit() else 4
        count = min(40, max(1, count))
        region = st.get("region", "IND")
        STATE.pop(chat_id, None)
        asyncio.create_task(run_scripted(chat_id, f"Generate {region} x{count}", f"1\n{region}\n{count}\n\n"))
    elif st and st.get("action") == "guild_clan":
        if not text.isdigit():
            await send_message(chat_id, "Clan ID sirf digits honi chahiye. Dobara bhejo:")
            return
        STATE.pop(chat_id, None)
        asyncio.create_task(run_scripted(chat_id, f"Join Guild {text}", f"2\n{text}\n\n"))
    else:
        await send_message(chat_id, "Menu se option choose karo:", main_menu())


async def handle_update(update):
    if "callback_query" in update:
        cb = update["callback_query"]
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        await tg("answerCallbackQuery", {"callback_query_id": cb.get("id")})
        if chat_id is None or not allowed(chat_id):
            return
        try:
            await handle_callback(chat_id, str(cb.get("data") or ""))
        except Exception as e:
            await send_message(chat_id, f"❌ Callback error: {e}")
        return
    msg = update.get("message")
    if not msg:
        return
    chat_id = (msg.get("chat") or {}).get("id")
    if chat_id is None or not allowed(chat_id):
        return
    try:
        await handle_text(chat_id, str(msg.get("text") or ""))
    except Exception as e:
        await send_message(chat_id, f"❌ Error: {e}")


async def main_loop():
    global HTTP
    if not TOKEN:
        print("TELEGRAM_BOT_TOKEN missing", flush=True)
        sys.exit(1)
    seed_files()
    HTTP = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=50))
    runner = await start_web()
    await restore_state()
    offset = 0
    sync_task = asyncio.create_task(state_sync_loop())
    keep_task = asyncio.create_task(keepalive_loop())
    print("Bot started", flush=True)
    try:
        while True:
            try:
                res = await tg("getUpdates", params={"timeout": 30, "offset": offset, "allowed_updates": json.dumps(["message", "callback_query"])})
                if not res.get("ok"):
                    print(f"[poll] getUpdates failed: {res.get('description')}", flush=True)
                    await asyncio.sleep(3)
                    continue
                for upd in res.get("result", []):
                    offset = max(offset, int(upd["update_id"]) + 1)
                    asyncio.create_task(handle_update(upd))
            except Exception as e:
                print(f"[poll] {e}", flush=True)
                await asyncio.sleep(2)
    finally:
        sync_task.cancel()
        keep_task.cancel()
        proc = ACTIVE.get("proc")
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except Exception:
                pass
        await backup_state()
        await runner.cleanup()
        await HTTP.close()


if __name__ == "__main__":
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        pass
