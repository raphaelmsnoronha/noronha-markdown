"""O que muda entre Windows e macOS: pasta de dados e abertura de arquivos."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

MAC = sys.platform == "darwin"

if MAC:
    # App aberto pelo Finder não herda o PATH do Terminal (Homebrew: pandoc, soffice...; ~/bin: ferr).
    os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin",
                                          str(Path.home() / "bin"), str(Path.home() / ".local" / "bin")])


def user_data_dir(app_dir: Path) -> Path:
    """config.json e logs. No .app do Mac não se grava dentro do pacote."""
    if MAC and getattr(sys, "frozen", False):
        folder = Path.home() / "Library" / "Application Support" / "NoronhaMarkdown"
        folder.mkdir(parents=True, exist_ok=True)
        return folder
    return app_dir


def open_path(path: Path) -> None:
    if MAC:
        if subprocess.run(["open", str(path)], capture_output=True).returncode:
            subprocess.Popen(["open", "-t", str(path)])  # sem programa associado: editor de texto
    else:
        os.startfile(path)  # type: ignore[attr-defined]


def reveal_in_folder(path: Path) -> None:
    """Abre a pasta (Explorer ou Finder) com o arquivo já selecionado."""
    subprocess.Popen(["open", "-R", str(path)] if MAC else ["explorer", f"/select,{path}"])


def mac_is_dark() -> bool:
    result = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True, text=True)
    return result.stdout.strip() == "Dark"
