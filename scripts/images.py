#!/usr/bin/env python3
"""Read images.toml, the list of images this repo builds and publishes.

Used as a module by the tests and as a CLI by the build scripts and CI:

    images.py list                 image names, one per line
    images.py matrix               CI matrix JSON: [{"image": ..., "kind": ...}]
    images.py get IMAGE FIELD      one field of an image (e.g. kind, definition)
    images.py artifacts IMAGE      that image's artifact file names
"""

import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGES_TOML = ROOT / "images.toml"
KINDS = {"ipa", "esp"}


def load() -> dict[str, dict]:
    with IMAGES_TOML.open("rb") as f:
        images = tomllib.load(f)["images"]
    for name, image in images.items():
        if image.get("kind") not in KINDS:
            raise SystemExit(f"{IMAGES_TOML}: {name}: kind must be one of {KINDS}")
        if not image.get("artifacts"):
            raise SystemExit(f"{IMAGES_TOML}: {name}: no artifacts listed")
        if image.get("require") and image.get("require_in") not in image["artifacts"]:
            raise SystemExit(
                f"{IMAGES_TOML}: {name}: require_in must name one of its artifacts"
            )
        if (
            image["kind"] == "ipa"
            and not (ROOT / image.get("definition", "")).is_file()
        ):
            raise SystemExit(f"{IMAGES_TOML}: {name}: definition file not found")
    return images


def get(name: str) -> dict:
    images = load()
    if name not in images:
        raise SystemExit(f"unknown image {name!r}; known: {', '.join(images)}")
    return images[name]


def main(argv: list[str]) -> None:
    match argv:
        case ["list"]:
            print("\n".join(load()))
        case ["matrix"]:
            print(
                json.dumps(
                    [
                        {"image": name, "kind": image["kind"]}
                        for name, image in load().items()
                    ]
                )
            )
        case ["get", name, field]:
            value = get(name).get(field)
            if value is None:
                raise SystemExit(f"{name} has no field {field!r}")
            print(value)
        case ["artifacts", name]:
            print("\n".join(get(name)["artifacts"]))
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
