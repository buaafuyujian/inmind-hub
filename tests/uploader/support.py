"""uploader 测试共享设施（原 test_core.py 模块内定义，供 test_retry 等模块复用）。"""

from __future__ import annotations

import hashlib

from inmind_hub.config import HubConfig
from inmind_hub.uploader import LfsUploader, UploadArtifact

REPO = 'owner/repo'
BRANCH = 'out'
TOKEN = 'fake-gitea-secret'
DATA = b'png-content'
OID = hashlib.sha256(DATA).hexdigest()
SIZE = len(DATA)
BATCH_URI = f'/{REPO}.git/info/lfs/objects/batch'
VERIFY_URI = f'/api/v1/repos/{REPO}/info/lfs/verify'


def make_artifact(tmp_path, name='a.png', content=DATA, lfs=True) -> UploadArtifact:
    local = tmp_path / name
    local.write_bytes(content)
    return UploadArtifact(
        local_path=local,
        path=name,
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        lfs=lfs,
    )


def make_uploader(httpserver, *, token=TOKEN, progress=None, read_timeout=None, max_retries=None,
                  backoff_base=None, backoff_cap=None):
    cfg = (
        HubConfig(
            base_url=httpserver.url_for('/'),
            token=token,
            chunk_size=7,
            read_timeout=read_timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
            backoff_cap=backoff_cap,
        )
        .resolve(env={})
    )
    return LfsUploader(cfg, REPO, BRANCH, progress=progress)


def upload_row(*, href, headers=None, verify_href=None):
    actions = {'upload': {'href': href, 'header': headers or {}}}
    if verify_href is not None:
        actions['verify'] = {'href': verify_href}
    return {'oid': OID, 'size': SIZE, 'actions': actions}
