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
    <td align="center"><a href="data/screenshots/lighttable.png"><img src="data/screenshots/lighttable.png" width="260" alt="The light table: bursts opened, a soft photo pointed out"></a></td>
    <td align="center"><a href="data/screenshots/story-wall.png"><img src="data/screenshots/story-wall.png" width="260" alt="The story wall: photos, quotes and slips of paper laid out in chapters"></a></td>
  </tr>
  <tr>
    <td align="center">Media</td>
    <td align="center">Light table</td>
    <td align="center">Story wall</td>
  </tr>
  <tr>
    <td align="center"><a href="data/screenshots/budget.png"><img src="data/screenshots/budget.png" width="260" alt="The budget of a reportage, in several currencies"></a></td>
    <td align="center"><a href="data/screenshots/paper-edit.png"><img src="data/screenshots/paper-edit.png" width="260" alt="A paper edit made of sentences of an interview"></a></td>
    <td align="center"><a href="data/screenshots/notes.png"><img src="data/screenshots/notes.png" width="260" alt="The notes of a day, with voice memos transcribed"></a></td>
  </tr>
  <tr>
    <td align="center">Budget</td>
    <td align="center">Paper edit</td>
    <td align="center">Notes, text and voice</td>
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
  **report** of each day past, with its best photos.
- **End of the day**: a checklist of what is left to do before you sleep.
- **Map** with categorised pins (meeting points, checkpoints, lodging,
  danger…) and the GPS tracks of the trip.
- **Budget** in any currency, with receipts attached and an expense report.
- **Notes** in rich text, tied to a day, and **voice memos** transcribed on
  the computer; a note can be exported for LibreOffice or as Markdown.
- **Files** for contracts, permits, scans, tracks, and everything else.
- **People** met and/or interviewed: their role, phone, e-mail, social
  networks and languages. Their faces
  are recognised in the photos: Carnet suggests who is who, and takes their
  picture from their highest-rated photo. Those who asked to remain anonymous
  are flagged everywhere and left out of deliveries.
- **Interpreter**: an offline conversation with someone who speaks another
  language, each sentence transcribed and translated on the computer; it
  can be kept in the day's notes.
- **Border mode**: a project can be sealed in an encrypted vault and removed
  from the computer before a checkpoint, optionally with a decoy opened by a
  second passphrase.

## Photography

- **Light table**: a dark, full-screen culling view with Lightroom-style
  keyboard shortcuts for stars, rejects and colour labels; bursts are
  stacked as one image, and blurry photos are flagged. Hard photos can be
  blurred on the screen.
- **Story wall**: arrange your photos and quotes on a wall, to find the
  order of the story. A photo opens from there in your RAW developer, or
  in another application.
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

- **Transcription** of interviews on the computer (whisper.cpp), with
  **translation** (Gemma) and **speaker recognition** (sherpa-onnx); a
  click on a sentence plays it, quotes go to the day's notes, subtitles
  can also be exported as SRT.
- **Search** by the words and by their meaning, in the open project: the
  interviews, notes and captions nearest a question, in any language.
- **Facts to check**: the figures, dates and institutions mentioned in
  speech or writing, to tick before writing.
- **Derush**: in the evening, the videos and sounds of the day on one
  page, to keep or leave with the keyboard; in the interviews, the
  sentences to keep, markers, and the sound of the recorder placed under
  that of the camera. What was kept opens in DaVinci Resolve Studio: a
  bin a day, markers and a timeline.
- **Paper edit**: sentences picked from the transcripts and put in
  order, then exported as an EDL or a Final Cut 7 XML for DaVinci
  Resolve and Premiere, with subtitles that follow the edit.

## In your workflow

- **Import** from a memory card, a phone or a camera plugged in by USB,
  or a folder: days to import chosen,
  every copy verified, files sorted by date and kind. Files added by hand
  into the project's folders are offered too, and moved ones are
  followed. The summary counts the photos, finds the soft ones, and says
  when the card must be kept.
- **Checks**: videos cut short or unreadable, sounds clipped, too low,
  silent or without their microphone, in one window, to see and hear
  where it goes wrong.
- **Media** by day: photos, RAW files, videos and sounds, with captions,
  tags, people, places, shot types and ratings; batch editing; a local AI
  can suggest a caption by looking at the picture and knowing the
  context. Places are named from GPS, photos geolocated from the
  track. Filtered by category, stars and colour labels.
- **Cloud**: the project copied to your own server (SSH,
  Nextcloud, Samba, FTP…) during the trip, encrypted when the server
  belongs to someone else, and synchronised between the field laptop
  and the computer at home.
- **Copies**: Carnet knows where each media exists (this computer, the
  server, your backup disks) and copies the missing ones by itself onto
  each backup disk plugged in, verified; it warns you when a photo exists
  in only one place.
- **Privacy**: a password lock, local AI models only, and backups that
  hold everything but the original media.
- **Integrity checks**: files damaged since import are found and
  reported.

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
libadwaita, GStreamer, Tesseract (French and English) and the other runtime
libraries, and can be copied to
another x86_64 Linux machine and made executable:

    chmod +x Carnet-VERSION-x86_64.AppImage
    ./Carnet-VERSION-x86_64.AppImage

The large optional AI programs and their models (whisper.cpp, llama.cpp and
sherpa-onnx) are not embedded; Carnet can still use versions installed on the
target machine. The AppImage contains update information for GitHub releases;
publish the adjacent `.zsync` file in the same release to enable them.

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
