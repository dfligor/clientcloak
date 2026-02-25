"""
Header/footer image extraction, replacement, and restoration for .docx files.

Legal documents commonly embed company logos in headers and footers, which
reveal client identities and defeat the purpose of cloaking. This module:

1. **Extracts** images from header/footer parts (``word/header*.xml``,
   ``word/footer*.xml``), recording their binary content and relationship
   metadata.
2. **Replaces** those images with a small "[Logo Removed]" placeholder PNG
   in the .docx ZIP, preserving the drawing XML structure and layout.
3. **Restores** original images during uncloaking by decoding base64 data
   from the mapping file back into the ZIP.

Only images that are **exclusively** referenced by header/footer parts are
touched. If an image file (e.g. ``word/media/image1.png``) is shared between
a header and the document body, it is left alone (conservative).

All operations follow the existing ZIP-level pattern used by ``comments.py``
and ``metadata.py``: read the saved .docx as a ZIP, modify entries, write
a new ZIP. No new dependencies — uses ``zipfile``, ``base64``,
``xml.etree.ElementTree`` (stdlib) and ``defusedxml`` (already a dep).
"""

from __future__ import annotations

import base64
import logging
import re
import zipfile
from io import BytesIO
from pathlib import Path

from defusedxml.ElementTree import fromstring as _safe_fromstring

from .models import ImageMapping

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# XML namespace URIs
# ---------------------------------------------------------------------------

_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"

# Relationship type for images
_REL_TYPE_IMAGE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
)

# ---------------------------------------------------------------------------
# Placeholder image (200x60 gray PNG with "[Logo Removed]" text)
# Generated at dev time with Pillow, embedded as a constant.
# ---------------------------------------------------------------------------

_PLACEHOLDER_PNG_B64 = (
    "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"
)

_PLACEHOLDER_PNG: bytes | None = None


def _get_placeholder_image() -> bytes:
    """Return the placeholder PNG bytes (decoded once, cached)."""
    global _PLACEHOLDER_PNG
    if _PLACEHOLDER_PNG is None:
        _PLACEHOLDER_PNG = base64.b64decode(_PLACEHOLDER_PNG_B64)
    return _PLACEHOLDER_PNG


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def extract_header_footer_images(docx_path: str | Path) -> list[ImageMapping]:
    """
    Extract image references from header/footer parts of a .docx file.

    Opens the .docx as a ZIP, finds ``word/header*.xml`` and
    ``word/footer*.xml`` parts, parses their ``.rels`` files to map
    relationship IDs to media paths, and reads the image binaries.

    Images that are also referenced by the document body or other
    non-header/footer parts are **excluded** (conservative approach).

    Args:
        docx_path: Path to the .docx file.

    Returns:
        A list of :class:`ImageMapping` instances for each unique
        header/footer-exclusive image found.
    """
    docx_path = Path(docx_path)

    with zipfile.ZipFile(docx_path, "r") as zf:
        names = set(zf.namelist())

        # Step 1: Identify header/footer XML parts
        hf_parts = [
            n for n in names
            if re.match(r"word/(header|footer)\d*\.xml$", n)
        ]
        if not hf_parts:
            return []

        # Step 2: Build a cross-document usage map.
        # For each media file, track which part types reference it.
        media_usage = _build_media_usage_map(zf, names)

        # Step 3: For each header/footer, extract image references
        results: list[ImageMapping] = []
        seen_media: set[str] = set()

        for part_path in sorted(hf_parts):
            part_name = Path(part_path).stem  # e.g. "header1"
            rels_path = f"word/_rels/{Path(part_path).name}.rels"

            if rels_path not in names:
                continue

            # Parse relationships to find image targets
            rels_xml = zf.read(rels_path)
            image_rels = _parse_image_relationships(rels_xml)
            if not image_rels:
                continue

            # Parse the header/footer XML for drawing elements
            part_xml = zf.read(part_path)
            image_refs = _find_image_refs_in_xml(part_xml)

            for rel_id, media_target in image_rels.items():
                if rel_id not in image_refs:
                    continue

                # Resolve the media path relative to word/
                media_path = _resolve_media_path(media_target)

                if media_path in seen_media:
                    continue

                if media_path not in names:
                    logger.debug(
                        "Media file %s referenced by %s not found in ZIP.",
                        media_path, part_path,
                    )
                    continue

                # Safety: skip images used by non-header/footer parts
                if _is_shared_with_body(media_path, part_path, media_usage):
                    logger.debug(
                        "Skipping %s: shared with body/other parts.",
                        media_path,
                    )
                    continue

                # Read image binary and base64-encode
                image_bytes = zf.read(media_path)
                image_b64 = base64.b64encode(image_bytes).decode("ascii")

                # Get dimensions from drawing element
                width_emu, height_emu = image_refs[rel_id]

                # Infer content type
                content_type = _infer_content_type(media_path)

                results.append(ImageMapping(
                    location=part_name,
                    part_name=media_path,
                    content_type=content_type,
                    relationship_id=rel_id,
                    image_data_b64=image_b64,
                    width_emu=width_emu,
                    height_emu=height_emu,
                ))
                seen_media.add(media_path)

    return results


