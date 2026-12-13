# Security Policy

## Privacy & Security Model

SpotShift is designed to run **100% locally** on your machine with zero external Python dependencies and zero telemetry:

- **No tokens on disk**: Spotify OAuth access & refresh tokens are kept strictly in RAM for the active session and discarded when SpotShift closes.
- **No Client Secret**: Authentication uses OAuth 2.0 PKCE (`S256`) directly against `accounts.spotify.com`.
- **Loopback-only local server**: The UI backend binds exclusively to `127.0.0.1`, enforces `Host` + `Origin` / `Sec-Fetch-Site` checks, custom `X-SpotShift-Client` CSRF header, strict `Content-Security-Policy`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer`.
- **Origin & SSRF guards**: Bearer tokens are strictly restricted to Spotify's API origin (`api.spotify.com`), playlist cover downloads are restricted to official Spotify image CDNs (`*.scdn.co`, `*.spotifycdn.com`), and exported CSV files neutralize spreadsheet formula injection.
- **Local settings location**: Non-sensitive preferences (`client_id`, language, theme, checklist) are stored in your OS user data directory (`%LOCALAPPDATA%\SpotShift` on Windows) — never inside the repository folder.

## Verifying `SpotShift.exe`

- `SpotShift.exe` is a lightweight native Windows launcher compiled directly from [`app/launcher.cs`](app/launcher.cs) using Windows' built-in `.NET` compiler (`csc.exe`), or built automatically on GitHub Actions from source via [`.github/workflows/build-exe.yml`](.github/workflows/build-exe.yml).
- You can always run SpotShift directly from source without any `.exe`:
  ```bash
  python app/run.py
  ```

## Reporting a Vulnerability

If you discover a security vulnerability in SpotShift:

1. **Do not** open a public issue with exploit details or sensitive tokens.
2. Report it privately using GitHub's **Security → Advisories → Report a vulnerability** button on this repository.
3. Include a clear description of the issue, steps to reproduce, and (if possible) a suggested fix.

Thank you for helping keep SpotShift safe for everyone.
