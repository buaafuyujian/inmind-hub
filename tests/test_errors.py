"""错误码体系测试：唯一性、状态码平移、序列化不携带凭证。"""

from __future__ import annotations

import pytest

from inmind_hub import errors
from inmind_hub.errors import (
    DownloadLockTimeout,
    GiteaDownloadError,
    GiteaDownloadHashMismatch,
    GiteaError,
    GiteaLfsHashMismatch,
    InmindExportResultUnknown,
    InmindHubError,
    InmindHubRetryExhausted,
    RemoteVerificationError,
)


def _all_error_classes() -> list[type[InmindHubError]]:
    """收集 errors 模块中全部 InmindHubError 子类（递归）。"""
    found = []

    def walk(cls):
        for sub in cls.__subclasses__():
            found.append(sub)
            walk(sub)

    walk(InmindHubError)
    return found


class TestCodeUniqueness:
    def test_all_codes_unique(self):
        classes = _all_error_classes()
        codes = [cls.code for cls in classes]
        assert len(codes) == len(set(codes)), '错误码重复: ' + str(sorted({c for c in codes if codes.count(c) > 1}))

    def test_no_default_base_codes_left(self):
        # 除基类外，每个具体异常都必须定义自己的 code 与 message
        for cls in _all_error_classes():
            assert cls.code != InmindHubError.code, f'{cls.__name__} 未定义 code'
            assert cls.message != InmindHubError.message, f'{cls.__name__} 未定义 message'

    @pytest.mark.parametrize(
        'cls,expected_code,expected_status',
        [
            (GiteaDownloadError, 'GITEA_DOWNLOAD_ERROR', 502),
            (DownloadLockTimeout, 'INMIND_DOWNLOAD_LOCK_TIMEOUT', 503),
            (GiteaDownloadHashMismatch, 'GITEA_DOWNLOAD_HASH_MISMATCH', 502),
            (GiteaLfsHashMismatch, 'GITEA_LFS_HASH_MISMATCH', 502),
            (InmindHubRetryExhausted, 'INMIND_HUB_RETRY_EXHAUSTED', 502),
            (RemoteVerificationError, 'INMIND_REMOTE_VERIFICATION_FAILED', 502),
        ],
    )
    def test_expected_codes_present(self, cls, expected_code, expected_status):
        assert cls.code == expected_code
        assert cls.status_code == expected_status


class TestStatusCodePorted:
    """关键状态码与 Label Studio 现网行为一致（平移断言）。"""

    @pytest.mark.parametrize(
        'cls,expected_status',
        [
            (errors.GiteaCredentialMissing, 401),
            (errors.GiteaAuthenticationError, 401),
            (errors.GiteaPermissionDenied, 403),
            (errors.DatasetRepositoryNotFound, 404),
            (errors.GiteaBranchNotFound, 404),
            (errors.GiteaFileNotFound, 404),
            (errors.GiteaFileTypeMismatch, 400),
            (errors.GiteaNotDirectory, 400),
            (errors.GiteaDefaultBranchUnavailable, 409),
            (errors.GiteaDefaultBranchChanged, 409),
            (errors.GiteaBaseBranchChanged, 409),
            (errors.InmindDefaultBranchOverwriteForbidden, 400),
            (errors.InmindExportTimeout, 504),
        ],
    )
    def test_status_code(self, cls, expected_status):
        assert cls.status_code == expected_status


class TestSerializationLeaksNothing:
    """异常序列化绝不携带凭证：str/repr/to_dict 只暴露白名单字段。"""

    SENSITIVE = ('gitea_token', 'secret-token-abc123', 'https://gitea.example.com', 'Authorization')

    @pytest.mark.parametrize('cls', _all_error_classes(), ids=lambda c: c.__name__)
    def test_str_repr_to_dict_clean(self, cls):
        # 即使异常在携带凭证的上下文中被构造，序列化结果也不允许泄露
        err = cls(path='data/images/a.jpg')
        for text in (str(err), repr(err)):
            for sensitive in self.SENSITIVE:
                assert sensitive not in text

        data = err.to_dict()
        allowed = {'code', 'message', 'path', 'status_code', 'candidate_commit', 'original_code', 'attempts'}
        assert set(data.keys()) <= allowed
        for value in data.values():
            if isinstance(value, str):
                for sensitive in self.SENSITIVE:
                    assert sensitive not in value

    def test_to_dict_whitelist(self):
        err = GiteaDownloadError(path='data/a.jpg')
        assert err.to_dict() == {
            'code': 'GITEA_DOWNLOAD_ERROR',
            'message': '文件下载连接失败或超时',
            'path': 'data/a.jpg',
            'status_code': 502,
        }

    def test_result_unknown_carries_candidate_commit(self):
        err = InmindExportResultUnknown(candidate_commit='deadbeef', expected_blobs=(('secret.txt', 'a' * 40),))
        assert err.to_dict()['candidate_commit'] == 'deadbeef'
        assert 'expected_blobs' not in err.to_dict()
        assert 'secret.txt' not in repr(err.to_dict())
        assert 'deadbeef' not in str(err)  # str 保持固定文案，commit 仅经 to_dict 暴露


class TestPathAndOverrides:
    def test_path_and_message_override(self):
        err = GiteaError(code='GITEA_X', message='自定义', path='p/b', status_code=400)
        assert err.code == 'GITEA_X'
        assert err.path == 'p/b'
        assert err.status_code == 400
        assert str(err) == '自定义'

    def test_positional_arg_is_message_not_code(self):
        # 回归：首个位置参数必须是展示文案，不得覆盖类错误码
        err = GiteaDownloadError('自定义文案', path='p/b')
        assert err.code == 'GITEA_DOWNLOAD_ERROR'
        assert err.message == '自定义文案'
        assert str(err) == '自定义文案'

    def test_retry_exhausted_wraps_cause(self):
        cause = GiteaLfsHashMismatch(path='data/big.bin')
        err = InmindHubRetryExhausted(cause=cause, attempts=5)
        assert err.code == 'INMIND_HUB_RETRY_EXHAUSTED'
        assert err.original_code == 'GITEA_LFS_HASH_MISMATCH'
        assert err.path == 'data/big.bin'
        assert err.attempts == 5
        assert err.to_dict()['original_code'] == 'GITEA_LFS_HASH_MISMATCH'

    def test_retry_exhausted_defaults(self):
        err = InmindHubRetryExhausted()
        assert err.original_code is None
        assert err.status_code == 502


class TestRepr:
    def test_repr_shows_class_code_path(self):
        err = GiteaLfsHashMismatch(path='data/big.bin')
        assert repr(err) == "LfsHashMismatch(code='GITEA_LFS_HASH_MISMATCH', path='data/big.bin')"

    def test_repr_leaks_nothing(self):
        err = GiteaDownloadError(path='data/a.jpg')
        for sensitive in ('gitea_token', 'https://gitea.example.com', 'Authorization'):
            assert sensitive not in repr(err)
