# Game Server Website: accounts, marketplace and payments (Django)

The production website for **BestServer Retro**, an Open Tibia game server I run. Players use it for:
- making their game accounts and characters
- following highscores and guilds
- buying and selling characters through several payment methods
- downloading the game client

Staff use its admin pages to watch the in-game economy, the AI-driven bots and the server's health.

It runs next to the C++ game server (The Forgotten Server, customised) and works directly on the game's MySQL database, so the site always shows the live game. Two game worlds share that database: the main world, and a ranked war world called Lucera.

## Features

**Accounts and community**
- Registration that creates the game account and first character in one step. Invite links with referral rewards are paid only after the invited player reaches a set level, with same-IP and monthly limits against self-invites. Each new account records where it came from.
- Login against the game's own account table, so one account works in the game and on the site.
- Email confirmation and password reset through Microsoft Graph.
- Per-world highscores, online lists, guilds, houses, bans and last kills.
- Character pages with equipment, inventory tree and depot, rebuilt from the game's item tables.
- News with a rich-text editor and an archive; guides for each game system (forge, refining, cooking, farming, durability, player shops, gates, spells); English, Spanish and Portuguese.
- Game client downloads, plus the auto-updater endpoint the client calls at launch.

**Character Bazaar (a marketplace for game characters)**
- Auctions paid in in-game coins: a bid holds the coins, and a scheduled job settles finished auctions.
- **Direct payments (P2P):** the buyer pays the seller in their own app (Zelle, Cash App, Venmo, PayPal, Pix, bank transfer). The site holds the character until the seller confirms, with cancel and dispute flows; the fee is paid in coins.
- **Mercado Pago marketplace:** sellers connect their own account with OAuth, and payments are split automatically, so the seller gets the price and the server gets an application fee.
- **Crypto (USDC/USDT on Polygon):** every order gets a unique exact amount. A worker runs every minute, reads finalized token transfers, matches them to orders, hands over the character and queues the seller's payout. Unmatched transfers wait for staff review.

**Payments and rewards**
- Coin store with Stripe Checkout and webhooks, PayPal, and Pix (Mercado Pago and manual claims).
- Coin cash-out to USDT/USDC. Coins are held when the request is made and staff pay by hand; no wallet keys live on the server.
- Streamer program: players link Twitch (OAuth) or YouTube (verification code in the channel description). A scheduled job finds streams and videos about the server and pays premium time by viewers and duration.

**Staff tools** (all behind Django's staff login)
- **Economy report:** where gold and coins come from and go, built from the game server's economy log.
- **Item trail:** follows real players' items and gold (trades, drops picked up by other accounts, mail) to detect real-money trading.
- **Bots:** what each autonomous in-game bot is doing, its day as a timeline, its gear and warnings.
- **AI pages:** the AI game master's server checks and incidents, and the AI character's self-review results.
- **Other reports:** runes made, player stalls, P2P, Pix and crypto admin.

## Architecture

```text
otserver/
├── main/        settings (read from .env), URLs, WSGI
├── pages/       the site, one views_*.py per area
│   ├── dbrouters.py, ot_models.py   game models routed to the game's MySQL database
│   ├── auth_backends.py             login against the game's account table
│   ├── crypto.py, streamers.py      payment and reward logic used by views and jobs
│   ├── ot_worlds.py                 the two worlds sharing one database
│   └── management/commands/         scheduled jobs: bazaar_close, crypto_bazaar,
│                                    referral_rewards, streamer_rewards, roll_exp_ranks
├── core/        context processors
├── locale/      es, pt translations
└── static/
```

There are two databases. `default` holds the site's own tables; `retrowar` is the game server's MySQL database, reached through a router so migrations never touch it.

The game server writes JSON-lines logs (economy, item trail, bot events), and the staff pages read them. The scheduled jobs run from cron.

## Tech stack

Python, Django 5.2, MySQL (PyMySQL), django-environ, Stripe, PayPal, Mercado Pago (OAuth marketplace and Pix), Polygon JSON-RPC (USDC/USDT), Twitch and YouTube APIs, Microsoft Graph (MSAL), TinyMCE, Apache + mod_wsgi, Cloudflare, Ubuntu.

## Running it

All secrets come from `otserver/.env` (never committed): Django secret key, database credentials, payment keys, mail and streaming credentials.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cd otserver
python manage.py migrate
python manage.py runserver
```

`deploy_otwebsite.sh` sets up a fresh Ubuntu server (Apache, mod_wsgi, MySQL, virtualenv, static files, ufw, optional Let's Encrypt). Example cron entries:

```cron
*/5 * * * * cd /srv/django_otwebsite/otserver && ../.venv/bin/python manage.py bazaar_close
*   * * * * cd /srv/django_otwebsite/otserver && ../.venv/bin/python manage.py crypto_bazaar
```

## History

- **September–November 2025:** first version (news, accounts, highscores, bazaar, Stripe/PayPal/Pix store, client updater).
- **November–December 2026:** grew into the current site: the marketplace payment options, crypto, streamer rewards, referrals, i18n, two worlds and the staff tools above. This part was built with Claude Code as an AI pair programmer, working under my direction.

This repository mirrors the code running in production. The server's hostnames and IP addresses were removed from `settings.py`.
