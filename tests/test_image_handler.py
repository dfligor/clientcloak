"""
Tests for header/footer image extraction, replacement, and restoration.
"""

import base64
import json
import zipfile
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from docx import Document

from clientcloak.image_handler import (
    _find_image_refs_in_xml,
    _get_placeholder_image,
    _parse_image_relationships,
    extract_header_footer_images,
    replace_header_footer_images,
    restore_header_footer_images,
)
from clientcloak.models import CloakConfig, ImageMapping


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# A 1x1 red PNG for testing
_TEST_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
    "nGP4z8BQDwAEgAF/pooBPQAAAABJRU5ErkJggg=="
)

# A 1x1 blue PNG (different from the test PNG above)
_TEST_PNG_2 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADklEQVQI"
    "12P4z8BQDwAEgAF/pooBPQAAAABJRU5ErkJggg=="
)


def make_docx_with_header_image(
    path: Path,
    body_text: str = "Hello world",
    *,
    num_header_images: int = 1,
    add_body_image: bool = False,
    shared_image: bool = False,
) -> Path:
    """
    Create a .docx with an image in the default header.

    This manually injects the necessary XML parts into the ZIP since
    python-docx's header image support is limited.

    Args:
        path: Output path for the .docx file.
        body_text: Text to put in the document body.
        num_header_images: Number of images to add to the header.
        add_body_image: If True, also add an image to the document body.
        shared_image: If True, the body image uses the same media file
            as the header image (to test the shared-image safety check).
    """
    # Create a basic docx with python-docx
    doc = Document()
    doc.add_paragraph(body_text)
    doc.save(str(path))

    # Now inject header + image via ZIP manipulation
    original = path.read_bytes()
    buf = BytesIO()

    with zipfile.ZipFile(BytesIO(original), "r") as zin, \
         zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:

        # Copy existing entries (except those we'll replace)
        existing = set(zin.namelist())
        skip = set()

        for item in zin.infolist():
            raw = zin.read(item.filename)

            # Modify document.xml to add header reference
            if item.filename == "word/document.xml":
                raw = _inject_header_reference(raw, add_body_image, shared_image)

            # Modify [Content_Types].xml to add header + image types
            if item.filename == "[Content_Types].xml":
                raw = _inject_content_types(raw)

            # Modify word/_rels/document.xml.rels to add header relationship
            if item.filename == "word/_rels/document.xml.rels":
                raw = _inject_document_rels(raw, add_body_image, shared_image)

            zout.writestr(item, raw)

        # Add header XML part
        header_xml = _build_header_xml(num_header_images)
        zout.writestr("word/header1.xml", header_xml)

        # Add header rels
        header_rels = _build_header_rels(num_header_images)
        zout.writestr("word/_rels/header1.xml.rels", header_rels)

        # Add image media files
        for i in range(num_header_images):
            img_name = f"word/media/image{i + 1}.png"
            zout.writestr(img_name, _TEST_PNG if i == 0 else _TEST_PNG_2)

        # If adding a body image that's NOT shared, add a separate media file
        if add_body_image and not shared_image:
            zout.writestr("word/media/body_image1.png", _TEST_PNG_2)

    path.write_bytes(buf.getvalue())
    return path


def _inject_header_reference(doc_xml: bytes, add_body_image: bool, shared_image: bool) -> bytes:
    """Add a header reference to document.xml's sectPr."""
    xml_str = doc_xml.decode("utf-8")

    # Add header reference in the section properties
    header_ref = '<w:headerReference w:type="default" r:id="rIdHdr1"/>'

    # Add body image drawing if requested
    body_drawing = ""
    if add_body_image:
        rid = "rIdBodyImg1"
        body_drawing = (
            '<w:p><w:r><w:drawing>'
            '<wp:inline distT="0" distB="0" distL="0" distR="0">'
            '<wp:extent cx="914400" cy="914400"/>'
            '<wp:docPr id="99" name="Body Image"/>'
            '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            '<pic:blipFill>'
            f'<a:blip r:embed="{rid}"/>'
            '</pic:blipFill>'
            '</pic:pic></a:graphicData></a:graphic>'
            '</wp:inline></w:drawing></w:r></w:p>'
        )

    if "</w:sectPr>" in xml_str:
        xml_str = xml_str.replace("</w:sectPr>", header_ref + "</w:sectPr>")
    else:
        # Add sectPr if not present
        xml_str = xml_str.replace(
            "</w:body>",
            f"<w:sectPr>{header_ref}</w:sectPr></w:body>",
        )

    if body_drawing:
        xml_str = xml_str.replace("</w:body>", body_drawing + "</w:body>")

    return xml_str.encode("utf-8")


