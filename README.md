# kobo-sync

Local `twbook.cc` → Kobo Clara rolling sync server. See `spec.md` for the full
design.

## Run with Docker

```bash
cp .env.example .env
# edit .env: set KOBO_AUTH_TOKEN and optionally PUBLIC_BASE_URL
docker compose up -d --build
```

Web UI: `http://<server>:8083/` — log in as the initial admin
(`ADMIN_USERNAME` / `ADMIN_PASSWORD`; if `ADMIN_PASSWORD` is blank a random
password is logged at first startup). Non-admin users can be created from the
hidden admin panel at `http://<server>:8083/admin`.

Each user gets their own library and Kobo endpoint:
`http://<server>:8083/kobo/<user.kobo_token>`. The bootstrap admin starts with
`KOBO_AUTH_TOKEN`; additional tokens are shown in `/admin` and can be
regenerated there. Books are stored once as shared canonical records; each user
has a membership (entitlement, add/remove state, sync cursor) plus an isolated
reading state, so two users adding the same source URL share one scrape, one
KEPUB/cover, and one chapter store while seeing only their own library,
progress, and removals.

The container runs headed Chromium on an Xvfb display (`headless=False`, never
headless). For an external desktop browser instead, launch headed Chrome with a
dedicated profile and `--remote-debugging-port=9222`, then set `BROWSER_CDP_URL`
in `.env` and forward the port over localhost/SSH.

## Multi-architecture image CI

`.github/workflows/docker.yml` builds and pushes the image for
`linux/amd64` and `linux/arm64` on pushes to `main` or version tags matching
`vX.Y.Z` (for example `v1.2.3`). Images are pushed to GitHub Container
Registry as `ghcr.io/<owner>/<repo>` with branch/version plus `latest` tags.

## Local development

```bash
uv sync
uv run pytest
DATA_DIR=./data TWBOOK_FETCH_MODE=http uv run uvicorn app.main:app --host 127.0.0.1 --port 8083
```

`TWBOOK_FETCH_MODE=http` is the fallback direct-HTTP mode (may require
`TWBOOK_COOKIE`). The default `browser` mode needs a display (Xvfb is used in
Docker) and Playwright's Chromium.

## Official Kobo store proxy

When `PROXY_OFFICIAL_KOBO=true`, local routes are served by this app and other
`/v1/...` routes are proxied to `storeapi.kobo.com` using a dual-auth session:

- Official auth tokens and headers returned by the store (`x-kobo-apitoken`,
  `x-kobo-userkey`, etc.) are preserved on initialization, auth, sync, and
  proxied responses so the device keeps its official Kobo session.
- `/v1/auth/device` and `/v1/auth/refresh` proxy to the official store when the
  device has a valid account.
- If the store rejects the device's official session or is unreachable,
  startup endpoints and auth fall back to local responses/dummy tokens, so
  local `twbook.cc` sync still works for devices without an official account.
- Local routes authenticate only by the path token; official headers never
  substitute for it.

## Logging

Application, scheduler, scraper, fetcher, and HTTP access logs are printed to
stdout. Set `DEBUG=true` and/or `LOG_LEVEL=DEBUG` for verbose logging; the
Kobo endpoint token in request paths is automatically redacted (`/kobo/<redacted>/...`).

## Font decoding

`app/fonts/reference_map.json` maps glyph-outline fingerprints to real Unicode
characters. It is regenerated from known fonts/maps under `tools/font_refs`:

```bash
uv run python tools/build_font_refs.py
```

If the site adds a new obfuscation glyph, a chapter fails with an
`unmapped font glyph(s)` error instead of storing garbled text; render the
glyph, add its character to a `*_map.json`, regenerate the reference map, and
retry.

Text is kept in Traditional Chinese (`zh-TW`). Already-Traditional text is not
passed through OpenCC; only detected Simplified passages are converted with
OpenCC `s2tw`.
