# -*- coding: utf-8 -*-
"""
Safe file upload handling - avoids Unicode encoding errors and rejects unsafe EPUB archives.
"""
import io
from pathlib import Path, PurePosixPath
import re
import sys
import time
import zipfile

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_EPUB_ENTRIES = 2000
MAX_EPUB_UNCOMPRESSED_BYTES = 150 * 1024 * 1024

# Set stdout to UTF-8 only when not captured by pytest
if (
    sys.platform == 'win32'
    and 'pytest' not in sys.modules
    and hasattr(sys.stdout, 'buffer')
    and hasattr(sys.stderr, 'buffer')
):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')


def safe_print(*args, **kwargs):
    """Safe print function that avoids encoding errors"""
    try:
        print(*args, **kwargs)
    except UnicodeEncodeError:
        safe_args = [repr(arg) if isinstance(arg, str) else arg for arg in args]
        print(*safe_args, **kwargs)


def _is_safe_zip_member(member_name: str, virtual_root: Path) -> bool:
    """Validate that a ZIP member path cannot escape virtual_root (Zip Slip guard)."""
    if not member_name or member_name.startswith('/') or member_name.startswith('\\'):
        return False
    normalized = member_name.replace('\\', '/')
    parts = [p for p in normalized.split('/') if p not in ('', '.')]
    if not parts or '..' in parts:
        return False
    if ':' in parts[0]:
        return False
    if PurePosixPath(normalized).is_absolute():
        return False
    try:
        target = virtual_root.joinpath(*parts).resolve()
        resolved_root = virtual_root.resolve()
        return target == resolved_root or resolved_root in target.parents
    except Exception:
        return False


def validate_epub_archive(filepath: Path):
    """Validate EPUB ZIP integrity, Zip Slip paths, and Zip Bomb limits."""
    if not zipfile.is_zipfile(str(filepath)):
        return '無效的 EPUB 檔案（非合法 ZIP 格式）'

    virtual_root = filepath.parent / '__zip_root_check__'
    try:
        with zipfile.ZipFile(str(filepath), 'r') as zf:
            infos = zf.infolist()
            if len(infos) > MAX_EPUB_ENTRIES:
                return f'EPUB 壓縮檔項目過多（上限 {MAX_EPUB_ENTRIES}）'

            total_uncompressed = 0
            for info in infos:
                if not _is_safe_zip_member(info.filename, virtual_root):
                    return f'EPUB 壓縮檔包含不安全路徑: {info.filename}'
                total_uncompressed += max(0, int(info.file_size))
                if total_uncompressed > MAX_EPUB_UNCOMPRESSED_BYTES:
                    return 'EPUB 解壓後總大小超過 150MB 上限'
    except (zipfile.BadZipFile, OSError, ValueError):
        return '損毀或無效的 EPUB 壓縮檔'

    return None


def _remove_file_quietly(filepath: Path):
    try:
        if filepath.exists():
            filepath.unlink()
    except OSError:
        pass


def handle_upload(file, upload_folder):
    """
    Handle file upload, supporting Unicode filenames and strict EPUB validation.

    Returns:
        dict: {'status': 'success'/'error', 'filename': ..., 'filepath': ..., ...}
    """
    safe_print("=== Upload File Handler ===")

    try:
        original_filename = file.filename
        safe_print(f"Uploading file (length: {len(original_filename)})")

        if '.' in original_filename:
            name_part = original_filename.rsplit('.', 1)[0]
            ext = original_filename.rsplit('.', 1)[1].lower()
        else:
            name_part = original_filename
            ext = ''

        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name_part)
        if not safe_name.strip():
            safe_name = 'file'

        timestamp = str(int(time.time() * 1000))
        unique_filename = f"{timestamp}_{safe_name}.{ext}" if ext else f"{timestamp}_{safe_name}"
        filepath = Path(upload_folder) / unique_filename

        safe_print(f"Saving with timestamp: {timestamp}")
        file.save(str(filepath))

        if not filepath.exists():
            return {'status': 'error', 'error': '文件保存失敗', 'status_code': 500}

        file_size = filepath.stat().st_size
        if file_size > MAX_UPLOAD_BYTES:
            _remove_file_quietly(filepath)
            return {'status': 'error', 'error': '檔案超過 25MB 上限', 'status_code': 413}

        if ext == 'epub':
            epub_err = validate_epub_archive(filepath)
            if epub_err:
                _remove_file_quietly(filepath)
                return {'status': 'error', 'error': epub_err, 'status_code': 400}

        safe_print(f"Saved successfully: {file_size} bytes")
        file_type = 'epub' if ext == 'epub' else 'txt'

        return {
            'status': 'success',
            'filename': original_filename,
            'filepath': str(filepath),
            'file_type': file_type,
            'file_size': file_size,
        }

    except Exception as e:
        safe_print(f"ERROR: {type(e).__name__}: {str(e)}")
        import traceback
        traceback.print_exc()
        return {
            'status': 'error',
            'error': f'上傳失敗: {str(e)}',
        }
