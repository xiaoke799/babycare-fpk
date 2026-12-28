# BabyCare (BabyCare-FPK) - Native Parenting App for fnOS

**Language / 语言**: [简体中文](README.md) | [English](README_EN.md)

## Introduction

BabyCare (育儿宝) is a native NAS parenting app for the fnOS platform (by fnOS / 飞牛), designed for families running a fnOS NAS. It is **local-first**: all parenting data — growth records, feeding logs, diaries, photos — stays entirely on your own NAS. Nothing is uploaded to third-party clouds, so your family's parenting data remains a truly private digital space.

> **Note**: This app is unrelated to the Chinese mobile app "育儿宝" (YuErBao) by Beibei Group. It is an independent open-source product running on fnOS NAS.

## Screenshots

![BabyCare · multi-baby management, feeding/sleep/diaper logging, medication reminders](docs/images/intro1.webp)

![BabyCare · WHO growth curves, development milestones, clinic summary](docs/images/intro2.webp)

![BabyCare · local-LLM AI Q&A, knowledge base and smart diary](docs/images/intro3.webp)

## Core Features

### 📊 Growth Records
- Height, weight and head-circumference tracking with WHO growth curves (percentiles)
- Automatic BMI calculation, growth-velocity tracking and record-correlation analysis
- Side-by-side photo management
- **Baby timeline**: browse every record by type and time range
- **Record calendar (home)**: one cell per day of the month, shade = that
  day's logging density; tap a day to jump to the timeline; hides itself
  for months with no records instead of drawing an empty grid
- Stage reports: sleep / feeding / diaper / growth analysis
- **Weekly / monthly report**: key metrics for the current period plus a
  comparison against the previous one
- Annual growth report (with an AI-generated summary)
- **Print / save the clinic summary as PDF** — recent temperature, medication,
  allergies and vaccines on one sheet to hand to the doctor
  Temperature entries come with a mini trend line (fever points solid,
  normal points hollow — readable in B&W print); no fever reference line is
  drawn since thresholds differ per measurement site — display only, no judging

### 🍼 Care Tracking
- Feeding logs (breast milk / formula / solids, with intake amount and nursing side)
- Sleep logs (sessions, quality, automatic statistics)
- Diaper change logs (wet / dirty / mixed)
- Pumping logs and tummy-time training records
- **Solid-food observation loop**: logging a new food automatically creates a
  "3-day watch" countdown; no reaction by the end of the window marks it safe,
  while any recorded reaction or a failed allergy test flags it as allergic.
  Recipes containing allergens show a red warning (status is derived live on
  read — no second source of truth to drift)

### 🏥 Health Records
- Checkup records, temperature monitoring, medication logs
- Vaccine management: schedule, manufacturer / batch / dose, reactions, antibody results
- **Printable vaccination record**: the one-pager nurseries ask for (completed
  doses sorted by actual date, with manufacturer and batch; upcoming plan
  attached) — printing it never mixes with the clinic summary
- Allergy tests, allergy history, fontanelle checks, teething records
- Lab indicators (name / value / reference range / abnormal flag)
- Vision and hearing screening results, including referral notes
- **Follow-up planning**: 12 routine + 6 preterm checkup slots with due
  reminders, automatically reconciled once a checkup is logged
- **Reminders**: feeding / diaper / medication / vaccine / checkup and custom health reminders
  (WeChat · DingTalk · Feishu · Bark · PushPlus, with do-not-disturb hours)
  ⚠️ Medication and checkup reminders are driven by the reminder configuration; the
  `next_dose_time` column on `medication_records` is a legacy field and is not scheduled

### 🎯 Development Assessment
- Developmental milestone tracking (with a "first time" flag)
- Milestone details (code / expected month age / status)
- **ASQ result entry** (five domain scores plus conclusion)
  ⚠️ The app ships **no ASQ items and no scoring algorithm** — the ASQ questionnaire
  must be purchased from its publisher. Record the scores and conclusion here
  (normal / monitor / refer); no automatic scoring is performed.
