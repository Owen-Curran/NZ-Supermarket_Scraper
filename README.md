# NZ Supermarket Scraper

Modular multi-chain New Zealand supermarket scraper that crawls per-store product catalogs and uploads gzipped per-store JSON snapshots (`stores/{chain}/{storeSlug}.json.gz`) and per-chain manifests (`stores/{chain}/index.json`) to Cloudflare R2.

Currently registered chains:
- `freshchoice` — FreshChoice (Myfoodlink storefront crawler via Patchright/Chrome; store registry in [`stores/freshchoice.json`](stores/freshchoice.json))
- `newworld` — New World (public guest catalogue API; 149-store registry in [`stores/newworld.json`](stores/newworld.json))
- `paknsave` — Pak'nSave (public guest catalogue API; 58-store registry in [`stores/paknsave.json`](stores/paknsave.json))

---

## Project Layout

```text
stores/
  freshchoice.json        # storeSlug -> branchName map for FreshChoice
  newworld.json           # storeSlug -> branchName map for New World
  paknsave.json           # storeSlug -> branchName map for Pak'nSave
src/
  config.py               # Shared env config and per-chain store loaders
  r2_sync.py              # Per-chain R2 uploads & local out/<chain>/ exports
  main.py                 # Multi-chain CLI (--chain, --list-chains, sharding, merge)
  ci_plan.py              # GitHub Actions matrix planner
  scrapers/
    __init__.py           # Chain registry (CHAINS, get_chain, create_scraper)
    base.py               # BaseSupermarketScraper, StoreScrapeResult, normalizers
    freshchoice.py        # FreshChoice Myfoodlink scraper implementation
    newworld.py           # New World guest API scraper + store-directory sync
    paknsave.py           # Pak'nSave guest API scraper + store-directory sync
```

---

## Adding a New Supermarket Chain

1. Create `src/scrapers/<chain>.py` with a subclass of `BaseSupermarketScraper` (from `src/scrapers/base.py`) implementing `scrape_store(self, store_slug, max_aisles=None) -> StoreScrapeResult`, using `normalize_product(...)` so snapshots match the canonical item schema (`id`, `title`, `price`, `unitText`, `unitPriceText`, `imageUrl`, `categoryPath`, `searchTokens`). `categoryPath` is a root-to-leaf array of category names and is `[]` when the category is unknown.
2. Add `stores/<chain>.json` mapping `storeSlug` -> display branch name.
3. Register the chain in `CHAINS` inside [`src/scrapers/__init__.py`](src/scrapers/__init__.py) (optionally providing a `sync_stores_fn` if the chain supports `--sync-stores`).

Once registered, `--chain <chain>`, sharding, `--dry-run` (`out/<chain>/`), R2 uploads (`stores/<chain>/`), and CI matrix planning all work automatically.

---

## Automated Daily Cloud Runs (GitHub Actions)

This repository includes [`.github/workflows/daily-scrape.yml`](.github/workflows/daily-scrape.yml), which runs automatically every day at **2:00 AM NZDT** (`0 13 * * *` UTC, which is **1:00 AM NZST** in winter) and supports parallel sharding without `stores/{chain}/index.json` race conditions.

### 1. Push this project to GitHub

`.gitignore` already excludes `.env`, `.venv/`, and `out/` so your local credentials and preview files are not committed.

```powershell
git init
git add .
git commit -m "Set up NZ Supermarket scraper with daily GitHub Actions workflow"
git branch -M main
git remote add origin https://github.com/<your-username>/<your-repo>.git
git push -u origin main
```

> **Public vs. Private repo minutes:**
> - **Public repositories** get **unlimited free** GitHub Actions minutes on standard `ubuntu-latest` runners.
> - **Private repositories** have **2,000 free minutes/month**. Scraping all ~74 FreshChoice stores every day will likely exceed 2,000 minutes/month on a private repo, whereas scraping a few specific stores fits easily.

### 2. Add Cloudflare R2 Secrets

In your GitHub repository, open **Settings → Secrets and variables → Actions → Secrets** (`Repository secrets`) and add the 4 values from your `.env` file:

