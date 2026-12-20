<img src="unraid/icon.png" alt="" width="96">

# potatoes

**Shrink the videos you want to keep but don't need in top quality.**

Potato re-encodes videos to x265 or AV1 in the background, often to half the size or less, and
puts the originals in a trash that empties on its own after a few hours. It runs in Docker and you
use it from a browser, on a phone, tablet or computer.

This is a fork of [stlxiii/potato](https://github.com/stlxiii/potato) that adds:

- **Least watched first:** connect Tautulli and potato lists what nobody watches, never played
  first. It can keep a few of them queued on its own.
- **Keep quality:** slow, high-quality x265 that keeps HDR10, then a picture-quality check (VMAF)
  that keeps the original if the new file doesn't look close enough.
- **Low-bitrate skip:** videos that are already lean for their resolution are left alone.
- **Statistics:** what potato saved, per month, library, codec and preset.
- **Encoder per preset:** graphics chip, processor, or automatic.

<p align="center">
  <img src="screenshots/tablet.png" width="97%" alt="A folder of movies on a tablet, with one being shrunk">
</p>

## Install

There's no published image, so build it on your server (x86-64):

```sh
docker build -t potato:local https://github.com/klppl/potatoes.git#main
docker run -d --name potato --restart unless-stopped -p 8383:5000 \
  -e POTATO_PASSWORD=choose-a-password \
  -v /srv/potato/config:/config -v /srv/potato/work:/work \
  -v /media/Movies:/data/Movies -v /media/TV:/data/TV \
  --device /dev/dri \
  potato:local
```

Then open `http://your-server:8383`.

- **/data/…**: your media folders. Add `:ro` to one potato should only look at.
- **/work**: a fast drive with free space of about twice your biggest video.
- **/config**: the database, settings and statistics. Keep it.
- **--device /dev/dri**: Intel or AMD graphics. Leave it out if you have none. For NVIDIA, use
  `--runtime=nvidia -e NVIDIA_VISIBLE_DEVICES=all`.
- Outside Unraid, set `PUID`, `PGID` (from `id`) and `UMASK=022`.

**Unraid:** build the image as above in the terminal, copy `unraid/potato.xml` to
`/boot/config/plugins/dockerMan/templates-user/my-potato.xml`, then **Add Container** → potato and
set **Repository** to `potato:local`. To update, build again and **Apply**.

## Use

- **Shrink:** tap the potato button on a video or folder and pick a preset.
- **Least watched:** in **Options → Tautulli**, add Tautulli's URL and API key, and a line for
  each Plex folder (`/media/Movies` → `/data/Movies`). **Test connection** checks the mappings.
  Then open **Least watched** and tap **Refresh**.
- **Statistics:** tap the "Saved …" line at the bottom of any page.

Every option can also be set with a variable, which then wins: see
[CONFIGURATION.md](CONFIGURATION.md).

## Safety

- Only `worker.py` deletes, moves or replaces files; the build fails if such code shows up anywhere
  else.
- A new file replaces the original only if it has the same length, is smaller by the minimum
  saving, passes the quality check when the preset has one, and the original hasn't changed.
- Originals wait in the trash (8 hours by default) as `name.old`, and you can restore them until
  then. Without array parity, that's your only undo.
- One password, plain HTTP: don't open the port to the internet.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest && python3 check_delete_isolation.py
```

The tests use temporary folders and tiny ffmpeg clips, never your media. `dev/run-dev.sh` runs a
test copy on port 8384 (copy `dev/dev.env.example` to `dev/dev.env` first; on Apple silicon set
`DOCKER_DEFAULT_PLATFORM=linux/amd64`). After changing an option, run `python3 dev/env-table.py`
and update [CONFIGURATION.md](CONFIGURATION.md).

## Credit and license

Potato is by [stlxiii](https://github.com/stlxiii/potato). Both are MIT licensed
([LICENSE](LICENSE)). The image also contains ffmpeg and VMAF, under their own licenses.
