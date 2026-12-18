#!/bin/sh
# Fills the test folder with small but real media files for testing potato-dev.
# Runs inside a throwaway Alpine container (see mock-media.sh), with the folder's parent at /w.
#   make-mock-media.sh        create the folder; refuses if it already has files
#   make-mock-media.sh reset  delete the folder and create it again
set -e
M="/w/${MOCK:-MockMedia}"
if [ "$1" = "reset" ]; then
  rm -rf "$M"
elif [ -d "$M" ] && [ -n "$(ls -A "$M")" ]; then
  echo "$M already has files. Run with: reset" >&2
  exit 1
fi

apk add -q --no-cache ffmpeg

n=0
ff() { ffmpeg -nostdin -loglevel error -y "$@"; }
# vid PATH [seconds]: a tiny H.264/AAC clip (or MPEG-4 for .avi); each one is tinted differently.
vid() {
  n=$((n + 1)); d=${2:-2}; mkdir -p "$(dirname "$1")"
  case "$1" in
    *.avi) ff -f lavfi -i "testsrc=size=160x90:rate=10:duration=$d" -vf "hue=h=$((n * 37 % 360))" \
             -c:v mpeg4 -q:v 20 "$1" ;;
    *) ff -f lavfi -i "testsrc=size=160x90:rate=10:duration=$d" -f lavfi -i "sine=frequency=$((200 + n * 20)):duration=$d" \
          -vf "hue=h=$((n * 37 % 360))" -c:v libx264 -preset ultrafast -crf 40 -pix_fmt yuv420p \
          -c:a aac -b:a 16k -shortest "$1" ;;
  esac
}
img() { mkdir -p "$(dirname "$1")"; ff -f lavfi -i "${3:-smptebars}=size=$2" -frames:v 1 "$1"; }
mp3() { mkdir -p "$(dirname "$1")"; ff -f lavfi -i "sine=frequency=$2:duration=3" -c:a libmp3lame -b:a 32k "$1"; }
srt() {
  cat > "$1" <<EOF
1
00:00:00,000 --> 00:00:01,000
Mock subtitle for $(basename "$1")

2
00:00:01,000 --> 00:00:02,000
Second line.
EOF
}

# Movies
D="$M/Movies/Alpha Test (2001)"
vid "$D/Alpha Test (2001) {tmdb-900001} MOCK.mkv" 3
srt "$D/Alpha Test (2001).en.srt"
img "$D/poster.jpg" 200x300 testsrc
img "$D/fanart.jpg" 320x180
D="$M/Movies/Beta Run (1999)"
vid "$D/Beta Run (1999) {tmdb-900002} MOCK.mp4"
vid "$D/Extras/Behind the Scenes.mkv" 1
vid "$D/Extras/Trailer.mp4" 1
printf 'Mock movie for testing potato.\nSource: generated.\n' > "$D/info.txt"
vid "$M/Movies/Café d'Été (2010)/Café d'Été (2010).mkv"
vid "$M/Movies/[Brackets] & Ampersands #1 (2015)/[Brackets] & Ampersands #1 (2015).mkv"
vid "$M/Movies/Old Format (1985)/Old Format (1985).avi"
vid "$M/Movies/Two Parts (2005)/Two Parts (2005) - pt1.mkv"
vid "$M/Movies/Two Parts (2005)/Two Parts (2005) - pt2.mkv"
mkdir -p "$M/Movies/Empty Folder (2022)"
vid "$M/Movies/.Hidden Movie (2000)/Hidden Movie (2000).mkv"
ln -s "Alpha Test (2001)" "$M/Movies/Link to Alpha Test"