- `R2_ACCOUNT_ID`
- `R2_ACCESS_KEY_ID`
- `R2_SECRET_ACCESS_KEY`
- `R2_BUCKET_NAME`

### 3. Switch easily between chains and stores

Open **Settings → Secrets and variables → Actions → Variables** (`Repository variables`) and set **`SCRAPE_CHAIN`** / **`SCRAPE_STORES`**. Scheduled runs scrape every registered chain unless you opt into a single chain:

- **All chains (default):** leave `SCRAPE_CHAIN` unset, or set it (or the manual `chain` input) to `both`, `all`, or `*`. FreshChoice, New World, and Pak'nSave each get their own shard matrix and their own index merge; the default matrix has 60 shards (20 per chain). The historical `both` value now means every registered chain.
- **One chain:** set `SCRAPE_CHAIN` to `freshchoice`, `newworld`, or `paknsave`, or pass that slug in the manual `chain` input. The manual input takes precedence over the repository variable.
- **Specific stores only:** set `SCRAPE_STORES` to comma-separated slugs, e.g. `nelsoncity,queenstown`. In all-chains mode each slug is matched against each chain's registry: matching stores are scraped, chains without a match are skipped, and a shared slug such as `papakura` runs that branch in every chain that has it. A slug not found in any selected chain fails the plan.
- **All stores for the selected chain(s):** leave `SCRAPE_STORES` **blank/unset** or set it to `all` / `*`. Each selected chain is automatically split across up to 20 parallel shards, then each chain merges its own shard indexes into `stores/{chain}/index.json`.

Optional repository variables you can set in the same place:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `SCRAPE_CHAIN` | `both` | `freshchoice`, `newworld`, `paknsave`, or `both` (`all` / `*` are aliases for every registered chain) |
| `SCRAPE_STORES` | *(unset = all)* | Comma-separated store slugs, or `all` / `*`; in `both` mode, matched per chain |
| `SCRAPE_SHARDS` | *(auto per chain: 1 for <6 stores, up to 20 for 6+)* | Override each chain's parallel shard count (`1`–`20`) |
| `SYNC_STORES` | `true` | Set to `false` to skip refreshing `stores/<chain>.json` for the selected chain(s) before scraping |
| `MIN_REQUEST_DELAY_SECONDS` | `1.2` | Minimum polite delay between page fetches |
| `MAX_REQUEST_DELAY_SECONDS` | `2.5` | Maximum polite delay between page fetches |
| `INTER_STORE_DELAY_SECONDS` | `15.0` | Delay between stores on the same shard |
| `REQUEST_TIMEOUT_SECONDS` | `30.0` | Page load timeout in seconds |
| `CLOUDFLARE_CHALLENGE_TIMEOUT_SECONDS` | `90` | Maximum wait for each Cloudflare challenge attempt (a stalled request is attempted up to 3 times total) |
| `SCRAPER_PROXY_SERVER` | *(unset)* | Optional fallback sticky proxy URL when WARP is disabled (use repository secrets `SCRAPER_PROXY_USERNAME` and `SCRAPER_PROXY_PASSWORD` for proxy auth) |

### 4. Run a quick manual smoke test first

Run a fast 1-store dry run from GitHub first:

1. Go to **Actions → Daily NZ Supermarket Scrape → Run workflow**.
2. Set:
   - `chain`: `freshchoice`
   - `stores`: `nelsoncity`
   - `dry_run`: `true`
   - `max_aisles`: `2`
   - `use_warp`: checked
3. Click **Run workflow**, wait ~1–2 minutes, and inspect the job logs and downloadable `dry-run-freshchoice-shard-0` artifact (`out/freshchoice/`) to verify items were parsed without `403`/`429` or challenge gates.

Once that succeeds, you can trigger a live manual run (`dry_run: false`) or let the `0 13 * * *` daily cron run automatically. The daily cron uses the default `both` selection, so it scrapes FreshChoice, New World, and Pak'nSave in parallel. For an all-chains dry run from the Actions page, set `chain: both` (or leave it blank when `SCRAPE_CHAIN` is unset) and inspect the per-chain artifacts such as `dry-run-freshchoice-shard-0`, `dry-run-newworld-shard-0`, and `dry-run-paknsave-shard-0`. Challenge diagnostics and shard-index artifacts are also chain-scoped.

