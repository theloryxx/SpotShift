# SpotShift

[English](#english) | [Українська](#українська) | [Русский](#русский)

A free, open-source, **zero-dependency** desktop app to move playlists, covers, Liked Songs, and your full Spotify library from one account to another — with both **No Dev Mode** and **1-Click Auto Transfer**.

![SpotShift Desktop UI](assets/preview.jpg)

---

## English

### Features
- **Native Windows Launcher (No CMD, No Shortcut)** — just double-click **`SpotShift.exe`** directly (source in `app/launcher.cs`).
- **100% Free & Zero Dependencies** — uses only the Python 3.10+ standard library (`pip install` is not required).
- **Modern Late-2026 Desktop UI + 6 Themes + 3 Languages** — sleek standalone Chromium app window (opens centered, no address bar, no browser tabs, zero CMD window) with **Neon**, **Auto (by season)**, and 4 scenic seasonal themes (**Winter**, **Spring**, **Summer**, **Autumn**), plus instant switching between **English**, **Українська**, and **Русский**.
- **Full Library & Cover Transfer** — transfers owned playlists (including custom JPEG cover artwork), **Liked Songs**, **Followed Artists**, **Saved Albums**, and **Saved Podcasts (Shows)**.
- **Dry-Run Diff Preview & Duplicate Cleaner** — preview exact changes before touching your new account, clean duplicate tracks inside your own playlists (matching URI + normalized title/artist), and download `.txt`/`.csv` reports of any skipped local/unavailable tracks.
- **GitHub Actions Auto `.exe` Builder** — pushing a `v*` tag automatically builds and publishes a standalone `SpotShift.exe` via `.github/workflows/build-exe.yml`.
- **Two Transfer Modes**:
  1. **No Dev Mode (Free, No Premium Required)** — paste playlist share links, automatically fetch playlist titles & covers via Spotify's official oEmbed API, open each playlist directly inside the Spotify Desktop App with 1 click (`spotify:playlist:` deep links), and track your progress. Also opens & converts Spotify's official GDPR export files (`Playlist1.json` and `YourLibrary.json`) to CSV / TXT.
  2. **Auto Transfer (Spotify API)** — 1-click bulk transfer of playlists and Liked Songs using your Spotify Developer Client ID (OAuth 2.0 PKCE, no Client Secret needed, 2026 Spotify Web API compliant). Always creates **your own** playlists with matching names on the new account (never adds foreign playlists), and smart-merges same-name playlists by analyzing song titles & artists so only missing songs are added with zero duplicates. Also supports direct import from `Playlist1.json` and `YourLibrary.json`.

### Quick Start (Windows)
1. Make sure Python 3.10+ is installed (or download the standalone `SpotShift.exe` from GitHub Releases).
2. Double-click **`SpotShift.exe`**.
3. Pick your mode in the sidebar:
   - **No Dev Mode**: works right away without Spotify Developer Dashboard or Premium.
   - **Auto Transfer**: create **ONE** app at https://developer.spotify.com/dashboard using the account that has **Spotify Premium** (do NOT create a second app on the free account). Set Redirect URI to `http://127.0.0.1:8888/callback` (click **Add**!), check **Web API**, save, copy the **single Client ID** into SpotShift, and add your second account's email under **Settings → User Management** inside that same app.

Optional launch flags:
```bash
python app/run.py --lang uk        # Start in Ukrainian (en | uk | ru)
python app/run.py --port 8888      # Custom callback port
```

---

## Українська

### Можливості
- **Оригінальний запуск через `SpotShift.exe` (без ярлика і без CMD)** — просто відкрийте подвійним кліком **`SpotShift.exe`** (вихідний код лаунчера в `app/launcher.cs`).
- **Безкоштовно та без сторонніх бібліотек** — лише стандартна бібліотека Python 3.10+ (`pip install` не потрібен).
- **Сучасний дизайн 2026 + 6 тем + 3 мови** — окреме вікно застосунку строго по центру екрана (без адресного рядка, вкладок і CMD), стандартна тема **Неон**, **Авто (за сезоном)** + 4 сезонні оформлення (**Зима**, **Весна**, **Літо**, **Осінь**), миттєве перемикання **EN / UA / RU**.
- **Повне перенесення медіатеки та обкладинок** — переносить власні плейлисти (включно з кастомними обкладинками), **«Вподобані треки»**, **підписки на виконавців**, **збережені альбоми** та **подкасти**.
- **Попередній перегляд (Diff), очистка дублікатів і звіти** — перегляд змін до перенесення, вбудована очистка дублікатів у плейлистах (за URI та назвою+виконавцем) і завантаження звіту щодо пропущених локальних/недоступних треків (`.txt`/`.csv`).
- **Автозбірка `SpotShift.exe` на GitHub** — готовий workflow `.github/workflows/build-exe.yml` автоматично збирає `.exe` під час публікації тегу `v*` або ручного запуску в GitHub Actions.
- **Два режими перенесення**:
  1. **Без режиму розробника (безкоштовно, без Premium)** — вставте посилання на плейлисти зі старого акаунта, програма сама завантажить їхні назви й обкладинки через офіційний Spotify oEmbed, відкриватиме кожен плейлист прямо в застосунку Spotify в 1 клік і зберігатиме прогрес. Також відкриває офіційний архів Spotify (`Playlist1.json` і `YourLibrary.json`) та експортує у CSV / TXT.
  2. **Автоперенос (Spotify API)** — автоматичне перенесення плейлистів і «Вподобаних треків» в 1 клік через `Client ID` (OAuth 2.0 PKCE, сумісний зі Spotify Web API 2026). Завжди створює **власні** плейлисти з такими ж назвами на новому акаунті (а не додає чужі), а при збігу назв аналізує пісні за назвою та виконавцем — додаючи лише нові треки без дублікатів. Також підтримує прямий імпорт із `Playlist1.json` та `YourLibrary.json`.

### Швидкий старт (Windows)
1. Переконайтеся, що встановлено Python 3.10+ (або завантажте автономний `SpotShift.exe` із GitHub Releases).
2. Відкрийте подвійним кліком **`SpotShift.exe`**.
3. Оберіть потрібний режим у лівому меню:
   - **Без режиму розр.** — працює одразу, без Developer Dashboard і без Premium.
   - **Автоперенос** — створіть **ОДИН** застосунок на https://developer.spotify.com/dashboard під акаунтом зі **Spotify Premium** (на безкоштовному акаунті другий застосунок створювати НЕ потрібно). Додайте Redirect URI `http://127.0.0.1:8888/callback` (натисніть **Add**!), позначте **Web API**, збережіть, вставте цей **єдиний Client ID** у SpotShift і додайте email другого акаунта в **Settings → User Management** усередині цього ж застосунку.

---

## Русский

### Возможности
- **Оригинальный запуск через `SpotShift.exe` (без ярлыка и без CMD)** — просто откройте двойным кликом **`SpotShift.exe`** (исходник лаунчера в `app/launcher.cs`).
- **Бесплатно и без сторонних библиотек** — используется только стандартная библиотека Python 3.10+ (`pip install` не нужен).
- **Современный дизайн 2026 + 6 тем + 3 языка** — отдельное окно приложения строго по центру экрана (без адресной строки, вкладок и CMD), стандартная тема **Неон**, **Авто (по сезону)** + 4 сезонных оформления (**Зима**, **Весна**, **Лето**, **Осень**), мгновенное переключение **EN / UA / RU**.
- **Полный перенос медиатеки и обложек** — переносит собственные плейлисты (включая кастомные обложки), **«Любимые треки»**, **подписки на исполнителей**, **сохранённые альбомы** и **подкасты**.
- **Предпросмотр (Diff), очистка дубликатов и отчёты** — предпросмотр изменений до переноса, встроенная очистка дубликатов внутри плейлистов (по URI и названию+исполнителю) и скачивание отчёта по пропущенным локальным/недоступным трекам (`.txt`/`.csv`).
- **Автосборка `SpotShift.exe` на GitHub** — готовый workflow `.github/workflows/build-exe.yml` автоматически собирает `.exe` при публикации тега `v*` или ручном запуске в GitHub Actions.
- **Два режима переноса**:
  1. **Без режима разработчика (бесплатно, без Premium)** — вставьте ссылки на плейлисты со старого аккаунта, программа сама подтянет их названия и обложки через официальный Spotify oEmbed, откроет каждый плейлист прямо в приложении Spotify в 1 клик (`spotify:playlist:`) и сохранит ваш прогресс переноса. Также умеет открывать официальный архив данных Spotify (`Playlist1.json` и `YourLibrary.json`) и экспортировать его в CSV / TXT.
  2. **Автоперенос (Spotify API)** — автоматический массовый перенос плейлистов и «Любимых треков» в 1 клик через ваш `Client ID` (OAuth 2.0 PKCE, совместим со Spotify Web API 2026). Всегда создаёт **собственные** плейлисты с такими же названиями на новом аккаунте (а не добавляет чужие), а при совпадении названий анализирует песни по названию и исполнителю — добавляя только новые треки без дубликатов. Также поддерживает прямой автоимпорт из `Playlist1.json` и `YourLibrary.json`.

### Быстрый старт (Windows)
1. Убедитесь, что установлен Python 3.10+ (или скачайте автономный `SpotShift.exe` из GitHub Releases).
2. Запустите двойным кликом **`SpotShift.exe`**.
3. Выберите удобный режим в левом меню:
   - **Без разраб. режима** — работает сразу, без Developer Dashboard и без Premium.
   - **Автоперенос** — создайте **ОДНО** приложение на https://developer.spotify.com/dashboard под аккаунтом со **Spotify Premium** (на бесплатном аккаунте второе приложение создавать НЕ нужно). Добавьте Redirect URI `http://127.0.0.1:8888/callback` (нажмите **Add**!), отметьте **Web API**, сохраните, вставьте этот **единый Client ID** в SpotShift и добавьте email второго аккаунта в **Settings → User Management** внутри этого же приложения.

Дополнительный запуск с параметрами:
```bash
python app/run.py --lang ru        # Запуск на русском (en | uk | ru)
```

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## Security & Privacy

SpotShift runs 100% locally with zero telemetry — Spotify OAuth tokens stay strictly in RAM and are never written to disk. See [SECURITY.md](SECURITY.md) for the full security model and how to report vulnerabilities.

## License

MIT License — see [LICENSE](LICENSE).
