# Stream Grabber

> [!NOTE]
> **This project is 100% AI-made ("vibe coded").** All of the code, tests and documentation were written by an AI assistant (Claude) from plain-language requests, without the code being written or line-by-line reviewed by a person. It's tested against a fake video site, but expect rough edges, and read the code before relying on it.

[![Tests](https://github.com/MelihAydinYanibol/stream-grabber/actions/workflows/tests.yml/badge.svg)](https://github.com/MelihAydinYanibol/stream-grabber/actions/workflows/tests.yml)

A small local tool for saving videos from web pages — one at a time or in bulk — with a browser-based interface. It handles both kinds of video sites:

- **HLS streams** (`.m3u8` playlists split into many small pieces), used by most embed players like JW Player or Video.js;
- **direct video files** (`.mp4`, `.webm` …) played by a site's own HTML5 `<video>` player.

It works the way download managers like IDM do: a real browser opens the page, the tool watches the network traffic for the video playlist the player requests, and then downloads the pieces with the same headers the browser used and joins them into one file.

![Stream Grabber downloading a list of videos in bulk, with the live speed meter and per-link status](docs/screenshot.png)

> **Use it responsibly.** Only download videos you have the right to save — your own uploads, content that is free to share, or content whose owner allows downloading. Downloading copyrighted material without permission is illegal in most countries, whatever tool is used. This project does not break DRM and will refuse DRM-protected streams.

---

## Features

- **One video** — open a page, click through any steps and ads yourself, and the real video is found and saved automatically (ads are recognised by being short).
- **Record & replay** — record your clicks once on one page, then repeat them automatically on a whole list of pages.
- **Bulk downloads** with:
  - **polite mode, on by default**: one page and one video at a time, gentle speed, pauses between pages, and backing off when a site pushes back
  - parallel page opening and parallel downloads, both configurable (when polite mode is off)
  - several connections per video
  - a total speed limit that can be changed while it runs
  - **alternative links** for each video (`main | alt1 | alt2`) tried in order
  - automatic retries; expired links are refreshed by reopening the page, and downloads resume from the pieces already saved
  - skipping of videos already downloaded, so a list can be re-run safely
- **Direct video files** — sites with their own HTML5 player that plays a plain `.mp4` work too: the file is split into pieces downloaded over several connections at once (like IDM), with resume and the speed limit.
- **Subtitles** — subtitle tracks that come with the video are saved next to it as `.srt` (or `.vtt`), with an optional language filter.
- **Jobs survive a restart** — the job list is saved; jobs that were running when the app closed can be resumed with one click, keeping everything already downloaded.
- **Links tab** — write a short Python script that prints links (numbered episodes, pages scraped from a listing, …) and send the result straight to Bulk. Templates included.
- **Live speed meter** (e.g. `↓ 81.2 Mbps`) with a graph, per-job speed and data used, and per-link status/progress.
- Clear error messages with hints, `failed.txt` / `report.json` after each bulk run, and a one-click **Retry failed**.
- Everything also works from the command line.

## Requirements

- Python **3.10+**
- [Playwright](https://playwright.dev/python/) (drives the browser) and `cryptography` (for AES-128 encrypted streams)
- Optional: [ffmpeg](https://ffmpeg.org/) on your PATH to get `.mp4` files. Without it you get `.ts` files, which play fine in VLC and most players.

## Installation

```bash
git clone https://github.com/MelihAydinYanibol/stream-grabber.git
cd stream-grabber
pip install -r requirements.txt
python -m playwright install chromium
```

If you'd rather use the Google Chrome you already have installed, skip the last line and tick **"Use my installed Google Chrome"** under *Settings* in the app (or pass `--chrome` on the command line).

## Quick start

```bash
python app.py
```

This opens **http://127.0.0.1:8777** in your browser (Windows: double-click `start.bat`; macOS/Linux: `./start.sh`). The app only listens on your own computer. The top bar shows whether everything needed is installed, with install buttons if something is missing.

### One video
1. Paste the page link, pick a quality, keep **Show browser window** ticked, click **Grab video**.
2. In the browser window that opens, click through the steps and ads until the real video plays.
3. Click **Video is playing** in the app. The longest stream that was seen is downloaded.

### Record steps (once per site)
1. In **Record**, paste an example page link and give the recording a name (e.g. the site's name).
2. Do your clicks in the browser window until the real video plays, then click **Finish recording**.
3. Check or edit the recording in **Steps** — change waits, or delete a click you made by accident (an ad, for example).

### Bulk
1. Paste links into **Bulk**, one per line, or generate them in **Links**.
2. Choose the recorded steps, quality, and how much to run at once.
3. Click **Download all** and follow each link's status in the job panel.

## Link list format

```text
https://site-a.example/show/ep-1
https://site-a.example/show/ep-2 | https://site-b.example/watch/ep-2
https://site-a.example/show/ep-3 | https://site-b.example/watch/ep-3 | https://site-c.example/3   # a comment
```

- One video per line. Anything after ` #` is a comment.
- **Alternatives** go on the same line separated by `|`. If one source fails, the next is tried. Once all have been tried, that counts as one round; *Extra tries per link* sets how many more rounds a line gets.
- A source whose page is gone (404) or which is DRM-protected is dropped, and the others are still tried.
- The **first link identifies the line**: it decides the file name and whether the video was already downloaded.
- With *"Use the steps recorded on each link's own site"* (on by default), each link uses the recording made on its own site — so record each site you use for alternatives once. Otherwise, the steps chosen in the dropdown are used.

## Subtitles

When a video has subtitles, they're saved next to it in the same folder:

```text
001 - My Show - Episode 1.mp4
001 - My Show - Episode 1.en.srt
001 - My Show - Episode 1.tr.srt
```

VLC, Jellyfin, Plex and most other players pick these up by themselves. Two kinds are found:

- **Subtitle tracks in the stream's playlist** (`#EXT-X-MEDIA:TYPE=SUBTITLES`), including ones split into many small pieces, which are joined and cleaned of repeats.
- **Subtitle files the page's player loads itself** (`.vtt` / `.srt` requests), as many embed players do. Seek-bar preview files (also `.vtt`) are recognised and skipped, and a track that's identical to one already saved isn't saved twice.

Subtitles are downloaded before the video, while the link is still fresh, and a subtitle that fails never fails the video. The **Download subtitles** checkbox on the *One video* and *Bulk* tabs turns them on or off. Under *Settings* you can keep only some languages (e.g. `en,tr`; `en` also matches `en-US` and `eng`), and choose `.srt` (default) or `.vtt`. On the command line: `--no-subs`, `--sub-langs en,tr`, `--sub-format vtt`.

## Jobs and resuming

The job list is saved in `.jobs/` and comes back when you start the app again. If the app was closed (or crashed) while jobs were running, they're marked **interrupted** and a bar above the job list offers **Resume all**. Any stopped, failed or interrupted download also has a **Resume** button.

Resuming runs the same job again in the same place: videos that finished are kept, half-done ones continue from the pieces already saved, and the rest are downloaded as usual. A resumed "One video" job with *Show browser window* needs you to click through the page again. *Clear finished* removes jobs from the list (and their saved state).

## Links tab (link generator)

Write Python that **prints one link per line**. Every printed line that starts with `http` becomes a link (a line like `a | b | c` becomes one link with alternatives). Anything else you print is shown as a message. `Ctrl+Enter` runs the script.

```python
seasons = {1: 8, 2: 10}          # season: number of episodes
for season, count in seasons.items():
    for ep in range(1, count + 1):
        print(f"https://example.com/show/season-{season}/episode-{ep}")
```

Templates: numbered episodes, seasons and episodes, collect links from a page, several pages of a list, alternative sites, read from a text file. Scripts can be saved by name (they're stored in `generators/`), and each run has a time limit.

The page-scraping templates read a page's HTML directly. Sites that build their episode lists with JavaScript won't show their links that way.

> The scripts run as normal Python on your computer, with your permissions — only run code you understand.

## Polite mode

Bulk jobs run in **polite mode** unless you turn it off. Hitting a site with many parallel page visits and connections looks like abuse, and sites respond with temporary or permanent blocks. Polite mode keeps a run's footprint small:

- one page opened and one video downloading at a time
- at most 4 connections and 30 Mbps, and one retry round per link
- a random pause (8–25 s by default, adjustable) between page visits to the same site
- a 10-minute pause for a site that refuses pages (HTTP 403/429/503) or fails three visits in a row — and if that keeps happening, the run stops instead of pressing on

Polite mode only ever *lowers* your settings. It reduces how much you ask of a site; it does not try to disguise automated traffic. If a site still blocks you, that's its decision — wait it out or contact the site.

From the command line it's on by default too; `--no-polite` turns it off, `--pause 15-40` changes the pause and `--cooldown 900` the back-off time.

## Bulk settings

The first five are the values used when polite mode is **off**; with it on they're capped as described above.

| Setting | Default | What it does |
|---|---|---|
| Pages opened at once | 2 | Browsers finding video streams in parallel. Each uses about 300 MB of RAM. |
| Videos downloading at once | 2 | Parallel downloads. |
| Connections per video | 8 | Pieces of one video fetched in parallel. |
| Speed limit (Mbps) | 0 (none) | Total for the whole job. It can be changed while the job runs. |
| Extra tries per link | 2 | Extra rounds over a line's sources; each one reopens the page for a fresh link. |
| Pause between pages (s) | 8–25 | Polite mode only: random pause between visits to the same site. |
| Ignore shorter than (s) | 90 | Streams shorter than this are treated as ads. |
| Ignore video files smaller than (MB) | 20 | Only for video files whose length can't be measured: smaller ones are treated as ads. |
| Wait for each button (s) | 15 | How long a replayed click waits for its button to appear. |
| Speed | 1 | 2 = wait half as long between clicks as when you recorded. |

Pages are only opened a little ahead of the downloads, so links that were found don't expire while waiting in the queue. Each page waits about 20 seconds after the last stream it sees (in case the real video comes after an ad), so the first downloads start a little after a job begins.

## Files the app creates

```text
downloads/          your videos (change the folder under Settings)
  done.json         which links are finished (used for skipping)
  report.json       result of the last bulk run, per link
  failed.txt        failed lines with reasons; usable as a links list
  *.parts/          pieces of unfinished downloads (removed when a video completes)
steps/              your recorded click steps (one .json per recording)
generators/         your saved link scripts
.jobs/              saved job list (one .job.json per job) and each bulk job's link list
```

## Command line

All features are available without the app.

**`hls_download.py`** — download a stream you already have the `.m3u8` link for (or a direct video file: add `--direct`, which is automatic for links ending in `.mp4`, `.webm` …):

```bash
python hls_download.py "https://…/master.m3u8" -o video.mp4 --referer "https://player-site/" \
    --quality 720 --threads 8 --limit 50
```

**`stream_grab.py`** — open a page and save its main video:

```bash
python stream_grab.py "https://page" --show -o video.mp4 --quality 720
python stream_grab.py "https://page" --print-only      # just show the stream link and headers
```

Options: `--show` (visible browser; finish with Enter or by closing the window), `--chrome`, `--match TEXT`, `--min-length 90`, `--min-size 20`, `--pick`, `--threads`, `--limit`, `--no-subs`, `--sub-langs`, `--sub-format`.

**`bulk_grab.py`** — record once, then run a list:

```bash
python bulk_grab.py record "https://first-page" steps/my-site.json
python bulk_grab.py run links.txt steps/my-site.json --steps-dir steps -o downloads \
    --quality 720                                  # polite mode (default)
python bulk_grab.py run links.txt steps/my-site.json -o downloads --no-polite \
    --pages 2 --parallel 2 --threads 8 --limit 100 --retries 2
```

Run `python <script> --help` for every option.

### Exit codes (`hls_download.py`)

| Code | Meaning |
|---|---|
| 0 | OK |
| 2 | Playlist unreadable / link expired |
| 3 | Some pieces failed (progress is saved; running again resumes) |
| 4 | DRM / unsupported encryption |
| 5 | Disk or output folder problem |
| 130 | Cancelled |

## How it works

1. **Find** — Playwright opens the page in Chromium (or your Chrome), replays the recorded clicks or waits for yours, and records every `.m3u8` request and every video file an HTML5 `<video>` loads, from every frame, along with its referer, cookies and user agent.
2. **Choose** — each playlist is read and its total length measured; a video file's length comes from the page's `<video>` element or from ffprobe. The longest one wins, because ads are short. Among equal lengths the master playlist (with the most qualities) is preferred. A video file whose length can't be measured is judged by its size instead: the biggest one over the minimum size.
3. **Download** — the chosen quality's pieces (or, for a video file, 4 MB byte ranges of it) are fetched in parallel with the same headers the browser used. Each request is retried with growing pauses, and an error page served instead of video is detected. AES-128 pieces are decrypted. Pieces that still fail get a second, slower pass.
4. **Join** — the pieces are joined into one `.ts` file and remuxed to `.mp4` with ffmpeg when it's available. Subtitles fetched at the start are written next to it.

The app (`app.py`) is a small Python standard-library web server. It runs the scripts as background jobs and reads their progress events.

## Troubleshooting

| Problem | What to try |
|---|---|
| "the browser isn't installed" | `python -m playwright install chromium`, or tick *Use my installed Google Chrome* |
| "no video stream was seen" | Use *Show browser window* and let the real video start playing before finishing |
| Only ads are found | Let the real video play longer, or lower *Ignore shorter than* / *Ignore video files smaller than* |
| A video file downloads with 1 connection | The site's server doesn't allow split downloads; it still works, just slower |
| YouTube / DASH-only players | Not supported (they serve audio and video separately as `.mpd`) |
| A replayed click is "NOT FOUND" | Raise *Wait for each button*, or record again on a more typical page |
| "streams seen but none could be read: …" | The text after the colon is the server's answer. The same headers the browser sent (cookies, referer, `sec-fetch-*`) are reused and the file's type is judged by its first bytes, so a 403 here usually means the link only works once or only inside the browser; try *Use my installed Google Chrome* |
| A download stops with HTTP 403 when the next page opens | Some sites play one video at a time, so a new link cancels the old one. Bulk mode notices this, gets a fresh link from the page, goes on from the saved pieces, and from then on opens that site's next page only after the current download is done |
| "link expired" / HTTP 403 | Grab again for a fresh link; already-downloaded pieces are kept |
| Files are `.ts`, not `.mp4` | Install ffmpeg and put it on your PATH |
| Port 8777 is busy | Set `STREAM_GRABBER_PORT=8778` before starting |
| Blocked, "too many requests", or a "VPN / server IP" page | Keep *Polite mode* on (or slow it further with a longer pause), wait for the block to expire, or contact the site |
| "kept refusing or failing … Stopped" | Polite mode stopped the run because the site kept pushing back. Try again later |
| No subtitles were saved | The video may have none, or the player only loads them when you turn captions on: use *Show browser window* and switch them on |

## Tests

The tests run against a fake video site (`tests/fakesite.py`) that behaves like a real one and misbehaves on purpose: an ad before the video, a player in a cross-origin iframe, required referer, busy-server errors, HTML error pages instead of video, links that expire mid-download, AES-128, DRM, dead pages, and subtitles in pieces.

```bash
pip install -r requirements.txt pytest
python -m pytest -m "not browser"     # fast: downloader, subtitles, app API, saved jobs (~1 min)
python -m pytest                      # everything, including end-to-end tests in a headless browser
```

The end-to-end tests check the full flow: finding the real video behind an ad, recording clicks and replaying them on other links, alternatives, recovering from an expired link, skipping on a second run, and closing the app mid-download then resuming. They're skipped when Playwright's browser isn't installed.

GitHub Actions runs the unit tests on Linux, Windows and macOS, and the end-to-end tests on Linux, for every push and pull request.

## Project layout

```text
app.py            local web app (UI + job runner, saved job list)
bulk_grab.py      record clicks; run a list with parallel find/download stages
stream_grab.py    find the main video on one page
hls_download.py   downloader for HLS streams and direct video files: retries, resume, AES-128, speed limit, subtitles
tests/            test suite and the fake video site it runs against
```

## License

GNU General Public License v3.0 (GPL-3.0) — see [LICENSE](LICENSE). You can use, change and share this project, but if you share a changed version, it has to stay open source under the same license.
