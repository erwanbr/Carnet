# <img src="data/icons/hicolor/scalable/apps/io.github.erwanbr.Carnet.svg" alt="" width="64" align="absmiddle"> Carnet

A notebook for photojournalists and video journalists on the go!

It covers every aspect of the framework, from the very first day
of preparation right through to delivery of the story, including
every day spent in the field.

Carnet runs on the reporter's own computer (GNU/Linux, GNOME,
GTK 4 and libadwaita), works offline, can automatically sync
media and metadata, and is powered by AI models that help you
work — with privacy in mind and full control over the delivered
images.

![The Dashboard of a reportage: the day's agenda, overdue tasks, what is coming up](data/screenshots/dashboard.png)

<table>
  <tr>
    <td align="center"><a href="data/screenshots/media.png"><img src="data/screenshots/media.png" width="260" alt="The media of a reportage, and the details of a photo"></a></td>
    <td align="center"><a href="data/screenshots/budget.png"><img src="data/screenshots/budget.png" width="260" alt="The budget of a reportage, in several currencies"></a></td>
    <td align="center"><a href="data/screenshots/notes.png"><img src="data/screenshots/notes.png" width="260" alt="The notes of a day, with voice memos transcribed"></a></td>
  </tr>
  <tr>
    <td align="center">Media</td>
    <td align="center">Budget</td>
    <td align="center">Notes, text and voice</td>
  </tr>
  <tr>
    <td align="center"><a href="data/screenshots/lighttable.png"><img src="data/screenshots/lighttable.png" width="260" alt="The light table: bursts opened, a soft photo pointed out"></a></td>
    <td align="center"><a href="data/screenshots/story-wall.png"><img src="data/screenshots/story-wall.png" width="260" alt="The story wall: photos laid out in chapters"></a></td>
    <td align="center"><a href="data/screenshots/derush.png"><img src="data/screenshots/derush.png" width="260" alt="An interview in Derush: the sentences kept, their translation, the markers"></a></td>
  </tr>
  <tr>
    <td align="center">Light table</td>
    <td align="center">Story wall</td>
    <td align="center">Derush</td>
  </tr>
</table>

## Preparing the story

- **Projects** with dates, places, tags and a cover; tiles or a list,
  searchable, sorted by status (upcoming, in progress, finished).
- **Safety**: travel documents and expiry dates (passport, visa,
  accreditation, insurance), with warnings before you leave.
- A project deleted by mistake can be brought back for 30 days.

## In the field

- **Dashboard** of the day: agenda of events and tasks, browsed day by day,
  copied to GNOME Calendar and its task list, with reminders (an event
  moved or a task ticked there, or on the phone, changes here too); the
  sun, the golden hour and, if you turn it on, the weather; a
  **report** of each day past, with its best photos. The day is drawn hour by
  hour, from its photos, events and light.
- **End of the day**: a checklist of what is left to do before you sleep.
- **Maps**: the route of each day, stop by stop where several photos were
  taken, with the GPS tracks and categorised pins (meeting points,
  checkpoints, lodging, danger…).
- **Budget** in any currency, with receipts attached and an expense report.
- **Notes** in rich text, tied to a day, and **voice memos** transcribed on
  the computer; a note can be exported for LibreOffice or as Markdown.
  Writing, recording and interpreting are all done beside the list.
- **Files** for contracts, permits, scans, tracks, and everything else.
- **People** met and/or interviewed: their role, phone, e-mail, social
  networks and languages. Their faces
  are recognised in the photos: Carnet suggests who is who, and takes their
  picture from their highest-rated photo. Those who asked to remain anonymous
  are flagged everywhere and left out of deliveries.
- **Interpreter**: an offline conversation with someone who speaks another
  language, each sentence transcribed (Cohere Nano or Whisper) and
  translated (Gemma) on the computer. Started once, it listens to both and
  finds who speaks by the language; what is said is written in a note of
  its own as it goes.
- **Border mode**: a project can be sealed in an encrypted vault and removed
  from the computer before a checkpoint, optionally with a decoy opened by a
  second passphrase.

## Photography

- **Light table**: a dark, full-screen culling view with Lightroom-style
  keyboard shortcuts for stars, rejects and colour labels; bursts are
  stacked as one image, and blurry photos are flagged. Hard photos can be
  blurred on the screen. **Pre-cull** suggests a first choice of a day:
  sharp, eyes open, well exposed, the best of each burst.
- **Story wall**: arrange your photos on a wall, to find the order of the
  story.
- **Metadata** written as the reporter works: XMP sidecars beside the
  photos imported, RAW or JPEG, which are never modified; IPTC and XMP
  inside the JPEGs delivered. Ratings, labels and keywords set in a RAW
  developer come back into Carnet. A photo taken in RAW+JPEG is shown once.
- **Delivery** of the developed JPEGs chosen by stars and labels,
  numbered, captioned from a template in the language you choose, as a
  folder or a zip; or sent to an agency by FTP or SFTP (even the RAW
  files, when nothing is developed yet); or offered to an editor as a PDF
  with rich text.

## Videography

- **Transcription** of interviews on the computer (Cohere Nano, or Whisper
  for the languages it does not know), with **translation** (Gemma) and
  **speaker recognition** (sherpa-onnx); a click on a sentence plays it,
  quotes go to the day's notes, subtitles can also be exported as SRT.
- **Search** by the words and by their meaning, in the open project: the
  interviews, notes and captions nearest a question, in any language.
- **Derush**: sort the videos and sounds from the keyboard, one at a time:
  kept or rejected, in and out, markers, category and tags, with what is
  said and its translation; then send them to DaVinci Resolve Studio.

## In your workflow

- **Import** from a memory card, a phone, a camera or a folder: days to
  import chosen, every copy verified, files sorted by date and kind.
  Files added by hand into the project's folders are offered too, and
  moved ones are followed.
- **Checks**: the integrity of each photo is checked, at the import and
  after. Videos cut short or out of focus, and sounds clipped, too low or
  silent, are pointed out too.
- **Media** by day: photos, RAW files, videos and sounds, with captions,
  tags, people, places, shot types and ratings; batch editing; a local AI
  can suggest a caption by looking at the picture and knowing the
  context. Places are named from GPS, photos geolocated from the
  track. Filtered by category, people, place, camera, lens, exposure,
  stars and colour labels.
- **Cloud**: the project copied to your own server (SSH,
  Nextcloud, Samba, FTP…) during the trip, encrypted when the server
  belongs to someone else, and synchronised between the field laptop
  and the computer at home. Followed in Storage & Cloud, from the
  Dashboard, with the copies on your disks.
- **Copies**: Carnet knows where each media exists (this computer, the
  server, your backup disks) and copies the missing ones by itself onto
  each backup disk plugged in, verified; it warns you when a photo exists
  in only one place.
- **Privacy**: a password lock, local AI models only (downloaded in
  Preferences › AI models), and backups that hold everything but the
  original media.

## Running it

From the source tree, with the system's Python (the Debian packages it
needs are listed at the top of `run`):

    ./run              # the application
    ./run list         # or any command below

