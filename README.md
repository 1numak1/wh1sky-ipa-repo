# wh1sky's IPA Repo

A GitHub-hosted, LiveContainer-ready IPA source in the same AltStore JSON shape as
YTLitePlus-style repositories (`apps.json` + per-app icons + `apps/*/meta.json`).

**IPAs are not stored in this repository.** The repo holds only JSON metadata, icons and
GitHub Actions workflows. IPA files live on external hosts (Catbox, Pixeldrain, IPFS, your own
server, …); a workflow downloads them to a temporary runner, verifies them, and commits only the
updated metadata + `apps.json`.

- **Source JSON:** [`apps.json`](apps.json)
- **Apps:** 5 patched, unsigned iOS builds (867.7 MB total)
- **Workflows:** auto-build `apps.json`, publish a version from an external URL, weekly link check
- **Secrets required:** none — workflows use the built-in `GITHUB_TOKEN`
- **UI:** none

---

## How it works

```text
IPA uploaded elsewhere (Catbox / Pixeldrain / IPFS / your server)
        │  direct URL
        ▼
Actions → "Publish app from external URL"
        │  downloads to a temp folder (never committed)
        │  verifies ZIP + Info.plist + bundle/version/build + size + SHA-256
        ▼
apps/<slug>/meta.json  +  apps/<slug>/icon.png  +  apps.json   (committed)
```

LiveContainer then reads `apps.json` from GitHub and downloads each IPA from its external URL.

---

## First-time setup

1. Push this folder to a GitHub repository with `main` as the default branch.
2. Enable write access for the built-in token: **Settings → Actions → General → Workflow
   permissions → Read and write permissions**.
3. Upload the five IPAs to your external host(s) and copy each **direct** download URL.
   > They must be direct file links (no login/cookies, no HTML landing pages). Catbox's limit is
   > 200 MB, so Duolingo (207.9 MB) and TeraBox (268.9 MB) need Pixeldrain, IPFS, or your own host.
4. For each app, open **Actions → Publish app from external URL → Run workflow**:
   - `slug`: one of the slugs in the table below
   - `url`: the direct external IPA URL
   - leave the new-app fields blank
5. Add this source in **LiveContainer → Sources → +**:

   ```text
   https://raw.githubusercontent.com/<owner>/<repo>/main/apps.json
   ```

   or open the deep link in Safari:

   ```text
   livecontainer://source?url=https%3A%2F%2Fraw.githubusercontent.com%2F<owner>%2F<repo>%2Fmain%2Fapps.json
   ```

Until step 4 is done, each app has a placeholder URL (`https://example.invalid/...`) and
`validate` prints a warning for it. `python3 scripts/repo.py validate --require-urls` turns those
warnings into errors once you want to enforce that every link is set.

### The five apps and their slugs

| Slug | App | Version | Build | Min iOS | Size | Scope / limits |
|---|---|---|---|---|---|---|
| `duolingo` | Duolingo: Language & Chess | 7.152.1 | 7.152.1.1 | 18.0 | 207.9 MB | Local Plus/Max getters + ad flags; hearts and Max AI stay server-side |
| `imo` | imo – International Calls & Chat | 2026.12.2 | 2026.12.0204 | 15.0 | 136.6 MB | Premium UI flag + ad suppression; cloud quotas stay server-side |
| `terabox` | TeraBox: 1TB Cloud & AI Space | 4.31.1 | 4.31.1.1 | 15.0 | 268.9 MB | Premium Plus flags + privilege gates; storage/transfer limits stay server-side |
| `notboring-camera` | (Not Boring) Camera | 1.66 | 3 | 18.2 | 162.3 MB | Super + Lifetime membership state pinned locally |
| `vpn-super` | VPN Super Unlimited Proxy | 2.66.1 | 1223081213 | 16.0 | 92.1 MB | **Experimental on LiveContainer:** VPN/notification extensions cannot run |

All five are **unsigned** patch builds; LiveContainer re-signs them with your imported
certificate (or skips signing when JIT is available). None was dynamically tested on a device.

---

## GitHub Actions workflows

### `build.yml` — rebuild `apps.json`

Triggers on pushes to `main` that touch `repo.json`, `apps/**`, `scripts/repo.py`, or the
workflow itself, plus manual runs.

- materializes optional `*.b64` seed assets (used once to seed the PNG icons as text, then removed)
- runs `python3 scripts/repo.py build`
- runs `python3 scripts/repo.py validate`
- commits `apps.json` / icons / header if they changed

So you can edit `repo.json` or any `apps/<slug>/meta.json` directly in the GitHub web UI and
the source JSON is regenerated for you.

### `publish-app.yml` — publish a version from an external URL

Manual run (`workflow_dispatch`). Inputs:

