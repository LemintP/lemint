#!/usr/bin/env python3
"""Resize and convert site images to WebP, and sync references in index.html."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import NamedTuple

from PIL import Image, ImageOps

SUPPORTED_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
NON_WEBP_EXTS = {".jpg", ".jpeg", ".png"}


class ImageRule(NamedTuple):
    max_width: int
    max_height: int
    quality: int


ROOT_SPECS: dict[str, ImageRule] = {
    "icon": ImageRule(256, 256, 85),
    "icon_trs": ImageRule(256, 256, 85),
    "background": ImageRule(1920, 1920, 82),
}

THUMBNAIL_RULE = ImageRule(1280, 1280, 82)

INDEX_IMG_PATTERN = re.compile(
    r"""(['"])((?:thumbnails/[^'"?#\r\n]+|icon|icon_trs|background))\.(jpe?g|png|webp)(\?[^'"]*)?\1""",
    re.IGNORECASE,
)


def normalize_mode(im: Image.Image) -> Image.Image:
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        return im.convert("RGBA") if im.mode != "RGBA" else im
    if im.mode != "RGB":
        return im.convert("RGB")
    return im


def save_webp_atomic(im: Image.Image, dst: Path, quality: int, icc_profile: bytes | None) -> None:
    tmp = dst.with_name(f".{dst.name}.tmp")
    save_kwargs: dict[str, object] = {
        "format": "WEBP",
        "quality": quality,
        "method": 6,
    }
    if icc_profile is not None:
        save_kwargs["icc_profile"] = icc_profile

    try:
        im.save(tmp, **save_kwargs)
        tmp.replace(dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def collect_targets(root: Path) -> list[tuple[Path, ImageRule]]:
    targets: list[tuple[Path, ImageRule]] = []

    for child in sorted(root.iterdir()):
        if child.name.startswith(".") or not child.is_file():
            continue
        if child.suffix.lower() not in SUPPORTED_EXTS:
            continue
        rule = ROOT_SPECS.get(child.stem)
        if rule is not None:
            targets.append((child, rule))

    thumbs_dir = root / "thumbnails"
    if thumbs_dir.is_dir():
        for child in sorted(thumbs_dir.iterdir()):
            if child.name.startswith(".") or not child.is_file():
                continue
            if child.suffix.lower() in SUPPORTED_EXTS:
                targets.append((child, THUMBNAIL_RULE))

    return targets


def format_kb(num_bytes: int) -> str:
    return f"{num_bytes / 1024:.1f}KB"


def optimize_images(root: Path) -> tuple[int, int, int]:
    targets = collect_targets(root)
    non_webp_targets = [(p, r) for p, r in targets if p.suffix.lower() in NON_WEBP_EXTS]
    webp_targets = [(p, r) for p, r in targets if p.suffix.lower() == ".webp"]

    just_generated: set[Path] = set()
    total_before = 0
    total_after = 0
    processed_count = 0

    # Phase 1: Convert non-WebP images (.jpg, .jpeg, .png) to .webp and remove originals.
    for src, rule in non_webp_targets:
        orig_bytes = src.stat().st_size
        dst = src.with_suffix(".webp")

        with Image.open(src) as opened:
            icc_profile = opened.info.get("icc_profile")
            im = ImageOps.exif_transpose(opened)
            im = normalize_mode(im)
            if im.width > rule.max_width or im.height > rule.max_height:
                im.thumbnail((rule.max_width, rule.max_height), Image.Resampling.LANCZOS)
            out_size = im.size
            save_webp_atomic(im, dst, rule.quality, icc_profile)

        src.unlink()
        new_bytes = dst.stat().st_size
        just_generated.add(dst.resolve())

        total_before += orig_bytes
        total_after += new_bytes
        processed_count += 1

        saved_pct = 100.0 * (1.0 - new_bytes / orig_bytes) if orig_bytes else 0.0
        rel_src = src.relative_to(root)
        rel_dst = dst.relative_to(root)
        print(
            f"[converted] {rel_src} -> {rel_dst} ({out_size[0]}x{out_size[1]}): "
            f"{format_kb(orig_bytes)} -> {format_kb(new_bytes)} ({saved_pct:.1f}% saved)"
        )

    # Phase 2: Resize/rotate oversized existing .webp files (or normalize .WEBP suffix);
    # skip already-optimized .webp files untouched to stay strictly idempotent.
    for src, rule in webp_targets:
        if src.resolve() in just_generated:
            continue

        orig_bytes = src.stat().st_size
        dst = src.with_suffix(".webp")

        with Image.open(src) as opened:
            orientation = opened.getexif().get(274)
            needs_rotate = orientation not in (None, 1)
            icc_profile = opened.info.get("icc_profile")
            im = ImageOps.exif_transpose(opened)
            needs_resize = im.width > rule.max_width or im.height > rule.max_height

            if not needs_resize and not needs_rotate:
                if src.suffix != ".webp":
                    tmp = src.with_name(f".{dst.name}.rename.tmp")
                    src.rename(tmp)
                    tmp.replace(dst)
                    processed_count += 1
                    print(f"[renamed] {src.relative_to(root)} -> {dst.relative_to(root)}")
                continue

            im = normalize_mode(im)
            if needs_resize:
                im.thumbnail((rule.max_width, rule.max_height), Image.Resampling.LANCZOS)
            out_size = im.size
            save_webp_atomic(im, dst, rule.quality, icc_profile)

        if src != dst:
            src.unlink(missing_ok=True)

        new_bytes = dst.stat().st_size
        total_before += orig_bytes
        total_after += new_bytes
        processed_count += 1

        saved_pct = 100.0 * (1.0 - new_bytes / orig_bytes) if orig_bytes else 0.0
        rel_src = src.relative_to(root)
        rel_dst = dst.relative_to(root)
        print(
            f"[optimized] {rel_src} -> {rel_dst} ({out_size[0]}x{out_size[1]}): "
            f"{format_kb(orig_bytes)} -> {format_kb(new_bytes)} ({saved_pct:.1f}% saved)"
        )

    return processed_count, total_before, total_after


def sync_index_html(root: Path) -> bool:
    index_path = root / "index.html"
    if not index_path.is_file():
        return False

    with index_path.open("r", encoding="utf-8", newline="") as f:
        original = f.read()

    def replace_match(match: re.Match[str]) -> str:
        quote = match.group(1)
        stem_path = match.group(2)
        ext = match.group(3)
        query = match.group(4) or ""

        if ext != "webp" and (root / f"{stem_path}.webp").is_file():
            return f"{quote}{stem_path}.webp{query}{quote}"
        return match.group(0)

    updated = INDEX_IMG_PATTERN.sub(replace_match, original)
    if updated == original:
        return False

    with index_path.open("w", encoding="utf-8", newline="") as f:
        f.write(updated)
    print("[updated] index.html image paths synced to .webp")
    return True


def main() -> int:
    default_root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Optimize site images to WebP and update index.html.")
    parser.add_argument("--root", type=Path, default=default_root, help="Repository root directory.")
    args = parser.parse_args()

    root = args.root.resolve()
    processed_count, total_before, total_after = optimize_images(root)
    html_changed = sync_index_html(root)

    if total_before > 0:
        total_pct = 100.0 * (1.0 - total_after / total_before)
        print(
            f"Total ({processed_count} files): {format_kb(total_before)} -> "
            f"{format_kb(total_after)} ({total_pct:.1f}% saved)"
        )
    elif processed_count == 0 and not html_changed:
        print("No images or index.html references needed optimization.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