- Developmental leap tracking (1–10)

### ✍️ Parenting Diary
- Capture your baby's growth moments, with simple Markdown formatting and inline photos
- Upload comparison photos (photos can be embedded in the diary text)
- Body text written by the parent; AI only describes photos and answers
  questions — it does not write journals for you
- **On this day**: what happened on the same day in previous years
- **Global search** across diaries, feeding logs, health records and more

### 🤖 AI-Assisted Parenting
- Smart summaries of growth records
- Parenting suggestions
- Photo content description
- Q&A
- **In-chat quick logging**: talk to the Xiaomeng bubble and it records —
  say "just had 120ml of formula" and the AI detects the record type,
  extracts the fields and shows a confirmation card; nothing is saved
  until you tap "Save". Authorization toggle in Settings → AI LLM (on by default)

### 📚 Parenting Knowledge Base
- Built-in articles on feeding, sleep, development, health and care
- Solid-food recipe recommendations (difficulty / nutrition / tips)
- Parent-child activity library (indoor/outdoor, seasonal), with favorites and completion log
- **This month at a glance**: age-tailored highlights (development · vaccines ·
  play · first foods · common questions · home safety · warning signs · first
  aid) — advisory only, never a diagnosis, and never any medication dosage

### ⏱️ Tools
- Feeding timer, sleep timer (can auto-create records on stop)
- **12/24-hour time format**: switch under "Settings → General → Time format".
  Time entry uses an in-app control independent of the device's system clock format —
  setting a tablet to 12-hour mode will not bring back an AM/PM picker
- Soothing sounds (synthesised locally, no external audio files) plus
  **12 bundled lullabies & kids' tunes** (sleep / nursery rhymes / play / classical,
  CC0 1.0 public-domain recordings shipped locally with zero network requests;
  sources and SHA-256 hashes in `app/frontend/audio/CREDITS.md`)
- **Family members & recorder**: tag who logged each record
- **Family member access mode**: switch other fnOS member accounts to
  "read-only" (view only — no accidental edits or deletions); defaults to
  fully writable so upgrades change nothing; integration / webhook
  permissions are unaffected (Settings → Family member access)
- **Daily milk target**: estimated from age and weight, or customised to a
  doctor's plan (30-3000 ml), with progress at a glance
- **Custom countdowns**: pin "days remaining" (follow-ups, due dates, ...)
  on the dashboard
- Diaper price comparison and expense tracking
- Data export: per-baby JSON, full JSON, vaccine CSV
- ZIP backup / restore including photo albums, export to / restore from fnOS shared folders
  ⚠ every backup in the list carries a **health badge** (ok / legacy / broken)
  and restores run a pre-flight check (manifest counts + content hash + zip
  CRC) — a broken backup is visible in the list, not only at restore time
  ⚠️ "Restore" consumes backup archives produced by this app; there is **no generic import**
- Delete safety code: required before deleting a baby or restoring a backup
- Integration API token (used by external integrations such as Home Assistant)
- **Inbound webhook**: a "one call, one entry" channel for bedside buttons,
  voice assistants and automation scripts (feeding / diaper / sleep /
  temperature / growth / medication / care — seven event types). Uses its own
  token that can be revoked independently of the integration token, with a
  field whitelist, numeric clamping, rate limiting and a call audit log
- **Outbound event webhook**: every newly created record is POSTed as JSON to
  a user-configured URL (signed with an HMAC `X-BabyCare-Signature` header so
  receivers can verify the source) — n8n / custom automations get a realtime
  feed instead of polling. Failed deliveries retry with backoff (1 min to 24 h,
  6 attempts); recent delivery status is shown in Settings. Off by default —
  enabling it means record data will be sent to the address you configure

### 🏠 Smart Home
- Built-in Home Assistant integration (`ha-integration/`): sensors, services, timer switches
- One baby = one device; entities are grouped under the matching baby device
- **Quick-record buttons**: "log breastfeeding" / "log diaper change" — one tap
  writes a record (great for dashboard cards, NFC stickers, voice assistants)