def _inject_content_types(ct_xml: bytes) -> bytes:
    """Add PNG and header content types."""
    xml_str = ct_xml.decode("utf-8")

    # Add PNG extension if not present
    if 'Extension="png"' not in xml_str:
        xml_str = xml_str.replace(
            "</Types>",
            '<Default Extension="png" ContentType="image/png"/></Types>',
        )

    # Add header override
    xml_str = xml_str.replace(
        "</Types>",
        '<Override PartName="/word/header1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
        "</Types>",
    )

    return xml_str.encode("utf-8")


def _inject_document_rels(rels_xml: bytes, add_body_image: bool, shared_image: bool) -> bytes:
    """Add header relationship to document.xml.rels."""
    xml_str = rels_xml.decode("utf-8")

    header_rel = (
        '<Relationship Id="rIdHdr1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" '
        'Target="header1.xml"/>'
    )

    body_image_rel = ""
    if add_body_image:
        if shared_image:
            # Point to the same media file as the header image
            body_image_rel = (
                '<Relationship Id="rIdBodyImg1" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                'Target="media/image1.png"/>'
            )
        else:
            body_image_rel = (
                '<Relationship Id="rIdBodyImg1" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                'Target="media/body_image1.png"/>'
            )

    xml_str = xml_str.replace(
        "</Relationships>",
        header_rel + body_image_rel + "</Relationships>",
    )

    return xml_str.encode("utf-8")


def _build_header_xml(num_images: int = 1) -> bytes:
    """Build a header1.xml with inline drawing elements."""
    ns_w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    ns_r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ns_wp = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
    ns_a = "http://schemas.openxmlformats.org/drawingml/2006/main"
    ns_pic = "http://schemas.openxmlformats.org/drawingml/2006/picture"

    drawings = ""
    for i in range(num_images):
        rid = f"rId{i + 1}"
        drawings += (
            f'<w:r><w:drawing>'
            f'<wp:inline distT="0" distB="0" distL="0" distR="0">'
            f'<wp:extent cx="1828800" cy="457200"/>'
            f'<wp:docPr id="{i + 1}" name="Logo {i + 1}"/>'
            f'<a:graphic xmlns:a="{ns_a}">'
            f'<a:graphicData uri="{ns_pic}">'
            f'<pic:pic xmlns:pic="{ns_pic}">'
            f'<pic:blipFill>'
            f'<a:blip r:embed="{rid}"/>'
            f'</pic:blipFill>'
            f'</pic:pic></a:graphicData></a:graphic>'
            f'</wp:inline></w:drawing></w:r>'
        )

    xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:hdr xmlns:w="{ns_w}" xmlns:r="{ns_r}" '
        f'xmlns:wp="{ns_wp}">'
        f'<w:p>{drawings}</w:p>'
        f'</w:hdr>'
    )
    return xml.encode("utf-8")


def _build_header_rels(num_images: int = 1) -> bytes:
    """Build header1.xml.rels with image relationships."""
    ns_rels = "http://schemas.openxmlformats.org/package/2006/relationships"
    ns_image = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"

    rels = ""
    for i in range(num_images):
        rels += (
            f'<Relationship Id="rId{i + 1}" '
            f'Type="{ns_image}" '
            f'Target="media/image{i + 1}.png"/>'
        )

    xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{ns_rels}">'
        f'{rels}'
        f'</Relationships>'
    )
    return xml.encode("utf-8")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestPlaceholderImage:
    """Tests for the placeholder PNG."""

    def test_returns_valid_png(self):
        img = _get_placeholder_image()
        assert img[:8] == b"\x89PNG\r\n\x1a\n"

    def test_cached(self):
        img1 = _get_placeholder_image()
        img2 = _get_placeholder_image()
        assert img1 is img2


