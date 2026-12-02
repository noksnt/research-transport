"""Transfer files between the local machine and Windows over OpenSSH."""
from .transport import TransferError, VerificationError, download, upload

__all__ = ["upload", "download", "TransferError", "VerificationError"]
__version__ = "0.1.0"