For New World, use the same workflow with `chain: newworld` and a store such as
`papakura`. It uses the public HTTPS API directly, so no browser challenge
handling is needed for that chain. For Pak'nSave, use `chain: paknsave` with a
store such as `papakura`; it also uses the public guest HTTPS API. An
all-chains specific-store run is also possible: `chain: both` and
`stores: papakura` scrapes the Papakura branch in each chain that has it.

By default, every scrape runner connects to free Cloudflare WARP and sends only the scraper traffic through WARP's local SOCKS5 proxy at `127.0.0.1:40000`. Scheduled runs use WARP automatically; untick `use_warp` for a manual run to use the fallback `SCRAPER_PROXY_SERVER` (or the runner's direct connection).

---

## FreshChoice Scraper Notes (Myfoodlink & Cloudflare)

### Category paths
FreshChoice items read `categoryPath` from the page's schema.org `BreadcrumbList` (with the visible breadcrumb as a fallback), dropping the store, home, and "All Products" entries. The stored path runs from the top-level department to the leaf category, for example `["Fridge, Deli & Eggs", "Eggs", "Free Range Eggs"]`. If the same product appears in several listings, the deeper refinement wins.

### Age-restricted categories (R18)
FreshChoice hides alcohol and tobacco categories behind an R18 date-of-birth gate until you sign in. To scrape those categories too, add a customer account **with its date of birth saved** and these two optional repository secrets:

- `SCRAPER_ACCOUNT_EMAIL`
- `SCRAPER_ACCOUNT_PASSWORD`

The FreshChoice scraper signs that account in once per store subdomain. If either secret is missing, or sign-in fails, the run still completes and simply skips the gated categories. The account credentials are only sent to FreshChoice's sign-in form.

### Cloudflare protection
The FreshChoice scraper is configured to get through Cloudflare's managed challenge without a third-party CAPTCHA-solving service:

- It uses [Patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python), a stealth-patched Playwright, with real Chrome by default.
- Chrome runs **headed by default** (`SCRAPER_HEADLESS=false`). Plain headless Chromium was tested against FreshChoice and stayed on Cloudflare's "Just a moment..." page; a headed window passed with HTTP 200.
- The browser profile and cookies live for the whole run instead of being cleared before every request. The scraper also visits each storefront once to establish a normal session before requesting its sitemap.
- The scraper keeps one tab open and reuses it for the whole run, so Cloudflare sees a continuous browser session instead of a new tab for every aisle.
- A `403` with `cf-mitigated: challenge` is not treated as an immediate store backoff. The scraper waits up to `CLOUDFLARE_CHALLENGE_TIMEOUT_SECONDS`, lets Cloudflare's JavaScript run, and clicks a Turnstile checkbox if one appears. A stalled challenge is refreshed and the request is attempted up to 3 times total. Once a normal HTML challenge clears, the scraper uses that rendered page instead of issuing another request that could trigger a fresh challenge.
- After the browser session is established, the scraper also fetches same-host pages through Chrome with that session's cookies and browser-like `Accept` headers, avoiding unnecessary full navigations. It falls back to a normal navigation if that fetch is rejected or challenged. Sitemap XML is still retrieved as raw XML rather than Chrome's XML-viewer HTML.
- Images, fonts, and other page resources are not blocked, giving Chrome a more natural request fingerprint.
- GitHub Actions runs the headed browser under `xvfb-run`, so no physical display is required there.

Cloudflare also scores IP reputation. If a datacenter runner or server keeps getting challenged, set a sticky residential/ISP proxy through the `SCRAPER_PROXY_*` variables in [`.env.example`](.env.example) (or the repository variable/secrets listed above).
GitHub-hosted runners use shared datacenter IPs, which are more likely to need a longer challenge wait or a proxy than a home connection. WARP changes the runner's exit IP, but its consumer VPN addresses are also shared and Cloudflare may still challenge them. Challenge wait progress and Turnstile click counts are logged when an attempt times out.

