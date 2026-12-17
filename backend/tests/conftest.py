"""Shared pytest fixtures for KTale backend tests."""
import zipfile
from pathlib import Path
import pytest


@pytest.fixture
def epub_path(tmp_path: Path) -> str:
    """Create a minimal valid EPUB archive with styled XHTML and NCX for offline tests."""
    epub_file = tmp_path / "sample.epub"
    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        '  <rootfiles>\n'
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        '  </rootfiles>\n'
        '</container>\n'
    )
    content_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="BookId">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        '    <dc:title>테스트 소설</dc:title>\n'
        '  </metadata>\n'
        '  <manifest>\n'
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n'
        '    <item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>\n'
        '  </manifest>\n'
        '  <spine toc="ncx">\n'
        '    <itemref idref="ch1"/>\n'
        '  </spine>\n'
        '</package>\n'
    )
    toc_ncx = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        '  <docTitle><text>테스트 소설</text></docTitle>\n'
        '  <navMap>\n'
        '    <navPoint id="navPoint-1" playOrder="1">\n'
        '      <navLabel><text>제1장 시작</text></navLabel>\n'
        '      <content src="ch1.xhtml"/>\n'
        '    </navPoint>\n'
        '  </navMap>\n'
        '</ncx>\n'
    )
    ch1_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml">\n'
        '<head><title>제1장</title></head>\n'
        '<body>\n'
        '  <h1 id="chapter-1" style="font-weight:bold;">제1장 아르카디아의 여명</h1>\n'
        '  <div class="dialog-box" data-speaker="noah">\n'
        '    <p class="narration">노아 레온하르트는 조용히 검을 들었다.</p>\n'
        '    <p class="dialogue">「여기가 바로 에테르 탑인가?」</p>\n'
        '  </div>\n'
        '</body>\n'
        '</html>\n'
    )

    with zipfile.ZipFile(epub_file, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml)
        zf.writestr("OEBPS/content.opf", content_opf)
        zf.writestr("OEBPS/toc.ncx", toc_ncx)
        zf.writestr("OEBPS/ch1.xhtml", ch1_xhtml)

    return str(epub_file)