Installing it:

    meson setup build --prefix=/usr && meson install -C build

Making a Debian package (its build dependencies are in `debian/control`):

    dpkg-buildpackage -us -uc -b

### AppImage

On an x86_64 Linux machine with Docker, build a self-contained AppImage with:

    ./packaging/appimage/build.sh

The image is written to `dist/Carnet-VERSION-x86_64.AppImage`. Docker uses an
Ubuntu 26.04 LTS build environment, so no compiler, Meson or GTK development
package is needed on the host. The resulting image includes Python, GTK 4,
libadwaita, GStreamer, Tesseract and the other runtime libraries, and can be
copied to another x86_64 Linux machine and made executable:

    chmod +x Carnet-VERSION-x86_64.AppImage
    ./Carnet-VERSION-x86_64.AppImage

The large optional AI programs and their models (whisper.cpp,
transcribe.cpp, llama.cpp and sherpa-onnx) are not embedded; Carnet can still
use versions installed on the target machine. The AppImage contains update
information for GitHub releases; publish the adjacent `.zsync` file in the
same release to enable them.

## Command line

Besides the GTK interface, `carnet` has a few commands meant for
automation (backups, synchronisation between machines). They never open a
window and work without a display.

    carnet list [--status in-progress|upcoming|finished|undated] [--json]
    carnet show PROJECT
    carnet export [-o FILE] [-p PROJECT]...
    carnet import FILE [--overwrite]
    carnet sync [--folder DIR]
    carnet password [--remove]

`PROJECT` is a numeric id or a (prefix of a) uuid. All commands accept
`--db PATH`; by default the database is `carnet/carnet.db` in
`$XDG_DATA_HOME` (`~/.local/share`).

`export` writes a zip archive (`carnet.json`, the cover images and the
project's files).
`import` merges an archive: projects are matched by uuid and an existing
project is only replaced when the archive holds a newer version (or with
`--overwrite`), so the same archive can be imported again safely.

Exit status: 0 on success, 1 on an error (reported on stderr), 2 on a usage
error.

`sync` synchronises with the other computers through the server chosen
in Preferences › Cloud, or through a shared folder given with `--folder`.
When the server is encrypted, its passphrase is read from the keyring or
from `CARNET_PASSPHRASE`. `password --remove` stops asking for a
forgotten password.

Example, nightly backup:

    carnet export -o /backup/carnet-$(date +%F).zip

The graphical application also accepts `--project ID` to open a project
directly.
