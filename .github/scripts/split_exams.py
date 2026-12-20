"""Split the repository's combined JLPT books using their dated M4A chapters."""
import json
import re
import subprocess
import uuid
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from lxml import etree as xml

OUTPUT = Path("exams")
COUNTS = {"N1": 31, "N2": 32, "N3": 31}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def probe(path):
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_streams", "-show_chapters", "-of", "json", str(path),
    ]))


def chapters(info, level):
    marks = info["chapters"]
    require(len(marks) == COUNTS[level], f"Unexpected chapter count for {level}")
    stream = info["streams"][0]
    require(stream["codec_name"] == "aac", "Expected AAC audio")
    starts = [round(float(m["start_time"]) * 1000) for m in marks]
    starts.append(round(float(stream["duration"]) * 1000))
    require(starts[0] == 0 and starts == sorted(set(starts)), "Invalid timestamps")
    for i, mark in enumerate(marks):
        # Two N3 titles use YYYY年M月 instead of YYYY.MM.
        title = mark["tags"]["title"]
        match = re.match(r"^(\d{4})[.年](\d{1,2})月?\s+" + level + r"\b", title)
        require(match, f"Unknown chapter: {title}")
        date = f"{match[1]}-{int(match[2]):02d}"
        yield date, starts[i], starts[i + 1]


def milliseconds(stamp):
    h, m, s, ms = map(int, re.split("[:,]", stamp))
    return ((h * 60 + m) * 60 + s) * 1000 + ms


def clock(ms):
    seconds, ms = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{ms:03}"


def subtitles(path):
    cues = []
    for block in path.read_text(encoding="utf-8-sig").strip().split("\n\n"):
        number, timing, text = block.split("\n", 2)
        require(int(number) == len(cues) + 1, f"Cue order in {path}")
        a, b = map(milliseconds, timing.split(" --> "))
        cues.append((a, b, text))
    return cues


def write_srt(path, cues, start, end):
    with path.open("w", encoding="utf-8", newline="\n") as out:
        for i, (a, b, text) in enumerate(cues, 1):
            require(start <= a < b <= end, f"{path}: cue {i} outside chapter")
            out.write(f"{i}\n{clock(a-start)} --> {clock(b-start)}\n{text}\n\n")
    restored = [(a + start, b + start, s) for a, b, s in subtitles(path)]
    require(restored == cues, f"Subtitle round trip failed for {path}")


def serialize(node):
    return xml.tostring(node, encoding="UTF-8", xml_declaration=True)


def write_book(src, path, date, offset):
    """Keep the original pages, images and styles, with session-local navigation."""
    def read(name):
        return src.read("EPUB/" + name)

    pages = [f"{date}-p{i}.xhtml" for i in range(1, 6)]
    files = {}
    numbers = []
    for name in pages:
        page = xml.fromstring(read(name))
        for node in page.iterfind(".//*[@data-cue]"):
            numbers.append(int(node.get("data-cue")))
            node.set("data-cue", str(len(numbers)))
        files[name] = serialize(page)
    require(numbers and numbers == list(range(offset + 1, offset + len(numbers) + 1)),
            f"Non-contiguous EPUB cue IDs for {path}")

    # N1 uses CSS background figures. N2 and N3 reference images in XHTML.
    markup = b"\n".join(files.values()).decode()
    css = []
    for line in read("style.css").decode().splitlines(keepends=True):
        rule = re.match(r"^\.(jlpt-image-\d+) .*url\(", line)
        if rule and not re.search(r"\b" + rule[1] + r"\b", markup):
            continue
        css.append(line)
    files["style.css"] = "".join(css).encode()
    images = set(re.findall(r'<img\b[^>]*\bsrc="([^"]+)"', markup))
    images.update(re.findall(r'url\("([^"]+)"\)', "".join(css)))
    for image in images:
        files[image] = read(image)

    package = xml.fromstring(read("package.opf"))
    metadata = package.find("{*}metadata")
    ident = metadata.find("{*}identifier")
    ident.text = uuid.uuid5(uuid.UUID(ident.text), date).urn
    title = metadata.find("{*}title")
    title.text = title.text.replace("2010–2026", date)
    nav = xml.fromstring(read("nav.xhtml"))
    nav.find(".//{*}title").text = title.text
    toc = nav.find(".//{*}nav/{*}ol")
    ncx = xml.fromstring(read("toc.ncx"))
    ncx.find(".//{*}meta[@name='dtb:uid']").set("content", ident.text)
    ncx.find("{*}docTitle/{*}text").text = title.text
    nav_map = ncx.find("{*}navMap")
    for parent, child, attr in [(toc, "a", "href"), (nav_map, "content", "src")]:
        for entry in list(parent):
            if entry.find("{*}" + child).get(attr).split("#")[0] != pages[0]:
                parent.remove(entry)
        require(len(parent) == 1, f"Missing navigation in {path}")
    for i, point in enumerate(nav_map.iterfind(".//{*}navPoint"), 1):
        point.set("playOrder", str(i))
    files["nav.xhtml"] = serialize(nav)
    files["toc.ncx"] = serialize(ncx)

    manifest = package.find("{*}manifest")
    spine = package.find("{*}spine")
    ids = {}
    for item in list(manifest):
        if item.get("href") in files:
            ids[item.get("id")] = item.get("href")
        else:
            manifest.remove(item)
    for ref in list(spine):
        if ref.get("idref") not in ids:
            spine.remove(ref)
    require(set(ids.values()) == set(files), f"Missing resource in {path}")
    require([ids[ref.get("idref")] for ref in spine] == pages, f"Wrong spine in {path}")
    files["package.opf"] = serialize(package)

    with ZipFile(path, "w") as out:
        out.writestr(ZipInfo("mimetype"), b"application/epub+zip", ZIP_STORED)
        out.writestr(ZipInfo("META-INF/container.xml"), src.read("META-INF/container.xml"), ZIP_DEFLATED)
        for name, data in sorted(files.items()):
            out.writestr(ZipInfo("EPUB/" + name), data, ZIP_DEFLATED)
    with ZipFile(path) as book:
        require(book.testzip() is None, f"ZIP CRC failure in {path}")
        documents = {n: xml.fromstring(book.read("EPUB/" + n)) for n in pages}
        for doc, tag, key in [(nav, "a", "href"), (ncx, "content", "src")]:
            targets = [x.get(key).partition("#") for x in doc.iterfind(".//{*}" + tag)]
            require([t[0] for t in targets] == [pages[0], *pages], f"Bad TOC in {path}")
            for name, _, anchor in targets:
                require(not anchor or documents[name].find(f".//*[@id='{anchor}']") is not None,
                        f"Missing {anchor} in {name}")
        local = [int(x.get("data-cue")) for d in documents.values()
                 for x in d.iterfind(".//*[@data-cue]")]
        require(local == list(range(1, len(numbers) + 1)), f"Cue mismatch in {path}")
    return len(numbers), images


