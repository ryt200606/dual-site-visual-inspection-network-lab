"""Fetch the published teaching dataset, or use an existing official release ZIP."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
import urllib.request

from prepare_kolektorsdd import ARCHIVE, build

HERE = Path(__file__).resolve().parent
EXPECTED = "65dc621693418585de9c4467d1340ea7958a6181816f0dc2883a1e8b61f9d4dc"


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


def already_installed(target):
    manifest = target / "manifest.json"
    if not manifest.is_file():
        return False
    data = json.loads(manifest.read_bytes())
    return data.get("source_archive_sha256") == EXPECTED and len(data["items"]) == 399 and all(
        (target / row[field]).is_file() and sha(target / row[field]) == row[checksum]
        for row in data["items"] for field, checksum in (("file","sha256"),("mask","mask_sha256"))
    )


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive",type=Path,help="Use a previously downloaded official ZIP")
    parser.add_argument("--output",type=Path,default=HERE / "kolektorsdd")
    args=parser.parse_args()
    if already_installed(args.output):
        print("Verified 399 JPEG/mask pairs in the existing dataset.")
        return
    with tempfile.TemporaryDirectory(prefix="ksdd-release-") as tmp:
        archive=args.archive or Path(tmp)/"KolektorSDD.zip"
        if not args.archive:
            req=urllib.request.Request(ARCHIVE,headers={"User-Agent":"DualSiteCoursework/1.0"})
            with urllib.request.urlopen(req,timeout=60) as result, archive.open("wb") as output:
                while chunk:=result.read(1024*1024):
                    output.write(chunk)
        if sha(archive)!=EXPECTED:
            raise ValueError("Official release digest differs. Check the source archive before importing.")
        build(archive,args.output)


if __name__=="__main__":
    main()
