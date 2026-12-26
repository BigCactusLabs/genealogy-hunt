# Genealogy Archives, APIs & Access Playbook

Reference for free/scriptable genealogy archives, verified API quirks, and human-handoff boundaries. Always fetch through `archive_fetch.py` (`gen fetch`), scan reels/montages with `census_scan.py` (`gen scan`), and run optional local OCR/HTR through `ocr_guard.py` (`gen ocr`). Machine-enforced host policies live in `references/blocked-hosts.json` (source of truth).

---

## 1. General Rules

- **Direct archives before web search.** Shared-IP search engines rate-limit quickly; query archival APIs and NARA/Archive.org reels first. Avoid heavy quotes or `OR` on Ecosia/Startpage/DDG; never rely on Bing alone from flagged IPs.
- **Check IP geolocation.** From UK/EU IPs, many U.S. newspaper portals, regional libraries, and some Australian portals return HTTP 403. Include state/country in search queries.
- **Verify media & keep raw downloads external.** `archive_fetch.py` checks magic bytes before accepting images/PDFs (blocking ~4 KB HTML error pages disguised as `.jpg`) and persists originals under `~/.cache/genealogy/<project>/raw-archive/`. Copy only verified archival originals or tight crops into `<project>/sources/`.
- **Don't trust seed clues or typed headers blindly.** Cross-check Generations 1–3 against contemporary records. Expect 2–4 year age understatement in censuses (especially women) and `MM/DD` vs `DD/MM` or 1-day/1-month swaps on secondary indexes.
- **Shell quoting with `$`.** Pass dollar amounts inside single quotes (or JSON files) so bash never expands `$1`.
- **OCR is a locator, never Direct evidence.** Follow `references/local-ocr.md`: crop first, run `gen ocr --hand print|script`, and confirm quoted names/dates visually on a tight crop.

---

## 2. By-Hand-Only & Browser-Only Hosts

`references/blocked-hosts.json` is enforced mechanically before any network request. Summary of major boundaries:

| Category | Hosts | Access Route |
|---|---|---|
| **Login / Paid / ToS prohibits AI agents** | `ancestry.com`, `myheritage.com`, `familysearch.org`, `archion.de`, `scotlandspeople.gov.uk`, `matricula-online.eu`, `data.matricula-online.eu`, `freecen.org.uk`, `freereg.org.uk` | Human browser / library visit / subscription / order (`human-handoff.md`). Note: `ancestors.familysearch.org/en/<ID>/<slug>` is a public tree view (still verify auto-standardized places and impossible dates). |
| **Strict `robots.txt` (`*`) blocks** | `stevemorse.org`, `nominatim.openstreetmap.org`, `akvz.de`, `digi.archives.cz`, `digi.ceskearchivy.cz`, `ebadatelna.soapraha.cz`, `newsdex.chpl.org`, `babel.hathitrust.org` | By-hand only (`human-handoff.md`). Do not geocode addresses via Nominatim. |
| **PoW / Turnstile / CAPTCHA / Spoofed rows** | `genealogycenter.info`, `archives.vosges.fr`, `archive.nrw.de`, `tamacounty.historyarchives.online`, `glorecords.blm.gov`, `civilrecords.irishgenealogy.ie`, `aron.vychodoceskearchivy.cz`, `imgx.vychodoceskearchivy.cz`, `geneteka.genealodzy.pl` | By-hand only. Never bypass or solve CAPTCHA/Turnstile/Anubis PoW gates. `geneteka.genealodzy.pl` serves synthetic placeholder rows to automated requests. Zamrsk (`aron`) is paused after the Dec 2026 AI-bot outage notice until human review. |
| **JS-rendered / rejects plain scripts (`human_browser_only`)** | `registers.nli.ie`, `historicpittsburgh.org`, `ilsos.gov`, `newspapers.library.in.gov`, `digital.lib.uiowa.edu`, `digital.statelib.lib.in.us`, `digitalarchives.wa.gov`, `kansashistory.gov`, `oregonnews.uoregon.edu`, `epublications.marquette.edu` | Permitted via **`gen browse`** (Blood Browser; stops automatically on any WAF/challenge page) or human browser; plain `gen fetch` refuses them. |
| **API-only / path-restricted** | `loc.gov`, `www.loc.gov` (`fo=json` only, `>=10s` apart); `tile.loc.gov` (`/text-services/` and `/image-services/` only) | Enforced mechanically before network access (`allowed_query_substring` and `allowed_path_prefixes`). |
| **User-local operator overrides** | `~/.cache/genealogy/host-overrides.json` | Optional local JSON (`{"hosts": {...}}`) merged on top of `blocked-hosts.json` for site-specific user rulings without editing the shared skill repo. |
| **Rate-limited public portals (`User-agent: *` robots check)** | `aad.archives.gov` (SSN stripped at fetch boundary), `findagrave.com`, `donslist.net`, `iowagravestones.org`, `iowawpagraves.org`, `cookcountyclerkil.gov`, `ohiohistory.org`, `digital.slub-dresden.de`, `sachsen.digital`, `news.google.com`, `books.google.com` | Automatically throttled by `archive_fetch.py` OS-level host locks (`gen fetch` and `gen browse` check `genealogy-hunt` and `*` in `robots.txt` only). |

