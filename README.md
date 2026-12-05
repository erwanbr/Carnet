# <img src="data/icons/hicolor/scalable/apps/io.github.erwanbr.Carnet.svg" alt="" width="64" align="absmiddle"> Carnet

A notebook for photojournalists and video journalists, from the first
day of preparation to the delivery of the story. Carnet runs on the
reporter's own computer (GNOME, GTK 4 and libadwaita), works offline in
the field, and never sends anything anywhere unless asked to.

![The Dashboard of a reportage: the day's agenda, overdue tasks, what is coming up](data/screenshots/dashboard.png)

<table>
  <tr>
    <td align="center"><a href="data/screenshots/media.png"><img src="data/screenshots/media.png" width="260" alt="The media of a reportage, and the details of a photo"></a></td>
    <td align="center"><a href="data/screenshots/map.png"><img src="data/screenshots/map.png" width="260" alt="The map of a reportage: pins, the GPS track and the photos"></a></td>
    <td align="center"><a href="data/screenshots/lighttable.png"><img src="data/screenshots/lighttable.png" width="260" alt="The light table: bursts opened, a soft photo pointed out"></a></td>
  </tr>
  <tr>
    <td align="center">Media</td>
    <td align="center">Map</td>
    <td align="center">Light table</td>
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

## Preparing the reportage

- **Projects** with dates, places, tags and a cover; tiles or a list,
  searchable, sorted by status (upcoming, in progress, finished).
- **Shot list**: the pictures the story needs; Carnet tells which are still
  missing.
- **Safety**: travel documents and their expiry (passport, visa,
  accreditation, insurance) with warnings before leaving; "I'm safe"
  check-ins, watched over by the computer at home, which sends an alert
  when one is missed.

## In the field

- **Dashboard** of the day: agenda of events and tasks, browsed day by day,
  copied to GNOME Calendar and its task list, with reminders; the **report**
  of each day gone by, with its best photos.
- **Map** with categorised pins (meeting points, checkpoints, lodging,
  danger…) and the GPS tracks of the trip.
- **Budget** in any currency, with receipts attached and an expense report.
- **Notes** in rich text, tied to a day, and **voice memos** transcribed on
  the computer; a note can be exported for LibreOffice or as Markdown.
- **Files** for contracts, permits, scans, tracks, and everything else.
- **People** met and/or interviewed, their role and contact. Their faces
  are recognised in the photos: Carnet suggests who is who, and takes their
  picture from their best rated photo. Those who asked to stay anonymous
  are flagged everywhere and left out of deliveries.
- **Interpreter**: an offline conversation with someone who speaks another
  language, each sentence transcribed and translated on the computer; it
  can be kept in the day's notes.
- **Border mode**: a project can be sealed in an encrypted vault and removed
  from the computer before a checkpoint, optionally with a decoy that a
  second passphrase opens.

## Photography

- **Light table**: a dark, full-screen culling view with Lightroom-style
  keyboard shortcuts for stars, rejects and colour labels; bursts are
  stacked as one print, and soft photos are pointed out.
- **Metadata** written as the reporter works: XMP sidecars beside RAW
  files, IPTC and XMP inside JPEG files. Ratings, labels and keywords set in
  a RAW developer come back into Carnet.
- **Delivery** of the developed JPEGs chosen by stars and labels,
  numbered, captioned from a template, as a folder or a zip; or sent to
  an agency by FTP or SFTP; or offered to an editor as a PDF with rich
  text, the photos and a map of where they were taken.
- **Content credentials** (C2PA): signatures of the camera shown and
  kept, and a chain of provenance signed by the photographer on
  delivery.

## Videography

- **Transcription** of interviews on the computer (whisper.cpp), with
  **translation** (Gemma) and **speaker recognition** (sherpa-onnx); a
  click on a sentence plays it, quotes go to the day's notes, subtitles
  can also be exported as SRT.
- **Search** by the words and by their meaning, in the open project (in
  every project from the project manager): the interviews, notes and
  captions nearest a question, in any language.
- **Facts to check**: the figures, dates and institutions said or written,
  to tick before writing.
- **Paper edit**: sentences picked from the transcripts and put in
  order, then exported as an EDL or a Final Cut 7 XML for DaVinci
  Resolve and Premiere.

## In your workflow

- **Import** from a memory card or a folder: days to import chosen,
  every copy verified, files sorted by date and kind. Files dropped by hand
  into the project's folders are picked up too, and moved ones are
  followed.
- **Media** by day: photos, RAW files, videos and sounds, with captions,
  tags, people, places, shot types and ratings; batch editing; a caption
  can be suggested by a local AI that looks at the picture and knows the
  context. Places are named from the GPS, photos geolocated from the
  track. Filtered by stars and colour labels.
- **Cloud**: the project copied to a server of one's own (SSH,
  Nextcloud, Samba, FTP…) during the trip, encrypted when the server
  belongs to someone else, and synchronised between the laptop used in
  the field and the computer at home.
- **Copies**: Carnet knows where each media exists (this computer, the
  server, your backup disks) and copies the missing ones onto a disk,
  verified; it tells you when a photo exists in one place only.
- **Privacy**: a password lock, local AI models only, and backups that
  hold everything but the original media.
- **Integrity checks**: files damaged or rewritten since the import are
  found and reported.

## Running it

From the source tree, with the system's Python (the Debian packages it
needs are listed at the top of `run`):

    ./run              # the application
    ./run list         # or any command below

Installing it, for instance to make a Debian package:

    meson setup build --prefix=/usr && meson install -C build

### AppImage

On an x86_64 Linux machine with Docker, build a self-contained AppImage with:

    ./packaging/appimage/build.sh

The image is written to `dist/Carnet-VERSION-x86_64.AppImage`. Docker uses an
Ubuntu 26.04 LTS build environment, so no compiler, Meson or GTK development
package is needed on the host. The resulting image includes Python, GTK 4,
libadwaita, GStreamer and the other runtime libraries, and can be copied to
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
    carnet checkin [--hours N | --stop]
    carnet guard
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
in Preferences › Cloud. `checkin` says "I'm safe" until the next
check-in; `guard`, run by a systemd timer on the computer at home,
sends an alert when a check-in did not come. `password --remove` stops
asking for a forgotten password.

Example, nightly backup:

    carnet export -o /backup/carnet-$(date +%F).zip

The graphical application also accepts `--project ID` to open a project
directly.
