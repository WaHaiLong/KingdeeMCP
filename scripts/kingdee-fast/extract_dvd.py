"""Extract the official Kingdee DVD zip with GBK filenames.

The V9.2 enterprise zip stores Chinese names in GBK. The default zip decoder
turns those names into mojibake, and the installer then fails to find
Resources\\安装图片_01.png.
"""
import argparse
import os
import sys
import zipfile


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--zip", required=True)
    parser.add_argument("--dest", required=True)
    args = parser.parse_args()

    if not os.path.isfile(args.zip):
        print("missing zip:", args.zip, file=sys.stderr)
        return 2

    os.makedirs(args.dest, exist_ok=True)
    with zipfile.ZipFile(args.zip, metadata_encoding="gbk") as archive:
        archive.extractall(args.dest)
        names = archive.namelist()

    marker = os.path.join(
        args.dest,
        "K3Cloud_DVD_9.2_ENT",
        "KDSetup",
        "Resources",
        "安装图片_01.png",
    )
    print("entries", len(names))
    print("image_ok", os.path.isfile(marker))
    if not os.path.isfile(marker):
        print("missing", marker, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
