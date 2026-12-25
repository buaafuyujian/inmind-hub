"""GitLab 占位适配器的最小契约：可实例化、方法显式拒绝。"""

import pytest

from inmind_hub.providers.gitlab import GitLabBackend, GitLabCommitBackend, GitLabProvider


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


_SKELETON_CASES = [
    ('provider', 'get_branch', ('owner/repo', 'main'), True),
    ('provider', 'list_branches', ('owner/repo',), True),
    ('provider', 'list_files', ('owner/repo', 'a' * 40), True),
    ('provider', 'file_download_url', ('owner/repo', 'a' * 40, 'data/a.txt'), False),
    ('provider', 'lfs_batch_url', ('owner/repo',), False),
    ('provider', 'lfs_auth_headers', (), False),
    ('provider', 'git_transport', ('owner/repo',), False),
    ('commit', 'snapshot', ('owner/repo', 'main'), False),
    ('commit', 'remote_tree', ('owner/repo', 'a' * 40), False),
    ('commit', 'remote_file', ('owner/repo', 'a' * 40, '.gitattributes'), False),
    ('commit', 'head_equals', ('owner/repo', 'main', 'a' * 40), True),
    ('commit', 'commit_parent', ('owner/repo', 'a' * 40), True),
    ('backend', 'get_branch', ('owner/repo', 'main'), True),
    ('backend', 'list_branches', ('owner/repo',), True),
    ('backend', 'list_files', ('owner/repo', 'a' * 40), True),
    ('backend', 'file_download_url', ('owner/repo', 'a' * 40, 'data/a.txt'), False),
    ('backend', 'lfs_batch_url', ('owner/repo',), False),
    ('backend', 'lfs_auth_headers', (), False),
    ('backend', 'git_transport', ('owner/repo',), False),
    ('backend', 'snapshot', ('owner/repo', 'main'), False),
    ('backend', 'remote_tree', ('owner/repo', 'a' * 40), False),
    ('backend', 'remote_file', ('owner/repo', 'a' * 40, '.gitattributes'), False),
    ('backend', 'head_equals', ('owner/repo', 'main', 'a' * 40), True),
    ('backend', 'commit_parent', ('owner/repo', 'a' * 40), True),
]


@pytest.mark.parametrize(('kind', 'method_name', 'args', 'is_async'), _SKELETON_CASES)
async def test_gitlab_skeleton_methods_raise_not_implemented(kind, method_name, args, is_async) -> None:
    """所有骨架方法都在入口直接拒绝，不做网络、配置或状态操作。"""
    instance = {'provider': GitLabProvider, 'commit': GitLabCommitBackend, 'backend': GitLabBackend}[kind]()
    with pytest.raises(NotImplementedError, match='尚未实现'):
        if is_async:
            await getattr(instance, method_name)(*args)
        else:
            getattr(instance, method_name)(*args)
