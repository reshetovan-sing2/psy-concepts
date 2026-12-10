#!/usr/bin/env python3
"""Build and install reviewed Behance captures from a local JSON manifest."""

import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WEBP_LIMIT = 16383
CAPTURE = re.compile(r"(\d+)-behance-(\d+)(-hero)?\.webp")
PROJECT = re.compile(r"[1-9]\d*")


def read_registry(directory):
    with (directory / "registry.csv").open(encoding="utf-8", newline="") as file:
        reader = csv.reader(file)
        if next(reader, None) != ["project_id", "status"]:
            raise ValueError("registry.csv must have columns project_id,status")
        rows = list(reader)
    if any(len(row) != 2 or not PROJECT.fullmatch(row[0]) for row in rows):
        raise ValueError("Invalid project ID or row in registry.csv")
    if len({row[0] for row in rows}) != len(rows):
        raise ValueError("Duplicate project IDs in registry.csv")
    captures = {}
    numbers = set()
    heroes = set()
    for file in directory.iterdir():
        match = CAPTURE.fullmatch(file.name)
        if not match:
            continue
        number, project_id, hero = match.groups()
        number = int(number)
        if hero:
            heroes.add((number, project_id))
            continue
        if number in numbers or project_id in captures:
            raise ValueError(f"Duplicate capture number or ID: {file.name}")
        captures[project_id] = number
        numbers.add(number)
    if any(captures.get(project_id) != number for number, project_id in heroes):
        raise ValueError("A hero has no matching full capture")
    if {pid for pid, status in rows if status == "saved"} != captures.keys():
        raise ValueError("Saved IDs and full WebP filenames disagree")
    return rows, max(numbers, default=0), set(captures)


def next_numbers(directory, ids):
    rows, last, captures = read_registry(directory)
    if not 1 <= len(ids) <= 10 or len(set(ids)) != len(ids):
        raise ValueError("A batch must contain one to ten unique project IDs")
    if any(not PROJECT.fullmatch(pid) or pid in captures for pid in ids):
        raise ValueError("Invalid ID or project already saved")
    return rows, [f"{n:02d}-behance-{pid}" for n, pid in enumerate(ids, last + 1)]


def registry_bytes(rows, ids):
    pending = set(ids)
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["project_id", "status"])
    for pid, status in rows:
        writer.writerow([pid, "saved" if pid in pending else status])
        pending.discard(pid)
    writer.writerows((pid, "saved") for pid in ids if pid in pending)
    return output.getvalue().encode("utf-8")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_image(spec, base, background):
    path = (base / spec["path"]).resolve()
    if "seconds" in spec:
        timestamp = float(spec["seconds"])
        if not math.isfinite(timestamp) or timestamp < 0:
            raise ValueError("Video timestamp must be a finite, nonnegative number")
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-nostdin", "-ss", str(timestamp), "-i",
             str(path), "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"],
            check=True, capture_output=True, timeout=90,
        )
        path = io.BytesIO(result.stdout)
    with Image.open(path) as image:
        index = spec.get("frame")
        if getattr(image, "is_animated", False) and index is None:
            raise ValueError(f"Choose a frame for animated asset {spec['path']}")
        if index is not None:
            image.seek(index)
        if min(image.size) < 2:
            raise ValueError(f"Image looks like a lazy-loading placeholder: {spec['path']}")
        if "A" in image.getbands() or "transparency" in image.info:
            layer = Image.new("RGBA", image.size, background)
            layer.alpha_composite(image.convert("RGBA"))
            return layer.convert("RGB")
        return image.convert("RGB")


