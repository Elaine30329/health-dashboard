# Health Dashboard

A mobile-friendly personal health dashboard. The page is fully client-side: the repository contains only AES-GCM ciphertext, and the decryption passphrase is not stored here.

Open the published page and enter the passphrase to decrypt locally in the browser.

Typography uses a subset of LXGW WenKai renamed "Winter Hand", licensed under
the SIL Open Font License 1.1; see `fonts/OFL.txt`.

## Automatic update

The `Update encrypted health dashboard` workflow runs daily at 09:00
Asia/Shanghai and can also be run manually from the Actions tab. It fetches
Xiaomi Health data, re-encrypts it locally with the passphrase, and commits only
the resulting ciphertext (`index.html`).

Private inputs are stored as GitHub Actions secrets:

- `MI_FITNESS_TOKEN`: Xiaomi token JSON
- `DASHBOARD_PASSPHRASE`: dashboard passphrase
- `SELF_NAME`, `RELATIVE_NAME`: displayed names
- `AVATAR_SELF_B64`, `AVATAR_RELATIVE_B64`: base64 avatar WebP files

The repository and the published page contain no plaintext names, avatars, or
health measurements.