- **Today's diaper count** sensor
- **Last feeding / sleep / diaper entities are true timestamps**: the backend
  now returns timezone-aware ISO8601 (`*_iso`), so HA shows relative times
  ("3 minutes ago") and templates can compare them directly; older backends
  fall back to plain strings, entity IDs unchanged
- When the token expires, HA re-authenticates in place — no need to remove and re-add
  the integration (entity IDs stay stable)
- The integration token can read data and write records only; it cannot change settings,
  delete a baby or touch backups
- Token auth; data still stays on your local NAS

## AI Features

BabyCare can integrate LLM capabilities in two modes:

### 1. Online API Mode
Calls external online LLM services (e.g. DeepSeek, Kimi, OpenAI).

⚠️ **Privacy notice**: when a third-party online API is selected, data such as baby photos, diaries and feeding logs is transmitted to that provider's servers and leaves your NAS. Use with care for highly sensitive information.

### 2. Locally Deployed LLM Mode (recommended, privacy-first)
The model runs on the NAS hardware itself; all AI inference stays local. Baby data never leaves your device, fully preserving the local privacy advantage.

See the [Privacy Policy](PRIVACY.md) and [User Agreement](USER_AGREEMENT.md) for details.

## Tech Stack

- **Backend**: Python Flask + Gunicorn + SQLite
- **Frontend**: vanilla HTML/CSS/JavaScript (responsive design)
- **Access**: fnOS gateway (Unix Socket)
- **Storage**: SQLite database + fnOS data directory
- **AI**: OpenAI-compatible APIs and local Ollama

## Project Structure

```
babycare-fpk/
├── manifest              # App package descriptor
├── NOTICE                # Third-party components & data attribution
├── README.md             # Project intro (Chinese)
├── USER_AGREEMENT.md     # User agreement
├── PRIVACY.md            # Privacy policy
├── LICENSE               # Apache-2.0
├── cmd/                  # Lifecycle scripts (main/install/upgrade/uninstall/config)
├── config/               # Runtime permissions & resources (shared folders / API scope)
├── wizard/               # Install/uninstall wizard
├── ha-integration/       # Home Assistant custom integration
├── app/
│   ├── backend/          # Python backend
│   │   ├── server.py     # Flask entry point
│   │   ├── ai_engine.py  # AI engine (local rule engine + LLM integration)
│   │   ├── growth_utils.py / who_data.py   # WHO growth standards math & data
│   │   ├── blueprints/   # Route modules
│   │   └── vendor/       # Offline dependencies (Flask & co., see NOTICE)
│   ├── frontend/         # Frontend pages (vanilla HTML/CSS/JS, responsive)
│   ├── ui/               # fnOS desktop entry
│   └── data/             # Data directory (generated at runtime)
├── ICON.PNG              # App icon
└── ICON_256.PNG          # App icon (256x256)
```

## Local Development

```bash
cd app/backend
pip install -r requirements.txt
python3 server.py    # default http://localhost:8090, override with BABYCARE_PORT
```

Local development mode disables passwordless login by default: set the environment
variable `BABYCARE_DEV_AUTH=1`, then log in via `POST /api/auth/login`. On fnOS
production the gateway handles authentication, so this switch is not needed.

## Packaging

Release artefacts **must be built and signed on Linux with `fnpack`** (a package
built on Windows has wrong `cmd/*` exec bits and fails to install on fnOS with
error 10237; it is only good for structural self-check, **never** as a release):

```bash
# content self-check (run before packing; a packed dir will fail, expected)
python app/backend/verify_fpk_contents.py
```

Name the built artefact `babycare-fpk.fpk` and keep an identical copy carrying the
version in its file name: `babycare-fpk-<version>.fpk` (e.g. `babycare-fpk-0.0.9.fpk`).

## License

This project is licensed under the [Apache License 2.0](LICENSE). Copyright 2026 xiaoke799.

## Privacy Policy

