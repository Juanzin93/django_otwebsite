# OT Server Website (Django)

The community website and account system for an Open Tibia game server. Players register, create and manage characters, browse highscores, guilds and houses, trade characters in an auction "bazaar" and buy in-game items with Stripe, PayPal or Pix. The game client also downloads its updates from this site.

It runs alongside a C++ game server (The Forgotten Server) and reads that server's MySQL database directly, so the site always shows the live game state.

## Features

**Players and accounts**
- Sign-up with email confirmation, login, password reset and change
- A custom authentication backend that checks passwords against the game server's own account table, so one account works in the game and on the site
- Account page: create, edit and delete characters

**Community**
- News with a rich-text editor (TinyMCE), monthly archive and per-article pages
- Highscores, online list, last kills, bans, team page
- Character pages with equipment, inventory tree and depot contents, rebuilt from the game's item tables (`snapshots.py`) and served as JSON
- Guild and house listings with detail pages
- Live server status and player count (JSON endpoints used by the front page)
- Game guides: rules, commands, bestiary and custom systems (ability orbs, refining)

**Character bazaar**
- Players list characters for auction and others bid with in-game coins; a bid places a hold on the bidder's coins
- A scheduled management command (`bazaar_close`) closes finished auctions: it pays the seller, or releases the hold when there's no sale

**Store and payments**
- Stripe Checkout with a webhook to confirm payments
- PayPal order create/capture flow
- Pix (Brazilian instant payments) through the Efí API, with a status endpoint and a webhook
- Donation page and direct "buy item" links

**Game client updater**
- `/api/` and `/api/updater.php` endpoints serve file lists to the OTClient-based game client, so players get updates automatically

**Email**
- A custom Django email backend that sends through Microsoft Graph (MSAL), used for sign-up confirmation and password reset

## Architecture

```
otserver/
├── main/       Django project: settings, root URLs, WSGI
├── pages/      the site: views split by area (news, store, pix, bazaar, guilds, houses, bans, updater)
│   ├── dbrouters.py      routes game models to the game server's MySQL database
│   ├── ot_models.py      unmanaged models over the game's tables
│   ├── auth_backends.py  login against the game's account table
│   ├── pix_providers.py  Efí Pix client
│   ├── mail_backends.py  Microsoft Graph email backend
│   └── management/commands/  scheduled jobs (bazaar_close, ...)
├── core/       shared context processors
├── api/        files served to the game client updater
└── static/
```

There are two databases. `default` holds the site's own data, and `retrowar` is the game server's MySQL database. A database router keeps migrations off the game database and sends the game models there.

## Tech stack

Python, Django 5.2, MySQL (PyMySQL), django-environ, Stripe, PayPal REST, Efí Pix, MSAL / Microsoft Graph, TinyMCE, Apache + mod_wsgi, Let's Encrypt (Certbot), Ubuntu.

## Deployment

`deploy_otwebsite.sh` sets up a fresh Ubuntu server in one run:
- installs Apache, mod_wsgi, MySQL and the Python build packages
- creates the virtualenv and installs `requirements.txt`
- creates the database and runs the migrations
- collects static files
- writes the Apache virtual host
- opens the firewall for Apache (ufw)
- optionally enables HTTPS with Certbot

Edit the `CONFIGURE ME` block at the top first (domain, paths, repository, database).

Settings come from a `.env` file read by django-environ: secret key, database credentials, payment keys and mail credentials. Never commit that file.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cd otserver
python manage.py migrate
python manage.py runserver
```

Scheduled jobs run from cron, for example:

```cron
*/5 * * * * cd /srv/django_otwebsite/otserver && ../.venv/bin/python manage.py bazaar_close
```

## Status

The site was built in 2025 for the author's game servers, and a newer version runs in production. This repository holds an earlier snapshot.

## Notes

The game data files under `otserver/api/data` (sprites, fonts, styles) belong to the game client and are included only so the updater can serve them.
