# SKFACEIT Online

Матчмейкинг, лобби, регистрация, ELO. Карты свои (не из CS2).

## Локально

```bash
python server.py
```

Открой http://localhost:3000

Без `smtp.json` аккаунты подтверждаются сразу — можно сразу входить.

---

## Как обычный сайт в интернете (рекомендуется)

### Вариант A — Render.com (бесплатно, обычный https-адрес)

1. Зарегистрируйся на https://render.com  
2. **New → Web Service**  
3. Подключи репозиторий GitHub с этой папкой **или** загрузи через Git  
4. Настройки:
   - **Runtime:** Python  
   - **Build Command:** (пусто или `true`)  
   - **Start Command:** `python server.py`  
5. Create Web Service  

Через 1–2 минуты будет адрес вида:

`https://skfaceit-online-xxxx.onrender.com`

Это обычный сайт: открывается с телефона, с другого города, без IP и порта.

> На бесплатном плане Render «засыпает» после ~15 мин без трафика — первый заход может подождать 30–60 сек.

### Вариант B — Railway.app

1. https://railway.app → New Project → Deploy from GitHub  
2. Start Command: `python server.py`  
3. Railway сам даст домен `*.up.railway.app`

### Вариант C — локально, но ссылка как у сайта (ngrok)

Пока сервер крутится у тебя на ПК:

```bash
python server.py
```

В другом терминале:

```bash
# установи ngrok: https://ngrok.com/download
ngrok http 3000
```

ngrok покажет `https://xxxx.ngrok-free.app` — этой ссылкой можно делиться.

В `smtp.json` (если нужен) поставь этот https в `PUBLIC_URL`.

---

## SMTP (опционально)

1. `smtp.json.example` → `smtp.json`  
2. Заполни (см. `SMTP_SETUP.txt`)  
3. На хостинге лучше задать переменные окружения:

`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM`, `PUBLIC_URL`

`PUBLIC_URL` на Render/Railway подхватится сам, если задан платформой.

---

## API health

`GET /api/health` → `{"ok": true}` — для проверки хостинга.

## SK-FACEIT community update

The web app now includes:
- Friend requests, accept/remove friends.
- Team creation, captain invitations, join/leave.
- The 5v5 map pool: Sandstone, Province, Rust, Mirage, Dust2, Dune, Breeze, Prison, Hanami. Players can select preferred maps in matchmaking; a lobby map is selected from the common pool.
- Season and ELO division labels (Bronze, Silver, Gold, Platinum, Diamond, Master, Challenger).
- Player profile API fields for season ELO, season matches, K/D, W/L, headshot rate and match history.
- Player reports and a key-protected moderation panel for bans, unbans, report resolution and season rollover.
- 1v1, 2v2 and 5v5 queue sizes.

### Render environment

Set `ADMIN_KEY` in Render → Environment to a long, unique secret. The admin panel requires this key. Do not put it in source code or commit it to GitHub.

The app stores user and community data under `data/` as JSON files. Render's ordinary instance filesystem can be ephemeral across redeploys/restarts. For durable production accounts, attach a persistent disk mounted at the service's `data` directory (or migrate storage to a managed PostgreSQL database). Do not treat this JSON storage as multi-instance production storage.

### Important current limitations

This update adds the social, map, season and moderation foundations. It does not yet provide a verified external-game match result feed, anti-cheat integration, a secure session-token architecture, or production-grade database transactions. The existing match flow still needs a dedicated next-stage implementation for player-submitted scores and opponent/admin confirmation before ELO changes are considered competition-grade.
