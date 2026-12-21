from cryptography.fernet import Fernet, MultiFernet
from django.conf import settings


class SecurityUtil:
    keys: list[Fernet]

    def __init__(self):
        self.keys = [
            Fernet(settings.CRYPTO_KEY.encode()),
        ]

    def get_fernet(self) -> MultiFernet:
        return MultiFernet(self.get_keys())

    def get_keys(self) -> list[Fernet]:
        return self.keys


FERNET_UTIL = SecurityUtil()
