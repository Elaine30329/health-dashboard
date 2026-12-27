# Health Dashboard

A mobile-friendly personal health dashboard. The page is fully client-side:
all health measurements, names, and avatars are stored in it as AES-GCM
ciphertext, and the decryption passphrase is not stored here. The repository
also contains the updater scripts and page template.

Open the published page and enter the passphrase to decrypt locally in the browser.

Typography uses a subset of LXGW WenKai renamed "Winter Hand", licensed under
the SIL Open Font License 1.1; see `fonts/OFL.txt`.

## Automatic update

The `Update encrypted health dashboard` workflow runs daily at 09:00
Asia/Shanghai and can also be run manually from the Actions tab. It fetches
Xiaomi Health data, re-encrypts it locally with the passphrase, and commits only
the resulting ciphertext (`index.html`).

The Xiaomi service token is refreshed with the stored passToken when needed.
If the passToken is revoked, run the local login flow again and replace the
`MI_FITNESS_TOKEN` secret.

Private inputs are stored as GitHub Actions secrets:

- `MI_FITNESS_TOKEN`: Xiaomi token JSON
- `DASHBOARD_PASSPHRASE`: dashboard passphrase
- `SELF_NAME`, `RELATIVE_NAME`: displayed names
- `AVATAR_SELF_B64`, `AVATAR_RELATIVE_B64`: base64 avatar WebP files

The repository and the published page contain no plaintext names, avatars, or
health measurements.
