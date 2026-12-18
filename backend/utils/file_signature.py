"""上传文件魔数校验：确认文件真实内容与扩展名一致。

仅对常见二进制格式做严格校验；纯文本/容器类扩展名跳过（由解析器/预览阶段处理）。
校验失败抛出 ValueError，由调用方转换为接口校验错误。
"""


def _is_zip(head: bytes) -> bool:
    return head.startswith((b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08'))


def _is_ole(head: bytes) -> bool:
    return head.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1')


def _is_ftyp(head: bytes) -> bool:
    return len(head) >= 12 and head[4:8] == b'ftyp'


def _is_riff(head: bytes, fmt: bytes) -> bool:
    return len(head) >= 12 and head[:4] == b'RIFF' and head[8:12] == fmt


def _is_mp3(head: bytes) -> bool:
    if head.startswith(b'ID3'):
        return True
    return len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0


def _is_aac(head: bytes) -> bool:
    if head.startswith((b'ID3', b'\xff\xf1', b'\xff\xf9')):
        return True
    return len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xF6) == 0xF0


_SIGNATURES = {
    'pdf': lambda h: h.startswith(b'%PDF'),
    'png': lambda h: h.startswith(b'\x89PNG\r\n\x1a\n'),
    'jpg': lambda h: h.startswith(b'\xff\xd8\xff'),
    'jpeg': lambda h: h.startswith(b'\xff\xd8\xff'),
    'gif': lambda h: h.startswith((b'GIF87a', b'GIF89a')),
    'webp': lambda h: _is_riff(h, b'WEBP'),
    'bmp': lambda h: h.startswith(b'BM'),
    'tiff': lambda h: h.startswith((b'II*\x00', b'MM\x00*')),
    'tif': lambda h: h.startswith((b'II*\x00', b'MM\x00*')),
    # Office Open XML / zip / epub
    'docx': _is_zip, 'xlsx': _is_zip, 'pptx': _is_zip, 'zip': _is_zip, 'epub': _is_zip,
    # 旧版 Office / Publisher
    'doc': _is_ole, 'xls': _is_ole, 'ppt': _is_ole, 'pub': _is_ole,
    'rar': lambda h: h.startswith(b'Rar!\x1a\x07'),
    '7z': lambda h: h.startswith(b'7z\xbc\xaf\x27\x1c'),
    # 音视频
    'mp4': _is_ftyp, 'm4v': _is_ftyp, 'mov': _is_ftyp, 'm4a': _is_ftyp,
    'webm': lambda h: h.startswith(b'\x1a\x45\xdf\xa3'),
    'mkv': lambda h: h.startswith(b'\x1a\x45\xdf\xa3'),
    'avi': lambda h: _is_riff(h, b'AVI '),
    'wav': lambda h: _is_riff(h, b'WAVE'),
    'flv': lambda h: h.startswith(b'FLV'),
    'mp3': _is_mp3,
    'aac': _is_aac,
    'ogg': lambda h: h.startswith(b'OggS'),
    'flac': lambda h: h.startswith(b'fLaC'),
    'amr': lambda h: h.startswith(b'#!AMR'),
    'psd': lambda h: h.startswith(b'8BPS'),
}


def verify_file_signature(ext: str, head: bytes) -> None:
    """校验文件头是否匹配扩展名；不匹配抛出 ValueError。

    - 空文件跳过（无法执行，不构成上传风险，保留「空文件」业务语义）；
    - 未纳入魔数校验的扩展名（文本/模型/其他）默认放行。
    """
    if not head:
        return
    ext = (ext or '').strip().lower().lstrip('.')
    checker = _SIGNATURES.get(ext)
    if checker is None:
        return
    if not checker(bytes(head)):
        raise ValueError(f'文件内容与扩展名 .{ext} 不匹配，请确认文件未被篡改或扩展名正确')
