from typing import Any

from src.models.secret_field import Secret


class SecretFormFieldMixin:
    def to_python(self, value: Secret | Any | None) -> Any | None:
        if isinstance(value, Secret):
            val = value.get_secret_value()
        else:
            val = value
        return super().to_python(val)
