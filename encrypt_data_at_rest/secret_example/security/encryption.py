import base64
import binascii
import logging

from cryptography.fernet import Fernet
from django.conf import settings

from security.utils import FERNET_UTIL

logger = logging.getLogger(__name__)


def create_fernet_key() -> str:
    return Fernet.generate_key().decode()


def fernet_encrypt(val: str) -> str:
    """
    Encrypts a value using the current Fernet key.

    :param val: The value to encrypt.
    :return: The encrypted value.
    """
    fernet = FERNET_UTIL.get_fernet()
    return fernet.encrypt(val.encode()).decode()


def calculate_min_required_length(max_chars: int, *, ascii_only: bool = False) -> int:
    if max_chars < 0:
        raise ValueError("Length cannot be negative")
    expected_byte_length = max_chars if ascii_only else max_chars * 4
    raw_bytes = 57 + expected_byte_length + (16 - (expected_byte_length % 16))
    return 4 * ((raw_bytes + 2) // 3)


def fernet_rotated(val: str, old_key: str) -> str:
    """
    Rotates the current encrypted value
    :param old_key: the old key you used to encrypt the value
    :param val: a fernet created value
    :return: The rotated value.
    """
    crypto_key: str = settings.CRYPTO_KEY
    if crypto_key == old_key:
        raise ValueError("CRYPTO_KEY is not set")
    fernet = FERNET_UTIL.get_fernet()
    return fernet.rotate(val.encode()).decode()


MIN_FERNET_BYTES = 73


def could_be_fernet(val: str) -> bool:
    try:
        raw = base64.urlsafe_b64decode(val.encode("ascii"))
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return False

    if base64.urlsafe_b64encode(raw).decode("ascii") != val:
        return False

    if len(raw) < MIN_FERNET_BYTES:
        return False

    if raw[0] != 0x80:
        return False

    return True


if __name__ == "__main__":
    print(create_fernet_key())