def replace_header_footer_images(
    input_path: str | Path,
    output_path: str | Path,
    image_mappings: list[ImageMapping],
) -> int:
    """
    Replace header/footer images with a placeholder PNG in the .docx ZIP.

    The drawing XML structure, relationships, and content types remain
    intact — only the binary image data in ``word/media/*`` is swapped.

    Args:
        input_path: Path to the source .docx file.
        output_path: Path for the modified .docx file (may equal input_path).
        image_mappings: List of :class:`ImageMapping` describing which
            media files to replace.

    Returns:
        The number of images replaced.
    """
    input_path = Path(input_path)
    output_path = Path(output_path)

    media_to_replace = {m.part_name for m in image_mappings}
    if not media_to_replace:
        return 0

    placeholder = _get_placeholder_image()
    input_bytes = input_path.read_bytes()
    replaced = 0

    buf = BytesIO()
    with zipfile.ZipFile(BytesIO(input_bytes), "r") as zin, \
         zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:

        for item in zin.infolist():
            if item.filename in media_to_replace:
                zout.writestr(item, placeholder)
                replaced += 1
            else:
                zout.writestr(item, zin.read(item.filename))

    output_path.write_bytes(buf.getvalue())
    return replaced


def restore_header_footer_images(
    input_path: str | Path,
    output_path: str | Path,
    image_mappings: dict[str, ImageMapping],
) -> int:
    """
    Restore original header/footer images during uncloaking.

    Decodes base64 image data from the mapping and writes it back into
    the .docx ZIP, replacing the placeholder.

    Args:
        input_path: Path to the cloaked .docx file.
        output_path: Path for the restored .docx file (may equal input_path).
        image_mappings: Dict of key -> :class:`ImageMapping` as stored in
            the mapping file's ``images`` field.

    Returns:
        The number of images restored.
    """
    input_path = Path(input_path)
    output_path = Path(output_path)

    if not image_mappings:
        return 0

    # Build lookup: media_path -> original bytes
    media_restore: dict[str, bytes] = {}
    for img in image_mappings.values():
        original_bytes = base64.b64decode(img.image_data_b64)
        media_restore[img.part_name] = original_bytes

    input_bytes = input_path.read_bytes()
    restored = 0

    buf = BytesIO()
    with zipfile.ZipFile(BytesIO(input_bytes), "r") as zin, \
         zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:

        for item in zin.infolist():
            if item.filename in media_restore:
                zout.writestr(item, media_restore[item.filename])
                restored += 1
            else:
                zout.writestr(item, zin.read(item.filename))

    output_path.write_bytes(buf.getvalue())
    return restored


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _build_media_usage_map(
    zf: zipfile.ZipFile,
    names: set[str],
) -> dict[str, set[str]]:
    """
    Build a map of media file -> set of part paths that reference it.

    Scans all ``.rels`` files under ``word/_rels/`` to find image
    relationships and records which document part references each media file.

    Returns:
        Dict mapping media paths (e.g. ``"word/media/image1.png"``) to
        sets of part paths (e.g. ``{"word/document.xml", "word/header1.xml"}``).
    """
    usage: dict[str, set[str]] = {}

    rels_files = [n for n in names if n.startswith("word/_rels/") and n.endswith(".rels")]

    for rels_path in rels_files:
        # Determine the parent part (e.g. word/_rels/document.xml.rels -> word/document.xml)
        rels_name = Path(rels_path).name  # "document.xml.rels"
        part_name = rels_name.removesuffix(".rels")  # "document.xml"
        part_path = f"word/{part_name}"

        try:
            rels_xml = zf.read(rels_path)
            image_rels = _parse_image_relationships(rels_xml)
        except Exception:
            continue

        for _rel_id, media_target in image_rels.items():
            media_path = _resolve_media_path(media_target)
            if media_path not in usage:
                usage[media_path] = set()
            usage[media_path].add(part_path)

    return usage


