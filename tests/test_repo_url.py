"""parse_repo_url 的解析、安全和错误处理测试。"""

import pytest

import inmind_hub


def test_parse_repo_url_with_embedded_credentials():
    config, repo = inmind_hub.parse_repo_url('http://admin:fake-token@172.19.70.30/admin/dataset.git')

    assert config.base_url == 'http://172.19.70.30'
    assert config.token == 'fake-token'
    assert repo == 'admin/dataset'


def test_parse_repo_url_without_credentials_or_git_suffix():
    config, repo = inmind_hub.parse_repo_url('https://gitea.example.com/owner/dataset/')

    assert config.base_url == 'https://gitea.example.com'
    assert config.token is None
    assert repo == 'owner/dataset'


def test_parse_repo_url_preserves_service_subpath_and_port():
    config, repo = inmind_hub.parse_repo_url('https://gitea.example.com:8443/root/owner/dataset.git')

    assert config.base_url == 'https://gitea.example.com:8443/root'
    assert repo == 'owner/dataset'


def test_parse_repo_url_decodes_credentials_and_validates_decoded_repo():
    config, repo = inmind_hub.parse_repo_url('http://admin:token%40with%3Aescaped@example.com/owner/data%20set.git')

    assert config.token == 'token@with:escaped'
    assert repo == 'owner/data set'


def test_parse_repo_url_explicit_token_overrides_embedded_token():
    config, _ = inmind_hub.parse_repo_url(
        'http://admin:url-token@example.com/owner/dataset.git',
        token='explicit-token',
    )

    assert config.token == 'explicit-token'


@pytest.mark.parametrize(
    'url',
    [
        '',
        ' https://example.com/owner/dataset.git',
        'ftp://example.com/owner/dataset.git',
        'https:///owner/dataset.git',
        'https://example.com/dataset.git',
        'https://example.com/owner/.git',
        'https://example.com/owner/dataset.git?ref=main',
        'https://example.com/owner/dataset.git#readme',
        'http://:token@example.com/owner/dataset.git',
        'http://example.com:invalid/owner/dataset.git',
        'https://example.com/owner/%2E%2E.git',
    ],
)
def test_parse_repo_url_rejects_invalid_urls(url):
    with pytest.raises(ValueError):
        inmind_hub.parse_repo_url(url)


def test_parse_repo_url_errors_do_not_echo_credentials():
    secret = 'fake-secret-token'
    with pytest.raises(ValueError) as caught:
        inmind_hub.parse_repo_url(f'http://admin:{secret}@example.com/owner/dataset.git?ref=main')

    assert secret not in str(caught.value)
    assert 'example.com' not in str(caught.value)
