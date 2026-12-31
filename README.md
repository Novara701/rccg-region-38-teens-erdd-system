# RCCG Region 38 Teens — ERDD Q&A Desk

A single-file Flask desk where teens submit Bible questions (anonymously if they
wish), the ERDD coordinator researches and answers them, Telegram delivers
notifications, and published Q&As land in a searchable public archive.

**One Python file. Templates inlined via `DictLoader`. No build step.**

<!--
  Screenshot capture guide (for repo maintainers):
  1. Run the app locally:  python app.py   →  http://127.0.0.1:5000
  2. Submit a few realistic questions/answers through the UI so the archive has data.
  3. Chrome/Edge: F12 → Ctrl+Shift+P → "Capture full size screenshot" (desktop)
     or toggle device toolbar (Ctrl+Shift+M) → pick a phone → "Capture screenshot" (mobile).
  4. Save into docs/screenshots/ with the exact filenames referenced below, then commit.
-->

| Home (desktop) | Archive (desktop) |
|:---:|:---:|
| ![Home — desktop](docs/screenshots/desktop-home.png) | ![Archive — desktop](docs/screenshots/desktop-archive.png) |

| Home (mobile) | Archive (mobile) |
|:---:|:---:|
| ![Home — mobile](docs/screenshots/mobile-home.png) | ![Archive — mobile](docs/screenshots/mobile-archive.png) |

## Features

- **Anonymous submissions** — teens can ask freely; no account required.
- **Coordinator workflow** — questions come in, get researched, answered, and published.
- **Telegram notifications** — new questions and answers are pushed to your chat(s);
  `TELEGRAM_CHAT_ID` accepts a comma-separated list for multiple recipients.
- **Searchable archive** — every published Q&A is full-text searchable.
- **Two databases, one code path** — SQLite locally out of the box; set `DATABASE_URL`
  (e.g. a Neon Postgres connection string) and it switches automatically.
- **Templates inlined** — all HTML lives inside `app.py` via `DictLoader`, so the whole
  backend deploys as a single file. Static assets are served from `public/`.
- **Production-aware defaults** — secure session cookies are enabled automatically on
  Render/Vercel; timestamps respect `TZ_OFFSET_HOURS` (defaults to UTC+1, Nigeria).

## Quickstart (local, SQLite)

```bash
git clone https://github.com/Novara701/rccg-region-38-teens-erdd-system.git
cd rccg-region-38-teens-erdd-system

python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install -r requirements.txt
python app.py
```

Open <http://127.0.0.1:5000>. The SQLite database (`diggingdeep.db`) is created and
migrated automatically on first run. To see the archive in action, submit a few test
questions through the form and answer them from the admin side.

## Configuration

All configuration is via environment variables — nothing is hardcoded.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `DATABASE_URL` | Production | *(unset → SQLite)* | Postgres connection string (e.g. Neon). When set, the app uses Postgres instead of the local SQLite file. |
| `DB_PATH` | No | `./diggingdeep.db` | Location of the SQLite file (local dev only). |
| `ADMIN_PASSWORD` | Yes (prod) | `changeme` | Password for the coordinator/admin area. **Change this in production.** |
| `SECRET_KEY` | Yes (prod) | local fallback | Signs Flask sessions. |
| `TELEGRAM_BOT_TOKEN` | For notifications | *(unset → disabled)* | Bot token from [@BotFather](https://t.me/BotFather). |
| `TELEGRAM_CHAT_ID` | For notifications | *(unset → disabled)* | Target chat id(s). Comma-separated for multiple recipients. |
| `TZ_OFFSET_HOURS` | No | `1` | Hours offset from UTC for displayed timestamps (Nigeria = `1`). |
| `PORT` | No | `5000` | HTTP port the server listens on. |

## Deploying to production

The app is designed for one-file deploys (Render, Railway, Fly.io, Vercel, …) with
Neon as the database:

1. Create a free database at [neon.com](https://neon.com) and copy its connection string.
2. Deploy the repo to any Python host that can run `python app.py`
   (start command: `gunicorn app:app` or plain `python app.py`).
3. Set the environment variables from the table above — at minimum `DATABASE_URL`,
   `ADMIN_PASSWORD`, `SECRET_KEY`, and the two `TELEGRAM_*` values.
4. Done — the schema is created on startup; no manual migration step.

Secure cookies (`SESSION_COOKIE_SECURE`) turn on automatically when the app detects
it is running on Render or Vercel.

## Project structure

```
.
├── app.py              # The entire application: routes, logic, and inlined
│                       # HTML templates (DictLoader). This is the whole backend.
├── public/             # Static assets (CSS/JS/images) served by the app
├── requirements.txt    # Python dependencies
├── diggingdeep.db      # Local SQLite database (git-ignored; auto-created)
├── LICENSE             # All rights reserved
└── README.md
```

## License

Proprietary — **all rights reserved**. See [LICENSE](LICENSE).
