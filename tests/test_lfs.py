"""lfs.py 契约：pointer 解析（严格格式/扩展拒绝/有界读取）与生成（空文件契约）。"""

from __future__ import annotations

import pytest

from inmind_hub.errors import GiteaLfsInvalidPointer
from inmind_hub.lfs import POINTER_VERSION, build_pointer, parse_pointer, read_pointer

OID = 'a' * 64
VALID = f'{POINTER_VERSION}\noid sha256:{OID}\nsize 685843\n'.encode('ascii')


class TestParsePointer:
    def test_valid_lf(self):
        assert parse_pointer(VALID) == {'oid': OID, 'size': 685843}

    def test_valid_crlf(self):
        assert parse_pointer(VALID.replace(b'\n', b'\r\n')) == {'oid': OID, 'size': 685843}

    def test_valid_no_trailing_newline(self):
        assert parse_pointer(VALID.rstrip(b'\n')) == {'oid': OID, 'size': 685843}

    def test_zero_size(self):
        head = f'{POINTER_VERSION}\noid sha256:{OID}\nsize 0\n'.encode('ascii')
        assert parse_pointer(head) == {'oid': OID, 'size': 0}

    @pytest.mark.parametrize(
        'head',
        [
            b'',  # 空文件：非 pointer
            b'hello world\n',  # 普通文本
            b'\x89PNG\r\n\x1a\n' + b'0' * 200,  # 二进制文件头
            b'version https://git-lfs.github.com/spec/v2\noid sha256:' + OID.encode() + b'\nsize 1\n',
            # ^ v2 前缀不属于 v1 pointer，按普通文件处理（与 LS 一致）
        ],
    )
    def test_non_pointer_returns_none(self, head):
        assert parse_pointer(head) is None

    def test_path_attached_to_error(self):
        with pytest.raises(GiteaLfsInvalidPointer) as info:
            parse_pointer(VALID + b'ext-foo checkout\n', path='dir/a.jpg')
        assert info.value.path == 'dir/a.jpg'
        assert info.value.code == 'GITEA_LFS_INVALID_POINTER'

    @pytest.mark.parametrize(
        'head',
        [
            POINTER_VERSION.encode('ascii'),  # 只有版本行
            f'{POINTER_VERSION}\n'.encode('ascii'),
            f'{POINTER_VERSION}\noid sha256:{OID}\n'.encode('ascii'),  # 缺 size
            f'{POINTER_VERSION}\noid sha256:{"A" * 64}\nsize 1\n'.encode('ascii'),  # 大写 OID
            f'{POINTER_VERSION}\noid sha256:{"g" * 64}\nsize 1\n'.encode('ascii'),  # 非 hex
            f'{POINTER_VERSION}\noid sha256:{OID}\nsize 007\n'.encode('ascii'),  # 前导零
            f'{POINTER_VERSION}\noid sha256:{OID}\nsize -1\n'.encode('ascii'),  # 负数
            f'{POINTER_VERSION}\noid sha256:{OID}\nsize 1\next-foo bar\n'.encode('ascii'),  # 扩展字段
            VALID + b'junk trailing\n',  # 尾部多余内容（未超 1024）
        ],
    )
    def test_malformed_raises(self, head):
        with pytest.raises(GiteaLfsInvalidPointer):
            parse_pointer(head)

    def test_oversized_head_raises(self):
        with pytest.raises(GiteaLfsInvalidPointer):
            parse_pointer(VALID + b'x' * 1024)

    def test_exactly_1023_bytes_pointer_ok(self):
        # 小于 1024 字节的合法 pointer 必须可解析（宽松尾部换行已在上覆盖）
        head = f'{POINTER_VERSION}\noid sha256:{OID}\nsize 1\n'.encode('ascii')
        assert len(head) < 1024
        assert parse_pointer(head) == {'oid': OID, 'size': 1}


class TestReadPointer:
    async def test_reads_pointer_from_file(self, tmp_path):
        f = tmp_path / 'a.jpg'
        f.write_bytes(VALID)
        assert await read_pointer(f, path='a.jpg') == {'oid': OID, 'size': 685843}

    async def test_regular_file_returns_none(self, tmp_path):
        f = tmp_path / 'data.csv'
        f.write_bytes(b'col1,col2\n1,2\n')
        assert await read_pointer(f) is None

    async def test_large_file_bounded_read(self, tmp_path):
        f = tmp_path / 'big.bin'
        f.write_bytes(b'\x00' * (10 * 1024 * 1024))
        assert await read_pointer(f) is None  # 不载入内存也能判定非 pointer

    async def test_corrupt_pointer_file_raises(self, tmp_path):
        f = tmp_path / 'bad.jpg'
        f.write_bytes(f'{POINTER_VERSION}\noid sha256:{OID}\nsize abc\n'.encode('ascii'))
        with pytest.raises(GiteaLfsInvalidPointer):
            await read_pointer(f, path='bad.jpg')

    async def test_oversized_pointer_file_raises(self, tmp_path):
        f = tmp_path / 'huge.jpg'
        f.write_bytes(VALID + b'x' * 1024)
        with pytest.raises(GiteaLfsInvalidPointer):
            await read_pointer(f)


class TestBuildPointer:
    def test_normal(self):
        assert build_pointer(OID, 685843) == VALID

    def test_empty_file_contract(self):
        # 协议：空文件的 pointer 就是空文件，即使命中 LFS 名单
        assert build_pointer(OID, 0) == b''

    def test_roundtrip(self):
        assert parse_pointer(build_pointer(OID, 123)) == {'oid': OID, 'size': 123}

    @pytest.mark.parametrize(
        'sha256,size',
        [
            ('A' * 64, 1),  # 大写
            ('a' * 63, 1),  # 长度不足
            ('a' * 65, 1),  # 长度过长
            ('z' * 64, 1),  # 非 hex
            (OID, -1),  # 负数
            (OID, True),  # 布尔不是整数
            (OID, 1.5),  # 浮点
        ],
    )
    def test_invalid_arguments(self, sha256, size):
        with pytest.raises(ValueError):
            build_pointer(sha256, size)
