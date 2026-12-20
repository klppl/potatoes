<img src="unraid/icon.png" alt="" width="96">

# potatoes

**Save disk space by shrinking the videos you want to keep but don't need in top quality.**

Some movies and shows you want to keep, but you'd never notice if they looked a little less
sharp: kids' shows, old series, things you might watch again some day. Potato re-encodes them
into much smaller files ("potato quality"), often half the size or less, and puts the
originals in a trash that empties on its own after a few hours. You can change your mind until then.

Potato runs in Docker and you use it from a web browser. It's built for phones and tablets, but it
works on a computer too.

This is a fork of [stlxiii/potato](https://github.com/stlxiii/potato). Everything potato does is
here, plus a few things this fork adds:

- **Least watched first.** Connect Tautulli and potato lists the videos nobody watches, never
  played first, so you shrink the ones you'll miss least. It can also keep a few of them queued on
  its own.
- **Keep quality.** A preset for videos you care about: slow, high-quality x265 on the processor
  that keeps HDR10 colours, then a picture-quality check (VMAF) that keeps the original if the new
  file doesn't look close enough to it.
- **Low-bitrate skip.** Videos that are already lean for their resolution are left alone instead of
  being squeezed further.
- **Statistics.** A page with what potato saved: per month, per library, per codec and preset, the
  biggest savings, why videos were skipped, and how long it took.
- **Encoder per preset.** Each preset can use the graphics chip, the processor, or whichever potato
  thinks best.

<p align="center">
  <img src="screenshots/tablet.png" width="97%" alt="A folder of movies on a tablet, with one being shrunk">
</p>
<p align="center">
  <img src="screenshots/phone.png" width="32%" alt="A folder of movies on a phone, with the size of each folder">
  <img src="screenshots/queue.png" width="32%" alt="The potato queue, with one video in progress and others waiting">
  <img src="screenshots/preset.png" width="32%" alt="The preset editor with a copy of Keep quality">
</p>
<p align="center"><sub>The files and numbers in these pictures are made up.</sub></p>

## What potato does

- **Shrink videos** one by one, or a whole folder at once, in the background. Pick a preset
  (Balanced, Higher quality, Keep quality, Smaller files…) and potato does the rest.
- **Uses your graphics chip** if it can, which makes shrinking many times faster. Potato finds the
  chip by itself.
- **Safe by design:** an original is only replaced once the new file has been checked, and it waits
  in the trash before it's deleted. Videos that wouldn't get meaningfully smaller are left alone.
- **See what you've saved:** the bottom of every page shows the total. Tap it for the Statistics page.
- **Also a simple file manager:** browse, upload, make folders, copy, move and delete, with a
  trash you can restore from.

## Install on Unraid

This fork has no published image, so you build it on your server once (and again to update). It
takes a few minutes.

1. **Build the image.** From a computer with a copy of this repository:

   ```sh
   git archive --format=tar main | ssh root@your-server 'docker build -t potato:local -'
   ```

   Or on the server itself (in the Unraid terminal):

   ```sh
   git clone https://github.com/klppl/potatoes.git /mnt/user/appdata/potato-src
   docker build -t potato:local /mnt/user/appdata/potato-src
   ```

   To update later, run `git pull` in that folder and build again, then **Apply** potato's settings
   in the Docker tab so it starts from the new image.
2. **Add the template.** Copy `unraid/potato.xml` to
   `/boot/config/plugins/dockerMan/templates-user/my-potato.xml` on the server. In the Docker tab,
   tap **Add Container** and pick **potato** under Template.
3. **Change Repository** to `potato:local`. (The template points at upstream's published image
   for Unraid's Apps tab.) Unraid then says "not available" for updates, which is expected for a
   local image.
4. Fill in the form:
   - **Password:** choose the password you'll use to sign in.
   - **Media**, **Movies** and **TV:** the shares that hold your videos, for example
     `/mnt/user/media`, or `/mnt/user/Movies` and `/mnt/user/TV`. Fill in at least one and leave
     the others empty. Use folders that already exist, because Unraid creates the ones that don't.
     Potato can only shrink videos in folders it can write to, so leave **Access Mode** (under
     **Edit**) on Read/Write.
   - **Work folder:** a folder on a fast pool (an SSD), for example `/mnt/cache/potato-work`. If
     your pool isn't called `cache`, use its name instead. Potato encodes videos there. It needs
     free space of about twice the size of the biggest video you shrink.
   - **Graphics:** leave `/dev/dri` in place if your server has Intel or AMD graphics (most Intel
     CPUs have it built in). If it has neither, tap **Remove** next to it, or potato won't start.
     For NVIDIA, see "Use your graphics chip" below.
   - **Web UI:** the port for potato's page. Change `8383` if something else uses it.
5. Tap **Apply**, then open potato from the Docker tab (its icon → **WebUI**) and sign in.

Potato runs as `nobody:users` with Unraid's usual permissions, like the rest of your shares, so
you don't need to set PUID, PGID or UMASK.

### Without the template

Add the container by hand: **Docker** tab → **Add Container**, **Name** `potato`, **Repository**
`potato:local`, then one line for each of these with **Add another Path, Port, Variable, Label or
Device**:

| Config Type | Name | Container value | Host value |
| --- | --- | --- | --- |
| Port | Web UI | `5000` | `8383` (any free port) |
| Variable | Password | Key `POTATO_PASSWORD` | the password you'll sign in with |
| Path | Config | `/config` | `/mnt/user/appdata/potato` |
| Path | Work folder | `/work` | `/mnt/cache/potato-work` |
| Path | Movies | `/data/Movies` | `/mnt/user/Movies` |
| Path | TV | `/data/TV` | `/mnt/user/TV` |
| Device | Graphics | `/dev/dri` | (Intel or AMD graphics only) |

Add one Path under `/data` for each share you want potato to see. Name them as you like.

## Install with Docker (any Linux server or NAS)

You need Docker on a 64-bit Intel or AMD (x86-64) machine. Build the image straight from GitHub:

```sh
docker build -t potato:local https://github.com/klppl/potatoes.git#main
```

Then create the container with your own folders on the left of each `:`, and open
`http://your-server:8383`:

```sh
docker run -d --name potato --restart unless-stopped \
  -p 8383:5000 \
  -e POTATO_PASSWORD=choose-a-password \
  -e PUID=1000 -e PGID=1000 -e UMASK=022 \
  -v /srv/potato/config:/config \
  -v /srv/potato/work:/work \
  -v /media/Movies:/data/Movies \
  -v /media/TV:/data/TV \
  --device /dev/dri \
  potato:local
```

Or with Docker Compose (`docker compose up -d --build`):

```yaml
services:
  potato:
    build: https://github.com/klppl/potatoes.git#main
    image: potato:local
    container_name: potato
    restart: unless-stopped
    ports:
      - "8383:5000"
    environment:
      POTATO_PASSWORD: choose-a-password
      PUID: "1000"
      PGID: "1000"
      UMASK: "022"
    volumes:
      - /srv/potato/config:/config
      - /srv/potato/work:/work
      - /media/Movies:/data/Movies
      - /media/TV:/data/TV
    devices:
      - /dev/dri:/dev/dri
```

- **PUID and PGID** are the user and group that will own the files potato writes. Use your own:
  run `id` on the server and copy the `uid` and `gid` numbers. The defaults (99 and 100) suit
  Unraid.
- **UMASK** `022` makes new files writable by their owner only. The default `000` (Unraid's
  convention) makes them writable by everyone.
- **/config** holds potato's database and settings. Keep it, or you lose your settings, the
  trash and the statistics.
- **/work** should be on a fast drive (an SSD) with free space of about twice the size of the
  biggest video you shrink. Without `/work`, potato works as a file manager only.
- **/data/…**: mount each media folder under `/data`. Add `:ro` to one you want potato to look at
  but never change.
- Leave out `--device /dev/dri` (or `devices:`) if the machine has no Intel or AMD graphics.

To update, build the image again and create the container again. Your settings stay in `/config`.

## Shrinking videos

<img src="screenshots/shrink.png" width="32%" align="right" alt="Shrinking a whole TV show: the potato dialog with a preset">

1. Find a video or a folder and tap its **potato** button (on a phone, tap **⋯** first). You can
   also select several items with **Select**.
2. Pick a preset. **x265 · Balanced** is a good start. Then tap **Shrink**.
3. A card at the bottom shows the progress. **Details**, or the potato button at the top right,
   lists the queue with Cancel buttons, and what finished until you clear it.

For each video, potato makes a smaller copy in the work folder and checks it. If the copy is at
least 5% smaller (you can change this), it takes the original's place. The original is renamed
`name.old` and goes to the trash. It's deleted after 8 hours (Options → Delete after), and until
then you can restore it from the trash button at the top. While a video is being shrunk, the
original stays where it is and can still be played.

Which preset?

- **x265** plays on nearly every TV, phone, tablet and media player from the last several years.
  Pick it if you're not sure.
- **AV1** makes even smaller files, but it takes longer to make, and older devices can't play it.
- **Balanced** is hard to tell from the original on a TV. **Smaller files** saves more, and you
  may notice the difference on a big screen. **Higher quality** saves less.
- **Keep quality** is for videos you care about. It encodes slowly on the processor (10-bit x265,
  quality 18), keeps HDR10 colours, skips videos whose bitrate is already low, and then compares
  the new file with the original. If the picture-quality score (VMAF) is under the minimum in
  Options (95 at first), the original is kept. Duplicate it and turn on **Film grain** for grainy
  films.
- **720p for phones and tablets** also lowers the resolution, for videos you only watch on small
  screens.

<br clear="right">

**Options → Potato** lets you choose the default preset and make your own: duplicate one, then
change it. Each preset has:

- **Encoder:** **Automatic** uses a graphics chip when potato found one (except for presets with
  film grain or a quality check, which stay off Intel and AMD chips), **CPU only** always uses the
  processor, and **GPU only** never falls back to it.
- **Keep HDR10**, **Check picture quality after shrinking**, **Skip videos whose bitrate is already
  low** and **Skip videos already in this codec**, as switches.

Things to know:

- Shrinking is slow on a processor: a 2-hour movie can take a few hours on a small server, and
  Keep quality much longer. A graphics chip does it in minutes. By default potato runs at the
  lowest priority, so the rest of the server comes first.
- Videos that are already x265 (with an x265 preset) or AV1 (with an AV1 preset) are skipped.
  Presets with the low-bitrate skip also skip videos under the limits in Options (8 Mb/s for 4K,
  3 for 1080p, 1.5 for 720p, 0.5 below that).
- Dolby Vision, HDR10+ and HLG videos are skipped, because their colours wouldn't survive. HDR10
  is kept only by x265 presets on the processor with **Keep HDR10** on (such as Keep quality).
- Audio tracks, subtitles and chapters are kept. MP4 and MKV files stay MP4 and MKV. Other
  formats (AVI, WMV…) become MKV.
- Potato only shrinks videos in folders it can write to.

## Shrink the least watched first

Potato can ask [Tautulli](https://tautulli.com) which videos on your Plex server nobody watches.

1. In **Options → Tautulli**, fill in Tautulli's URL (as potato's container reaches it) and its API
   key.
2. Under **Plex path → potato path**, add a line for each Plex library folder, for example
   `/media/Movies` → `/data/Movies`. Plex and potato usually see the same files under different
   names; this tells potato which is which. **Test connection** checks a few files in each library.
3. Save, then open **Least watched** and tap **Refresh**. Potato goes through your movies and
   episodes in the background (allow a few minutes per thousand videos).

The list puts never-played videos first, then the ones played longest ago, bigger files first
when it's a tie. Each one shows a rough saving: 35% for H.264 and older formats, 10% for HEVC and
AV1. Pick a preset and shrink one video, or **Queue top** for the first few.

**Automatically shrink least watched** does this on its own: it refreshes the list once a day and
keeps up to **Queue limit** videos queued, with the **Automatic preset**. It uses the same minimum
saving, checks and trash as when you shrink by hand, and doesn't try the same unchanged file twice.

- Use HTTPS if Tautulli is on another network. Potato sends the key in a header, and puts it in the
  address only for older Tautulli versions that need it, so turn off query logging on any proxy in
  front of those.
- A key saved in Options is kept in potato's database: protect your config folder and its backups.
  With `POTATO_TAUTULLI_API_KEY` set, set `POTATO_TAUTULLI_URL` too; both are then locked in
  Options.
- Plex paths must be absolute Unix paths, without `;` or `=`. Folders without a line are skipped.

## Statistics

Tap the total at the bottom of any page. The Statistics page shows how much potato saved in all,
the number of videos and the average saving, then saved per month for the last year, per library
folder, per codec (H.264 → x265 and so on) and per preset, and the ten biggest savings. It also
counts the videos left as they were, with the most common reasons, and the time spent, per GB on
the graphics chip and on the processor. With Tautulli connected, it adds a rough estimate of what
the least-watched videos could still save.

Potato keeps one short line per finished video for this page. Unlike the job lists, these lines
aren't removed by **Keep history for**. A database from before this page existed starts with the
shrinks it still lists; earlier savings count in the total but not in the details.

## Use your graphics chip

A graphics chip shrinks videos many times faster than the processor, with files a little bigger
at the same quality. You don't need to set anything up in potato. When it starts, it tests every
graphics chip it can see, and **Options → Hardware encoding** says what it found. Some chips can
make x265 but not AV1. Potato then makes AV1 on the processor. If the chip fails on a video,
potato shrinks that video on the processor instead (unless the preset says **GPU only**).

Potato can only see a chip that you give to the container:

- **Intel or AMD** (including the graphics built into most Intel CPUs): add the device
  `/dev/dri`. On Unraid that's **Add another Path, Port, Variable, Label or Device** → Config
  Type **Device**, value `/dev/dri`. With Docker it's `--device /dev/dri`.
- **NVIDIA**: on Unraid, install the **Nvidia Driver** plugin first. Then add
  `--runtime=nvidia` to Extra Parameters (Advanced View) and a Variable `NVIDIA_VISIBLE_DEVICES`
  set to `all`. With Docker, install the NVIDIA Container Toolkit and use
  `--runtime=nvidia -e NVIDIA_VISIBLE_DEVICES=all`.

Restart potato after adding a chip.

## Configuration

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

The table is made from `settings.py` with `python3 dev/env-table.py`, and a test checks that every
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

## The file manager

- **Delete** puts an item in the trash (the trash button at the top right). It's really deleted
  after the delay set in Options, and until then you can restore it. **Delete now** skips the wait.
- **Select** (next to Filters) lets you pick several items to copy, move, delete or shrink
  together. Copies and moves run in the background with a progress card. Nothing is ever
  overwritten: if a name is taken, the new item gets a number, as in `file (1).txt`.
- **The ⋯ button** on a file or folder opens everything you can do with it: copy, move, shrink or
  delete. For a video, its format is at the bottom: length, codec, resolution, audio and
  subtitles.
- If the main page would show nothing but one mounted folder, potato opens that folder instead.
- **Upload** and **New folder** appear in folders potato can write to. An upload waits in the work
  folder until it's complete, and is refused if there isn't enough room for it.
- **The ruler button** at the top right turns sizes on and off for the whole app. They're off at
  first, because adding up folders on a big library takes a while and can wake sleeping disks. With
  sizes on, every file and folder shows its size, and you can sort by **Largest** once potato has
  counted the folders in the background.
- **Filters** shows hidden files and items in the trash.
- **Log** shows everything potato did: deletes, shrinks, copies, sign-ins and errors.

## The trash, and how potato keeps your files safe

- The web page never deletes, moves or overwrites anything itself. It only records what you asked
  for. A separate background process, `worker.py`, does the work after checking that each file is
  still the one you picked (same size and date). It's the only code in potato that deletes, moves
  or replaces files: the image build fails if such code turns up anywhere else.
- Deleted items wait in the trash for the delay in Options (8 hours at first), and you can restore
  them until then. A shrunk video's original waits there as `name.old`.
- A shrunk video replaces the original only if it has a video track, the same length, is smaller by
  the minimum saving, passes the picture-quality check when the preset has one, and only if the
  original hasn't changed in the meantime. The new file is copied next to the original under a
  hidden name first, and then swapped in with two renames, so the name never holds a half-written
  file.
- If potato restarts in the middle of a job, it finishes a swap that was under way or cleans up the
  work folder and starts that video over.
- A folder with another mounted volume inside can't be deleted or moved, so nothing reaches into
  that volume by accident.
- If your array has no parity, the trash is your only undo: keep **Delete after** long enough to
  notice a problem.

## Security

- There's one password, and anyone who has it can change everything in the folders you map. Map only
  the folders potato needs.
- potato uses plain HTTP. Don't open its port to the internet: from outside, use a VPN, or a reverse
  proxy with HTTPS that passes on the `Host` or `X-Forwarded-Host` header. Behind a proxy, potato
  sees every visitor as one address, so ten wrong passwords stop all new sign-ins for 15 minutes.
- Signing out ends that device's sign-in for good. Changing the password signs every device out.

## Development

To try local changes, build the image with `docker build -t potato:local .` and recreate the
container.

- `app.py` is the web app (Flask, served by gunicorn). `worker.py` is the background process, the
  only code that deletes, moves or overwrites files. `run.py` starts both, switches to PUID:PGID,
  and copies their output to the Log page. `check_delete_isolation.py` runs during the build and
  fails it if code that deletes, moves or overwrites files appears anywhere but `worker.py`
  (subfolders included; `tests/` and virtual environments are skipped).
- `media.py` builds the ffmpeg commands and the picture-quality check, `presets.py` holds the
  presets, `hardware.py` finds graphics chips, `tautulli.py` talks to Tautulli, `figures.py` adds
  up the Statistics page, `settings.py` holds the options, `volumes.py` knows which folders are
  mounted, and `db.py` holds the SQLite database.
- `requirements.txt` pins the exact Python packages: raise the versions there to update them.
- `dev/run-dev.sh` runs a test copy, `potato-dev`, on port 8384 with no password
  (`POTATO_DEV=1`). `dev/mock-media.sh` fills a test folder with tiny real videos, pictures and
  subtitles (`reset` starts it over). Both read your folders from `dev/dev.env`: copy
  `dev/dev.env.example` to `dev/dev.env` and set them there. git ignores `dev.env`, so your paths
  stay on your machine. On a Mac with Apple silicon, set `DOCKER_DEFAULT_PLATFORM=linux/amd64`
  first: the image is built for x86-64.
- `dev/env-table.py` prints the table under Configuration from `settings.py`.
- `tests/fixtures/tautulli/server.py` is a small fake Tautulli for the tests and for trying the
  Least watched page by hand.
- `unraid/potato.xml` is the template for Unraid's Apps tab, `unraid/icon.svg` the icon (`icon.png`
  is made from it, 512 × 512), and `ca_profile.xml` the page about the project in Apps. They point
  at upstream.
- `screenshots/` holds the pictures on this page, made from the test copy with invented files.

### Running the tests

You need Python 3.13 or later and ffmpeg (with x265) on your PATH. From the repository folder:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
python3 check_delete_isolation.py
```

The tests use temporary folders and tiny videos made with ffmpeg, never your media. They cover the
code that replaces and deletes files (shrinking, the swap with the original, recovering after a
restart, the trash and `check_delete_isolation.py`), keep quality, Tautulli, the statistics, and
this README's links and variables.

## Credit and license

Potato was made by [stlxiii](https://github.com/stlxiii/potato); this fork adds the features listed
at the top. Both are free to use, change and share under the [MIT License](LICENSE). The Docker
image also contains other software, such as ffmpeg and VMAF, with licenses of their own.