def _is_shared_with_body(
    media_path: str,
    current_part: str,
    media_usage: dict[str, set[str]],
) -> bool:
    """
    Check if a media file is referenced by any non-header/footer part.

    Returns True if the image should be left alone (it's shared).
    """
    referencing_parts = media_usage.get(media_path, set())
    for part in referencing_parts:
        if part == current_part:
            continue
        # If referenced by anything other than a header/footer, it's shared
        if not re.match(r"word/(header|footer)\d*\.xml$", part):
            return True
    return False


def _parse_image_relationships(rels_xml: bytes) -> dict[str, str]:
    """
    Parse a ``.rels`` file and return image relationships.

    Returns:
        Dict of relationship_id -> target path (e.g. ``"rId7" -> "media/image1.png"``).
    """
    root = _safe_fromstring(rels_xml)
    result: dict[str, str] = {}

    for rel in root.findall(f"{{{_NS_RELS}}}Relationship"):
        rel_type = rel.get("Type", "")
        if rel_type == _REL_TYPE_IMAGE:
            rel_id = rel.get("Id", "")
            target = rel.get("Target", "")
            if rel_id and target:
                result[rel_id] = target

    return result


def _find_image_refs_in_xml(xml_data: bytes) -> dict[str, tuple[int, int]]:
    """
    Find image references (``<a:blip>``) in header/footer XML.

    Scans both ``<wp:inline>`` and ``<wp:anchor>`` drawing elements for
    ``<a:blip r:embed="rIdN"/>`` and extracts dimensions from the
    ``<wp:extent>`` element.

    Returns:
        Dict of relationship_id -> (width_emu, height_emu).
    """
    root = _safe_fromstring(xml_data)
    refs: dict[str, tuple[int, int]] = {}

    # Find all drawing elements (both inline and anchor)
    for drawing in root.iter():
        if drawing.tag not in (
            f"{{{_NS_WP}}}inline",
            f"{{{_NS_WP}}}anchor",
        ):
            continue

        # Get dimensions from wp:extent
        extent = drawing.find(f"{{{_NS_WP}}}extent")
        width = 0
        height = 0
        if extent is not None:
            try:
                width = int(extent.get("cx", "0"))
                height = int(extent.get("cy", "0"))
            except (ValueError, TypeError):
                pass

        # Find a:blip with r:embed
        for blip in drawing.iter(f"{{{_NS_A}}}blip"):
            embed_id = blip.get(f"{{{_NS_R}}}embed", "")
            if embed_id:
                refs[embed_id] = (width, height)

    return refs


def _resolve_media_path(target: str) -> str:
    """
    Resolve a relationship target to a full ZIP path.

    Targets in header/footer rels are relative to ``word/``,
    e.g. ``"media/image1.png"`` -> ``"word/media/image1.png"``.
    """
    if target.startswith("word/"):
        return target
    return f"word/{target}"


def _infer_content_type(media_path: str) -> str:
    """Infer MIME content type from a media file path."""
    ext = Path(media_path).suffix.lower()
    types = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".tiff": "image/tiff",
        ".tif": "image/tiff",
        ".bmp": "image/bmp",
        ".emf": "image/x-emf",
        ".wmf": "image/x-wmf",
        ".svg": "image/svg+xml",
    }
    return types.get(ext, "application/octet-stream")