Useful local overrides:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `SCRAPER_HEADLESS` | `false` | `true` runs without a visible window, but is more likely to be challenged |
| `SCRAPER_BROWSER_CHANNEL` | `chrome` | Installed Google Chrome channel; falls back to bundled Chromium if unavailable |
| `SCRAPER_USER_DATA_DIR` | temporary | Persist the Chrome profile (including clearance cookies) between local runs |
| `SCRAPER_TEMP_DIR` | `.tmp` locally; `/tmp` in CI | Directory for Patchright's browser temporary files; CI uses `/tmp` to keep Chrome's Unix socket path short |
| `SCRAPER_PROXY_SERVER` | *(unset)* | Sticky proxy URL, e.g. `http://proxy.example.com:8080` |
| `SCRAPER_PROXY_USERNAME` / `SCRAPER_PROXY_PASSWORD` | *(unset)* | Proxy authentication |
| `SCRAPER_ACCOUNT_EMAIL` / `SCRAPER_ACCOUNT_PASSWORD` | *(unset)* | FreshChoice account used to unlock age-restricted categories (date of birth must be saved on the account) |

On a display-less Linux host, run the headed browser under Xvfb:

```bash
xvfb-run -a .venv/bin/python -m src.main --chain freshchoice --dry-run --store nelsoncity
```

If Google Chrome is not installed, install Patchright's bundled fallback browser with `patchright install chromium`.

---

## New World Scraper Notes (public guest API)