| Input | Required | Purpose |
|---|---|---|
| `slug` | yes | `duolingo`, `imo`, `terabox`, `notboring-camera`, `vpn-super`, or a new lowercase slug |
| `url` | yes | Direct external URL of the `.ipa` |
| `release_notes` | no | `localizedDescription` for this version |
| `date` | no | Version date `YYYY-MM-DD`; defaults to today, or the existing date when re-publishing the same build |
| `expected_sha256` | no | Abort if the downloaded IPA's SHA-256 does not match |
| `name`, `developer`, `subtitle`, `description`, `category`, `tint` | no | New-app metadata (or optional overrides for an existing app) |

What the job does:

1. Runs `repo.py add-url <url> --slug <slug>`:
   downloads the IPA into a temporary directory, reads `Payload/*.app/Info.plist`, checks it is a
   valid IPA, extracts the bundle ID / version / build / minimum iOS / privacy keys, computes
   byte size + SHA-256, extracts the icon if the app has none yet, and inserts the version at the
   top of `versions[]` (old versions are kept for rollback).
2. Runs `repo.py build` and `repo.py validate`.
3. Commits **only** `apps.json`, `apps/<slug>/meta.json`, `apps/<slug>/icon.png` (and `repo.json`
   if a new app was appended to `featuredApps`). The job refuses to commit anything ending in
   `.ipa`; the downloaded IPA is deleted with the temp directory.

Publishing the same version + build again with a new URL (for example, replacing the initial
placeholder) updates that version in place and keeps its original date and release notes unless
you pass new ones. A different version/build is added as a new entry.

### `check-links.yml` — weekly reachability check

Runs every Monday and on manual dispatch:

```bash
python3 scripts/repo.py check-urls
```

It sends `HEAD` to each external URL and falls back to a `Range: bytes=0-1023` GET for hosts
that reject `HEAD`. Placeholder URLs are skipped with a warning. A `Content-Length` mismatch
with the recorded metadata size is reported as a warning. The job fails if any real link is
unreachable.

`build.yml` and `publish-app.yml` share the `apps-json` concurrency group, so their commits do
not overlap. Pushes made with `GITHUB_TOKEN` do not trigger new workflow runs, so there is no
loop.

---

## `apps.json` format

Same shape as YTLitePlus-style sources: top-level metadata, `apps[]` and `news[]`; each app
carries both legacy single-version fields (`version`, `versionDate`, `versionDescription`,
`downloadURL`, `size`) and a `versions[]` array, plus `appPermissions`, `screenshotURLs`,
`iconURL`, `tintColor`, `category`, etc.

```json
{
  "name": "wh1sky's IPA Repo",
  "identifier": "com.wh1sky.iparepo",
  "subtitle": "Cracked iOS apps, packaged for LiveContainer.",
  "description": "…",
  "tintColor": "38bdf8",
  "iconURL": "assets/source-icon.png",
  "headerURL": "assets/header.jpg",
  "apps": [
    {
      "beta": false,
      "name": "Duolingo: Language & Chess",
      "bundleIdentifier": "com.duolingo.DuolingoMobile",
      "developerName": "Duolingo",
      "subtitle": "Language lessons with client-side Plus/Max flags unlocked",
      "version": "7.152.1",
      "versionDate": "2026-12-26",
      "versionDescription": "Initial upload — …",
      "downloadURL": "https://your-host.example/Duolingo-7.152.1.ipa",
      "localizedDescription": "…",
      "iconURL": "apps/duolingo/icon.png",
      "tintColor": "58cc02",
      "category": "lifestyle",
      "size": 207864955,
      "screenshotURLs": [],
      "appPermissions": { "entitlements": ["…"], "privacy": { "…": "…" } },
      "versions": [
        {
          "version": "7.152.1",
          "buildVersion": "7.152.1.1",
          "buildNumber": "7.152.1.1",
          "date": "2026-12-26",
          "minOSVersion": "18.0",
          "localizedDescription": "Initial upload — …",
          "downloadURL": "https://your-host.example/Duolingo-7.152.1.ipa",
          "size": 207864955
        }
      ]
    }
  ],
  "news": []
}
```

LiveContainer-specific notes:

- **`buildNumber` is included alongside `buildVersion`.** LiveContainer's decoder maps its
  `buildVersion` property from the JSON key `buildNumber`; AltStore uses `buildVersion`.
- **`downloadURL` is always absolute** because the IPA lives on an external host. Old versions
  keep their old URLs when a new version is published.
- **Icons and header are relative paths** (`apps/…`, `assets/…`). LiveContainer resolves them
  against the `apps.json` URL, i.e. to raw GitHub content. If a client requires absolute icon
  URLs, run `repo.py build --base-url https://raw.githubusercontent.com/<owner>/<repo>/main/`
  (and pass the same `--base-url` to `validate`).
- **`appPermissions`**: existing apps keep their entitlements (extracted from the original
  decrypted bundle) and refresh privacy keys from the new IPA's `Info.plist`. New apps added
  through `publish-app.yml` get the privacy keys and an empty `entitlements` list; edit
  `apps/<slug>/meta.json` if you want to add entitlement names.

---

## Repository layout

