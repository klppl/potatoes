# potato

A small web file manager for one folder, built for phones and tablets.

## Run with Docker

Every push to `main` builds the image with GitHub Actions and publishes it as
`ghcr.io/stlxiii/potato:latest`. Start the container, with the folder to manage mounted at
`/data`:

```sh
docker run -d --name potato -p 5000:5000 -e POTATO_PASSWORD=choose-a-password \
  -v /path/to/files:/data -v /path/to/potato-config:/config ghcr.io/stlxiii/potato:latest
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

## Dev copy

`dev/` runs a second copy for testing on the Unraid host, `potato-dev` on port 8384, with no
password. It mounts Movies and TV read-only, plus `MockMedia` writable, and keeps its
database in `/path/to/potato-dev`.

- `dev/run-dev.sh` builds the image `potato:dev` from this folder and recreates the container.
- `dev/mock-media.sh` fills MockMedia with tiny real files (videos, pictures, subtitles, music,
  hidden files, a link, deep folders). `dev/mock-media.sh reset` starts it over.
