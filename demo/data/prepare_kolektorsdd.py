"""Import the official fine-annotation release without re-encoding any source file."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import zipfile

from PIL import Image

SOURCE = "https://www.vicos.si/resources/kolektorsdd/"
ARCHIVE = "https://data.vicos.si/datasets/KSDD/KolektorSDD.zip"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def build(archive, output):
    items = []
    with zipfile.ZipFile(archive) as dataset:
        names = sorted(n for n in dataset.namelist() if re.fullmatch(r"kos\d{2}/Part\d+\.jpg", n))
        for name in names:
            mask_name = name[:-4] + "_label.bmp"
            frame, labels = dataset.read(name), dataset.read(mask_name)
            with Image.open(io.BytesIO(frame)) as photo, Image.open(io.BytesIO(labels)) as mask:
                if photo.format != "JPEG" or mask.format != "BMP" or photo.size != mask.size:
                    raise ValueError(name)
                bbox = mask.convert("L").getbbox()
                width, height = photo.size
            for rel, data in ((name, frame), (mask_name, labels)):
                path = output / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            items.append(dict(id=name[:-4], file=name, mask=mask_name, sha256=digest(frame),
                              mask_sha256=digest(labels), bytes=len(frame), verdict="NG" if bbox else "OK",
                              width=width, height=height, defect_bbox=bbox))
    if len(items) != 399 or sum(r["verdict"] == "NG" for r in items) != 52:
        raise ValueError("Frame and annotation counts differ from the official KSDD release.")
    index = dict(dataset="Kolektor Surface-Defect Dataset", short_name="KolektorSDD",
                 attribution="Kolektor Group d.o.o.; Domen Tabernik, Samo Šela, Jure Skvarč, Danijel Skočaj",
                 source=SOURCE, source_archive=ARCHIVE, source_archive_sha256=digest(archive.read_bytes()),
                 license="CC BY-NC-SA 4.0", license_url="https://creativecommons.org/licenses/by-nc-sa/4.0/",
                 paper="https://doi.org/10.1007/s10845-019-01476-x",
                 label_rule="NG if the original fine-annotation mask contains a nonzero pixel, otherwise OK.",
                 items=items)
    # The frozen course manifest was produced on Windows. Keep its exact fingerprint across hosts.
    encoded = (json.dumps(index, ensure_ascii=False, indent=2) + "\n").replace("\n", "\r\n")
    (output / "manifest.json").write_bytes(encoded.encode("utf-8"))
    print(f"{len(items)} original JPEGs / 52 NG / 347 OK; ZIP SHA-256 {index['source_archive_sha256']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", default=Path(__file__).resolve().parent / "kolektorsdd", type=Path)
    args = parser.parse_args()
    build(args.archive, args.output)
