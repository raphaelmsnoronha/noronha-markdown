from __future__ import annotations

import subprocess

from config import APP_NAME
from plataforma import MAC


def notify_info(title: str, message: str) -> None:
    _notify(title, message)


def notify_success(title: str, message: str) -> None:
    _notify(f"✔ {title}", message)


def notify_error(title: str, message: str) -> None:
    _notify(f"✖ {title}", message)


def _notify(title: str, message: str) -> None:
    try:
        if MAC:
            subprocess.Popen(["osascript", "-e", "on run a", "-e",
                              "display notification (item 2 of a) with title (item 1 of a)",
                              "-e", "end run", title[:60], message[:250]])
            return
        from plyer import notification

        # O balão do Windows corta textos longos: título até 64 e mensagem até 256 caracteres.
        notification.notify(title=title[:60], message=message[:250], app_name=APP_NAME, timeout=8)
    except Exception:
        # Notifications are convenient but should never break conversion.
        return
