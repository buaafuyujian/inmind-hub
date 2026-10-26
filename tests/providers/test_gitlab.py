"""GitLab 占位适配器的最小契约：可实例化、三方法显式拒绝。"""

import pytest

from inmind_hub.providers.gitlab import GitLabProvider


def test_gitlab_provider_is_stub() -> None:
    """占位类可实例化（无 __init__ 约束），方法体显式拒绝并指明原因。"""
    provider = GitLabProvider()
    with pytest.raises(NotImplementedError, match='C17'):
        # 同步方法直接调用即可，不应在拒绝前去碰网络。
        provider.file_download_url('fyjuser/fyj-test', 'a' * 40, 'data/a.txt')


async def test_gitlab_provider_async_methods_are_stub() -> None:
    """异步方法同样显式拒绝，错误信息指向搁置决策。"""
    provider = GitLabProvider()
    with pytest.raises(NotImplementedError, match='尚未实现'):
        await provider.list_branches('fyjuser/fyj-test')
    with pytest.raises(NotImplementedError, match='尚未实现'):
        await provider.list_files('fyjuser/fyj-test', 'a' * 40)

