# Health Dashboard

A mobile-friendly personal health dashboard. The page is fully client-side:
all health measurements, names, and avatars are stored in it as AES-GCM
ciphertext. Each build generates a fresh key and embeds it in the page, so the
page opens automatically without an access code. The repository also contains
the updater scripts and page template.

Open the published page and it will decrypt itself locally. **Anyone with the
link can view the dashboard.**

Typography uses a subset of LXGW WenKai renamed "Winter Hand", licensed under
the SIL Open Font License 1.1; see `fonts/OFL.txt`.

## Automatic update

The `Update encrypted health dashboard` workflow runs daily at 08:45
Asia/Shanghai, with a 09:20 backup run that skips if `index.html` was already
updated after 08:30. This leaves room for GitHub's scheduler delay and still
refreshes the page if the primary run is skipped. It can also be run manually
from the Actions tab. It fetches the last 90 days of Xiaomi Health data,
re-encrypts it locally with a build-generated key, and commits the resulting
ciphertext (`index.html`) plus a plaintext `version.json` containing only the
build timestamp and date range. The page auto-unlocks.

The dashboard defaults to 30 days and can switch between 7, 14, 30, and 90
days. After loading, it checks `version.json` every 10 minutes and reloads
when a new build appears, keeping the selected person and range.

The Xiaomi service token is refreshed with the stored passToken when needed.
If the passToken is revoked, run the local login flow again and replace the
`MI_FITNESS_TOKEN` secret.

A failed update opens or comments on an issue titled `健康看板自动更新失败`;
the next successful run closes it. This is in addition to GitHub's normal
workflow notifications.

Private inputs are stored as GitHub Actions secrets:

- `MI_FITNESS_TOKEN`: Xiaomi token JSON
- `SELF_NAME`, `RELATIVE_NAME`: displayed names
- `AVATAR_SELF_B64`, `AVATAR_RELATIVE_B64`: base64 avatar WebP files

The repository's HTML contains no plaintext names, avatars, or health
measurements; the page automatically decrypts them when opened. There is no
access code, so anyone with the URL can view the dashboard.