```text
.
├── .github/workflows/
│   ├── build.yml              rebuild + validate + commit apps.json
│   ├── publish-app.yml        download an external IPA, verify, update metadata, commit
│   └── check-links.yml        weekly external-link check
├── apps.json                  generated source JSON (do not hand-edit)
├── repo.json                  source name, colours, featured order, news
├── apps/<slug>/meta.json      app metadata + versions[] (source of truth)
├── apps/<slug>/icon.png       app icon
├── assets/source-icon.png     source icon
├── assets/header.jpg          source header (3:2)
├── scripts/repo.py            add-url / build / validate / check-urls / info
├── Makefile                   local shortcuts
├── LICENSE                    MIT for tooling + metadata only
└── .gitignore                 blocks *.ipa and ipas/
```

No `ipas/` directory is needed; the repo never stores IPA payloads.

---

## Local usage

Requires Python 3.9+ and only the standard library. On Linux, icon conversion falls back to
ImageMagick if present, or writes the extracted PNG as-is.

```bash
# download an external IPA, verify it and update metadata (same command the Action runs)
python3 scripts/repo.py add-url "https://your-host.example/App-1.2.3.ipa" \
  --slug my-app --name "My App" --developer "Developer" \
  --subtitle "Short summary" --description "Full description." \
  --category utilities --tint '#38BDF8'

# update an existing app with a new version
python3 scripts/repo.py add-url "https://your-host.example/App-1.2.4.ipa" \
  --slug my-app --release-notes "What changed in 1.2.4." --date 2027-01-15

# regenerate apps.json
python3 scripts/repo.py build

# checks
python3 scripts/repo.py validate                   # metadata + schema + freshness
python3 scripts/repo.py validate --require-urls    # also fail on placeholder URLs
python3 scripts/repo.py validate --check-urls      # also HEAD/ranged-GET each URL
python3 scripts/repo.py validate --verify-remote   # download every IPA and verify size/sha/Info.plist
python3 scripts/repo.py check-urls                 # same link check as the weekly workflow
python3 scripts/repo.py info                       # summary table

# or via make
make build validate check-urls info
```

`add-url` options: `--release-notes`, `--date`, `--expected-sha256`, `--icon path.png` (local
only), `--name`, `--developer`, `--subtitle`, `--description`, `--category`, `--tint`.

`add-url` refuses to overwrite an existing slug if the IPA's bundle ID differs, and aborts
without touching metadata if the download fails, the file is not a valid IPA, or the expected
SHA-256 does not match.

---

## External host notes

`publish-app.yml` runs on a GitHub-hosted Ubuntu runner, so the URL must be reachable from the
public internet without cookies or logins, and should return the IPA bytes directly.

| Host | Good to know |
|---|---|
| **Pixeldrain** | Direct form: `https://pixeldrain.com/api/file/<id>?download` (or `https://pixeldrain.com/api/file/<id>`). Handles large IPAs. |
| **IPFS / Pinata** | Use a gateway file URL such as `https://gateway.pinata.cloud/ipfs/<CID>/Duolingo-7.152.1.ipa`. Public gateways can be slow for 100 MB+ files. |
| **Catbox** | Permanent, but the limit is 200 MB — too small for Duolingo and TeraBox. |
| **Litterbox** | 72-hour temporary links; not suitable for a permanent source. |
| **Your server / R2 / S3** | Best for long-term stability and speed. Make the object public and use its direct HTTPS URL. |

The workflow computes and records the SHA-256 at publish time. Pass `expected_sha256` when you
already know the uploaded file's hash if you want the run to abort on any mismatch.

---

## Caveats and honest bounds

- **Client-side only.** Patches flip local flags/gates. Server-checked entitlements, quotas,
  Max/AI features, VIP nodes, storage/transfer limits and real purchase validation are not
  bypassed. Expect the backend to keep treating the account as free.
- **LiveContainer limitation — no guest app extensions.** Widgets, notification services, share
  extensions and network extensions cannot be registered. **VPN Super** is therefore
  experimental: its tunnel/OpenVPN/notification logic lives in four untouched extensions and will
  not run inside LiveContainer.
- **Unsigned IPAs.** Original `_CodeSignature` files are stale leftovers; LiveContainer re-signs
  guest apps with your imported certificate. For imo, CloudKit can crash if a signer copies
  wildcard `icloud-services` entitlements verbatim.
- **Static verification only.** None of the five builds was launched on a device; crashes or
  anti-tamper checks are still possible.
- **Account risk.** Modified clients can be detected. Use throwaway accounts; do not spend money
  inside patched apps.
- **Credits inside apps.** Patches add a credit row/link labelled **Cracked by wh1sky**
  (Telegram [@namae_wa_wh1sky](https://t.me/namae_wa_wh1sky)) in each app's settings/menu.
- **Legal.** For educational and research use only. Use only on apps/accounts you own or are
  authorized to test. App names, icons, trademarks and IPA binaries belong to their respective
  owners. Not affiliated with Apple, LiveContainer, or any app developer.

---

## Credits

Patches, metadata and repo tooling by **wh1sky** · Telegram
[@namae_wa_wh1sky](https://t.me/namae_wa_wh1sky). Feedback and corrections are welcome.
