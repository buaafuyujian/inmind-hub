"""上传后的可选远端核验：四档策略与公共落地判定（包内私有实现）。"""

from .base import ExpectedFile, ExpectedLfsObject, RemoteVerifier, VerificationContext
from .blob_content import BlobContentVerifier
from .full import FullVerifier
from .landing import CandidateState, LandingResolver, require_landed
from .metadata import MetadataVerifier
from .off import OffVerifier

__all__ = [
    'BlobContentVerifier',
    'CandidateState',
    'ExpectedFile',
    'ExpectedLfsObject',
    'FullVerifier',
    'LandingResolver',
    'MetadataVerifier',
    'OffVerifier',
    'RemoteVerifier',
    'VerificationContext',
    'require_landed',
]