class TestExtractHeaderFooterImages:
    """Tests for extract_header_footer_images()."""

    def test_no_headers(self, tmp_path):
        """Document with no headers returns empty list."""
        path = tmp_path / "no_header.docx"
        doc = Document()
        doc.add_paragraph("Plain document")
        doc.save(str(path))

        result = extract_header_footer_images(path)
        assert result == []

    def test_single_header_image(self, tmp_path):
        """Document with one header image extracts correctly."""
        path = tmp_path / "header_logo.docx"
        make_docx_with_header_image(path, "Agreement text")

        result = extract_header_footer_images(path)
        assert len(result) == 1

        img = result[0]
        assert img.location == "header1"
        assert img.part_name == "word/media/image1.png"
        assert img.content_type == "image/png"
        assert img.relationship_id == "rId1"
        assert img.width_emu == 1828800
        assert img.height_emu == 457200

        # Verify the base64 decodes to the original test PNG
        decoded = base64.b64decode(img.image_data_b64)
        assert decoded == _TEST_PNG

    def test_multiple_header_images(self, tmp_path):
        """Document with multiple header images extracts all."""
        path = tmp_path / "multi_logo.docx"
        make_docx_with_header_image(path, "Agreement", num_header_images=2)

        result = extract_header_footer_images(path)
        assert len(result) == 2

        media_paths = {img.part_name for img in result}
        assert "word/media/image1.png" in media_paths
        assert "word/media/image2.png" in media_paths

    def test_shared_image_not_extracted(self, tmp_path):
        """Image shared between header and body is NOT extracted."""
        path = tmp_path / "shared.docx"
        make_docx_with_header_image(
            path, "Agreement",
            add_body_image=True,
            shared_image=True,
        )

        result = extract_header_footer_images(path)
        # The header image is also referenced by the body, so it should be skipped
        assert len(result) == 0

    def test_body_image_separate_not_affected(self, tmp_path):
        """Header image extracted even when body has its own separate image."""
        path = tmp_path / "separate.docx"
        make_docx_with_header_image(
            path, "Agreement",
            add_body_image=True,
            shared_image=False,
        )

        result = extract_header_footer_images(path)
        # Only the header-exclusive image should be extracted
        assert len(result) == 1
        assert result[0].part_name == "word/media/image1.png"


class TestReplaceHeaderFooterImages:
    """Tests for replace_header_footer_images()."""

    def test_replaces_image_with_placeholder(self, tmp_path):
        """Replacement swaps the media file with the placeholder PNG."""
        path = tmp_path / "replace_test.docx"
        make_docx_with_header_image(path)

        extracted = extract_header_footer_images(path)
        assert len(extracted) == 1

        count = replace_header_footer_images(path, path, extracted)
        assert count == 1

        # Verify the media file is now the placeholder
        placeholder = _get_placeholder_image()
        with zipfile.ZipFile(path, "r") as zf:
            media_bytes = zf.read("word/media/image1.png")
            assert media_bytes == placeholder

    def test_empty_mappings_noop(self, tmp_path):
        """Empty mappings list does nothing."""
        path = tmp_path / "noop.docx"
        make_docx_with_header_image(path)

        count = replace_header_footer_images(path, path, [])
        assert count == 0

    def test_output_is_valid_docx(self, tmp_path):
        """Output file after replacement is still a valid ZIP/docx."""
        path = tmp_path / "valid.docx"
        make_docx_with_header_image(path)

        extracted = extract_header_footer_images(path)
        replace_header_footer_images(path, path, extracted)

        # Should be a valid ZIP
        assert zipfile.is_zipfile(path)

        # Document body text should still be intact
        doc = Document(str(path))
        body_text = "\n".join(p.text for p in doc.paragraphs)
        assert "Hello world" in body_text


class TestRestoreHeaderFooterImages:
    """Tests for restore_header_footer_images()."""

    def test_round_trip(self, tmp_path):
        """Extract -> replace -> restore produces identical image data."""
        path = tmp_path / "roundtrip.docx"
        make_docx_with_header_image(path)

        # Read original image
        with zipfile.ZipFile(path, "r") as zf:
            original_img = zf.read("word/media/image1.png")

        # Extract and replace
        extracted = extract_header_footer_images(path)
        replace_header_footer_images(path, path, extracted)

        # Verify it's the placeholder now
        with zipfile.ZipFile(path, "r") as zf:
            assert zf.read("word/media/image1.png") != original_img

        # Build mapping dict (same as cloaker.py does)
        image_mappings = {
            f"{img.location}/{img.relationship_id}": img
            for img in extracted
        }

        # Restore
        restored = restore_header_footer_images(path, path, image_mappings)
        assert restored == 1

        # Verify original image is back
        with zipfile.ZipFile(path, "r") as zf:
            restored_img = zf.read("word/media/image1.png")
            assert restored_img == original_img

    def test_empty_mappings_noop(self, tmp_path):
        """Empty mappings dict does nothing."""
        path = tmp_path / "noop.docx"
        make_docx_with_header_image(path)

        count = restore_header_footer_images(path, path, {})
        assert count == 0

    def test_multiple_images_round_trip(self, tmp_path):
        """Round-trip with multiple header images."""
        path = tmp_path / "multi_roundtrip.docx"
        make_docx_with_header_image(path, num_header_images=2)

        # Read originals
        with zipfile.ZipFile(path, "r") as zf:
            orig1 = zf.read("word/media/image1.png")
            orig2 = zf.read("word/media/image2.png")

        # Extract, replace, restore
        extracted = extract_header_footer_images(path)
        replace_header_footer_images(path, path, extracted)

        image_mappings = {
            f"{img.location}/{img.relationship_id}": img
            for img in extracted
        }
        restored = restore_header_footer_images(path, path, image_mappings)
        assert restored == 2

        with zipfile.ZipFile(path, "r") as zf:
            assert zf.read("word/media/image1.png") == orig1
            assert zf.read("word/media/image2.png") == orig2


