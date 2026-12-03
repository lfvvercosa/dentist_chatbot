"""Owner-only storage for one local Google test-calendar refresh token."""

import json
import os
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.services.calendars.calendar import CalendarError

_STORE_ERROR = "The saved Google connection needs a private directory and an owner-only file."


class GoogleRefreshTokenStore:
    def __init__(self, path: Path, binding: str):
        self._path = path.expanduser()
        self._binding = binding

    def _check_directory(self) -> None:
        info = self._path.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError(_STORE_ERROR)

    def read(self) -> str | None:
        try:
            self._check_directory()
            with os.fdopen(
                os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            ) as file:
                info = os.fstat(file.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                ):
                    raise OSError(_STORE_ERROR)
                data = json.load(file)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise CalendarError(_STORE_ERROR) from None
        if not isinstance(data, dict):
            raise CalendarError("The saved Google connection could not be read.")
        if data.get("binding") != self._binding:
            return None
        refresh_token = data.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise CalendarError("The saved Google connection could not be read.")
        return refresh_token

    def write(self, refresh_token: str) -> None:
        temporary = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._check_directory()
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent, delete=False
            ) as file:
                temporary = Path(file.name)
                json.dump({"binding": self._binding, "refresh_token": refresh_token}, file)
            temporary.replace(self._path)
        except OSError:
            raise CalendarError(_STORE_ERROR) from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def clear(self) -> None:
        try:
            self._check_directory()
            self._path.unlink(missing_ok=True)
        except FileNotFoundError:
            return
        except OSError:
            raise CalendarError(_STORE_ERROR) from None