---

## 3. United States

- **NARA 1950 U.S. Census API & IIIF (`1950census.archives.gov`):**
  - Search: `https://1950census.archives.gov/api/search?state=IL&county=Cook&name=Smith&page=1`
  - Major cities are often indexed as `county=City, County` (e.g. `county=Chicago, Cook`). Space-separated `name` tokens use OR logic — filter results in Python.
  - Crop directly via IIIF: `https://1950census.archives.gov/iiif/2/<encoded_path>/<x>,<y>,<w>,<h>/full/0/default.jpg`. Always read **Sample Lines** at the bottom of the sheet (parents' birthplaces, 1949 residence, education, weeks worked, income; items 34–38 apply only to the last sample line).
  - Cursive indexing misses short surnames; resolve the street address from 1940 census/draft card/city directory first to jump straight to the Enumeration District (ED).
- **NARA Catalog API v2 (`catalog.archives.gov`):** Official public catalog search and media links.
- **Archive.org NARA Census & Soundex Reels (`archive.org` via `gen scan`):**
  - Population schedules 1850–1920: query `identifier:populationschedu*` (1850–70), `10thcensus*` (1880), `12thcensusofpopu*` (1900), `13thcensus*` (1910), `14thcensusofpopu*` (1920), or state census reel collections via `gen scan reels`. Inspect `reel-meta` for counties/leaf count before paging. A FamilySearch "Image number" is usually within ±1–2 of leaf `n<N>`.
  - Soundex reels (1880, 1900, 1920): items named `soundex<year><state><reel>`; check metadata `volume` for the Soundex code range (compute codes with `gen scan soundex <surname>`). 1880 Soundex covers only households with a child aged ≤10. Some 1910 states have Miracode or Soundex reels on archive.org while others do not—verify via `gen scan reels` before assuming coverage.
  - Avoid leading-wildcard queries (`*...*`, e.g. `identifier:*state*`) in `gen scan reels --query` — they cause `archive.org/advancedsearch.php` read timeouts and are refused by default; use prefix or exact terms (`identifier:populationschedu*`, `title:Ohio`).
  - Sweep leaves at default `--width 2000` (`/page/n<N>_w2000.jpg`, or `--width 1600` for Soundex cards — ~0.2–1.2 MB/leaf vs ~6 MB full-res), and re-fetch ONLY confirmed hit leaves with `--full` (`--width 0`). Wait for `gen scan fetch-leaves` to exit (or check with `test -f`) before viewing images — never poll unfinished leaf paths with `Read`. Note that `archive.org/download/...` redirects to `ia*.us.archive.org`, counting ~2 requests per leaf, so set `--max-requests` to ~2.5× target leaves (and pass `--max-host-requests` on a fresh `--run-id` if the user approves a larger sweep). Confirm county/township/sheet on the header crop (`--region 0,0,1,0.11`) before sweeping; use `gen scan montage` to scan 12–16 surname columns in one image.
  - **Reclaim The Records & state/county indexes on archive.org:** state death indexes, typed county cemetery books (use `--hand print`), and WPA grave lists are widely digitized. County histories ("mugbooks") are useful migration clues but often slip dates by 1–5 years. Lending-only books return search excerpts with page numbers (grade as Secondary; note page unseen).
  - **FTS `page_production` HTTP 400 pitfall:** Archive.org inside-book search endpoints (`ia*.us.archive.org/fulltext/inside.php` / `page_production`) return HTTP 400 when malformed or unsupported parameters are passed; prefer `archive.org/metadata/<id>` + `*_djvu.txt` / `_abbyy.gz` or `gen scan fetch-leaves` over scraping `page_production`. Note that a single dark/borrow-only item HTTP 403 on `ia*.archive.org` does not impose a 24h shard-wide cooldown.
- **Library of Congress / Chronicling America (`loc.gov`, `api_only`, `>=10s` apart):**
  - Title metadata (check `number_first_issue` / `number_last_issue` first): `https://www.loc.gov/item/<lccn>/?fo=json`
  - Title word search: `https://www.loc.gov/collections/chronicling-america/?q=WORD&fa=number_lccn:<lccn>&dates=1910/1919&fo=json`
  - Page metadata & `fulltext_file` (`tile.loc.gov/text-services/...`): `https://www.loc.gov/resource/<lccn>/<yyyy-mm-dd>/ed-1/?sp=<page>&fo=json`
  - **`tile.loc.gov` path rule (machine-enforced):** Only `/text-services/` and `/image-services/` are allowed. `/storage-services/` returns HTTP 403 and is refused locally by `gen fetch` before connecting so it never triggers a 24h host cooldown.
  - Legacy newspaper OCR (especially Fraktur/German-language titles) is noisy: word-search misses are NOT negative evidence, and common words can false-match surnames. Fetch page images for known dates and inspect visually or run `gen ocr --hand print`.
  - **NDNP-Open-OCR & Bulk Datasets (Aug 2026+):** LOC publishes upgraded Chronicling America OCR batches (`_ver02` ALTO XML + PDF + JPEG2000) via the Chronicling America Datasets portal and open-source pipeline `LibraryOfCongress/ndnp-open-ocr` (Tesseract + layout segmentation). Prefer bulk datasets over scraping single `tile.loc.gov` text files for large corpora.
- **Open ONI State Newspaper Portals (e.g. Nebraska Newspapers `nebnewspapers.unl.edu`):**
  - Open ONI sites expose Chronicling-America-compatible `?format=json` search/title/issue endpoints and IIIF page images with clean robots.txt access (e.g. `https://nebnewspapers.unl.edu/search/pages/results/?andtext=Surname&date1=1900&date2=1920&format=json`).
- **CONTENTdm Regional Collections (e.g. ACPL `cdm15155.contentdm.oclc.org`):**
  - Check `gen policy` first: some CONTENTdm hosts allow API endpoints (`cdm15155.contentdm.oclc.org` exposes `/digital/bl/dmwebservices/index.php?q=dmQuery/<alias>/...` and IIIF `/iiif/2/<alias>:<ptr>/full/max/0/default.jpg`), while sibling CONTENTdm portals (`digital.lib.uiowa.edu`, `digital.statelib.lib.in.us`) return HTTP 403 on `/robots.txt` and are `by_hand_only`.
- **Google News Archive (`news.google.com/newspapers` — currently `robots_disallow`):**
  - `https://news.google.com/robots.txt` disallows `/newspapers`, so `gen fetch` exits with code 3 (`robots_disallow`). Treat as a human browser lookup unless `robots.txt` changes.
  - Reference for manual downloads/crops: `?nid=<paper>&dat=YYYYMMDD&printsec=frontpage` (`&img=1&w=2500` is overview only; zoom-4 tiles are served in **3×3 blocks** and must be reordered by 3×3 block before stitching; expect occasional 404 issues on individual dates).
- **NARA AAD Social Security NUMIDENT (`aad.archives.gov`, series 5057, 1936–2007):**
  - **Deceased only**; deaths ≥2008 are excluded. `archive_fetch.py` enforces `strip_ssn`, 8s delay, and 15/run cap. Never save raw dumps into `sources/`.
  - SS-5 applications give exact birth date/place, parents' names, mother's maiden name, and prior names (death/claim files give dates only). Coverage is partial (~3 in 10); check a child's SS-5 to recover a mother's maiden name, and search compound surnames both spaced and collapsed (`VAN DER BERG` / `VANDERBERG`).
  - File units (`dt=`): SS-5 `A-B=3446`, `C-D=3447`, `E-G=3428`, `H-J=3429`, `K-L=3430`, `M-N=3432`, `O-R=3433`, `S-T=3434`, `U-Z=3435`; death `3400–3408`; claim `3440–3445`. Keep a cookie jar for the initial "Please Wait" page; read field codes from `fielded-search.jsp?dt=<n>&tf=F&cat=all`, query `display-partial-records.jsp`, detail `record-detail.jsp?dt=..&sc=..&rid=..`.
- **Find a Grave (`findagrave.com`):** Plain `location=` text is ignored — always use `locationId=` (e.g. `state_<id>`, `county_<id>`, `country_<id>`) or `/cemetery/<id>/memorial-search`. Valid fuzz filters are only `1, 3, 5, 10, 25`. Check **"Other"** photos for death certificates/clippings/church scans, verify typed headers against actual markers, and deduplicate photos (`cmp -s`).
- **Other U.S. lookups:**
  - *VA Nationwide Gravesite Locator* (`gravelocator.cem.va.gov/ngl/`): covers private graves with VA markers mainly from **1997 onward**.
  - *Newspapers.com*: subscription required; log public hit citations only as unverified leads until read verbatim.
  - *Wayback fallback*: when static county sites (e.g. `files.usgwarchives.net`) time out, check `web.archive.org/web/<ts>id_/<url>`.
  - *Common human-handoff U.S. orders*: free FamilySearch account collections (state death indexes, state censuses, naturalizations), county recorder non-certified vital copies, state vital-records offices, and university or historical-society library copying desks.

---

## 4. Germany, Central Europe & Czech Lands

- **Prussian civil registration (*Standesamt* / USC)** began **1 October 1874**; earlier records are church registers only. Note FamilySearch German collection titles start with the **place name** (e.g. `"Wedding."` = Berlin-Wedding, not a marriage).
- **Gazetteers & metasearch:** Meyers Gazetteer (`meyersgaz.org`) maps historic German Empire villages to civil registries and parishes; CompGen local family books (`ofb.genealogy.net`) and metasearch (`meta.genealogy.net/metasearch/search?lastname=<name>`). Archion's catalog shows held church books (images require paid pass: human-only).
- **State archives & digital portals:**
  - *Landesarchiv NRW:* The search frontend `archive.nrw.de` is gated by Anubis PoW (`by_hand_only`), **but** once you have a DFG-Viewer METS URL on `www.landesarchiv-nrw.de` (e.g. `https://www.landesarchiv-nrw.de/data02/AbtOWL/.../mets.xml` or `data03`), both the `mets.xml` manifest and its full-resolution JPEG civil-register page images are served cleanly over `www.landesarchiv-nrw.de` (`allow`, 1s delay).
  - Other German state archives using Anubis PoW often offer free/low-cost human-requested digitization on demand for published finding aids.
- **Poland:**
  - *Poznan Project* (`poznan-project.psnc.pl`): 1800–1899 Posen marriages (`POST /getresults.php`; unpack `js/place_selector_data.js` for exact `parish_id` when county names repeat).
  - *PTG PomGenBaza* (`ptg.gda.pl`) and *BASIA* (`basia.famula.pl`): check parish dropdown coverage before recording a zero-hit miss.
  - *Genealogia w Archiwach* (`genealogiawarchiwach.pl`): Vaadin 7 SPA — close `.v-window-closebox`, use `Browse Teams (PRADZIAD)` + town FilterSelect (many Evangelical units have `date: no data`, hiding them from year filters). Check `westpreussen.de/pages/forschungshilfen/kirchenbuecher.php` first for surviving years.
- **Czech lands:**
  - *Zamrsk (`aron.vychodoceskearchivy.cz`)* is **by-hand only** (paused after AI-bot outage notice). Registers are typically German Kurrent with Czech notes (`gen ocr --hand script -m kurrent` on tight crops when human-downloaded). A marginal note *"Křestní list vydán <date>"* marks a baptismal certificate issue (emigration clue, not proof).
  - *Opava (`digi.archives.cz`)* is by-hand only (`Disallow: /` + CAPTCHA). *Třeboň* (`digi.ceskearchivy.cz`), *Plzeň* (`portafontium.eu`), *Prague* (`ebadatelna.soapraha.cz`), and *Brno* (`mza.cz/actapublica`) host digitized regional parish books.

---

## 5. UK, Ireland, Sweden & Benelux

- **Ireland 1901, 1911 & 1926 Census JSON APIs (free, no login):**
  - 1901/1911: `https://api-census.nationalarchives.ie/census/query` (`firstname`, `limit=500`, exact match). Household form PDFs referenced by API results are hosted on `nl-ams-1.linodeobjects.com` (`allow`, `skip_robots: true` because S3 returns 403 on `/robots.txt`).
  - 1926 (26 counties): `https://c26-api.nationalarchives.ie/api/census/query_c26a` (`first_name`).
  - To catch compound given names (`Mary Ann`, `John William`), query by surname + integer age window and filter in Python.
  - Note `civilrecords.irishgenealogy.ie` is CAPTCHA-gated (`by_hand_only`). Older `irishgenealogy.ie` endpoints also fail TLS with older Python LibreSSL.
- **United Kingdom:** *FreeBMD* (`freebmd.org.uk/cgi/search.pl`, check `>99%` completeness; supports Soundex; robots checked dynamically by `archive_fetch.py`). *UK Probate Search* (`probatesearch.service.gov.uk`, OR-matches first-name tokens — filter strictly).
- **Sweden (Riksarkivet IIIF):** `sok.riksarkivet.se` search is ALTCHA/CAPTCHA-gated and selected migration/later volumes require a free login, **but** public parish-book images load unauthenticated via IIIF manifests and canvases: `https://lbiiif.riksarkivet.se/arkis!<volume_id>` (manifest) and `https://lbiiif.riksarkivet.se/arkis!<volume_id>_<5-digit-img>/canvas`.
- **Netherlands / Belgium / France — Open Archives:**
  - Public JSON API v1.1 (`https://api.openarchieven.nl/1.1` / `api.openarch.nl`, max 4 req/s; always attribute the underlying source archive): `/records/search.json`, `/records/match.json`, `/records/show.json`.
  - Remote MCP server: `https://mcp.openarchieven.nl/` (Streamable HTTP exposing the same record search/match/show and historical-context tools).

---

## 6. Australia & New Zealand

- **Trove (`trove.nla.gov.au`):** Extract **all** `.zone` elements plus `document.body.innerText` (a single `.zone` reads only column 1). Never repeat `l-decade=` in one URL (earlier decades are dropped), and always pair `l-year=` with a single `l-decade=` (e.g. `l-decade=192&l-year=1920`). Post-~1954 in-copyright articles are indexed but hidden online (log citation as human-handoff lead). Watch cross-notice boundaries on dense Family Notices pages.
- **GenealogySA (`genealogysa.org.au/resources/online-database-search`):** Free tier gives counts and rows across 26 DBs; cross-reference Marriage Book/Page across both surnames. Births end **1928**; uses `year_from` + `accuracy` (not `year_to`) and rejects blank surnames.
- **Victoria BDM (`my.rio.bdm.vic.gov.au/efamily-history/-`):** Trailing `*` wildcard catches historical abbreviations (`William*`, `Elizabeth*`).
- **WA BDM (`wa.gov.au/.../online-index-search-tool`):** Angular Material SPA; parse `table.mat-table.pi-table` (not `table.pi-year-table`).
- **Ryerson Index (`ryersonindex.org/search.php`):** Short given names substring-match (`Ann` hits `Hannah`/`Joanne`) — use full names or filter strictly.
- **WWI AIF / NAA:** UNSW AIF Project (`aif.adfa.edu.au`) is structured and free; NAA RecordSearch offers public service files as PDF or web viewer.