The New World scraper uses the same public guest catalogue API as
[newworld.co.nz](https://www.newworld.co.nz). It does not need a customer account.

- `--sync-stores` fetches the online store directory from the API and writes the
  active stores to `stores/newworld.json`. Slugs are the branch name without the
  `New World` prefix, spaces, or punctuation (for example, `New World Papakura`
  is `papakura`).
- Each item's `categoryPath` comes from the product's API `categoryTrees`, ordered
  from `level0` to the deepest level. When a product has several trees, the first
  regular grocery tree is preferred over seasonal and promotional tiles. A
  product without a tree falls back to its flat category fields or the path of
  the department being crawled.
- Each run obtains a short-lived guest bearer token from
  `POST https://www.newworld.co.nz/api/user/get-current-user`. The token is reused
  across requests, refreshed before expiry, and refreshed immediately on a `401`.
- Product searches are scoped to one store and walked through the store's
  `GET /v1/edge/store/{storeId}/categories` tree. The storefront caps any single
  search at 1,000 results and accepts at most 50 results per page. A capped
  department is split into its child categories; a still-capped leaf is split by
  its brand facets.
- Two small supplemental sweeps cover products that have no category tree:
  uncategorised products and tobacco products. Both are deduplicated by product
  ID against the department results. They run for full-store crawls, not for a
  deliberately partial `--max-aisles` run.
- `--max-aisles N` limits the number of top-level departments crawled. Seasonal
  tiles (`Cracker Deals` and `Christmas`) are moved behind the regular grocery
  departments so the default two-department dry run is useful. A full New World
  store is around 13,000–14,000 products, so `--max-aisles 2` is only a smoke
  test.
- Titles combine brand, product name, and pack size where the API provides
  them. `price` is the store-specific `singlePrice.price` (the API reports cents);
  `unitText` is `each` or `per kg`; `unitPriceText` comes from the API's
  comparative price; and images use New World's `a.fsimg.co.nz` product-image
  URL. The snapshot keeps the current selling price but not separate multi-buy
  promotion fields.
- New World requests use `httpx` rather than a browser. They still honour
  `MIN_REQUEST_DELAY_SECONDS`, `MAX_REQUEST_DELAY_SECONDS`,
  `REQUEST_TIMEOUT_SECONDS`, and the `SCRAPER_PROXY_*` settings. SOCKS support is
  included in `requirements.txt` so the existing Cloudflare WARP proxy works.

---

## Pak'nSave Scraper Notes (public guest API)

The Pak'nSave scraper uses the same public Foodstuffs guest catalogue platform
as [paknsave.co.nz](https://www.paknsave.co.nz). It does not need a customer
account or a browser.

- `--sync-stores` fetches the online store directory from
  `GET https://api-prod.paknsave.co.nz/v1/edge/store` and writes the active
  stores to [`stores/paknsave.json`](stores/paknsave.json) (currently 58 stores).
  Slugs are the branch name without the `PAK'nSAVE` banner, spaces, apostrophes,
  or punctuation (for example `PAK'nSAVE Cameron Road` is `cameronroad`). The API
  occasionally omits the banner apostrophe (`PAKnSAVE Wairau Road`); the display
  name is normalised to `PAK'nSAVE` either way.
- Each item's `categoryPath` comes from the product's API `categoryTrees`, ordered
  from `level0` to the deepest level. When a product has several trees, the first
  regular grocery tree is preferred over seasonal and promotional tiles. A
  product without a tree falls back to its flat category fields or the path of
  the department being crawled.
- Each run obtains a short-lived guest bearer token from
  `POST https://www.paknsave.co.nz/api/user/get-current-user`. The token is
  reused across requests, refreshed before expiry, and refreshed immediately on
  a `401`.
- Product searches are scoped to one store and walk the store's
  `GET /v1/edge/store/{storeId}/categories` tree. The storefront caps any single
  search at 1,000 results and accepts at most 50 results per page. A capped
  department is split into its child categories; a still-capped leaf is split
  by its brand facets.
- Two small supplemental sweeps cover products that have no category tree:
  uncategorised products and tobacco products. Both are deduplicated by product
  ID against the department results. They run for full-store crawls, not for a
  deliberately partial `--max-aisles` run.
- `--max-aisles N` limits the number of top-level departments crawled.
  Promotional and seasonal tiles (`Super Deals Week 1`, `Featured`, and similar
  deal tiles) are moved behind the regular grocery departments so the default
  two-department dry run is useful.
- Titles combine brand, product name, and pack size where the API provides
  them. `price` is the shelf price `singlePrice.price` (the API reports cents).
  `unitText` is `each` or `per kg`; `unitPriceText` comes from
  `singlePrice.comparativePrice`; images use the Foodstuffs `a.fsimg.co.nz`
  product-image URL built from the SKU. Separate offers in `promotions`
  (multi-buys and promotional prices) are not folded into the snapshot, matching
  the New World scraper.
- Pak'nSave requests use `httpx` rather than a browser. They still honour
  `MIN_REQUEST_DELAY_SECONDS`, `MAX_REQUEST_DELAY_SECONDS`,
  `REQUEST_TIMEOUT_SECONDS`, and the `SCRAPER_PROXY_*` settings, including the
  existing Cloudflare WARP SOCKS proxy in CI.

---

## Local CLI Reference

```powershell
# List registered supermarket chains
.\.venv\Scripts\python.exe -m src.main --list-chains

# Dry run for a single store (writes to out/<chain>/)
.\.venv\Scripts\python.exe -m src.main --chain freshchoice --dry-run --store nelsoncity

# Scrape specific stores and upload to R2 (stores/<chain>/)
.\.venv\Scripts\python.exe -m src.main --chain freshchoice --store nelsoncity,queenstown

# Refresh stores/freshchoice.json from baskt.nz
.\.venv\Scripts\python.exe -m src.main --chain freshchoice --sync-stores

# Refresh the New World store directory
.\.venv\Scripts\python.exe -m src.main --chain newworld --sync-stores

# New World dry run (three top-level departments, writes to out/newworld/)
.\.venv\Scripts\python.exe -m src.main --chain newworld --dry-run --store papakura --max-aisles 3

# Full New World scrape for one store and upload to R2 (stores/newworld/)
.\.venv\Scripts\python.exe -m src.main --chain newworld --store papakura

# Refresh the Pak'nSave store directory
.\.venv\Scripts\python.exe -m src.main --chain paknsave --sync-stores

# Pak'nSave dry run (two top-level grocery departments, writes to out/paknsave/)
.\.venv\Scripts\python.exe -m src.main --chain paknsave --dry-run --store papakura --max-aisles 2

# Full Pak'nSave scrape for one store and upload to R2 (stores/paknsave/)
.\.venv\Scripts\python.exe -m src.main --chain paknsave --store papakura
```