def layout(project, base, width, bg):
    frames = []
    scales = []
    y = 0.0
    for block in project["blocks"]:
        gap = float(block.get("gap_after", 0))
        if not math.isfinite(gap) or gap < 0:
            raise ValueError("gap_after must be finite and nonnegative")
        if "text" in block:
            height = float(block["height"])
            if not math.isfinite(height) or height <= 0:
                raise ValueError("Text block height must be finite and positive")
            frames.append((y, block))
        else:
            items = block["images"]
            if not items:
                raise ValueError("An image block must contain at least one image")
            height = 0.0
            for spec in items:
                frame = load_image(spec, base, bg)
                w = float(spec.get("width", width))
                x = float(spec.get("x", (width - w) / 2))
                if not all(map(math.isfinite, (w, x))) or w <= 0 or x < 0 or x + w > width:
                    raise ValueError("Image lies outside the canvas")
                h = frame.height * w / frame.width
                height = max(height, h)
                scales.append(frame.width / w)
                frames.append((y, (x, w, h, frame)))
        y += height + gap
    if not frames:
        raise ValueError("No author blocks found")
    return frames, y, min(scales, default=1)


def draw_text(draw, width, top, scale, block):
    size = float(block.get("size", 20))
    if not math.isfinite(size) or size <= 0:
        raise ValueError("Text size must be finite and positive")
    font = ImageFont.truetype("DejaVuSans.ttf", max(1, round(size * scale)))
    margin = round(width * 0.08)
    align = block.get("align", "left")
    if align not in {"left", "center"}:
        raise ValueError("Text align must be left or center")
    lines = []
    for paragraph in block["text"].split("\n"):
        line = ""
        for word in paragraph.split():
            candidate = f"{line} {word}" if line else word
            if line and draw.textlength(candidate, font=font) > width - 2 * margin:
                lines.append(line)
                line = word
            else:
                line = candidate
        lines.append(line)
    if any(draw.textlength(line, font=font) > width - 2 * margin for line in lines):
        raise ValueError("An unbroken text run is wider than the block")
    step = max(1, round(size * scale * 1.4))
    if step * len(lines) > round(float(block["height"]) * scale):
        raise ValueError("Increase height for a text block that would be clipped")
    for index, line in enumerate(lines):
        x = margin if align == "left" else (width - draw.textlength(line, font=font)) / 2
        draw.text((x, top + index * step), line, font=font, fill=block.get("color", "#696969"),
                  anchor="lt")


def save_webp(image, path, lossless=False):
    if max(image.size) > WEBP_LIMIT:
        raise ValueError(f"WebP dimensions exceed {WEBP_LIMIT}: {path.name}")
    image.save(path, format="WEBP", lossless=lossless, quality=95, method=5)
    with Image.open(path) as output:
        output.load()
        if output.size != image.size or (lossless and output.tobytes() != image.tobytes()):
            raise ValueError(f"Output verification failed: {path.name}")


def build_project(project, stem, base, target):
    width = float(project.get("canvas_width", 1058))
    bg = project.get("background", "#ffffff")
    if not math.isfinite(width) or width <= 0:
        raise ValueError("canvas_width must be finite and positive")
    frames, height, scale = layout(project, base, width, bg)
    scale = min(scale, WEBP_LIMIT / max(width, height))
    canvas = Image.new("RGB", (max(1, round(width * scale)), max(1, round(height * scale))), bg)
    draw = ImageDraw.Draw(canvas)
    for y, item in frames:
        if isinstance(item, dict):
            draw_text(draw, canvas.width, round(y * scale), scale, item)
            continue
        x, w, h, frame = item
        left, top = round(x * scale), round(y * scale)
        size = (max(1, round((x + w) * scale) - left), max(1, round((y + h) * scale) - top))
        image = frame if frame.size == size else frame.resize(size, Image.Resampling.LANCZOS)
        canvas.paste(image, (left, top))
    save_webp(canvas, target / f"{stem}.webp")
    if not project.get("hero"):
        return
    pieces = []
    for spec in project["hero"]:
        frame = load_image(spec, base, bg)
        box = spec.get("crop", (0, 0, frame.width, frame.height))
        x1, y1, x2, y2 = box
        if any(type(value) is not int for value in box) or not (0 <= x1 < x2 <= frame.width and 0 <= y1 < y2 <= frame.height):
            raise ValueError("Hero crop lies outside source pixels")
        pieces.append(frame.crop(box))
    if len({piece.width for piece in pieces}) != 1:
        raise ValueError("Hero slices must have the same pixel width")
    hero_height = sum(piece.height for piece in pieces)
    if max(pieces[0].width, hero_height) > WEBP_LIMIT:
        raise ValueError("Hero must fit WebP without resizing")
    hero = Image.new("RGB", (pieces[0].width, hero_height), bg)
    y = 0
    for piece in pieces:
        hero.paste(piece, (0, y))
        y += piece.height
    save_webp(hero, target / f"{stem}-hero.webp", lossless=True)


