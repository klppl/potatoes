# potato

A small web file manager for one folder, built for phones and tablets.

## Run with Docker

Every push to `main` builds the image with GitHub Actions and publishes it as
`ghcr.io/stlxiii/potato:latest`. Start the container, with the folder to manage mounted at
`/data` and a fast scratch folder (an SSD, such as Unraid's cache drive) at `/work` for shrinking
videos:

```sh
docker run -d --name potato -p 5000:5000 -e POTATO_PASSWORD=choose-a-password \
  -v /path/to/files:/data -v /path/to/potato-config:/config -v /path/on/ssd/potato-work:/work \
  ghcr.io/stlxiii/potato:latest
```

To try local changes, build the image yourself with `docker build -t potato .` and run
`potato` in place of the published name.

Then open http://localhost:5000 and sign in with that password.

## Settings

| Variable | Purpose |
| --- | --- |
| `POTATO_PASSWORD` | Required. The password for the sign-in page. Without it nobody can sign in. |
| `SECRET_KEY` | Optional. Signs the sign-in cookie. If unset, potato makes one and keeps it in `/config/secret_key`, so sign-ins survive restarts when `/config` is mounted. |
| `PUID`, `PGID` | User and group potato runs as. Default `99` and `100` (Unraid's nobody:users). At start it gives its `/config` folder to them. |
| `UMASK` | Permissions for new files and folders. Default `000` (folders 777, files 666, as on Unraid's shares); `022` makes them writable by their owner only. |
| `DATA_ROOT` | Folder to manage inside the container. Default `/data`. |
| `POTATO_DB` | Database of items marked for deletion. Default `/config/potato.db`; mount `/config` so it survives a recreate. |
| `POTATO_WORK` | Scratch folder for shrinking videos. Default `/work`. Potato only offers shrinking when a volume is mounted there. |
| `POTATO_WORKER_POLL_SECONDS` | How often the worker checks for items to remove. Default `5`. |
| `POTATO_DEV` | `1` only for a test copy: no password, its own cookie, and a Dev badge. Never set it on the real one. |

Ten wrong passwords from one address lock it out for 15 minutes.

## Options

The gear button at the top right opens Options. Each option can also be fixed with an
environment variable (in Unraid: Add another Variable in the container settings). A variable
always wins, and the dialog shows that option greyed out. Without one, the value saved in the
dialog applies, or else the default.

| Option | Variable | Default |
| --- | --- | --- |
| Delete after: how long deleted items wait in the trash. Items already there follow a new value. | `POTATO_DELETE_DELAY_HOURS` | `8` hours |
| Read-only mode: no uploads, new folders, copies, moves or deletes, and the worker pauses. Restore still works. | `POTATO_READ_ONLY` (`1` or `0`) | off |
| Stay signed in for | `POTATO_SESSION_DAYS` | `30` days |
| Keep history for: the Log page and finished jobs | `POTATO_HISTORY_DAYS` | `30` days |
| Potato default preset: picked first in the potato dialog | `POTATO_SHRINK_PRESET` (a preset's name) | x265 · Balanced |
| Potato minimum saving: keep the original unless the new file is at least this much smaller (the dialog can change it for one job) | `POTATO_SHRINK_MIN_SAVING` | `5` % |
| Potato hardware encoding: `auto` uses a graphics chip when one is found (see below), `off` always uses the CPU | `POTATO_SHRINK_HARDWARE` | `auto` |
| Potato videos at a time: how many videos are shrunk at once (1 to 8) | `POTATO_SHRINK_JOBS` | `1` |
| Potato processors: the CPUs the encoder may use, numbered as in Unraid's CPU pinning (`0-3`, `2,3,6,7`) | `POTATO_SHRINK_CPUS` | all |
| Potato priority: `lowest`, `low` or `normal` | `POTATO_SHRINK_PRIORITY` | `lowest` |

A variable that isn't valid is ignored, with a warning on the Log page.

## How deleting works

The web app never deletes anything. Deleting an item in the UI only marks it in a small
SQLite database (`db.py`) and hides it from the list. A separate background process,
`worker.py`, is the only code that removes files and folders. It does so once the delay has
passed, and only if the item is still the one that was marked (same type, and for files the
same size and modification time); otherwise it skips it. If removing fails, for example on a
read-only mount, it keeps the mark and retries with a growing wait, up to an hour.

Until the worker removes an item, it can be restored: Filters → Show deleted, then Restore.
The trash button at the top right lists everything scheduled for deletion, with Restore,
Delete now and Delete all now. Delete now only makes the item due; the worker still does the
deleting, with the same checks, within a few seconds.
Filters also has a switch for hidden files (names starting with a dot).

Folder sizes are counted in the background as soon as a folder is opened (everything inside
each subfolder, leaving out items in the trash), one folder at a time, newest first. Sorting by
Largest becomes available when the count is in; if it was your last sort, the page switches to
it then. Counts are kept for 10 minutes, or until potato deletes, restores, copies or moves
something, so going back or deeper is instant. A first count reads the whole folder tree: a few
seconds on a big library, and it can wake sleeping disks.

## Copy and move

Tap the Select button (next to Filters), pick files and folders, then Copy, Move or
Delete them together. Single files also have Copy to… and Move to… in their action sheet.
A folder picker lets you choose where; only folders on a writable mount can be chosen.

The web app only queues the job; `worker.py` carries it out in the background, with a
progress card and Cancel. Nothing is overwritten: a taken name gets a number. A move
within one mount is an instant rename. Between mounts (Movies → TV, say) it is a copy,
checked file by file, after which the original goes to the trash for the usual delay.
Items marked for deletion are left out of copies. A cancelled or failed copy is cleaned up.

The Log button at the top shows what potato logged, newest first: the worker's deletes,
skips and errors, and the web app's sign-ins, uploads, marks and restores. `run.py` keeps
a copy of everything both processes print in the database (the last 20,000 lines, up to
Keep history for), and still passes it to the container log.

`run.py` starts the web app (served by gunicorn: one process, 16 threads; add options in
`GUNICORN_CMD_ARGS`) and the worker together and stops the container if either exits.
`check_delete_isolation.py` runs during `docker build` and fails the build if delete, move
or overwrite calls appear anywhere but `worker.py`. Uploads never overwrite: a name that is
taken gets a number, as in `file (1).txt`.

## Potato: shrinking videos

The potato button on a video or a folder (also in the action sheet and the selection bar) opens
the shrink dialog: pick a preset, and change the minimum saving for this job if you like. For a
folder, every video inside it counts, subfolders included; hidden items, links and items in the
trash are left out, and so are videos in read-only folders.

A preset sets the codec (x265/HEVC or AV1), the quality (the encoder's CRF), the encoder speed, an
optional maximum height, the audio (keep, or AAC stereo), and whether to skip videos already in
that codec. Options → Potato lists them: the built-in ones can't change, but any preset can be
duplicated, and your own can be edited and removed. Options also sets the default preset, the
minimum saving, the processors the encoder may use and its priority (lowest by default, so the
rest of the server goes first). A queued video keeps a copy of its preset, so later edits don't
change it.

The worker shrinks one video at a time (or more: Options → Videos at a time) with ffmpeg. On the
CPU (x265 or SVT-AV1) a two-hour 1080p movie takes a few hours on a 4-core CPU, and much less on a
big one; on a graphics chip (see below) it takes minutes. For each video:

1. It copies the original to `/work` and encodes the copy there. The original stays where it is,
   and can still be played, until the end.
2. It checks the result (a video track, same length) and keeps it only if it is smaller by at
   least the minimum saving. HDR and Dolby Vision videos are skipped: their colors would not survive.
3. If the original hasn't changed in the meantime, it copies the new file next to it under a
   temporary name, renames the original to `name.old` and the new file to the original's name, and
   puts `name.old` in the trash for the usual delay (Options → Delete after). Until then it can be
   restored from the trash.

MP4 and MKV files keep their container; other formats (AVI, WMV…) become `.mkv`. Audio, subtitle
tracks, chapters and metadata are kept (MP4 keeps text subtitles only). The file keeps its
modification time.

The bottom of every page shows how much potato has saved since its database was created, and on
how many videos. The total is kept in the database, so clearing the queue or the history does not
lower it.

A card shows the progress; Details opens the queue, with Cancel for each video and for all, and
the recent results. A restart starts the current video over; anything left in `/work` is removed
at start. In read-only mode the worker finishes the current encode but waits to swap the files.

## Hardware encoding

A graphics chip can shrink videos many times faster than the CPU, with files a little bigger at
the same quality. Potato finds one on its own: at start it tries a tiny test video on every
graphics device the container can see, and Options → Hardware encoding says what it found and
which codecs it can do (older chips do x265 but not AV1; those still use the CPU for AV1). If the
chip can't handle a particular video, potato shrinks that one on the CPU instead. Set Hardware
encoding to Off to always use the CPU.

The container only sees a graphics chip if you give it one. On Unraid, edit the container:

- **Intel or AMD** (including the graphics built into most Intel CPUs): Add another Path, Port,
  Variable, Label or Device → Config Type **Device**, value `/dev/dri`.
- **NVIDIA**: install the Nvidia Driver plugin first. Then add `--runtime=nvidia` to Extra
  Parameters and a Variable `NVIDIA_VISIBLE_DEVICES` set to `all` (or the card's GPU ID that
  the plugin shows).

With `docker run`, that is `--device /dev/dri`, or `--runtime=nvidia -e NVIDIA_VISIBLE_DEVICES=all`.
Potato joins the devices' group itself, so nothing else is needed.

## Dev copy

`dev/` runs a second copy for testing on the Unraid host, `potato-dev` on port 8384, with no
password. It mounts Movies and TV read-only, plus `MockMedia` writable, and keeps its work folder and
database in `/path/to/potato-dev`.

- `dev/run-dev.sh` builds the image `potato:dev` from this folder and recreates the container.
- `dev/mock-media.sh` fills MockMedia with tiny real files (videos, pictures, subtitles, music,
  hidden files, a link, deep folders). `dev/mock-media.sh reset` starts it over.
