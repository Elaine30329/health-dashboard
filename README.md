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
Asia/Shanghai (scheduled early to allow for GitHub's scheduler delay) and can
also be run manually from the Actions tab. It fetches
Xiaomi Health data, re-encrypts it locally with a build-generated key, and
commits only the resulting ciphertext (`index.html`). The page auto-unlocks.

The Xiaomi service token is refreshed with the stored passToken when needed.
If the passToken is revoked, run the local login flow again and replace the
`MI_FITNESS_TOKEN` secret.

Private inputs are stored as GitHub Actions secrets:

- `MI_FITNESS_TOKEN`: Xiaomi token JSON
- `SELF_NAME`, `RELATIVE_NAME`: displayed names
- `AVATAR_SELF_B64`, `AVATAR_RELATIVE_B64`: base64 avatar WebP files

The repository's HTML contains no plaintext names, avatars, or health
measurements; the page automatically decrypts them when opened. There is no
access code, so anyone with the URL can view the dashboard.