def build(directory, manifest, output):
    if output.exists():
        raise ValueError(f"Build directory already exists: {output}")
    projects = json.loads(manifest.read_text(encoding="utf-8"))["projects"]
    ids = [str(project["id"]) for project in projects]
    registry = directory / "registry.csv"
    original = digest(registry)
    rows, stems = next_numbers(directory, ids)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".behance-build-") as temp:
        stage = Path(temp)
        for project, stem in zip(projects, stems):
            try:
                build_project(project, stem, manifest.parent, stage)
            except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
                raise ValueError(f"{stem}: {exc}") from exc
        if digest(registry) != original:
            raise ValueError("Repository registry changed during build")
        files = {file.name: digest(file) for file in sorted(stage.glob("*.webp"))}
        (stage / "batch.json").write_text(json.dumps(
            {"ids": ids, "base_registry": original, "files": files}, indent=2
        ) + "\n", encoding="utf-8")
        (stage / "registry.csv").write_bytes(registry_bytes(rows, ids))
        stage.rename(output)
    print(f"{len(ids)} projects, {len(files) - len(ids)} heroes: {output}")


def install(directory, output):
    plan = json.loads((output / "batch.json").read_text(encoding="utf-8"))
    registry = directory / "registry.csv"
    lock = directory / ".behance-batch.lock"
    lock.touch(exist_ok=False)
    try:
        rows, stems = next_numbers(directory, plan["ids"])
        allowed = {f"{stem}{suffix}.webp" for stem in stems for suffix in ("", "-hero")}
        required = {f"{stem}.webp" for stem in stems}
        files = plan["files"]
        if not required <= files.keys() <= allowed or digest(registry) != plan["base_registry"]:
            raise ValueError("Batch does not match the current registry")
        updated = registry_bytes(rows, plan["ids"])
        if (output / "registry.csv").read_bytes() != updated:
            raise ValueError("Staged registry does not match the batch")
        installed = []
        with tempfile.TemporaryDirectory(dir=directory, prefix=".behance-install-") as temp:
            stage = Path(temp)
            for name, expected in files.items():
                path = stage / name
                path.write_bytes((output / name).read_bytes())
                if digest(path) != expected:
                    raise ValueError(f"Staged file changed after build: {name}")
            staged_registry = stage / "registry.csv"
            staged_registry.write_bytes(updated)
            try:
                for name in files:
                    destination = directory / name
                    os.link(stage / name, destination)
                    installed.append(destination)
                if digest(registry) != plan["base_registry"]:
                    raise ValueError("Repository registry changed during install")
                staged_registry.replace(registry)
            except BaseException:
                for path in installed:
                    path.unlink()
                raise
    finally:
        lock.unlink()
    print(f"Installed {len(plan['ids'])} projects and their registry in {directory}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path, default=Path("screenshots"))
    commands = parser.add_subparsers(dest="command", required=True)
    build_cmd = commands.add_parser("build", help="Render a batch in a new staging directory")
    build_cmd.add_argument("manifest", type=Path)
    build_cmd.add_argument("output", type=Path)
    install_cmd = commands.add_parser("install", help="Install a visually reviewed batch")
    install_cmd.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "build":
            build(args.screenshots, args.manifest, args.output)
        else:
            install(args.screenshots, args.output)
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