def copy_audio(src, dest, start, end, level, date):
    # Stream copy retains the encoded AAC. MP4 edit lists handle sub-frame seeks.
    seek = ["-ss", f"{start / 1000:.3f}"] if start else []
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", *seek, "-i", str(src),
        "-t", f"{(end-start) / 1000:.3f}", "-map", "0:a:0", "-c:a", "copy",
        "-map_metadata", "-1", "-map_chapters", "-1",
        "-metadata", f"title=JLPT {level} 聴解 {date}", "-metadata", f"album=JLPT {level} 聴解",
        "-movflags", "+faststart", "-f", "ipod", str(dest),
    ], check=True)
    stream = probe(dest)["streams"][0]
    duration = float(stream["duration"]) * 1000
    require(stream["codec_name"] == "aac" and abs(float(stream["start_time"])) < .001,
            f"Wrong audio format or offset for {dest}")
    require(abs(duration - (end - start)) <= 25, f"Duration mismatch for {dest}: {duration} ms")
    return duration


def split(level):
    src, = Path(".").glob(f"JLPT {level} * audiobook/*.m4a")
    cues = subtitles(src.with_suffix(".srt"))
    offset = 0
    dates = []
    used = set()
    with ZipFile(src.with_suffix(".epub")) as book:
        for date, start, end in chapters(probe(src), level):
            base = OUTPUT / level / date / f"JLPT-{level}-{date}"
            base.parent.mkdir(parents=True, exist_ok=False)
            count, images = write_book(book, base.with_suffix(".epub"), date, offset)
            used.update(images)
            subset = cues[offset:offset + count]
            require(len(subset) == count, f"Missing cues for {base}")
            write_srt(base.with_suffix(".srt"), subset, start, end)
            duration = copy_audio(src, base.with_suffix(".m4a"), start, end, level, date)
            require(subset[-1][1] - start <= duration + 1, f"Last subtitle exceeds audio in {base}")
            print(f"{level} {date}: {count} cues, {len(images)} figures, {duration/1000:.3f}s")
            dates.append(date)
            offset += count
        require(offset == len(cues), f"Unused subtitles in {level}")
        require(used == {n[5:] for n in book.namelist() if n.endswith((".jpg", ".png"))},
                f"Missing illustrations for {level}")
    return dates


def main():
    sessions = {level: split(level) for level in COUNTS}
    lines = [
        "# JLPT listening by exam date", "",
        "Open a session and download all three matching files into the same folder. "
        "The M4A contains the audio, the EPUB contains the five question sections, "
        "and the SRT follows the audio from the start of that session.", "",
        "Each link opens the exam folder. A dash means the combined book has no session for that date.", "",
        "| Exam | N1 | N2 | N3 |", "| --- | --- | --- | --- |",
    ]
    for date in sorted(set().union(*sessions.values())):
        links = [f"[{level}]({level}/{date}/)" if date in dates else "—"
                 for level, dates in sessions.items()]
        lines.append("| " + " | ".join([date, *links]) + " |")
    (OUTPUT / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Verified {sum(map(len, sessions.values()))} sets.")


if __name__ == "__main__":
    main()
