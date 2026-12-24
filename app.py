from __future__ import annotations

import argparse
import multiprocessing
import subprocess
import sys
import threading
from pathlib import Path

from config import APP_NAME, load_config
from conversion import convert_file, convert_text, save_markdown  # noqa: F401  (convert_file é a API pública)
from explorer_selection import get_selected_files
from hotkey import register_hotkey, run_hotkey_listener, unhook_hotkeys, wait_for_hotkeys  # noqa: F401
from logger import setup_logger
from lote import repetidos
from notifications import notify_error, notify_info, notify_success
from plataforma import reveal_in_folder

_busy = threading.Lock()
_last_output: list[Path] = []


def convert_selected_file() -> None:
    """Atalho global e bandeja: converte o que estiver selecionado no Explorer."""
    logger = setup_logger()
    if not _busy.acquire(blocking=False):
        notify_info(APP_NAME, "Já há uma conversão em andamento. Aguarde o aviso de conclusão.")
        return
    try:
        selected = get_selected_files()
        if not selected:
            notify_error("Nada para converter", "Nenhum arquivo selecionado no Windows Explorer.")
            return
        _convert_with_notifications(selected)
    except Exception as exc:
        logger.exception("Falha na conversão por atalho")
        notify_error("Falha ao converter", str(exc))
    finally:
        _busy.release()


def _convert_with_notifications(paths: list[Path], mode: str = "auto") -> int:
    """Converte avisando o início, o sucesso e cada erro. Devolve o número de falhas."""
    logger = setup_logger()
    total = len(paths)
    first = Path(paths[0]).name
    notify_info(f"{APP_NAME}: convertendo…", first if total == 1 else f"{total} arquivos, começando por {first}")
    outputs, errors, copies = _convert_batch(paths, mode)
    extra = f" {copies} cópia(s) idêntica(s) não repetida(s)." if copies else ""
    if outputs:
        _last_output[:] = [outputs[-1]]
    if errors:
        done = f"{len(outputs)} de {total} convertido(s). " if total > 1 else ""
        notify_error("Falha ao converter", done + " | ".join(errors) + extra)
    elif total == 1:
        notify_success("Markdown gerado", str(outputs[0]))
    else:
        notify_success("Markdown gerado", f"{len(outputs)} arquivos convertidos em {outputs[-1].parent}.{extra}")
    return len(errors)


def _convert_batch(paths: list, mode: str) -> tuple[list[Path], list[str], int]:
    """Converte o lote, uma vez só por conteúdo. Devolve saídas, erros e número de cópias."""
    logger = setup_logger()
    outputs: list[Path] = []
    errors: list[str] = []
    done: dict[int, Path] = {}
    # saídas deste lote não se sobrescrevem entre si, nem apagam um .md que também é entrada
    taken = {Path(path).resolve() for path in paths if Path(path).suffix.lower() == ".md"}
    copies = repetidos([Path(path) for path in paths])
    for index, path in enumerate(paths):
        name = Path(path).name
        if index in copies:
            original = Path(paths[copies[index]]).name
            if copies[index] in done:
                print(f"Cópia idêntica, não convertida: {name} = {original} ({done[copies[index]]})")
            else:
                errors.append(f"{name}: cópia idêntica de {original}, que não foi convertido")
                print(f"Erro em {errors[-1]}", file=sys.stderr)
            continue
        try:
            done[index] = convert_file(path, mode, taken=taken)
            outputs.append(done[index])
            print(f"Arquivo Markdown gerado: {outputs[-1]}")
        except Exception as exc:
            logger.exception("Falha ao converter arquivo")
            errors.append(f"{name}: {exc}")
            print(f"Erro em {name}: {exc}", file=sys.stderr)
    return outputs, errors, len(copies)


def _open_window() -> None:
    if getattr(sys, "frozen", False):
        subprocess.Popen([sys.executable, "--gui"])
    else:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--gui"])


def _show_last_output() -> None:
    if _last_output and _last_output[0].exists():
        reveal_in_folder(_last_output[0])
    else:
        notify_info(APP_NAME, "Nenhum Markdown foi gerado desde que o programa abriu.")


def run_background() -> None:
    config = load_config()
    logger = setup_logger()
    logger.info("Aplicativo iniciado em segundo plano. Hotkey=%s", config.hotkey)
    shortcut = config.hotkey.replace("+", " + ").title()
    notify_info(APP_NAME, f"Rodando em segundo plano. Selecione um arquivo no Explorer e aperte {shortcut}.")

    def on_hotkey() -> None:
        # Fora da thread do teclado, para um OCR demorado não travar o atalho.
        threading.Thread(target=convert_selected_file, daemon=True).start()

    register_hotkey(config.hotkey, on_hotkey)

    try:
        from tray import run_tray

        run_tray(on_hotkey, unhook_hotkeys, _open_window, _show_last_output, config.hotkey)
    except Exception as exc:
        logger.warning("Bandeja indisponível; mantendo apenas hotkey. error=%s", exc)
        wait_for_hotkeys()


def install_requirements() -> int:
    requirements = Path(__file__).with_name("requirements.txt")
    return subprocess.call([sys.executable, "-m", "pip", "install", "-r", str(requirements)])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="NoronhaMarkdown",
        description=f"{APP_NAME}: converte Word, PDF, planilhas, e-mails, páginas, imagens, .p7s, .zip e áudio em Markdown.",
    )
    parser.add_argument("file", nargs="*", help="Arquivo(s) para converter direto, sem abrir a janela.")
    parser.add_argument(
        "--mode",
        choices=["auto", "docx", "pdf", "pdf_ocr", "image", "html", "excel"],
        default="auto",
        help="Tipo de conversão a usar.",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Abre a janela (os arquivos informados já entram na lista).",
    )
    parser.add_argument(
        "--background",
        action="store_true",
        help="Executa em segundo plano aguardando o atalho global.",
    )
    parser.add_argument(
        "--sem-aviso",
        action="store_true",
        help="Não mostra notificações do Windows ao converter pela linha de comando.",
    )
    parser.add_argument(
        "--install-deps",
        action="store_true",
        help="Instala as dependências listadas em requirements.txt.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    if args.install_deps:
        if getattr(sys, "frozen", False):
            print("O aplicativo pronto já traz as dependências.", file=sys.stderr)
            return 2
        return install_requirements()

    logger = setup_logger()
    try:
        if args.background:
            if sys.platform == "darwin":
                print("O modo em segundo plano (atalho global) existe só no Windows.", file=sys.stderr)
                return 2
            run_background()
            return 0
        if args.gui or not args.file:
            from gui import run_gui

            run_gui(args.file)
            return 0
        if args.sem_aviso:
            return 1 if _convert_batch(args.file, args.mode)[1] else 0
        # Botão direito do Explorer: abre a janela já convertendo, para acompanhar o progresso.
        from gui import run_gui

        run_gui(args.file, auto_start=True)
        return 0
    except KeyboardInterrupt:
        logger.info("Aplicativo encerrado pelo usuário.")
        return 0
    except Exception as exc:
        logger.exception("Falha na execução")
        notify_error(f"{APP_NAME}: erro", str(exc))
        if sys.stderr is not None:
            print(f"Erro: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    multiprocessing.freeze_support()  # no .exe, os processos de leitura de PDF voltam por aqui
    raise SystemExit(main())
