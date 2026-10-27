"""重定向行为配置化（C18）契约测试：config 解析 + 传输层开关行为。

配置解析覆盖 env 布尔变体、上下界校验、显式参数覆盖 env；
传输层用 stub 客户端（复用 test_downloader 的 StubClient/FakeResponse）
精确控制 3xx 序列，验证 lfs_follow_redirects 开关与 max_redirect_hops 上限。
"""

from __future__ import annotations

import pytest

from inmind_hub.config import HubConfig
from inmind_hub.errors import GiteaLfsDownloadError
from tests.downloader.support import FakeResponse, StubClient, make_downloader

# ---------------------------------------------------------------------------
# HubConfig：新配置项解析
# ---------------------------------------------------------------------------

def test_redirect_config_defaults() -> None:
    """缺省（无显式参数、无 env）时：跟随重定向开、跳数上限 5。"""
    cfg = HubConfig().resolve(env={})
    assert cfg.lfs_follow_redirects is True
    assert cfg.max_redirect_hops == 5


@pytest.mark.parametrize('raw', ['1', 'true', 'TRUE', 'yes', 'on'])
def test_env_bool_true_variants(raw: str) -> None:
    """宽松布尔写法（与常见运维习惯对齐）：真值变体全部解析为 True。"""
    cfg = HubConfig().resolve(env={'INMIND_HUB_LFS_FOLLOW_REDIRECTS': raw})
    assert cfg.lfs_follow_redirects is True


@pytest.mark.parametrize('raw', ['0', 'false', 'False', 'no', 'off'])
def test_env_bool_false_variants(raw: str) -> None:
    """假值变体全部解析为 False。"""
    cfg = HubConfig().resolve(env={'INMIND_HUB_LFS_FOLLOW_REDIRECTS': raw})
    assert cfg.lfs_follow_redirects is False


def test_env_bool_invalid_rejected() -> None:
    """无法判定的布尔字符串报错而不是猜：禁跳开关猜错是安全事故。"""
    with pytest.raises(ValueError, match='INMIND_HUB_LFS_FOLLOW_REDIRECTS'):
        HubConfig().resolve(env={'INMIND_HUB_LFS_FOLLOW_REDIRECTS': 'maybe'})


def test_explicit_param_overrides_env() -> None:
    """显式 False 必须穿透 env 的 true——or 语义会把 False 吞掉，回归锚点。"""
    cfg = HubConfig(lfs_follow_redirects=False).resolve(
        env={'INMIND_HUB_LFS_FOLLOW_REDIRECTS': 'true'}
    )
    assert cfg.lfs_follow_redirects is False


def test_hops_env_parsed_as_int() -> None:
    cfg = HubConfig().resolve(env={'INMIND_HUB_MAX_REDIRECT_HOPS': '3'})
    assert cfg.max_redirect_hops == 3


@pytest.mark.parametrize('raw', ['0', '-1'])
def test_hops_below_minimum_rejected(raw: str) -> None:
    """跳数下限 1：0 或负数配置是笔误，报错而不是禁用重定向。"""
    with pytest.raises(ValueError, match='max_redirect_hops'):
        HubConfig().resolve(env={'INMIND_HUB_MAX_REDIRECT_HOPS': raw})


def test_hops_above_maximum_rejected() -> None:
    """跳数上限 10：更大的值只可能是配置错误（正常链 2-3 跳足矣）。"""
    with pytest.raises(ValueError, match='max_redirect_hops'):
        HubConfig(max_redirect_hops=11).resolve(env={})


# ---------------------------------------------------------------------------
# 传输层：开关与上限经 Downloader 配置快照生效
# ---------------------------------------------------------------------------

async def _lfs_stream(downloader, tmp_path, stub):
    downloader._client = stub  # type: ignore[assignment]
    await downloader._stream(
        'http://objects.example/data', tmp_path / '0', 'a.bin', 0, headers={}, lfs=True
    )


async def test_follow_disabled_rejects_redirect(httpserver, tmp_path):
    """lfs_follow_redirects=False：首个 3xx 即确定性失败，不重试、不再请求。"""
    stub = StubClient([FakeResponse(302, {'Location': 'http://elsewhere.example/x'})])
    async with make_downloader(httpserver, tmp_path, lfs_follow_redirects=False) as downloader:
        with pytest.raises(GiteaLfsDownloadError) as error:
            await _lfs_stream(downloader, tmp_path, stub)
    assert error.value.retryable is False
    assert len(stub.requests) == 1


async def test_follow_enabled_follows_redirect(httpserver, tmp_path):
    """默认（开）：302 → 200 正常完成；显式 True 与缺省行为一致。"""
    # 绝对 Location 跳到模拟服务器（等效跨源对象存储）；
    # 相对 Location 以当前 URL 为基准解析，已由 test_redirect_relative_location_resolved 覆盖。
    target = httpserver.url_for('/next')
    stub = StubClient(
        [
            FakeResponse(302, {'Location': target}),
            FakeResponse(200),
        ]
    )
    async with make_downloader(httpserver, tmp_path, lfs_follow_redirects=True) as downloader:
        await _lfs_stream(downloader, tmp_path, stub)
    assert [url for url, _ in stub.requests] == ['http://objects.example/data', target]


async def test_hops_limit_from_config(httpserver, tmp_path):
    """max_redirect_hops=2：第 3 跳仍 3xx 即报错，请求数恰好 3。"""
    responses = [FakeResponse(302, {'Location': f'/r{i}'}) for i in range(4)]
    stub = StubClient(responses)
    async with make_downloader(httpserver, tmp_path, max_redirect_hops=2) as downloader:
        with pytest.raises(GiteaLfsDownloadError):
            await _lfs_stream(downloader, tmp_path, stub)
    assert len(stub.requests) == 3


async def test_hops_above_default_can_complete(httpserver, tmp_path):
    """max_redirect_hops=6：完成六跳后接收最终响应，目标文件正常落盘。"""
    responses = [FakeResponse(302, {'Location': f'/r{i}'}) for i in range(6)]
    responses.append(FakeResponse(200))
    stub = StubClient(responses)
    async with make_downloader(httpserver, tmp_path, max_redirect_hops=6) as downloader:
        await _lfs_stream(downloader, tmp_path, stub)
    assert len(stub.requests) == 7
    assert (tmp_path / '0').is_file()


async def test_hops_above_default_exhaustion_raises(httpserver, tmp_path):
    """max_redirect_hops=10：超限必须报错，不能无文件却正常返回。"""
    responses = [FakeResponse(302, {'Location': f'/r{i}'}) for i in range(11)]
    stub = StubClient(responses)
    async with make_downloader(httpserver, tmp_path, max_redirect_hops=10) as downloader:
        with pytest.raises(GiteaLfsDownloadError) as error:
            await _lfs_stream(downloader, tmp_path, stub)
    assert error.value.retryable is False
    assert len(stub.requests) == 11
    assert not (tmp_path / '0').exists()