class TestCloakConfigIntegration:
    """Test that remove_header_images=False skips image processing."""

    def test_config_default_true(self):
        config = CloakConfig(
            party_a_name="Acme",
            party_b_name="BigCo",
        )
        assert config.remove_header_images is True

    def test_config_can_disable(self):
        config = CloakConfig(
            party_a_name="Acme",
            party_b_name="BigCo",
            remove_header_images=False,
        )
        assert config.remove_header_images is False


class TestParseImageRelationships:
    """Tests for _parse_image_relationships()."""

    def test_parses_image_rels(self):
        xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'<Relationship Id="rId1" '
            b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
            b'Target="media/image1.png"/>'
            b'<Relationship Id="rId2" '
            b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            b'Target="styles.xml"/>'
            b'</Relationships>'
        )
        result = _parse_image_relationships(xml)
        assert result == {"rId1": "media/image1.png"}

    def test_empty_rels(self):
        xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'</Relationships>'
        )
        result = _parse_image_relationships(xml)
        assert result == {}


class TestFindImageRefsInXml:
    """Tests for _find_image_refs_in_xml()."""

    def test_finds_inline_drawing(self):
        ns_w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        ns_r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        ns_wp = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
        ns_a = "http://schemas.openxmlformats.org/drawingml/2006/main"

        xml = (
            f'<w:hdr xmlns:w="{ns_w}" xmlns:r="{ns_r}" xmlns:wp="{ns_wp}">'
            f'<w:p><w:r><w:drawing>'
            f'<wp:inline><wp:extent cx="100" cy="200"/>'
            f'<a:graphic xmlns:a="{ns_a}">'
            f'<a:graphicData>'
            f'<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            f'<pic:blipFill><a:blip r:embed="rId1"/></pic:blipFill>'
            f'</pic:pic></a:graphicData></a:graphic>'
            f'</wp:inline></w:drawing></w:r></w:p>'
            f'</w:hdr>'
        ).encode("utf-8")

        result = _find_image_refs_in_xml(xml)
        assert "rId1" in result
        assert result["rId1"] == (100, 200)

    def test_finds_anchor_drawing(self):
        ns_w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        ns_r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        ns_wp = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
        ns_a = "http://schemas.openxmlformats.org/drawingml/2006/main"

        xml = (
            f'<w:hdr xmlns:w="{ns_w}" xmlns:r="{ns_r}" xmlns:wp="{ns_wp}">'
            f'<w:p><w:r><w:drawing>'
            f'<wp:anchor><wp:extent cx="500" cy="300"/>'
            f'<a:graphic xmlns:a="{ns_a}">'
            f'<a:graphicData>'
            f'<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            f'<pic:blipFill><a:blip r:embed="rId5"/></pic:blipFill>'
            f'</pic:pic></a:graphicData></a:graphic>'
            f'</wp:anchor></w:drawing></w:r></w:p>'
            f'</w:hdr>'
        ).encode("utf-8")

        result = _find_image_refs_in_xml(xml)
        assert "rId5" in result
        assert result["rId5"] == (500, 300)


class TestImageMappingSerialization:
    """Test that ImageMapping round-trips through JSON correctly."""

    def test_mapping_file_with_images(self, tmp_path):
        from clientcloak.mapping import create_mapping, load_mapping, save_mapping

        img = ImageMapping(
            location="header1",
            part_name="word/media/image1.png",
            content_type="image/png",
            relationship_id="rId1",
            image_data_b64=base64.b64encode(b"fake png").decode(),
            width_emu=914400,
            height_emu=228600,
        )

        mapping = create_mapping(
            original_file="test.docx",
            mappings={"[Customer]": "Acme Corp"},
            images={"header1/rId1": img},
        )

        assert mapping.version == "1.1"
        assert "header1/rId1" in mapping.images

        # Save and reload
        mapping_path = tmp_path / "mapping.json"
        save_mapping(mapping, mapping_path)
        loaded = load_mapping(mapping_path)

        assert loaded.version == "1.1"
        assert len(loaded.images) == 1
        assert loaded.images["header1/rId1"].part_name == "word/media/image1.png"
        assert loaded.images["header1/rId1"].image_data_b64 == img.image_data_b64

    def test_mapping_file_without_images(self, tmp_path):
        from clientcloak.mapping import create_mapping, save_mapping

        mapping = create_mapping(
            original_file="test.docx",
            mappings={"[Customer]": "Acme Corp"},
        )
        assert mapping.version == "1.0"
        assert mapping.images == {}
