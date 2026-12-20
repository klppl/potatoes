# Configuration

Tap the gear button at the top right for Options. Each option can also be fixed with a variable
on the container. A variable always wins, and the option then appears greyed out. A variable with
a value potato can't use is ignored, with a warning on the Log page.

| Variable | What it does | Default |
| --- | --- | --- |
| `POTATO_PASSWORD` | The sign-in password. Without it potato stays locked. Changing it signs every device out. | required |
| `POTATO_DELETE_DELAY_HOURS` | **Delete after.** How long deleted items wait in the trash before the worker removes them. Items already in the trash follow the new time. | `8` hours |
| `POTATO_READ_ONLY` | **Read-only mode.** No uploads, new folders, copies, moves or deletes. The worker pauses too; nothing in the trash is removed until you turn this off. | `0` (off) |
| `POTATO_SHOW_SIZES` | **Show sizes.** Sizes in the file list, and sorting by Largest. potato reads every folder to add them up, which takes a while on a big library and can wake sleeping disks. The ruler button at the top does the same. | `0` (off) |
| `POTATO_SESSION_DAYS` | **Stay signed in for.** How long a sign-in lasts on each device. | `30` days |
| `POTATO_HISTORY_DAYS` | **Keep history for.** How long the Log page and the lists of finished jobs keep their entries. | `30` days |
| `POTATO_SHRINK_PRESET` | **Default preset.** Picked first in the potato dialog. The variable takes a preset's name. | `x265-balanced` |
| `POTATO_SHRINK_MIN_SAVING` | **Minimum saving.** Keep the original unless the new file is at least this much smaller. The potato dialog can change it for one job. | `5` % |
| `POTATO_SHRINK_HARDWARE` | **Hardware encoding.** Automatic uses a graphics chip when potato finds one: many times faster, with files a little bigger at the same quality. Off always uses the CPU. | `auto` (or `off`) |
| `POTATO_SHRINK_JOBS` | **Videos at a time.** How many videos potato shrinks at once. More can finish sooner on a server with many cores or a graphics chip; each one needs its own room in the work folder. | `1` |
| `POTATO_SHRINK_CPUS` | **Processors.** Which CPUs the encoder may use, numbered as in Unraid's CPU pinning: 0-3 or 2,3,6,7. Empty: all of them. | all |
| `POTATO_SHRINK_PRIORITY` | **Priority.** Lowest lets everything else on the server go first. Normal finishes sooner on a busy server. Applies from the next video. | `lowest` (or `low` or `normal`) |
| `POTATO_SHRINK_MIN_VMAF` | **Minimum picture quality.** For presets that check picture quality after shrinking: keep the original if the score falls below this (50 to 100; 95 is hard to tell from the original). | `95` |
| `POTATO_SHRINK_MIN_BITRATE_2160P` | **Skip 4K videos below.** For presets that skip low-bitrate videos: leave 4K videos alone under this bitrate. Set to 0 to never skip. | `8` Mb/s |
| `POTATO_SHRINK_MIN_BITRATE_1080P` | **Skip 1080p videos below.** For presets that skip low-bitrate videos: leave 1080p videos alone under this bitrate. Set to 0 to never skip. | `3` Mb/s |
| `POTATO_SHRINK_MIN_BITRATE_720P` | **Skip 720p videos below.** For presets that skip low-bitrate videos: leave 720p videos alone under this bitrate. Set to 0 to never skip. | `1.5` Mb/s |
| `POTATO_SHRINK_MIN_BITRATE_SD` | **Skip SD videos below.** For presets that skip low-bitrate videos: leave videos smaller than 720p alone under this bitrate. Set to 0 to never skip. | `0.5` Mb/s |
| `POTATO_TAUTULLI_URL` | Tautulli's address as potato's container reaches it, including any base path. | none |
| `POTATO_TAUTULLI_API_KEY` | Tautulli's API key (Settings → Web Interface). Set the URL with it. | none |
| `POTATO_PLEX_PATHS` | Where Plex's folders are in potato, separated by semicolons: `/movies=/data/Movies;/tv=/data/TV`. | none |
| `POTATO_TAUTULLI_DAYS` | Leave out videos added in the last this many days. `0` includes them. | `30` |
| `POTATO_TAUTULLI_AUTO` | `1` shrinks least-watched videos on its own: refreshes daily, tops up the queue hourly. | `0` (off) |
| `POTATO_TAUTULLI_LIMIT` | How many videos automatic mode keeps queued, counting ones you queued yourself. | `3` |
| `POTATO_TAUTULLI_PRESET` | The preset automatic mode uses: a preset's name or id. | `x265-balanced` |

This table is made from `settings.py` with `python3 dev/env-table.py`, and a test checks that every
variable potato reads is listed here.

Other variables:

| Variable | Purpose |
| --- | --- |
| `PUID`, `PGID` | User and group potato runs as. Default `99` and `100` (Unraid's nobody:users). |
| `UMASK` | Permissions for new files and folders. Default `000` (folders 777, files 666, as on Unraid's shares). |
| `TZ` | Time zone for times in the app and the months on the Statistics page, for example `Europe/London`. |
| `SECRET_KEY` | Optional. Signs the sign-in cookie. If unset, potato makes one and keeps it in `/config`. |
| `GUNICORN_CMD_ARGS` | Optional. Extra options for the web server. |

Set by the image, rarely changed: `DATA_ROOT` (`/data`), `POTATO_WORK` (`/work`), `POTATO_DB`
(`/config/potato.db`) and `POTATO_WORKER_POLL_SECONDS` (`5`, how often the worker looks at the
trash). `POTATO_DEV` set to `1` turns off the password for the test copy in `dev/`: never set it on a real
install.
