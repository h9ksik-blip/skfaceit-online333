#!/usr/bin/env python3
"""SKFACEIT online — matchmaking + registration with email confirm."""
from __future__ import annotations
import json, time, uuid, threading, random, hashlib, hmac, os, smtplib, secrets
from email.message import EmailMessage
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

PORT = int(os.environ.get("PORT", "3000"))
# 0.0.0.0 — доступен из сети / на хостинге; для локалки тоже ок
HOST = os.environ.get("HOST", "0.0.0.0")
PUBLIC = Path(__file__).parent / "public"
DATA = Path(__file__).parent / "data"
DATA.mkdir(exist_ok=True)
USERS_FILE = DATA / "users.json"
FEATURES_FILE = DATA / "features.json"
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
ROOT = Path(__file__).parent

def _load_smtp_config() -> dict:
    """Load SMTP from smtp.json (preferred) or environment variables."""
    # Prefer platform public URL (Render, Railway, Fly, …)
    public_guess = (
        os.environ.get("PUBLIC_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or os.environ.get("RAILWAY_PUBLIC_DOMAIN")
        or os.environ.get("FLY_APP_NAME")
        or ""
    )
    if public_guess and not public_guess.startswith("http"):
        public_guess = "https://" + public_guess
    if not public_guess:
        public_guess = f"http://127.0.0.1:{PORT}"
    cfg = {
        "SMTP_HOST": "",
        "SMTP_PORT": 587,
        "SMTP_USER": "",
        "SMTP_PASS": "",
        "SMTP_FROM": "",
        "PUBLIC_URL": public_guess,
    }
    conf_path = ROOT / "smtp.json"
    if conf_path.exists():
        try:
            file_cfg = json.loads(conf_path.read_text(encoding="utf-8"))
            for k in cfg:
                if k in file_cfg and file_cfg[k] not in (None, ""):
                    cfg[k] = file_cfg[k]
            print(f"[smtp] loaded config from {conf_path}")
        except Exception as e:
            print(f"[smtp] failed to read smtp.json: {e}")
    for k in cfg:
        if k in os.environ and os.environ[k]:
            cfg[k] = os.environ[k]
    cfg["SMTP_PORT"] = int(cfg["SMTP_PORT"] or 587)
    if not cfg["SMTP_FROM"]:
        cfg["SMTP_FROM"] = cfg["SMTP_USER"] or "noreply@skfaceit.local"
    return cfg

_SMTP = _load_smtp_config()
SMTP_HOST = _SMTP["SMTP_HOST"]
SMTP_PORT = _SMTP["SMTP_PORT"]
SMTP_USER = _SMTP["SMTP_USER"]
SMTP_PASS = _SMTP["SMTP_PASS"]
SMTP_FROM = _SMTP["SMTP_FROM"]
PUBLIC_URL = _SMTP["PUBLIC_URL"]

MAPS_5V5 = ["Sandstone", "Province", "Rust", "Mirage", "Dust2", "Dune", "Breeze", "Prison", "Hanami"]
MAPS_2V2 = list(MAPS_5V5)
MAPS_1V1 = ["Block", "Bridge", "Cableway", "Pipeline", "Pool", "Temple", "Yard"]
MAPS_BY_MODE = {"1v1": MAPS_1V1, "2v2": MAPS_2V2, "5v5": MAPS_5V5}
MAPS = list(dict.fromkeys(MAPS_5V5 + MAPS_1V1))
BOT_NAMES = ["NightOwl", "FrostByte", "VenomX", "SilentK", "Razor", "Ghostly", "Titan", "Nebula", "Cipher", "Aether", "Blaze", "Orbit"]

# FACEIT-like ELO / Level system (no game-specific content)
# Start: 1000 ELO = Level 4
LEVEL_BANDS = [
    (1, 100, 500),
    (2, 501, 750),
    (3, 751, 900),
    (4, 901, 1050),
    (5, 1051, 1200),
    (6, 1201, 1350),
    (7, 1351, 1530),
    (8, 1531, 1750),
    (9, 1751, 2000),
    (10, 2001, 99999),
]
START_ELO = 1000


def elo_to_level(elo: int) -> int:
    elo = max(100, int(elo))
    for lvl, lo, hi in LEVEL_BANDS:
        if lo <= elo <= hi:
            return lvl
    return 10


def level_progress(elo: int) -> dict:
    """Progress inside current level band for UI bar."""
    elo = max(100, int(elo))
    lvl = elo_to_level(elo)
    lo, hi = 100, 500
    for l, a, b in LEVEL_BANDS:
        if l == lvl:
            lo, hi = a, b
            break
    if lvl >= 10:
        # open-ended: show full bar past 2001
        pct = 100
        need = 0
    else:
        span = max(1, hi - lo + 1)
        pct = int(min(100, max(0, (elo - lo) / span * 100)))
        need = max(0, hi + 1 - elo)
    return {"level": lvl, "elo": elo, "pct": pct, "need": need, "lo": lo, "hi": hi if lvl < 10 else None}




def expected_score(ra: float, rb: float) -> float:
    return 1.0 / (1.0 + 10 ** ((rb - ra) / 400.0))


def elo_delta(ra: int, rb: int, score: float, k: int = 24) -> int:
    """score: 1 win, 0 loss, 0.5 draw."""
    exp = expected_score(ra, rb)
    return int(round(k * (score - exp)))


def apply_match_result(lobby: dict) -> dict:
    """Simulate match when all ready; update users stats. Returns result dict."""
    mode = lobby.get("mode", "5v5")
    team_a = [p for p in lobby["players"] if p["team"] == "a"]
    team_b = [p for p in lobby["players"] if p["team"] == "b"]
    avg_a = sum(p["elo"] for p in team_a) / max(1, len(team_a))
    avg_b = sum(p["elo"] for p in team_b) / max(1, len(team_b))

    # score: best-of style for 5v5 (16 max), shorter for 1v1
    if mode == "1v1":
        target = 13
        sa = random.randint(0, target)
        sb = target if sa < target else random.randint(0, target - 1)
        if random.random() < 0.08:
            sa = sb = target  # rare draw-ish -> force one winner
            if random.random() < 0.5:
                sa += 1
            else:
                sb += 1
    else:
        target = 16
        sa = random.randint(8, target)
        sb = target if sa < target else random.randint(8, target - 1)
        if sa == target and sb == target:
            sb = target - 1

    a_won = sa > sb
    result = {
        "map": lobby["map"],
        "mode": mode,
        "score_a": sa,
        "score_b": sb,
        "winner": "a" if a_won else "b",
        "players": [],
    }

    users = load_users()
    changed = False

    for p in lobby["players"]:
        if p.get("bot"):
            continue
        nick = p["nick"]
        # find user by nick
        email_key = None
        u = None
        for em, uu in users.items():
            if uu.get("nick", "").lower() == nick.lower():
                email_key = em
                u = uu
                break
        if not u:
            continue

        on_a = p["team"] == "a"
        won = (on_a and a_won) or ((not on_a) and (not a_won))
        opp_avg = avg_b if on_a else avg_a
        my_elo = int(u.get("elo", START_ELO))
        d = elo_delta(my_elo, int(opp_avg), 1.0 if won else 0.0, k=28 if mode == "1v1" else 24)
        # slight variance
        d += random.randint(-2, 2)
        if won and d < 4:
            d = 4 + random.randint(0, 3)
        if (not won) and d > -4:
            d = -4 - random.randint(0, 3)

        new_elo = max(100, my_elo + d)
        kills = random.randint(8, 28) if mode == "5v5" else random.randint(12, 35)
        deaths = max(1, random.randint(6, 24) if mode == "5v5" else random.randint(8, 30))
        if won:
            kills += random.randint(2, 6)
        else:
            deaths += random.randint(1, 5)
        hs = round(random.uniform(28, 62), 1)

        old_w = int(u.get("wins", 0))
        old_l = int(u.get("losses", 0))
        matches_prev = old_w + old_l
        old_kd = float(u.get("kd", 1.0))
        old_hs = float(u.get("hs", 40.0))
        # rolling average
        new_kd = round((old_kd * matches_prev + kills / deaths) / (matches_prev + 1), 2) if matches_prev else round(kills / deaths, 2)
        new_hs = round((old_hs * matches_prev + hs) / (matches_prev + 1), 1) if matches_prev else hs

        u["elo"] = new_elo
        u["wins"] = old_w + (1 if won else 0)
        u["losses"] = old_l + (0 if won else 1)
        u["kd"] = new_kd
        u["hs"] = new_hs

        hist = u.get("history") or []
        hist.insert(0, {
            "r": "W" if won else "L",
            "m": lobby["map"],
            "s": f"{sa}-{sb}" if on_a else f"{sb}-{sa}",
            "kd": f"{kills}/{deaths}",
            "elo_d": d,
            "ts": now(),
        })
        u["history"] = hist[:30]
        changed = True

        # update live client elo
        if nick in clients:
            clients[nick]["elo"] = new_elo

        result["players"].append({
            "nick": nick,
            "team": p["team"],
            "won": won,
            "elo_before": my_elo,
            "elo_after": new_elo,
            "elo_delta": d,
            "kills": kills,
            "deaths": deaths,
            "hs": hs,
        })

    if changed:
        save_users(users)

    lobby["result"] = result
    lobby["chat"].append({
        "sys": True,
        "text": f"Матч окончен {sa}:{sb} — победа Team {'A' if a_won else 'B'}",
        "ts": now(),
    })
    return result


def user_public(u: dict, email: str | None = None) -> dict:
    elo = int(u.get("elo", START_ELO))
    prog = level_progress(elo)
    wins = int(u.get("wins", 0))
    losses = int(u.get("losses", 0))
    hist = u.get("history") or []
    return {
        "nick": u.get("nick", "?"),
        "email": email,
        "elo": elo,
        "level": prog["level"],
        "level_pct": prog["pct"],
        "level_need": prog["need"],
        "wins": wins,
        "losses": losses,
        "wl": f"{wins}-{losses}",
        "kd": round(float(u.get("kd", 1.0)), 2),
        "hs": round(float(u.get("hs", 40.0)), 1),
        "matches": wins + losses,
        "history": hist[:10],
        "division": division_for_elo(int(u.get("season_elo", elo))),
        "season_elo": int(u.get("season_elo", elo)),
        "season_matches": int(u.get("season_matches", 0)),
        "total_kills": int(u.get("total_kills", 0)),
        "total_deaths": int(u.get("total_deaths", 0)),
        "win_rate": round((wins / (wins + losses) * 100), 1) if wins + losses else 0,
        "team_id": u.get("team_id"),
        "friends_count": len(u.get("friends", [])),
    }



lock = threading.Lock()
clients: dict[str, dict] = {}
queue: list[str] = []
lobbies: dict[str, dict] = {}


def now() -> float:
    return time.time()


def load_users() -> dict:
    if not USERS_FILE.exists():
        return {}
    try:
        return json.loads(USERS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_users(users: dict) -> None:
    USERS_FILE.write_text(json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8")


def load_features() -> dict:
    if not FEATURES_FILE.exists():
        return {"teams": {}, "reports": [], "bans": {}, "season": {"id": 1, "name": "Season 1", "active": True, "started": now()}, "season_history": []}
    try:
        data = json.loads(FEATURES_FILE.read_text(encoding="utf-8"))
        data.setdefault("teams", {}); data.setdefault("reports", []); data.setdefault("bans", {})
        data.setdefault("season", {"id": 1, "name": "Season 1", "active": True, "started": now()})
        data.setdefault("season_history", [])
        return data
    except Exception:
        return {"teams": {}, "reports": [], "bans": {}, "season": {"id": 1, "name": "Season 1", "active": True, "started": now()}, "season_history": []}

def save_features(data: dict) -> None:
    tmp = FEATURES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(FEATURES_FILE)

def find_user(users: dict, nick: str):
    for email, user in users.items():
        if user.get("nick", "").lower() == nick.lower() and user.get("confirmed"):
            return email, user
    return None, None

def division_for_elo(elo: int) -> str:
    if elo >= 2001: return "Challenger"
    if elo >= 1751: return "Master"
    if elo >= 1531: return "Diamond"
    if elo >= 1201: return "Platinum"
    if elo >= 901: return "Gold"
    if elo >= 501: return "Silver"
    return "Bronze"

def is_banned(features: dict, nick: str) -> bool:
    ban = features.get("bans", {}).get(nick.lower())
    return bool(ban and (ban.get("until", 0) == 0 or ban.get("until", 0) > now()))

def hash_pass(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    dig = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return dig.hex(), salt


def verify_pass(password: str, salt: str, stored: str) -> bool:
    dig, _ = hash_pass(password, salt)
    return hmac.compare_digest(dig, stored)


def send_confirm_email(email: str, nick: str, token: str) -> bool:
    link = f"{PUBLIC_URL.rstrip('/')}/?confirm={token}"
    subject = "SKFACEIT — подтверждение регистрации"
    text_body = (
        f"Привет, {nick}!\n\n"
        f"Подтверди регистрацию на SKFACEIT:\n{link}\n\n"
        f"Ссылка действует для одного подтверждения.\n"
        f"Если это не ты — просто игнорируй письмо.\n"
    )
    html_body = f"""<!DOCTYPE html>
<html><body style="font-family:Arial,sans-serif;background:#0f0f13;color:#e8e8ed;padding:24px">
  <div style="max-width:480px;margin:0 auto;background:#1a1a24;border:1px solid #2a2a38;border-radius:12px;padding:28px">
    <div style="font-size:20px;font-weight:800;margin-bottom:8px"><span style="background:#ff5500;color:#fff;padding:4px 8px;border-radius:4px">SK</span> FACEIT</div>
    <p>Привет, <strong>{nick}</strong>!</p>
    <p>Подтверди регистрацию, чтобы войти в аккаунт:</p>
    <p style="text-align:center;margin:28px 0">
      <a href="{link}" style="background:#ff5500;color:#fff;text-decoration:none;padding:12px 24px;border-radius:8px;font-weight:700;display:inline-block">Подтвердить почту</a>
    </p>
    <p style="color:#8b8b9e;font-size:13px">Или открой ссылку:<br>{link}</p>
    <p style="color:#8b8b9e;font-size:12px">Если это не ты — просто игнорируй письмо.</p>
  </div>
</body></html>"""
    if not SMTP_HOST or not SMTP_USER or not SMTP_PASS:
        print("\n========== EMAIL (SMTP не настроен) ==========")
        print(f"To: {email}")
        print(f"Subject: {subject}")
        print(text_body)
        print("Создай файл smtp.json (см. smtp.json.example)")
        print("==============================================\n")
        return False

    msg = EmailMessage()
    msg["From"] = SMTP_FROM
    msg["To"] = email
    msg["Subject"] = subject
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
        print(f"[mail] sent confirmation to {email}")
        return True
    except Exception as e:
        print(f"[mail] FAILED: {e}")
        print(f"[mail] fallback link for {email}: {link}")
        return False


# --- matchmaking (same as before) ---
def lobby_public(lobby: dict) -> dict:
    return {
        "id": lobby["id"],
        "map": lobby["map"],
        "mode": lobby["mode"],
        "endsAt": int(lobby["ends_at"] * 1000),
        "players": [
            {
                "id": p["id"],
                "nick": p["nick"],
                "elo": p["elo"],
                "team": p["team"],
                "ready": p["ready"],
                "bot": p["bot"],
            }
            for p in lobby["players"]
        ],
        "chat": lobby.get("chat", [])[-50:],
        "started": lobby.get("started", False),
        "ended": lobby.get("ended", False),
        "end_reason": lobby.get("end_reason"),
        "result": lobby.get("result"),
    }


def create_lobby(nicks: list[str], mode: str, selected_map: str | None = None) -> dict:
    need = 2 if mode == "1v1" else (4 if mode == "2v2" else 10)
    players = []
    for i, nick in enumerate(nicks):
        c = clients.get(nick, {})
        if mode == "1v1":
            team = "a" if i == 0 else "b"
        else:
            team = "a" if i < (1 if mode == "1v1" else (2 if mode == "2v2" else 5)) else "b"
        players.append(
            {
                "id": "h_" + nick,
                "nick": nick,
                "elo": c.get("elo", START_ELO),
                "team": team,
                "ready": False,
                "bot": False,
            }
        )
    used = {p["nick"].lower() for p in players}
    bi = 0
    while len(players) < need:
        name = BOT_NAMES[bi % len(BOT_NAMES)]
        bi += 1
        if name.lower() in used:
            name = f"{name}{bi}"
        used.add(name.lower())
        idx = len(players)
        team = "b" if mode == "1v1" else ("a" if idx < (2 if mode == "2v2" else 5) else "b")
        players.append(
            {
                "id": f"bot_{idx}",
                "nick": name,
                "elo": random.randint(900, 1600),
                "team": team,
                "ready": False,
                "bot": True,
            }
        )

    lid = "L" + uuid.uuid4().hex[:8]
    lobby = {
        "id": lid,
        "map": selected_map if selected_map in MAPS_BY_MODE.get(mode, MAPS_5V5) else random.choice(MAPS_BY_MODE.get(mode, MAPS_5V5)),
        "mode": mode,
        "players": players,
        "ends_at": now() + 90,
        "chat": [{"sys": True, "text": "Лобби создано", "ts": now()}],
        "started": False,
        "ended": False,
        "end_reason": None,
    }
    lobbies[lid] = lobby
    for nick in nicks:
        if nick in clients:
            clients[nick]["status"] = "lobby"
            clients[nick]["lobby_id"] = lid
    threading.Thread(target=bot_ready_loop, args=(lid,), daemon=True).start()
    return lobby


def bot_ready_loop(lid: str):
    while True:
        time.sleep(1.2 + random.random() * 1.5)
        with lock:
            lobby = lobbies.get(lid)
            if not lobby or lobby["ended"] or lobby["started"]:
                return
            if now() > lobby["ends_at"]:
                end_lobby(lobby, "timeout")
                return
            waiting = [p for p in lobby["players"] if p["bot"] and not p["ready"]]
            if not waiting:
                return
            p = random.choice(waiting)
            p["ready"] = True
            lobby["chat"].append({"sys": True, "text": f"{p['nick']} готов", "ts": now()})
            check_ready(lobby)


def check_ready(lobby: dict):
    if lobby["ended"] or lobby["started"]:
        return
    if all(p["ready"] for p in lobby["players"]):
        lobby["started"] = True
        lobby["chat"].append({"sys": True, "text": "Все готовы! Запуск матча...", "ts": now()})

        def _finish():
            # brief "match" duration
            time.sleep(2.0 + random.random() * 1.5)
            with lock:
                if lobby["id"] not in lobbies or lobby.get("ended"):
                    return
                try:
                    apply_match_result(lobby)
                except Exception as e:
                    print(f"[match] result failed: {e}")
                    lobby["chat"].append({"sys": True, "text": "Ошибка симуляции матча", "ts": now()})
                end_lobby(lobby, "started")

        threading.Thread(target=_finish, daemon=True).start()


def end_lobby(lobby: dict, reason: str):
    lobby["ended"] = True
    lobby["end_reason"] = reason
    for p in lobby["players"]:
        if p["bot"]:
            continue
        c = clients.get(p["nick"])
        if c:
            c["status"] = "idle"
            c["lobby_id"] = None


def try_matchmake():
    by_mode = {"5v5": [], "2v2": [], "1v1": []}
    for nick in list(queue):
        c = clients.get(nick)
        if not c or c["status"] != "queue":
            continue
        mode = c.get("mode", "5v5")
        if mode in by_mode:
            by_mode[mode].append(nick)
    new_queue = []
    for mode, lst in by_mode.items():
        need = 2 if mode == "1v1" else (4 if mode == "2v2" else 10)
        while len(lst) >= need:
            batch = lst[:need]
            lst = lst[need:]
            common = set(clients.get(batch[0], {}).get("maps", MAPS))
            for player_nick in batch[1:]: common &= set(clients.get(player_nick, {}).get("maps", MAPS))
            create_lobby(batch, mode, random.choice(sorted(common)) if common else random.choice(MAPS))
        new_queue.extend(lst)
    queue.clear()
    queue.extend(new_queue)


def touch(nick: str):
    if nick in clients:
        clients[nick]["last_seen"] = now()


def cleanup():
    while True:
        time.sleep(10)
        with lock:
            dead = [n for n, c in clients.items() if now() - c.get("last_seen", 0) > 30]
            for n in dead:
                if n in queue:
                    queue.remove(n)
                lid = clients[n].get("lobby_id")
                if lid and lid in lobbies:
                    lob = lobbies[lid]
                    lob["players"] = [p for p in lob["players"] if p["nick"] != n]
                    lob["chat"].append({"sys": True, "text": f"{n} отключился", "ts": now()})
                    if all(p["bot"] for p in lob["players"]):
                        end_lobby(lob, "empty")
                del clients[n]


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PUBLIC), **kwargs)

    def log_message(self, fmt, *args):
        print(f"[{self.address_string()}] {fmt % args}")

    def _json(self, code: int, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        n = int(self.headers.get("Content-Length", 0))
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            return self.api_get(parsed)
        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            return self.api_post(parsed)
        self._json(404, {"error": "not found"})

    def api_get(self, parsed):
        qs = parse_qs(parsed.query)
        path = parsed.path
        with lock:
            if path == "/api/health" or path == "/health":
                return self._json(200, {"ok": True, "service": "skfaceit"})

            if path == "/api/online":
                online = sum(1 for c in clients.values() if now() - c.get("last_seen", 0) < 15)
                return self._json(200, {"online": max(online, len(clients))})

            if path == "/api/leaderboard":
                users = load_users()
                rows = []
                for email, u in users.items():
                    if not u.get("confirmed"):
                        continue
                    pub = user_public(u)
                    rows.append(pub)
                rows.sort(key=lambda x: (-x["elo"], x["nick"].lower()))
                for i, r in enumerate(rows, 1):
                    r["rank"] = i
                    r["kd_s"] = f"{r['kd']:.2f}"
                    r["hs_s"] = f"{int(r['hs'])}%"
                return self._json(200, {"players": rows, "total": len(rows)})

            if path == "/api/me":
                nick = (qs.get("nick") or [""])[0].strip()
                users = load_users()
                for email, u in users.items():
                    if u.get("nick", "").lower() == nick.lower() and u.get("confirmed"):
                        return self._json(200, user_public(u, email))
                return self._json(404, {"error": "not found"})


            if path == "/api/maps":
                return self._json(200, {"maps": MAPS, "maps_by_mode": MAPS_BY_MODE, "modes": ["1v1", "2v2", "5v5"]})

            if path == "/api/community":
                nick = (qs.get("nick") or [""])[0].strip()
                users = load_users(); email, me = find_user(users, nick)
                if not me: return self._json(404, {"error": "Игрок не найден"})
                features = load_features()
                friends = []
                for friend in me.get("friends", []):
                    _, fu = find_user(users, friend)
                    if fu: friends.append(user_public(fu))
                requests = [n for n in me.get("friend_requests", []) if find_user(users, n)[1]]
                my_teams = [t for t in features["teams"].values() if nick.lower() in [x.lower() for x in t.get("members", [])]]
                invites = [t for t in features["teams"].values() if nick.lower() in [x.lower() for x in t.get("invites", [])]]
                season = features["season"]
                return self._json(200, {"friends": friends, "friend_requests": requests, "teams": my_teams, "team_invites": invites, "season": season, "division": division_for_elo(int(me.get("elo", START_ELO))), "maps": MAPS})

            if path == "/api/admin":
                key = (qs.get("key") or [""])[0]
                if not ADMIN_KEY or not hmac.compare_digest(key, ADMIN_KEY):
                    return self._json(403, {"error": "Доступ запрещён"})
                users = load_users(); features = load_features()
                rows = [user_public(u, em) for em, u in users.items() if u.get("confirmed")]
                rows.sort(key=lambda x: -x["elo"])
                return self._json(200, {"players": rows, "reports": features["reports"], "bans": features["bans"], "season": features["season"]})

            if path == "/api/confirm":
                token = (qs.get("token") or [""])[0].strip()
                users = load_users()
                found = None
                for email, u in users.items():
                    if u.get("confirm_token") == token:
                        found = email
                        break
                if not found:
                    return self._json(400, {"error": "Неверная или устаревшая ссылка"})
                users[found]["confirmed"] = True
                users[found]["confirm_token"] = None
                save_users(users)
                return self._json(200, {"ok": True, "nick": users[found]["nick"], "email": found})

            if path == "/api/state":
                nick = (qs.get("nick") or [""])[0]
                if not nick:
                    return self._json(400, {"error": "nick required"})
                touch(nick)
                c = clients.get(nick)
                if not c:
                    clients[nick] = {
                        "elo": START_ELO,
                        "mode": "5v5",
                        "status": "idle",
                        "lobby_id": None,
                        "last_seen": now(),
                    }
                    c = clients[nick]
                resp = {"status": c["status"], "online": len(clients), "queue_total": len(queue)}
                lid = c.get("lobby_id")
                if lid and lid in lobbies:
                    lob = lobbies[lid]
                    if now() > lob["ends_at"] and not lob["ended"] and not lob["started"]:
                        end_lobby(lob, "timeout")
                    resp["lobby"] = lobby_public(lob)
                    if lob["ended"]:
                        resp["status"] = "idle"
                        c["status"] = "idle"
                        c["lobby_id"] = None
                return self._json(200, resp)

        self._json(404, {"error": "not found"})

    def api_post(self, parsed):
        path = parsed.path
        data = self._read_json()
        with lock:
            # --- COMMUNITY / MODERATION / SEASONS ---
            if path in {"/api/friends/request", "/api/friends/accept", "/api/friends/remove", "/api/teams/create", "/api/teams/invite", "/api/teams/accept", "/api/teams/leave", "/api/reports/create", "/api/admin/ban", "/api/admin/unban", "/api/admin/report/resolve", "/api/admin/season"}:
                nick = str(data.get("nick", "")).strip()
                users = load_users(); email, me = find_user(users, nick)
                features = load_features()
                if path == "/api/friends/request":
                    target = str(data.get("target", "")).strip(); te, tu = find_user(users, target)
                    if not me or not tu: return self._json(404, {"error": "Игрок не найден"})
                    if nick.lower() == target.lower(): return self._json(400, {"error": "Нельзя добавить себя"})
                    if target.lower() in [x.lower() for x in me.get("friends", [])]: return self._json(400, {"error": "Уже в друзьях"})
                    tu.setdefault("friend_requests", [])
                    if nick not in tu["friend_requests"]: tu["friend_requests"].append(nick)
                    save_users(users); return self._json(200, {"ok": True, "message": "Заявка отправлена"})
                if path == "/api/friends/accept":
                    sender = str(data.get("target", "")).strip(); se, su = find_user(users, sender)
                    if not me or not su or sender not in me.get("friend_requests", []): return self._json(400, {"error": "Заявка не найдена"})
                    me.setdefault("friends", []); su.setdefault("friends", [])
                    if sender not in me["friends"]: me["friends"].append(sender)
                    if nick not in su["friends"]: su["friends"].append(nick)
                    me["friend_requests"].remove(sender); save_users(users)
                    return self._json(200, {"ok": True})
                if path == "/api/friends/remove":
                    target = str(data.get("target", "")).strip(); _, tu = find_user(users, target)
                    if not me: return self._json(404, {"error": "Игрок не найден"})
                    me["friends"] = [x for x in me.get("friends", []) if x.lower() != target.lower()]
                    if tu: tu["friends"] = [x for x in tu.get("friends", []) if x.lower() != nick.lower()]
                    save_users(users); return self._json(200, {"ok": True})
                if path == "/api/teams/create":
                    if not me: return self._json(404, {"error": "Игрок не найден"})
                    if me.get("team_id"): return self._json(400, {"error": "Сначала покинь текущую команду"})
                    name = str(data.get("name", "")).strip()[:24]
                    if len(name) < 3: return self._json(400, {"error": "Название: минимум 3 символа"})
                    if any(t["name"].lower() == name.lower() for t in features["teams"].values()): return self._json(400, {"error": "Название занято"})
                    tid = "T" + uuid.uuid4().hex[:8]
                    features["teams"][tid] = {"id": tid, "name": name, "captain": nick, "members": [nick], "invites": [], "created": now(), "elo": int(me.get("elo", START_ELO))}
                    me["team_id"] = tid; save_users(users); save_features(features)
                    return self._json(200, {"ok": True, "team": features["teams"][tid]})
                if path == "/api/teams/invite":
                    tid = str(data.get("team_id", "")); target = str(data.get("target", "")).strip(); t = features["teams"].get(tid); _, tu = find_user(users, target)
                    if not me or not t or t.get("captain", "").lower() != nick.lower(): return self._json(403, {"error": "Только капитан может приглашать"})
                    if not tu: return self._json(404, {"error": "Игрок не найден"})
                    if tu.get("team_id"): return self._json(400, {"error": "Игрок уже в команде"})
                    if target not in t["invites"]: t["invites"].append(target)
                    save_features(features); return self._json(200, {"ok": True})
                if path == "/api/teams/accept":
                    tid = str(data.get("team_id", "")); t = features["teams"].get(tid)
                    if not me or not t or nick not in t.get("invites", []): return self._json(400, {"error": "Приглашение не найдено"})
                    if me.get("team_id"): return self._json(400, {"error": "Ты уже в команде"})
                    t["invites"].remove(nick); t["members"].append(nick); me["team_id"] = tid
                    save_features(features); save_users(users); return self._json(200, {"ok": True})
                if path == "/api/teams/leave":
                    if not me or not me.get("team_id"): return self._json(400, {"error": "Ты не в команде"})
                    tid = me["team_id"]; t = features["teams"].get(tid)
                    if t:
                        if t["captain"].lower() == nick.lower():
                            for member in t["members"]:
                                _, mu = find_user(users, member)
                                if mu: mu["team_id"] = None
                            del features["teams"][tid]
                        else:
                            t["members"] = [x for x in t["members"] if x.lower() != nick.lower()]; me["team_id"] = None
                    save_features(features); save_users(users); return self._json(200, {"ok": True})
                if path == "/api/reports/create":
                    target = str(data.get("target", "")).strip(); category = str(data.get("category", "other"))[:32]; details = str(data.get("details", "")).strip()[:500]
                    if not me or not find_user(users, target)[1] or target.lower() == nick.lower(): return self._json(400, {"error": "Некорректная жалоба"})
                    features["reports"].append({"id": "R" + uuid.uuid4().hex[:8], "from": nick, "target": target, "category": category, "details": details, "status": "open", "created": now()})
                    save_features(features); return self._json(200, {"ok": True, "message": "Жалоба отправлена администрации"})
                if path.startswith("/api/admin/"):
                    key = str(data.get("key", ""))
                    if not ADMIN_KEY or not hmac.compare_digest(key, ADMIN_KEY): return self._json(403, {"error": "Доступ запрещён"})
                    if path == "/api/admin/ban":
                        target = str(data.get("target", "")).strip(); reason = str(data.get("reason", "")).strip()[:250]; hours = max(0, min(8760, int(data.get("hours", 0))))
                        if not find_user(users, target)[1]: return self._json(404, {"error": "Игрок не найден"})
                        features["bans"][target.lower()] = {"nick": target, "reason": reason, "by": "admin", "created": now(), "until": now()+hours*3600 if hours else 0}
                        save_features(features); return self._json(200, {"ok": True})
                    if path == "/api/admin/unban":
                        target = str(data.get("target", "")).strip().lower(); features["bans"].pop(target, None); save_features(features); return self._json(200, {"ok": True})
                    if path == "/api/admin/report/resolve":
                        rid = str(data.get("report_id", "")); found = next((r for r in features["reports"] if r["id"] == rid), None)
                        if not found: return self._json(404, {"error": "Жалоба не найдена"})
                        found["status"] = "resolved"; found["resolution"] = str(data.get("resolution", "Рассмотрено"))[:250]; save_features(features); return self._json(200, {"ok": True})
                    if path == "/api/admin/season":
                        name = str(data.get("name", "")).strip()[:40]
                        if len(name) < 3: return self._json(400, {"error": "Название сезона слишком короткое"})
                        features["season_history"].append(features["season"]); features["season"] = {"id": int(features["season"].get("id", 0))+1, "name": name, "active": True, "started": now()}
                        for u in users.values():
                            u["season_elo"] = int(u.get("elo", START_ELO)); u["season_matches"] = 0
                        save_users(users); save_features(features); return self._json(200, {"ok": True, "season": features["season"]})
                return self._json(404, {"error": "Неизвестное действие"})

            # --- AUTH ---
            if path == "/api/register":
                nick = str(data.get("nick", "")).strip()
                email = str(data.get("email", "")).strip().lower()
                password = str(data.get("password", ""))
                if len(nick) < 3 or len(nick) > 16 or not all(c.isalnum() or c in "_-" for c in nick):
                    return self._json(400, {"error": "Никнейм 3–16: латиница, цифры, _ и -"})
                if "@" not in email or "." not in email.split("@")[-1]:
                    return self._json(400, {"error": "Некорректный email"})
                if len(password) < 6:
                    return self._json(400, {"error": "Пароль минимум 6 символов"})
                users = load_users()
                if email in users:
                    return self._json(400, {"error": "На эту почту уже есть аккаунт"})
                if any(u.get("nick", "").lower() == nick.lower() for u in users.values()):
                    return self._json(400, {"error": "Никнейм занят"})
                token = secrets.token_urlsafe(32)
                pw_hash, salt = hash_pass(password)
                smtp_ready = bool(SMTP_HOST and SMTP_USER and SMTP_PASS)
                # Without SMTP — auto-confirm for local/dev so login works immediately
                auto_ok = not smtp_ready
                users[email] = {
                    "nick": nick,
                    "password_hash": pw_hash,
                    "salt": salt,
                    "confirmed": auto_ok,
                    "confirm_token": None if auto_ok else token,
                    "created": now(),
                    "elo": START_ELO,
                    "wins": 0,
                    "losses": 0,
                    "kd": 1.0,
                    "hs": 40.0,
                    "history": [],
                    "friends": [], "friend_requests": [], "team_id": None,
                    "season_elo": START_ELO, "season_matches": 0,
                    "total_kills": 0, "total_deaths": 0, "total_hs": 0.0,
                }
                save_users(users)
                if auto_ok:
                    print(f"[auth] SMTP off — auto-confirmed {nick} <{email}>")
                    return self._json(
                        200,
                        {
                            "ok": True,
                            "need_confirm": False,
                            "auto_confirmed": True,
                            "email_sent": False,
                            "message": "Аккаунт создан (SMTP выключен — подтверждение не нужно). Можно войти.",
                            "nick": nick,
                            "email": email,
                        },
                    )
                mailed = send_confirm_email(email, nick, token)
                return self._json(
                    200,
                    {
                        "ok": True,
                        "need_confirm": True,
                        "email_sent": mailed,
                        "message": "Письмо отправлено. Подтверди почту по ссылке."
                        if mailed
                        else "Не удалось отправить письмо — используй кнопку подтверждения.",
                        "dev_token": None if mailed else token,
                    },
                )

            if path == "/api/login":
                login = str(data.get("login", "")).strip()
                password = str(data.get("password", ""))
                users = load_users()
                user = None
                email_key = None
                for email, u in users.items():
                    if u.get("nick", "").lower() == login.lower() or email == login.lower():
                        user = u
                        email_key = email
                        break
                if not user or not verify_pass(password, user["salt"], user["password_hash"]):
                    return self._json(401, {"error": "Неверный логин или пароль"})
                if is_banned(load_features(), user.get("nick", "")):
                    ban = load_features().get("bans", {}).get(user.get("nick", "").lower(), {})
                    return self._json(403, {"error": "Аккаунт заблокирован: " + str(ban.get("reason", "нарушение правил"))})
                if not user.get("confirmed"):
                    return self._json(403, {
                        "error": "Почта не подтверждена. Проверь письмо или нажми «Подтвердить» после регистрации.",
                        "need_confirm": True,
                        "email": email_key,
                    })
                # online presence
                nick = user["nick"]
                clients[nick] = {
                    "elo": user.get("elo", START_ELO),
                    "mode": "5v5",
                    "status": clients.get(nick, {}).get("status", "idle"),
                    "lobby_id": clients.get(nick, {}).get("lobby_id"),
                    "last_seen": now(),
                }
                pub = user_public(user, email_key)
                return self._json(200, {"ok": True, **pub})

            if path == "/api/resend":
                email = str(data.get("email", "")).strip().lower()
                users = load_users()
                if email not in users:
                    return self._json(404, {"error": "Аккаунт не найден"})
                u = users[email]
                if u.get("confirmed"):
                    return self._json(400, {"error": "Уже подтверждён"})
                token = secrets.token_urlsafe(32)
                u["confirm_token"] = token
                save_users(users)
                mailed = send_confirm_email(email, u["nick"], token)
                return self._json(200, {"ok": True, "email_sent": mailed, "dev_token": None if mailed else token})

            nick = str(data.get("nick", "")).strip()[:16]

            if path == "/api/auth":
                # lightweight presence after client login
                if len(nick) < 2:
                    return self._json(400, {"error": "bad nick"})
                if nick not in clients:
                    clients[nick] = {
                        "elo": int(data.get("elo") or START_ELO),
                        "mode": "5v5",
                        "status": "idle",
                        "lobby_id": None,
                        "last_seen": now(),
                    }
                else:
                    clients[nick]["last_seen"] = now()
                return self._json(200, {"ok": True, "nick": nick})

            if not nick:
                return self._json(400, {"error": "nick required"})
            if nick not in clients:
                clients[nick] = {
                    "elo": START_ELO,
                    "mode": "5v5",
                    "status": "idle",
                    "lobby_id": None,
                    "last_seen": now(),
                }
            touch(nick)
            c = clients[nick]

            if path == "/api/queue/join":
                if is_banned(load_features(), nick):
                    return self._json(403, {"error": "Аккаунт заблокирован"})
                if c["status"] == "lobby":
                    return self._json(400, {"error": "in lobby"})
                mode = data.get("mode") if data.get("mode") in ("1v1", "2v2", "5v5") else "5v5"
                c["mode"] = mode
                allowed_maps = MAPS_BY_MODE[mode]
                selected_maps = [m for m in data.get("maps", allowed_maps) if m in allowed_maps]
                c["maps"] = selected_maps or list(allowed_maps)
                c["status"] = "queue"
                c["lobby_id"] = None
                if nick not in queue:
                    queue.append(nick)
                try_matchmake()
                return self._json(200, {"ok": True, "status": c["status"], "lobby_id": c.get("lobby_id")})

            if path == "/api/queue/leave":
                if nick in queue:
                    queue.remove(nick)
                if c["status"] == "queue":
                    c["status"] = "idle"
                return self._json(200, {"ok": True})

            if path == "/api/lobby/ready":
                lid = c.get("lobby_id")
                if not lid or lid not in lobbies:
                    return self._json(400, {"error": "no lobby"})
                lob = lobbies[lid]
                for p in lob["players"]:
                    if p["nick"] == nick and not p["bot"]:
                        p["ready"] = bool(data.get("ready"))
                        txt = f"{nick} готов" if p["ready"] else f"{nick} снял готовность"
                        lob["chat"].append({"sys": True, "text": txt, "ts": now()})
                        check_ready(lob)
                        break
                return self._json(200, {"lobby": lobby_public(lob)})

            if path == "/api/lobby/chat":
                lid = c.get("lobby_id")
                text = str(data.get("text", "")).strip()[:120]
                if not lid or lid not in lobbies or not text:
                    return self._json(400, {"error": "bad"})
                lobbies[lid]["chat"].append({"sys": False, "user": nick, "text": text, "ts": now()})
                return self._json(200, {"ok": True})

            if path == "/api/lobby/leave":
                lid = c.get("lobby_id")
                if lid and lid in lobbies:
                    lob = lobbies[lid]
                    lob["players"] = [p for p in lob["players"] if p["nick"] != n]
                    lob["chat"].append({"sys": True, "text": f"{nick} покинул лобби", "ts": now()})
                    if all(p["bot"] for p in lob["players"]):
                        end_lobby(lob, "empty")
                c["status"] = "idle"
                c["lobby_id"] = None
                return self._json(200, {"ok": True})

        self._json(404, {"error": "not found"})


def main():
    threading.Thread(target=cleanup, daemon=True).start()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"SKFACEIT online → http://{HOST}:{PORT}")
    print(f"PUBLIC_URL={PUBLIC_URL}")
    if not SMTP_HOST:
        print("SMTP не настроен — без smtp.json аккаунты подтверждаются автоматически.")
    print("Открой PUBLIC_URL в браузере. На хостинге это будет обычный https-сайт.")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