See the [Privacy Policy](PRIVACY.md). All data is stored on your own NAS **by
default**; when you enable online AI features, data in the scope described in
the policy is sent to the third-party provider you choose.

## User Agreement

See the [User Agreement](USER_AGREEMENT.md).

## Data Compliance

- WHO growth reference data: [WHO Child Growth Standards](https://www.who.int/tools/child-growth-standards)
- Health encyclopedia content is for reference only and does not constitute medical advice
- When using online AI features, comply with the terms of the corresponding AI provider

## Versioning

Version numbers follow the `manifest` file and git tags; git commits and package
versions are independent — several development milestones may be merged into a
single release version.

- v0.0.1 (2026-09-13) - First open-source release (git tag v0.0.1)
- v0.0.2 (2026-10-03) - Content compliance and write-path hardening.
  Removed all concrete medication dosages and medical advice from the
  knowledge base, added the "This month at a glance" page, and fixed the
  silently dead reminder scheduler, silently aborted DB migrations, a
  webhook rate-limit bypass via forged X-Forwarded-For, indicator
  ownership loss on health-record edits, plus unified time formats and
  legacy data cleanup across all record write paths
- v0.0.3 (2026-10-16) - Feature completeness and release hygiene. Added
  the AI writer page (11 scenarios), daily milk target (estimated +
  doctor-customised), follow-up planning (12 routine + 6 preterm slots)
  with post-checkup reconciliation, custom countdowns, a next-follow-up
  dashboard chip, and Home Assistant quick-record buttons plus a
  today-diaper-count sensor. Fixed report charts staying empty due to
  field-name mismatches and fabricated "healthy rhythm" conclusions with
  no data. API failures are now visible in the UI. Global typography
  polish and unified card layout. Documentation and version numbers
  brought back in sync
- v0.0.4 (2026-10-17) - In-chat quick logging via the Xiaomeng bubble.
  Speak directly in the floating chat to log: the AI detects one of 11
  record types (feeding / sleep / diaper / growth / temperature /
  medication / vaccine / pumping / milestone / teething / allergy test),
  extracts the fields and pops a "Record this?" card showing the parsed
  result with yes/no; nothing is written unless you tap "Save". New
  authorization toggle in Settings → AI LLM (on by default); unauthorized
  requests are rejected with HTTP 403
- v0.0.5 (2026-10-17) - UI and information-architecture pass (cumulative
  since v0.0.4). **UI**: the home page is built from rows (greeting → search &
  date → 5 quick-log buttons → "on this day" → today's summary beside the milk
  target → body measurements beside upcoming reminders → recent records),
  fixing three structural bugs: desktop quick buttons were too narrow and
  wrapped "Feeding" onto two lines, the two-column layout left ~150px of dead
  space at the bottom left, and on mobile the search bar jumped above the
  greeting. On desktop the app column is now a centred panel floating on a
  canvas — it keeps visible side margins even when the window is not maximised —
  and the record / growth / knowledge / system grids use three columns instead
  of two 500px ones where each group's 1~3 icons hugged the left edge and left
  a hole in the middle and on the right. Summary cards lose three colour bars
  that carried no meaning, and block spacing is now a single step. The install
  wizard's agreement step now puts the "I accept the terms" checkbox above the
  terms text so it is always visible, with the full text scrollable underneath
  (and still available in Settings → Privacy & Terms) — the fnOS wizard drops
  container border/scroll styles, so a checkbox below the long text was pushed
  below the fold and "Next" silently did nothing. The About page version now comes only from the backend
  instead of being hard-coded.
  **Information architecture**: the health follow-up plan moved out of the
  clinic summary into Health Record → Follow-up (right after Checkups), and the
  custom countdown moved out of the summary into its own page under a new
  "Tools" group in the Record tab (soothing sounds moved there from System as
  well) — the clinic summary is a retrospective report for the doctor, while
  follow-ups and countdowns are the parent's own future schedule and private
  events. Print output now whitelists only the summary body.
  **Logging entry**: removed the standalone AI writer page and the "Smart" nav
  group (one-sentence logging is now handled by the in-chat confirmation card;
  diary drafting, weekly summaries and milestone suggestions went with the
  page, backend AI endpoints are kept for future use). The AI tool-calling path
  no longer writes records directly: previously the model could silently log a
  sentence without confirmation and duplicate the confirmation card, now all
  new records go through detect → yes/no card → tap "Save", with no bypass.
  Queries and analysis are unaffected. Also fixed countdown ordering: it was
  sorted by date ascending only, so already-past events sat at the very top;
  past ones now sink to the bottom
- v0.0.6 (2026-12-17) - Record semantics, AI reliability and compliance texts
  (cumulative since v0.0.5). **Record semantics**: milk volume counts only
  bottle feeds with a logged ml amount (nursing is excluded rather than
  mistaking minutes for millilitres), and the daily milk target uses the same
  rule as the weekly report; sleep is attributed by wake day, so an overnight
  stretch counts entirely toward the day the baby woke; fever is judged per
  measurement site (axillary 37.5 / oral 37.8 / ear 38.0 / rectal 38.0) instead
  of one flat threshold. **Better assistant**: Xiaomeng can now edit and delete
  reminders and records, distinguishes "invalid API key" from "wrong model name"
  (still including the HTTP status code for self-diagnosis), and the connection
  test hits the same endpoint as real chat, ending "test passes but chat fails".
  **New**: care events (bath / massage / play / swimming / outdoor / water /
  supplements, with type and amount), lab indicators and vision/hearing
  screening, health follow-up plans and reminders, early-education check-ins,
  daily milk target. **Fixes**: reminders not firing, wrong milk volume in the
  weekly report, misaligned fields in the doctor visit summary, stale dosage left
  behind when a care record changes type. **Compliance**: user agreement and
  privacy policy bumped to 1.2 (AI capability list, IP and commercial-use
  boundary, fever thresholds, data inventory and AI egress scope, children's
  data clauses rewritten to match the implementation), so consent is requested
  again.
- v0.0.7 (2026-12-17) - Time prefill and AI model catalogue fixes.
  **Blank time fields**: editing a sleep / pumping / medication record sent the
  stored space-separated timestamp (`YYYY-MM-DD HH:MM:SS`) straight into
  `datetime-local`; strict browsers (iOS Safari, older WeChat WebView kernels)
  clear such values, leaving start and end time empty. Times are now normalised
  to the standard `T` form with a fallback. The sleep timer's start time keeps
  seconds, so short sessions no longer overstate (or zero) their duration.
  **AI model catalogue**: the built-in Doubao (Volcengine Ark) list is updated
  to current models (default `doubao-seed-2-2-turbo-261215`, with
  doubao-seed-2-1-pro / lite / turbo, coze, deepseek, glm, kimi and other Ark
  models), vision models updated too — fixes "connection OK but model catalogue
  may be outdated". A successful test now fills the vendor's available chat
  models into the model dropdown automatically (no extra "Fetch from vendor"
  click); image / video / 3D / embedding models are filtered out, and remembered
  catalogues merge per provider instead of overwriting each other.
- v0.0.13 (2026-12-21) - Sleep pipeline fixes and polish (no DB schema change).
  **Reversed sleep times**: an end time earlier than the start on the same day (e.g. 18:50 → 18:45)
  is no longer treated as an overnight session worth 23 h 55 min; frontend and backend reject it with
  “end time must be later than start time; for overnight sleep pick tomorrow as the end date”.
  AI create / update, timer-generated records, batch import and legacy repair follow the same rule.
  **Quick “night sleep” & prediction card**: the quick button now records an ongoing sleep (add the end
  time on waking to compute the duration); “next sleep prediction” got its own card so it no longer
  overwrites the sleep analysis; editing a sleep record preserves second-level start / end times.
  **Statistics**: all sleep stats use the wake-day convention in a half-open window that excludes
  future-dated records; weekly / monthly averages divide by days that actually have records;
  ongoing records (NULL duration) are excluded from `days_with_record` and totals.
  **Infants 0–3 months**: aligned with AASM 2016 (no recommended duration under 4 months); sleep
  analysis, growth page, AI insights and Q&A no longer judge “too little / normal / consult” and
  instead show what to watch; the frontend uses calendar month age. Static asset version is `?v=0.0.13`.
- v0.0.16 (2026-12-27) - Statistics & report overhaul (no DB schema change).
  **Silently truncated reports**: the sleep / feeding / diaper report tabs computed everything in the browser from list
  endpoints whose default `limit` is 100 (max 500). A 30-day window at 8–12 feeds a day means 240–360 rows, so reports
  only counted the latest 100 — counts, milk volume, daily averages and the chart were all too low, with no visible sign.
  They now use server-side aggregation (`/feeding/report`, `/sleep/report`; `/diaper/report` gained `start`/`end`),
  one `GROUP BY` over the whole window, so row count no longer changes the result.
  **Feeding semantics fixed**: solids were filtered by `'solids'` while the backend enum is `solid` (always 0);
  only `bottle` was counted, dropping bottle-breast and mixed feeds; “total amount” added grams of solids into millilitres.
  Milk now uses the whitelist (breast / bottle / bottle_breast / mixed), solids are reported in grams, plus breast-feeding
  count/duration, per-subtype bottle counts, and average ml per milk feed.
  **Daily average & period comparison**: the denominator is now “days with records” (5 days of logging is no longer
  averaged over 30), and both milk and sleep are compared with the immediately preceding equal-length window;
  when the previous window is empty the UI says so instead of reporting 0%.
  **Sleep & diaper**: sleep adds daily average, night / nap split, longest / shortest, with ≤0 durations counted separately
  and excluded from totals; diaper uses the backend report (no more hardcoded `/30`), stool texture / amount / colour in
  Chinese; the report page now shows the exact “统计区间” range.
  **Gates**: new `verify_report_stats.py` (49 checks, including the “list returns only 100 rows” negative control) and
  class rule C17, 113 gates in total; also fixed the tummy-time gate’s hardcoded date, which went red from day 8 onwards.
- v0.0.15 (2026-12-26) - Release of the fix for “all 12 baby-music tracks fail to play” on a real device (no DB schema change).
  **Root cause** (see v0.0.14 item 13): the audio URL was built from a relative path, `new Audio('audio/' + name)`,
  and the fnOS entry `/app/babycare-fpk` has no trailing slash, so it resolved to `/app/audio/x.mp3` —
  no app prefix and outside the `/audio/` login whitelist, hence 401 on all 12 tracks.
  **Fix**: it is now `(window.GATEWAY_PREFIX || '') + '/audio/' + name`, the same convention as css / js in index.html.
  **Why a version bump**: the bad URL only exists in the old app.js; a cached copy keeps failing even after the
  backend files change, so static assets move to `?v=0.0.15` and this release installs through an App Center upgrade
  (same-version overwrite is rejected by App Center).
  **Pre-release device test**: the packaged code was unpacked onto the running NAS and served as a separate instance
  (own port and data directory, leaving the installed instance and user data untouched); a real browser clicked all
  12 cards through both entry points (with and without trailing slash) and every track reached “playing” (24/24),
  with all audio requests returning 206 `audio/mpeg`. Covered by the `verify_sounds_page.py` gate
  and rule C16 (no relative URLs for static assets).
- v0.0.14 (2026-12-25) - Auto-backup failure fixed and hardened (no DB schema change).
  **Scheduled and manual auto-backup produced no files**: reproduced on a real device — both paths failed with
  “Working outside of application context” because the background thread had no Flask app context.
  The thread now pushes an app context before collecting data, and writes backups into the same directory
  the backup list / download / restore / overview read from (the fnOS shared `backups` folder, visible in the file manager)
  instead of a private folder the list could never see.
  **Visible status, real error messages**: last success time, last success / failure message and next run time
  are persisted in `app_settings`, so they survive restarts and do not re-trigger backups early; the settings page
  shows the failure reason, and failures back off for 10 minutes instead of retrying every 60 seconds.
  **Safer writes and rotation**: backups are written to a temp file and atomically renamed (no half-written zip on failure);
  retention rotation now covers both manual and auto `.zip` archives, each in its own queue; same-second triggers no longer
  overwrite each other and concurrent triggers return 409. Clicking “Back up now” refreshes the status and the backup list.
  Static asset version is `?v=0.0.14`.
- v0.0.12 (2026-12-20) - Timer digit jitter fix + block accidental dismissal while timing.
  **Ticking timers no longer shake the digits or layout**: sleep, tummy-time, pumping (single /
  simultaneous / separate sides), feeding side timers, the top timer bar, cooking steps and the
  white-noise countdown used to write plain text such as `00:00:01` and rely only on
  `font-variant-numeric: tabular-nums`. On devices or fallback fonts where tnum is unavailable
  or digits are proportional, each second changed the text width and made centered digits and
  nearby layout jitter. Every digit now renders inside a fixed-width `.tm-d` cell (textContent
  stays unchanged) and all timer displays also set `tabular-nums` + `tnum`; `0–9` changes never
  alter width or position.
  **Prevent losing unsaved timers**: while feeding side timers, pumping timers (single / simultaneous / separate)
  or the cooking-step timer are running, tapping the blank modal backdrop, the X button or Cancel no longer
  closes the record modal; a toast asks the user to stop and save the timer first. Once the timer is stopped,
  backdrop dismissal works as before, and non-timer forms are unaffected.
  **Narrow-screen side-timer layout**: on screens ≤520 px the feeding timer boxes use a two-row layout
  (label + button / time on its own row) so `00:00` never wraps or overflows at 320–390 px.
  Static asset version is now `?v=0.0.12`.
- v0.0.11 (2026-12-19) - Tablet and Web minimum-window layout polish.
  **Tablet enlarged-layout detection**: some large tablets in landscape have a
  ~1280×800 CSS viewport, which used to fall back to the desktop sidebar and 6-column
  cards. A pre-paint script now marks tablets via `data-device="tablet"` when the primary
  pointer is coarse and the screen short edge is ≥600 px, or the UA is a tablet (iPad /
  Android·HarmonyOS tablet without Mobile / Tablet); 768–1599 px then use the enlarged
  layout — icon rail, 3-column quick entries, 2×2 overview, single-column dashboard and
  the full care subtitle.
  **Web minimum window uses tablet layout**: the desktop breakpoint moved from 1100 px to
  1280 px, so fnOS Web's default minimum window (iframe ~1100×596) and 768–1279 px narrow
  windows use the enlarged tablet layout, while ≥1280 px mouse desktops keep the full
  sidebar, 6-column quick entries and two-column dashboard. Static asset version is now
  `?v=0.0.11`.
- v0.0.10 (2026-12-19) - Multi-round audit and device regression.
  **Activity modals fixed**: "Complete activity", "View logs", activity stats, favourites,
  parent guide and the diaper report modal were created dynamically with `.modal-overlay`
  and appended to body without `.show`; since the overlay defaults to `display:none`,
  clicking those buttons appeared to do nothing. They now go through `mountModal()`
  (dedupe by id, adds `.show`, closes on backdrop click), pinned by the new
  `verify_modal_visibility` gate; static asset version is now `?v=0.0.10.4`.
  **Web minimum window uses tablet layout**: fnOS Web app windows open at about 1100 px,
  which previously sat exactly on the 1100 px desktop breakpoint and still showed the full
  sidebar with 6 small quick cards. The desktop breakpoint is now 1280 px: 768–1279 px
  (including 1024 / 1100 / 1200 narrow desktop windows and portrait tablets) use the
  enlarged tablet layout — icon rail, 3-column quick entries, 2×2 overview and a single-column
  dashboard with the full "洗澡 / 抚触 / 户外" subtitle — while mouse desktops at ≥1280 px
  keep the full sidebar, 6-column quick entries and two-column dashboard.
  **Tablet enlarged layout fixed (large tablets)**: device
  detection previously relied only on viewport width, so some large tablets in landscape
  (~1280 CSS px, ≥1100) fell into the desktop layout with the full sidebar and 6-column
  cards. A pre-paint script now marks tablets via `data-device="tablet"` when the primary
  pointer is coarse or the UA is a tablet, applying the enlarged tablet layout (icon rail,
  3-column quick entries, 2×2 overview, single-column dashboard) from 768–1599 px, with
  the full "洗澡 / 抚触 / 户外" care subtitle; mouse desktops (≥1100 px) and phones
  (<768 px) keep their existing layouts.
  **Care entry shows bath hint**: the mobile home quick button used to hide the subtitle,
  leaving only "照护" and making the bath entry look missing; phones and tablets now show
  "洗澡 / 抚触 / 户外" (a compact "洗澡 · 抚触" at 901–1439 px), which also fixes the
  truncated subtitle at 1280/1366 px.
  **About-page version on real devices fixed**: fnOS App Center stores the manifest
  at `/var/apps/<app>/manifest` with padded `version = x.y.z`; the old loader only
  searched upward from the code directory and matched `version=` literally, so
  `/api/storage/app-info` returned an empty version and About showed "版本 —".
  It now handles the App Center layout, target symlink and padded separator, pinned
  by the new `verify_manifest_version` gate.
  **Stale colour tokens fixed**: the solids cooking mode step card, progress track
  and step number referenced retired variables (`--bg-card` / `--border` / `--primary`),
  losing their background and border; the same broken variables on the auto-backup
  select, photos empty state, AI inline code border and custom-model hint are now
  mapped to the current theme tokens.
  **Accessibility & cleanup**: the sidebar section collapse chevron now keeps
  `aria-expanded` in sync, and unused activity-category icon references were removed;
  all 110 backend gates plus desktop / tablet / mobile / multi-width / dark-mode
  device regressions pass.
- v0.0.9 (2026-12-18) - Full UI redesign.
  **Unified visuals**: new colour, card, radius, shadow and icon system across all
  37 pages — dashboard, overview, growth, knowledge, records, timeline, reports and
  settings; dark mode added, with chart grids, ticks and data points taking their
  colours from the active theme.
  **Layout**: settings now uses a left nav + right form; mobile fixes for the pill
  nav, tooth chart, photos page, AI composer and countdown delete button;
  knowledge cards show excerpt, reading time and date again; record lists group
  by day without the large empty gap.
  **400 on save fixed**: the shared request helper now serialises JSON bodies, so
  countdowns, the milk goal reset, ASQ next-screening date and the preterm toggle
  save correctly.
  **Detail fixes**: growth chart labels the latest point again (it used to label
  the earliest); month-guide warning text is red again; the routine chart renders
  at container width instead of being stretched blurry.
- v0.0.8 (2026-12-17) - Timers keep running with the screen off.
  **Screen-off timers no longer stall**: when the phone locks or the app goes to
  the background the WebView pauses timers, so the breastfeeding side timers,
  pumping timers (single / simultaneous / independent sides), tummy-time timer
  and cooking-mode timer used to stop counting and came back short. All of them
  now compute elapsed time from wall-clock anchors and refresh immediately when
  the screen wakes or the page regains focus; the sleep timer and sound
  sleep-timer countdown are calibrated the same way (paused time is not
  counted). Switching steps in cooking mode no longer resets the timer display
  or button state.
  **Care record save 404**: saving a care record ("记一次照护") put the gateway
  prefix into the request URL while the shared request helper prepends it
  again, so on a real device behind the fnOS gateway every save returned
  "页面不存在(404)". The call now passes a relative path and both creating and
  editing care records work again.
  **Site-wide API audit**: all 300+ frontend API calls were audited; the vaccine
  "Export CSV" button bypassed the shared request helper and missed the gateway
  prefix, causing a 404, and is now fixed. A new automated gate verifies that
  every API call targets an existing route with a matching HTTP method and
  prepends the gateway prefix exactly once.