# Bigger clips for potato (shrinking): detailed, high bitrate H.264, so x265 and AV1 have room to save
big() {
  mkdir -p "$(dirname "$1")"
  ff -f lavfi -i "mandelbrot=size=640x360:rate=24" -f lavfi -i "sine=frequency=330:duration=$2" -t "$2" \
     -c:v libx264 -preset ultrafast -crf 14 -pix_fmt yuv420p -c:a aac -b:a 128k "$1"
}
big "$M/Movies/Potato Test (2024)/Potato Test (2024).mkv" 20
srt "$M/Movies/Potato Test (2024)/Potato Test (2024).en.srt"
big "$M/Movies/Potato Test MP4 (2024)/Potato Test MP4 (2024).mp4" 15
ff -f lavfi -i "mandelbrot=size=640x360:rate=24" -t 10 -c:v mpeg4 -q:v 2 "$M/Movies/Potato Test AVI (1999).avi"
# Embedded subtitles and a second audio track (MKV keeps them all; MP4 keeps its mov_text and AC-3)
mkdir -p "$M/Movies/Subs Test (2020)" "$M/Movies/Subs MP4 (2020)" "$M/Movies/Already HEVC (2020)"
S=/tmp/subs.srt; srt "$S"
ff -f lavfi -i "mandelbrot=size=640x360:rate=24" -f lavfi -i "sine=frequency=330:duration=12" \
   -f lavfi -i "sine=frequency=500:duration=12" -i "$S" -t 12 -map 0 -map 1 -map 2 -map 3 \
   -c:v libx264 -preset ultrafast -crf 14 -c:a:0 aac -c:a:1 ac3 -c:s srt \
   -metadata:s:s:0 language=eng -metadata:s:a:1 language=fre "$M/Movies/Subs Test (2020)/Subs Test (2020).mkv"
ff -f lavfi -i "mandelbrot=size=640x360:rate=24" -f lavfi -i "sine=frequency=330:duration=12" -i "$S" -t 12 \
   -map 0 -map 1 -map 2 -c:v libx264 -preset ultrafast -crf 14 -c:a ac3 -c:s mov_text "$M/Movies/Subs MP4 (2020)/Subs MP4 (2020).mp4"
# Already HEVC: skipped when "Skip videos already in this codec" is on
ff -f lavfi -i "mandelbrot=size=640x360:rate=24" -t 8 -c:v libx265 -preset ultrafast -crf 20 -x265-params log-level=error \
   "$M/Movies/Already HEVC (2020)/Already HEVC (2020).mkv"
rm -f "$S"

# TV
D="$M/TV/Mock Show (2010)"
mkdir -p "$D"; printf 'title: Mock Show\nyear: 2010\n' > "$D/.plexmatch"
img "$D/poster.jpg" 200x300 testsrc2
for e in 1 2 3 4 5 6; do vid "$D/Season 1/Mock.Show.S01E0$e.Episode.$e.720p.WEB.h264-MOCK.mkv" 1; done
for e in 1 2 3 4; do vid "$D/Season 2/Mock.Show.S02E0$e.Episode.$e.720p.WEB.h264-MOCK.mkv" 1; done
vid "$D/Specials/Mock.Show.S00E01.Christmas.Special.mkv" 1
D="$M/TV/Another Series (2021)/Season 01"
for e in 1 2 3; do
  vid "$D/Another Series - S01E0$e - Part $e.mp4" 1
  srt "$D/Another Series - S01E0$e - Part $e.en.srt"
done

# Music
D="$M/Music/Mock Artist/Mock Album (2020)"
mp3 "$D/01 - Low Tone.mp3" 220
mp3 "$D/02 - Middle Tone.mp3" 440
mp3 "$D/03 - High Tone.mp3" 880
img "$D/cover.jpg" 300x300 rgbtestsrc

# Downloads: loose files and odd cases
D="$M/Downloads"
vid "$D/Some.Release.Name.2024.720p.WEB.x264-MOCK.mkv"
vid /tmp/part.mkv 3; head -c 4000 /tmp/part.mkv > "$D/Unfinished.Download.mkv.part"
printf 'Mock release notes.\n' > "$D/readme.nfo"
printf 'Plain text notes.\nLine two.\n' > "$D/notes.txt"
head -c 6148 /dev/urandom > "$D/.DS_Store"
head -c 2048 /dev/urandom > "$D/Thumbs.db"
mkdir -p "$D/Deep/Nested/Folders/Five/Levels"
printf 'Found me.\n' > "$D/Deep/Nested/Folders/Five/Levels/deep-file.txt"
printf 'A long name.\n' > "$D/A file with a very long name that keeps going and going to see how the list wraps or cuts it off on a small phone screen.txt"
printf '' > "$D/empty-file.txt"

# Same owner and modes as Unraid's shares (nobody:users)
chown -R -h 99:100 "$M"
find "$M" -type d -exec chmod 777 {} +
find "$M" -type f -exec chmod 666 {} +
echo "Made $(find "$M" -type f | wc -l) files, $(du -sh "$M" | cut -f1) in all."
