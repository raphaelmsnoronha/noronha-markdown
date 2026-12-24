from __future__ import annotations

import ctypes
import os
import queue
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from tkinter import BooleanVar, TclError, Menu, StringVar, Tk, filedialog, messagebox, ttk

from config import APP_ID, APP_NAME, config_error, load_config, resource_path, save_setting
from conversion import Converted, convert_text, merge_documents, save_markdown
from converters.common import ConversionCancelled, check_cancel
from eta import MIN_ELAPSED, file_units_done, format_duration, page_progress, remaining_seconds, work_units
from file_detector import DIALOG_FILETYPES, TYPE_LABELS, detect_file_type, is_supported
from logger import setup_logger
from lote import repetidos
from markdown_writer import validate_output_path, write_markdown
from partes import dividir_saida
from postprocess import mask_data
from plataforma import MAC, mac_is_dark, open_path, reveal_in_folder
from postprocess import estimate_tokens, format_tokens

FOLDER_CONFIRM_LIMIT = 200
CLIPBOARD_WARN_CHARS = 2_000_000

STATUS_TEXT = {
    "fila": "Na fila",
    "convertendo": "Convertendo…",
    "pronto": "Pronto",
    "incompleto": "Incompleto",
    "erro": "Erro",
    "cancelado": "Cancelado",
}


@dataclass
class Item:
    path: Path
    status: str = "fila"
    output: Path | None = None
    tokens: int = 0
    error: str = ""
    note: str = ""  # complemento da situação (ex.: "OCR")


def run_gui(initial_files: Iterable[str | Path] | None = None, auto_start: bool = False) -> None:
    app = MainWindow(initial_files)
    if auto_start and initial_files:
        # Botão direito do Explorer: já abre convertendo, com a barra de progresso à vista.
        app.window.after(400, app.start)
    app.window.mainloop()


def _prepare_process() -> None:
    """Nitidez em telas com escala 125%/150% e ícone próprio na barra de tarefas."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass


def _create_window() -> Tk:
    try:
        from tkinterdnd2 import TkinterDnD

        return TkinterDnD.Tk()
    except Exception:
        return Tk()


def _system_is_dark() -> bool:
    try:
        if MAC:
            return mac_is_dark()
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except Exception:
        return False


def _on_screen(geometry: str) -> bool:
    """Evita reabrir a janela em um monitor que não está mais ligado."""
    width, _, x, y = (int(value) for value in re.findall(r"-?\d+", geometry.replace("+-", "+-")))
    if MAC:
        try:
            from AppKit import NSScreen

            screens = NSScreen.screens()
            base = screens[0].frame().size.height
            frames = [screen.frame() for screen in screens]
        except Exception:
            return True
        return any(
            x + width > f.origin.x + 100 and x < f.origin.x + f.size.width - 100
            and base - f.origin.y - f.size.height <= y < base - f.origin.y - 100
            for f in frames
        )
    try:
        metric = ctypes.windll.user32.GetSystemMetrics
        left, top, total_w, total_h = metric(76), metric(77), metric(78), metric(79)
    except (AttributeError, OSError):
        return True
    return x + width > left + 100 and x < left + total_w - 100 and top - 20 <= y < top + total_h - 100


class MainWindow:
    def __init__(self, initial_files: Iterable[str | Path] | None = None) -> None:
        _prepare_process()
        self.logger = setup_logger()
        self.window = _create_window()
        self.window.title(APP_NAME)
        self._set_window_icon()
        self.scale = max(1.0, self.window.winfo_fpixels("1i") / 96)

        config = load_config()
        self.items: dict[str, Item] = {}
        self.events: queue.Queue[Callable[[], None]] = queue.Queue()
        self.worker: threading.Thread | None = None
        self.cancel = threading.Event()
        self.started_at = 0.0
        self.progress_text = ""
        self.current_label = ""
        self.current_iid = ""
        # Estimativa de tempo: peso de cada arquivo (páginas do PDF; 1 para o resto)
        self.units: dict[str, int] = {}
        self.total_units = 0
        self.done_units = 0.0
        self.skipped_units = 0  # arquivos com erro: não entram no ritmo
        self.advanced_iids: set[str] = set()
        self.ocr_done = self.ocr_total = 0
        self.merging = False
        self.text_phase = False  # True: lendo o texto digital; False: OCR
        self.job_count = 0
        self.file_fraction = 0.0
        self.file_started_at = 0.0
        self.ocr_started_at = 0.0
        self.merged_tokens = 0
        self.split_limit = 0
        self.last_output: Path | None = None
        self.closing = False
        self.dark = False
        self.accent_style = "TButton"

        self.status_var = StringVar(value="Arraste arquivos ou pastas para a lista, ou use Adicionar.")
        self.progress_var = StringVar(value="")
        self.destination_mode = StringVar(value="pasta" if config.output_dir else "origem")
        self.destination_dir = config.output_dir
        self.destination_var = StringVar(value=config.output_dir or "(nenhuma pasta escolhida)")
        self.force_ocr_var = BooleanVar(value=False)
        self.merge_var = BooleanVar(value=False)
        self.open_after_var = BooleanVar(value=False)
        self.overwrite_var = BooleanVar(value=config.overwrite)
        self.clean_var = BooleanVar(value=config.clean_headers_footers)
        self.mask_var = BooleanVar(value=config.mask_data)

        self._apply_theme(config.theme)
        self._build()
        self._restore_geometry(config.window_geometry)
        self._enable_drag_drop()
        self._refresh_hint()
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)
        self.window.after(80, self._pump_events)
        if MAC:
            self.window.createcommand("::tk::mac::Quit", self._on_close)
            self.window.createcommand("::tk::mac::OpenDocument", lambda *paths: self.add_paths(paths))
            self._mac_menu()

        problem = config_error()
        if problem:
            self.status_var.set(problem)
        if initial_files:
            self.add_paths(initial_files)

    # ------------------------------------------------------------------ aparência

    def _px(self, value: int) -> int:
        return int(value * self.scale)

    def _mac_menu(self) -> None:
        """Sem isto a barra do topo mostra o menu do console do Tcl."""
        bar = Menu(self.window)
        files = Menu(bar, tearoff=False)
        for label, key, action in (("Adicionar arquivos…", "o", self._choose_files),
                                   ("Colar arquivos", "v", self._paste_files),
                                   ("Fechar", "w", self._on_close)):
            files.add_command(label=label, accelerator=f"Command-{key.upper()}", command=action)
            if key != "v":  # ⌘V já tem atalho próprio
                self.window.bind(f"<Command-{key}>", lambda event, run=action: run())
        bar.add_cascade(label="Arquivo", menu=files)
        bar.add_cascade(label="Janela", menu=Menu(bar, name="window", tearoff=False))
        self.window.configure(menu=bar)

    def _set_window_icon(self) -> None:
        if MAC:  # o ícone vem do .app; um .ico aqui vira ícone genérico na barra de título
            return
        icon_path = resource_path("resources", "icon.ico")
        if not icon_path.exists():
            icon_path = Path(__file__).resolve().parent / "resources" / "icon.ico"
        try:
            if icon_path.exists():
                self.window.iconbitmap(str(icon_path))
        except Exception:
            return

    def _apply_theme(self, theme: str) -> None:
        self.dark = theme == "escuro" or (theme not in ("claro", "escuro") and _system_is_dark())
        style = ttk.Style(self.window)
        try:
            import sv_ttk

            sv_ttk.set_theme("dark" if self.dark else "light", self.window)
            self.accent_style = "Accent.TButton"
        except Exception:
            self.dark = False
            self.accent_style = "TButton"
            try:
                style.theme_use("vista")
            except Exception:
                pass
            style.configure(".", font=("Segoe UI", 10))
        style.configure("Treeview", rowheight=self._px(28))
        muted = "#9aa0a6" if self.dark else "#6b7280"
        style.configure("Hint.TLabel", foreground=muted)
        style.configure("Muted.TLabel", foreground=muted)
        self._dark_titlebar()
        if hasattr(self, "tree"):
            self._configure_tags()

    def _dark_titlebar(self) -> None:
        if MAC:
            look = "darkaqua" if self.dark else "aqua"
            # Tk 8.6 usa o primeiro comando; o Tk 9 trocou pelo segundo.
            for command in (("::tk::unsupported::MacWindowStyle", "appearance", ".", look),
                            ("wm", "attributes", ".", "-appearance", look)):
                try:
                    self.window.tk.call(*command)
                    break
                except Exception:
                    continue
            return
        try:
            self.window.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.window.winfo_id())
            value = ctypes.c_int(1 if self.dark else 0)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
        except Exception:
            pass

    def _toggle_theme(self) -> None:
        theme = "claro" if self.dark else "escuro"
        self._persist_setting("theme", theme)
        self._apply_theme(theme)
        self.theme_button.configure(text="Tema claro" if self.dark else "Tema escuro")

    def _configure_tags(self) -> None:
        self.tree.tag_configure("pronto", foreground="#81c784" if self.dark else "#2e7d32")
        self.tree.tag_configure("incompleto", foreground="#ffca28" if self.dark else "#b26a00")
        self.tree.tag_configure("erro", foreground="#ef9a9a" if self.dark else "#c62828")
        self.tree.tag_configure("cancelado", foreground="#ffcc80" if self.dark else "#b26a00")

    def _restore_geometry(self, geometry: str) -> None:
        self.window.minsize(self._px(760), self._px(520))
        if re.fullmatch(r"\d+x\d+[+-]\d+[+-]\d+", geometry or "") and _on_screen(geometry):
            try:
                self.window.geometry(geometry)
                return
            except Exception:
                pass
        self.window.geometry(f"{self._px(940)}x{self._px(640)}")

    # ------------------------------------------------------------------ montagem

    def _build(self) -> None:
        pad = self._px(8)
        root = ttk.Frame(self.window, padding=pad * 2)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)

        # Linha 0: entrada de arquivos
        top = ttk.Frame(root)
        top.grid(row=0, column=0, sticky="ew")
        self.add_button = ttk.Button(top, text="Adicionar arquivos…", command=self._choose_files)
        self.add_button.pack(side="left")
        self.add_folder_button = ttk.Button(top, text="Adicionar pasta…", command=self._choose_folder)
        self.add_folder_button.pack(side="left", padx=(pad, 0))
        self.remove_button = ttk.Button(top, text="Remover", command=self._remove_selected)
        self.remove_button.pack(side="left", padx=(pad, 0))
        self.clear_button = ttk.Button(top, text="Limpar lista", command=self._clear)
        self.clear_button.pack(side="left", padx=(pad, 0))
        self.theme_button = ttk.Button(
            top, text="Tema claro" if self.dark else "Tema escuro", command=self._toggle_theme
        )
        self.theme_button.pack(side="right")

        # Linha 1: lista
        list_frame = ttk.Frame(root)
        list_frame.grid(row=1, column=0, sticky="nsew", pady=(pad, pad))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        columns = ("arquivo", "pasta", "tipo", "situacao", "tokens")
        self.tree = ttk.Treeview(list_frame, columns=columns, show="headings", selectmode="extended")
        for column, title, width, stretch in (
            ("arquivo", "Arquivo", 300, True),
            ("pasta", "Pasta", 120, False),
            ("tipo", "Tipo", 80, False),
            ("situacao", "Situação", 220, False),
            ("tokens", "Tamanho p/ IA", 110, False),
        ):
            self.tree.heading(column, text=title, anchor="w")
            self.tree.column(column, width=self._px(width), minwidth=self._px(60), anchor="w", stretch=stretch)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scrollbar.set)
        self._configure_tags()

        self.hint = ttk.Label(
            list_frame,
            text=(
                "Arraste arquivos ou pastas para cá (ou clique para escolher)\n"
                "Word, PDF, Excel, e-mails, HTML, imagens, TXT, MD e LaTeX"
            ),
            style="Hint.TLabel",
            justify="center",
            cursor="hand2",
        )
        self.hint.bind("<Button-1>", lambda event: self._choose_files())

        self.tree.bind("<Delete>", lambda event: self._remove_selected())
        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<Return>", lambda event: self._open_selected())
        self.tree.bind("<Button-3>", self._show_menu)
        self.tree.bind("<Control-a>", lambda event: self.tree.selection_set(self.tree.get_children()))
        self.tree.bind("<Alt-Up>", lambda event: self._move(-1))
        self.tree.bind("<Alt-Down>", lambda event: self._move(1))
        self.window.bind("<Control-v>", lambda event: self._paste_files())
        if MAC:  # Command no lugar de Control; botão direito é o 2
            self.window.bind("<Command-v>", lambda event: self._paste_files())
            self.tree.bind("<Command-a>", lambda event: self.tree.selection_set(self.tree.get_children()))
            self.tree.bind("<Button-2>", self._show_menu)
            self.tree.bind("<BackSpace>", lambda event: self._remove_selected())
            self.tree.bind("<Option-Up>", lambda event: self._move(-1))
            self.tree.bind("<Option-Down>", lambda event: self._move(1))
            self.tree.bind("<Control-Button-1>", lambda event: (self._show_menu(event), "break")[1])

        self.menu = Menu(self.window, tearoff=False)
        self.menu.add_command(label="Abrir o Markdown", command=self._open_selected)
        self.menu.add_command(label="Mostrar na pasta", command=self._open_folder)
        self.menu.add_command(label="Copiar o Markdown", command=self._copy_markdown)
        self.menu.add_command(label="Copiar a mensagem de erro", command=self._copy_error)
        self.menu.add_separator()
        self.menu.add_command(label="Converter de novo", command=self._requeue_selected)
        self.menu.add_command(label=f"Mover para cima  ({'⌥' if MAC else 'Alt+'}↑)", command=lambda: self._move(-1))
        self.menu.add_command(label=f"Mover para baixo  ({'⌥' if MAC else 'Alt+'}↓)", command=lambda: self._move(1))
        self.menu.add_separator()
        self.menu.add_command(label=f"Remover da lista  ({'⌫' if MAC else 'Delete'})", command=self._remove_selected)

        # Linha 2: destino
        destination = ttk.Frame(root)
        destination.grid(row=2, column=0, sticky="ew")
        destination.columnconfigure(3, weight=1)
        ttk.Label(destination, text="Salvar:").grid(row=0, column=0, sticky="w", padx=(0, pad))
        ttk.Radiobutton(
            destination, text="ao lado do arquivo original", value="origem",
            variable=self.destination_mode, command=self._destination_changed,
        ).grid(row=0, column=1, sticky="w")
        ttk.Radiobutton(
            destination, text="nesta pasta:", value="pasta",
            variable=self.destination_mode, command=self._destination_changed,
        ).grid(row=0, column=2, sticky="w", padx=(pad * 2, pad))
        ttk.Label(destination, textvariable=self.destination_var, anchor="w", style="Muted.TLabel").grid(
            row=0, column=3, sticky="ew"
        )
        ttk.Button(destination, text="Escolher…", command=self._choose_destination).grid(
            row=0, column=4, sticky="e", padx=(pad, 0)
        )

        # Linha 3: opções
        options = ttk.Frame(root)
        options.grid(row=3, column=0, sticky="ew", pady=(pad, 0))
        self.option_boxes = []
        for text, variable, command in (
            ("Forçar OCR", self.force_ocr_var, None),
            ("Juntar em um .md", self.merge_var, None),
            ("Mascarar dados", self.mask_var, self._mask_changed),
        ):
            box = ttk.Checkbutton(options, text=text, variable=variable)
            if command:
                box.configure(command=command)
            box.pack(side="left", padx=(0, pad * 2))
            self.option_boxes.append(box)

        self.more_button = ttk.Menubutton(options, text="Mais opções…")
        self.more_menu = Menu(self.more_button, tearoff=False)
        self.more_menu.add_checkbutton(label="Abrir ao terminar", variable=self.open_after_var)
        self.more_menu.add_checkbutton(
            label="Substituir o .md que já existir",
            variable=self.overwrite_var,
            command=lambda: self._persist_setting("overwrite", self.overwrite_var.get()),
        )
        self.more_menu.add_checkbutton(
            label="Tirar cabeçalho e rodapé repetidos (PDF)",
            variable=self.clean_var,
            command=lambda: self._persist_setting("clean_headers_footers", self.clean_var.get()),
        )
        self.more_button.configure(menu=self.more_menu)
        self.more_button.pack(side="left")
        self.option_boxes.append(self.more_button)

        # Linha 4: andamento
        progress = ttk.Frame(root)
        progress.grid(row=4, column=0, sticky="ew", pady=(pad, 0))
        progress.columnconfigure(1, weight=1)
        self.bar = ttk.Progressbar(progress, mode="determinate", length=self._px(220))
        self.bar.grid(row=0, column=0, sticky="w", padx=(0, pad))
        ttk.Label(progress, textvariable=self.progress_var, anchor="w").grid(
            row=0, column=1, sticky="ew"
        )
        self.cancel_button = ttk.Button(progress, text="Cancelar", command=self._cancel, state="disabled")
        self.cancel_button.grid(row=0, column=2, sticky="e", padx=(pad, 0))
        self.bar.grid_remove()
        self.cancel_button.grid_remove()

        # Linha 5: ações
        ttk.Separator(root).grid(row=5, column=0, sticky="ew", pady=pad)
        actions = ttk.Frame(root)
        actions.grid(row=6, column=0, sticky="ew")
        ttk.Button(actions, text="Copiar Markdown", command=self._copy_markdown).pack(side="left")
        ttk.Button(actions, text="Mostrar na pasta", command=self._open_folder).pack(side="left", padx=(pad, 0))
        self.convert_button = ttk.Button(
            actions, text="Converter", style=self.accent_style, command=self.start, width=18
        )
        self.convert_button.pack(side="right")

        # Linha 7: mensagem
        self.status_label = ttk.Label(root, textvariable=self.status_var, anchor="w", style="Muted.TLabel")
        self.status_label.grid(row=7, column=0, sticky="ew", pady=(pad, 0))
        root.bind(
            "<Configure>",
            lambda event: self.status_label.configure(wraplength=max(200, event.width - pad * 4)),
        )

    def _refresh_hint(self) -> None:
        if self.items:
            self.hint.place_forget()
        else:
            self.hint.place(relx=0.5, rely=0.55, anchor="center")

    # ------------------------------------------------------------------ arrastar e colar

    def _enable_drag_drop(self) -> None:
        if self._enable_tkinterdnd2():
            return
        self._enable_windnd()

    def _enable_tkinterdnd2(self) -> bool:
        try:
            from tkinterdnd2 import DND_FILES
        except Exception:
            return False

        def dropped(event: object) -> None:
            data = getattr(event, "data", "")
            try:
                paths = self.window.tk.splitlist(data)
            except TclError:
                self.status_var.set("Não foi possível ler o que foi arrastado. Use Adicionar arquivos.")
                return
            self.add_paths(paths)

        try:
            for widget in (self.window, self.tree, self.hint):
                widget.drop_target_register(DND_FILES)  # type: ignore[attr-defined]
                widget.dnd_bind("<<Drop>>", dropped)  # type: ignore[attr-defined]
            return True
        except Exception:
            return False

    def _enable_windnd(self) -> None:
        try:
            import windnd
        except Exception:
            self.status_var.set("Arrastar arquivos está indisponível; use o botão Adicionar.")
            return

        def dropped(files: list[bytes | str]) -> None:
            self.add_paths([_decode_drop_path(item) for item in files])

        try:
            self.window.update_idletasks()
            windnd.hook_dropfiles(self.window, func=dropped, force_unicode=True)
        except Exception:
            self.status_var.set("Arrastar arquivos está indisponível; use o botão Adicionar.")

    def _paste_files(self) -> None:
        """Ctrl+V: arquivos copiados no Explorer (ou um caminho copiado como texto)."""
        paths: list[str] = []
        if MAC:  # o texto da área de transferência só traz os nomes, sem a pasta
            try:
                from AppKit import NSURL, NSPasteboard, NSPasteboardURLReadingFileURLsOnlyKey

                urls = NSPasteboard.generalPasteboard().readObjectsForClasses_options_(
                    [NSURL], {NSPasteboardURLReadingFileURLsOnlyKey: True}) or []
                paths = [str(url.path()) for url in urls]
            except Exception:
                paths = []
        else:
            try:
                import win32clipboard
                import win32con

                win32clipboard.OpenClipboard()
                try:
                    if win32clipboard.IsClipboardFormatAvailable(win32con.CF_HDROP):
                        paths = list(win32clipboard.GetClipboardData(win32con.CF_HDROP))
                finally:
                    win32clipboard.CloseClipboard()
            except Exception:
                paths = []
        if not paths:
            try:
                text = self.window.clipboard_get()
                paths = [line.strip().strip('"') for line in text.splitlines() if line.strip()][:500]
                paths = [path for path in paths if len(path) < 400 and Path(path).exists()]
            except Exception:
                paths = []
        if paths:
            self.add_paths(paths)
        else:
            self.status_var.set("Não há arquivos na área de transferência para colar.")

    # ------------------------------------------------------------------ lista

    @property
    def running(self) -> bool:
        return self.worker is not None

    def _choose_files(self) -> None:
        if self.running:
            return
        selected = filedialog.askopenfilenames(title="Escolha os arquivos", filetypes=DIALOG_FILETYPES)
        if selected:
            self.add_paths(selected)

    def _choose_folder(self) -> None:
        if self.running:
            return
        selected = filedialog.askdirectory(title="Escolha a pasta (as subpastas também entram)")
        if selected:
            self.add_paths([selected])

    def add_paths(self, paths: Iterable[str | Path]) -> None:
        if self.running:
            self.status_var.set("Aguarde a conversão terminar para adicionar mais arquivos.")
            return
        paths = [Path(str(raw)) for raw in paths]
        folders = [path for path in paths if path.is_dir()]
        if folders:
            # Pasta grande ou na nuvem demora: a varredura não pode congelar a janela.
            self.status_var.set("Lendo a pasta…")

            def scan() -> None:
                found: list[Path] = []
                for folder in folders:
                    try:
                        found.extend(sorted(p for p in folder.rglob("*") if p.is_file() and is_supported(p)))
                    except OSError:
                        self.logger.warning("Não foi possível ler uma pasta.")
                others = [path for path in paths if path not in folders]
                self.events.put(lambda: self.add_paths(others + found))

            threading.Thread(target=scan, daemon=True).start()
            return
        files: list[Path] = []
        unsupported = 0
        for raw in paths:
            path = Path(str(raw))
            try:
                if path.is_file():
                    if is_supported(path):
                        files.append(path)
                    else:
                        unsupported += 1
            except OSError:
                unsupported += 1
        if len(files) > FOLDER_CONFIRM_LIMIT and not messagebox.askyesno(
            "Muitos arquivos", f"Foram encontrados {len(files)} arquivos. Adicionar todos à lista?"
        ):
            return

        existing = {item.path for item in self.items.values()}
        added = repeated = 0
        for path in files:
            if path in existing:
                repeated += 1
                continue
            existing.add(path)
            item = Item(path=path)
            iid = self.tree.insert("", "end", values=self._row(item))
            self.items[iid] = item
            added += 1

        parts = [f"{added} arquivo(s) adicionado(s)"]
        if unsupported:
            parts.append(f"{unsupported} ignorado(s) por formato não suportado")
        if repeated:
            parts.append(f"{repeated} já estava(m) na lista")
        self.status_var.set("; ".join(parts) + ".")
        self._refresh_hint()

    def _row(self, item: Item) -> tuple[str, str, str, str, str]:
        situation = STATUS_TEXT[item.status]
        if item.status == "erro" and item.error:
            situation = f"Erro: {item.error.splitlines()[0]}"
        elif item.note:
            situation = f"{situation} ({item.note})" if item.status in ("pronto", "incompleto") else item.note
        tokens = format_tokens(item.tokens) if item.tokens else ""
        kind = TYPE_LABELS.get(detect_file_type(item.path), "?")
        return (item.path.name, str(item.path.parent), kind, situation, tokens)

    def _update_row(self, iid: str) -> None:
        item = self.items.get(iid)
        if item is None or not self.tree.exists(iid):
            return
        tag = item.status if item.status in ("pronto", "incompleto", "erro", "cancelado") else ""
        self.tree.item(iid, values=self._row(item), tags=(tag,) if tag else ())

    def _remove_selected(self) -> None:
        if self.running:
            return
        for iid in self.tree.selection():
            self.tree.delete(iid)
            self.items.pop(iid, None)
        self._refresh_hint()

    def _clear(self) -> None:
        if self.running:
            return
        self.tree.delete(*self.tree.get_children())
        self.items.clear()
        self._refresh_hint()
        self.status_var.set("Lista vazia. Arraste arquivos ou pastas, ou use Adicionar.")

    def _move(self, step: int) -> str:
        if self.running:
            return "break"
        selection = [iid for iid in self.tree.get_children() if iid in self.tree.selection()]
        if step > 0:
            selection.reverse()
        total = len(self.tree.get_children())
        for iid in selection:
            index = self.tree.index(iid) + step
            if 0 <= index < total:
                self.tree.move(iid, "", index)
        return "break"

    def _requeue_selected(self) -> None:
        if self.running:
            return
        for iid in self.tree.selection():
            item = self.items[iid]
            item.status, item.error, item.note = "fila", "", ""
            self._update_row(iid)

    def _show_menu(self, event: object) -> None:
        iid = self.tree.identify_row(getattr(event, "y", 0))
        if not iid:
            return
        if iid not in self.tree.selection():
            self.tree.selection_set(iid)
        item = self.items[iid]
        has_output = item.output is not None and item.output.exists()
        for index in (0, 1, 2):
            self.menu.entryconfigure(index, state="normal" if has_output else "disabled")
        self.menu.entryconfigure(3, state="normal" if item.error else "disabled")
        self.menu.tk_popup(getattr(event, "x_root", 0), getattr(event, "y_root", 0))

    def _on_double_click(self, event: object) -> None:
        iid = self.tree.identify_row(getattr(event, "y", 0))
        if not iid:
            return
        item = self.items[iid]
        if item.status == "erro":
            messagebox.showerror(
                "Erro na conversão",
                f"{item.path.name}\n\n{item.error}\n\nOs detalhes ficam no app.log, na pasta logs do programa.",
            )
        else:
            self._open_selected()

    # ------------------------------------------------------------------ destino e opções

    def _persist_setting(self, key: str, value: str | bool) -> bool:
        try:
            save_setting(key, value)
        except (OSError, ValueError) as exc:
            messagebox.showwarning(
                "Falha ao salvar a configuração",
                f"A alteração vale nesta janela. Falha ao atualizar o config.json:\n{exc}",
            )
            return False
        return True

    def _destination_changed(self) -> None:
        if self.destination_mode.get() == "origem":
            if self._persist_setting("output_dir", ""):
                self.status_var.set(
                    "Cada Markdown será salvo ao lado do arquivo original"
                    + ("." if MAC else " (vale também para o atalho Ctrl+Alt+M e o botão direito).")
                )
        elif self.destination_dir:
            self._persist_setting("output_dir", self.destination_dir)
        else:
            self._choose_destination()

    def _choose_destination(self) -> None:
        selected = filedialog.askdirectory(
            title="Escolha a pasta para salvar os Markdown",
            initialdir=self.destination_dir or str(Path.home()),
        )
        if selected:
            self.destination_dir = str(Path(selected))
            self.destination_var.set(self.destination_dir)
            self.destination_mode.set("pasta")
            if self._persist_setting("output_dir", self.destination_dir):
                self.status_var.set(
                    "Destino salvo." if MAC else
                    "Destino salvo. Vale também para o atalho Ctrl+Alt+M e para o botão direito do Explorer."
                )
        elif not self.destination_dir:
            self.destination_mode.set("origem")

    def _output_dir(self) -> str:
        return self.destination_dir if self.destination_mode.get() == "pasta" else ""

    def _mask_changed(self) -> None:
        enabled = self.mask_var.get()
        self._persist_setting("mask_data", enabled)
        if enabled:
            messagebox.showinfo(
                "Mascarar dados: confira o resultado",
                "Esta opção troca por [CPF], [CNPJ], [E-MAIL] e [TELEFONE] apenas os dados escritos "
                "com a pontuação usual.\n\n"
                "Ela NÃO encontra nomes sozinha, nem RG, endereço, conta bancária ou CPF sem pontos. "
                "Para trocar nomes, liste-os em \"mask_names\" no config.json "
                "(ex.: \"Fulano de Tal\": \"AUTOR\").\n\n"
                "Leia o Markdown antes de enviar a uma IA: a opção reduz a exposição, não garante o sigilo.",
            )

    # ------------------------------------------------------------------ conversão

    def start(self, merged_path: Path | None = None) -> None:
        """Converte a lista. `merged_path` só é passado por testes; na janela ele é perguntado."""
        if self.running:
            return
        order = list(self.tree.get_children())
        if not order:
            messagebox.showwarning("Lista vazia", "Adicione um ou mais arquivos para converter.")
            return

        output_dir = self._output_dir()
        if self.merge_var.get():
            if merged_path is None:
                first = self.items[order[0]].path
                chosen = filedialog.asksaveasfilename(
                    title="Salvar o Markdown reunido como",
                    initialdir=output_dir or str(first.parent),
                    initialfile=f"{first.parent.name or 'documentos'} - reunido.md",
                    defaultextension=".md",
                    filetypes=[("Markdown", "*.md")],
                )
                if not chosen:
                    return
                merged_path = Path(chosen)
            try:
                validate_output_path(merged_path, (self.items[iid].path for iid in order))
            except (OSError, RuntimeError, ValueError) as exc:
                messagebox.showerror("Destino inválido", str(exc))
                return
            targets = order
        else:
            merged_path = None
            targets = [iid for iid in order if self.items[iid].status != "pronto"]
            if not targets:
                if not messagebox.askyesno(
                    "Tudo já foi convertido",
                    "Todos os arquivos da lista já foram convertidos.\n\nConverter todos de novo?",
                ):
                    return
                targets = order

        for iid in targets:
            item = self.items[iid]
            item.status, item.error, item.note = "fila", "", ""
            item.output, item.tokens = None, 0
            self._update_row(iid)

        config = replace(
            load_config(), overwrite=self.overwrite_var.get(),
            clean_headers_footers=self.clean_var.get(), mask_data=self.mask_var.get(),
        )
        self.split_limit = config.limite_tokens_md
        jobs = [(iid, self.items[iid].path) for iid in targets]
        inputs = tuple(path for _, path in jobs)
        force_ocr = self.force_ocr_var.get()
        open_after = self.open_after_var.get()
        cancel = self.cancel = threading.Event()
        self.merged_tokens = 0
        self._set_running(True, len(jobs))
        self._set_units({iid: 1 for iid, _ in jobs})

        def post(action: Callable[[], None]) -> None:
            self.events.put(action)

        def worker() -> None:
            converted: list[tuple[str, Converted]] = []
            outputs: list[Path] = []
            # saídas do lote não se sobrescrevem, nem apagam um .md que também é entrada
            taken = {path.resolve() for path in inputs if path.suffix.lower() == ".md"}
            errors = 0
            cancelled = False
            stop_weights = threading.Event()

            def scan_weights() -> None:
                for iid, path in jobs:
                    if cancel.is_set() or stop_weights.is_set():
                        break
                    weight = work_units(path)
                    if cancel.is_set() or stop_weights.is_set():
                        break
                    post(lambda i=iid, w=weight: self._set_unit(i, w))

            threading.Thread(target=scan_weights, daemon=True).start()
            try:
                copies = repetidos([path for _, path in jobs], cancel)
            except ConversionCancelled:
                copies = {}
            done: dict[int, Path | None] = {}  # posição convertida -> .md (None no reunido)
            repeated: list[tuple[str, str]] = []
            for number, (iid, path) in enumerate(jobs, 1):
                if cancel.is_set():
                    cancelled = True
                    break
                post(lambda i=iid, n=number, p=path: self._job_started(i, n, len(jobs), p))
                if number - 1 in copies:
                    original = copies[number - 1]
                    name = jobs[original][1].name
                    if original in done:
                        repeated.append((path.name, name))
                        post(lambda i=iid, n=name, o=done[original]: self._job_repeated(i, n, o))
                    else:
                        errors += 1
                        post(lambda i=iid, n=name: self._job_failed(
                            i, f"Cópia idêntica de {n}, que não foi convertido."))
                    post(lambda i=iid: self._advance(i))
                    continue
                try:
                    ocr_types = (".pdf", ".p7s", ".zip", ".rar")
                    mode = "pdf_ocr" if force_ocr and path.suffix.lower() in ocr_types else "auto"
                    result = convert_text(
                        path, mode, config=config, cancel=cancel,
                        progress=lambda message: post(lambda m=message: self._job_detail(m)),
                    )
                    if merged_path is None:
                        output = save_markdown(
                            result.source, result.markdown, output_dir, config=config,
                            taken=taken, cancel=cancel,
                        )
                        outputs.append(output)
                        done[number - 1] = output
                        post(lambda i=iid, r=result, o=output: self._job_done(i, r, o))
                    else:
                        converted.append((iid, result))
                        done[number - 1] = None
                        post(lambda i=iid: self._job_prepared(i))
                except ConversionCancelled:
                    cancelled = True
                    post(lambda i=iid: self._job_failed(i, "", cancelled=True))
                    break
                except Exception as exc:
                    errors += 1
                    self.logger.exception("Falha ao converter o arquivo")
                    post(lambda i=iid, e=str(exc) or type(exc).__name__: self._job_failed(i, e))
                post(lambda i=iid: self._advance(i))

            if merged_path is not None and not cancelled and len(converted) + len(repeated) == len(jobs):
                post(self._merging)
                try:
                    check_cancel(cancel)
                    text = merge_documents(
                        [result for _, result in converted], merged_path.stem,
                        config.mask_data, config.mask_names, repeated,
                    )
                    write_markdown(merged_path, text, inputs=inputs, cancel=cancel)
                    rotulo = mask_data(merged_path.stem, config.mask_names)[0] if config.mask_data else None
                    dividir_saida(merged_path, text, config.limite_tokens_md, rotulo)
                    outputs.append(merged_path)
                    post(lambda t=estimate_tokens(text): self._merge_done(converted, merged_path, t))
                    for index in copies:
                        iid, name = jobs[index][0], jobs[copies[index]][1].name
                        post(lambda i=iid, n=name: self._job_repeated(i, n, merged_path))
                except ConversionCancelled:
                    cancelled = True
                except Exception as exc:
                    errors = len(jobs)
                    self.logger.exception("Falha ao gravar o Markdown reunido")
                    for iid, _ in jobs:
                        post(lambda i=iid, e=str(exc) or type(exc).__name__: self._job_failed(i, e))
            stop_weights.set()
            post(lambda: self._finish(outputs, errors, cancelled, open_after, merged_path is not None, jobs))

        self.worker = threading.Thread(target=worker, daemon=True)
        self.worker.start()

    def _pump_events(self) -> None:
        """Aplica na janela o que a thread de conversão pediu (o Tk só aceita a thread principal)."""
        try:
            while True:
                self.events.get_nowait()()
        except queue.Empty:
            pass
        except Exception:
            self.logger.exception("Falha ao atualizar a janela")
        if self.running:
            self.progress_var.set(self._progress_line(time.monotonic()))
        if not self.closing or self.running:
            self.window.after(80, self._pump_events)

    # ------------------------------------------------------------------ tempo estimado

    def _file_remaining(self, now: float) -> float | None:
        if self.file_fraction <= 0:
            return None
        return remaining_seconds(now - self.ocr_started_at, self.file_fraction, 1.0)

    def _total_remaining(self, now: float) -> float | None:
        current = 0.0
        if self.text_phase:
            current = min(self.ocr_done, self.units.get(self.current_iid, 1))
        elif self.ocr_total:
            current = file_units_done(self.units.get(self.current_iid, 1), self.ocr_done, self.ocr_total)
        done = self.done_units + current
        return remaining_seconds(now - self.started_at, done, self.total_units - self.skipped_units)

    def _progress_line(self, now: float) -> str:
        """Ex.: '2/5 · peticao.pdf · OCR: página 12 de 80  ·  01:10  ·  esta etapa: falta ~03:20  ·  total: falta ~08:00'."""
        elapsed = now - self.started_at
        parts = [self.progress_text, format_duration(elapsed)]
        file_left = self._file_remaining(now)
        if file_left is not None:
            parts.append(f"esta etapa: falta ~{format_duration(file_left)}")
        if self.merging:
            pass
        elif self.job_count > 1:
            total_left = self._total_remaining(now)
            if total_left is not None:
                parts.append(f"total: falta ~{format_duration(total_left)}")
            elif elapsed >= MIN_ELAPSED:
                parts.append("total: calculando…")
        return "  ·  ".join(part for part in parts if part)

    def _set_units(self, weights: dict[str, int]) -> None:
        self.units = dict(weights)
        self.total_units = sum(weights.values())
        if self.total_units:
            self.bar.configure(maximum=self.total_units, value=self.done_units + self.skipped_units)

    def _set_unit(self, iid: str, weight: int) -> None:
        if not self.running or iid not in self.units:
            return
        old = self.units[iid]
        if old == weight:
            return
        self.units[iid] = weight
        delta = weight - old
        self.total_units += delta
        if iid in self.advanced_iids:
            item = self.items.get(iid)
            if item is not None and item.status == "erro":
                self.skipped_units += delta
            else:
                self.done_units += delta
        if self.total_units:
            self.bar.configure(maximum=self.total_units, value=self.done_units + self.skipped_units)

    def _advance(self, iid: str) -> None:
        self.advanced_iids.add(iid)
        weight = self.units.get(iid, 1)
        item = self.items.get(iid)
        if item is not None and item.status == "erro":
            self.skipped_units += weight
        else:
            self.done_units += weight
        self.file_fraction, self.ocr_done, self.ocr_total, self.text_phase = 0.0, 0, 0, False
        self.bar.configure(value=self.done_units + self.skipped_units)

    def _merging(self) -> None:
        self.merging = True
        self.file_fraction = 0.0
        self.progress_text = "Juntando e gravando o Markdown reunido…"

    def _set_running(self, running: bool, total: int = 0) -> None:
        state = "disabled" if running else "normal"
        for widget in (self.add_button, self.add_folder_button, self.remove_button, self.clear_button,
                       self.convert_button, *self.option_boxes):
            widget.configure(state=state)
        self.cancel_button.configure(state="normal" if running else "disabled", text="Cancelar")
        if running:
            self.bar.grid()
            self.cancel_button.grid()
            self.started_at = self.file_started_at = time.monotonic()
            self.units, self.total_units, self.done_units, self.skipped_units = {}, 0, 0.0, 0
            self.advanced_iids = set()
            self.job_count, self.file_fraction, self.merging = total, 0.0, False
            self.ocr_done = self.ocr_total = 0
            self.progress_text = "Preparando…"
            self.bar.configure(maximum=max(total, 1), value=0)
            self.status_var.set("Convertendo… A janela continua livre; use Cancelar para interromper.")
        else:
            self.bar.grid_remove()
            self.cancel_button.grid_remove()

    def _job_started(self, iid: str, number: int, total: int, path: Path) -> None:
        self.current_iid = iid
        self.file_started_at = self.ocr_started_at = time.monotonic()
        self.file_fraction, self.ocr_done, self.ocr_total, self.text_phase = 0.0, 0, 0, False
        self.current_label = f"{number}/{total}  ·  {path.name}"
        self.progress_text = self.current_label
        item = self.items.get(iid)
        if item:
            item.status, item.note = "convertendo", ""
            self._update_row(iid)
            self.tree.see(iid)

    def _job_detail(self, message: str) -> None:
        self.progress_text = f"{self.current_label}  ·  {message}"
        pages = page_progress(message)
        if pages is not None:
            self.ocr_done, self.ocr_total = pages
            self.text_phase = message.startswith("Texto")
            if self.ocr_done == 0:
                self.ocr_started_at = time.monotonic()
            self.file_fraction = self.ocr_done / self.ocr_total
        item = self.items.get(self.current_iid)
        if item and item.status == "convertendo":
            file_left = self._file_remaining(time.monotonic())
            item.note = f"{message} · falta ~{format_duration(file_left)}" if file_left else message
            self._update_row(self.current_iid)

    def _job_prepared(self, iid: str) -> None:
        item = self.items[iid]
        item.note = "Aguardando os demais documentos para gravar o reunido."
        self._update_row(iid)

    def _job_repeated(self, iid: str, original: str, output: Path | None) -> None:
        item = self.items.get(iid)
        if not item:
            return
        if output is None:  # reunido: a situação final vem quando o arquivo for gravado
            item.note = f"Cópia idêntica de {original}"
        else:
            item.status, item.error, item.output = "pronto", "", output
            item.note = f"cópia idêntica de {original}, convertida uma vez"
        self._update_row(iid)

    def _job_done(self, iid: str, result: Converted, output: Path) -> None:
        item = self.items.get(iid)
        if not item:
            return
        failed_pages = tuple(getattr(result, "failed_pages", ()) or ())
        warnings = tuple(getattr(result, "warnings", ()) or ())
        incomplete = bool(failed_pages) or any(
            mark in warning.lower() for warning in warnings for mark in ("pdf com defeito", "não convertido")
        )
        item.status = "incompleto" if incomplete else "pronto"
        item.error = ""
        item.output, item.tokens = output, result.tokens
        notes = []
        if failed_pages:
            if len(failed_pages) == 1:
                notes.append(f"pág. {failed_pages[0]} falhou")
            else:
                notes.append(f"pág. {', '.join(str(page) for page in failed_pages)} falharam")
        if result.used_ocr:
            notes.append("OCR")
        if result.pages:
            notes.append(f"{result.pages} pág.")
        if result.masked:
            notes.append(f"{result.masked} dado(s) mascarado(s)")
        notes.extend(warnings)
        if self.split_limit and result.tokens > self.split_limit:
            notes.append("dividido em índice e partes")
        item.note = ", ".join(notes)
        self.last_output = output
        self._update_row(iid)

    def _job_failed(self, iid: str, error: str, cancelled: bool = False) -> None:
        item = self.items.get(iid)
        if not item:
            return
        item.status, item.error, item.note = ("cancelado" if cancelled else "erro"), error, ""
        self._update_row(iid)

    def _merge_done(self, converted: list[tuple[str, Converted]], merged_path: Path, tokens: int) -> None:
        self.merged_tokens = tokens
        for iid, result in converted:
            self._job_done(iid, result, merged_path)

    def _finish(
        self, outputs: list[Path], errors: int, cancelled: bool, open_after: bool,
        merged: bool, jobs: list[tuple[str, Path]],
    ) -> None:
        if self.worker is not None:
            self.worker.join()
            self.worker = None
        cancelled = cancelled or self.cancel.is_set()
        for iid, _ in jobs:
            if self.items[iid].status in ("fila", "convertendo"):
                if cancelled:
                    self._job_failed(iid, "", cancelled=True)
                elif merged:
                    self._job_failed(iid, "O reunido precisa de todos os documentos convertidos.")
                    errors += 1
        self._set_running(False)  # antes do resumo: erro adiante não pode travar os botões
        elapsed = int(time.monotonic() - self.started_at)
        self.progress_var.set(f"Tempo: {elapsed // 60:02d}:{elapsed % 60:02d}")
        ready = [item for item in self.items.values() if item.status == "pronto"]
        incomplete = [item for item in self.items.values() if item.status == "incompleto"]
        error_count = sum(1 for item in self.items.values() if item.status == "erro")
        counts = f"{len(ready)} pronto(s), {len(incomplete)} incompleto(s), {error_count} erro(s)"
        if merged and outputs:
            summary = (
                f"Reunido em {outputs[-1].name}: {counts} "
                f"({format_tokens(self.merged_tokens)} tokens)."
            )
        else:
            total = sum(item.tokens for item in (*ready, *incomplete))
            summary = f"{counts}. A lista soma {format_tokens(total)} tokens."
        if cancelled:
            summary = "Conversão cancelada. " + summary
        if errors or error_count:
            summary += (
                " Veja a coluna Situação (duplo clique mostra a mensagem; "
                "detalhes no app.log, na pasta logs do programa)."
            )
        self.status_var.set(summary)
        if not cancelled:
            self.bar.configure(value=self.bar.cget("maximum"))
        if self.closing:
            self._close()
            return
        self.window.bell()
        if open_after and outputs and not cancelled:
            try:
                if len(outputs) == 1:
                    open_path(outputs[0])
                else:
                    reveal_in_folder(outputs[-1])
            except OSError:
                pass

    def _cancel(self) -> None:
        if self.running:
            self.cancel.set()
            self.cancel_button.configure(state="disabled", text="Cancelando…")
            self.status_var.set("Cancelando… o arquivo em andamento será interrompido.")

    # ------------------------------------------------------------------ resultado

    def _outputs_of(self, iids: Iterable[str]) -> list[Path]:
        found: list[Path] = []
        for iid in iids:
            output = self.items[iid].output
            if output is not None and output.exists() and output not in found:
                found.append(output)
        return found

    def _selected_outputs(self) -> list[Path]:
        """Saídas dos itens selecionados; sem seleção (ou sem saída nela), de toda a lista."""
        return self._outputs_of(self.tree.selection()) or self._outputs_of(self.tree.get_children())

    def _open_selected(self) -> None:
        outputs = self._selected_outputs()
        if not outputs:
            self.status_var.set("Nenhum Markdown gerado ainda para abrir.")
            return
        for output in outputs[:5]:  # no máximo 5 de uma vez, para não abrir dezenas de janelas
            try:
                open_path(output)
            except OSError as exc:
                self.status_var.set(f"Não foi possível abrir {output.name}: {exc}")

    def _open_folder(self) -> None:
        selected = self._outputs_of(self.tree.selection())
        if selected:
            target: Path | None = selected[0]
        elif self.last_output is not None and self.last_output.exists():
            target = self.last_output
        else:
            everything = self._outputs_of(self.tree.get_children())
            target = everything[-1] if everything else None
        if target is None:
            self.status_var.set("Nenhum Markdown gerado ainda.")
            return
        reveal_in_folder(target)

    def _copy_markdown(self) -> None:
        outputs = self._selected_outputs()
        if not outputs:
            self.status_var.set("Nenhum Markdown gerado ainda para copiar. Converta primeiro.")
            return
        try:
            texts = [output.read_text(encoding="utf-8") for output in outputs]
        except (OSError, UnicodeError) as exc:
            self.status_var.set(f"Não foi possível ler o Markdown: {exc}")
            return
        text = "\n\n---\n\n".join(text.strip() for text in texts) + "\n"
        self._to_clipboard(text)
        message = (
            f"Markdown copiado: {len(outputs)} arquivo(s), {format_tokens(estimate_tokens(text))} tokens. "
            f"Cole na IA com {'⌘V' if MAC else 'Ctrl+V'}."
        )
        if len(text) > CLIPBOARD_WARN_CHARS:
            message += " O texto é muito grande; se a IA recusar, anexe o arquivo .md."
        self.status_var.set(message)

    def _copy_error(self) -> None:
        errors = [
            f"{self.items[iid].path}: {self.items[iid].error}"
            for iid in self.tree.selection()
            if self.items[iid].error
        ]
        if errors:
            self._to_clipboard("\n".join(errors))
            self.status_var.set("Mensagem de erro copiada.")

    def _to_clipboard(self, text: str) -> None:
        try:
            import pyperclip

            pyperclip.copy(text)  # continua na área de transferência depois de fechar a janela
        except Exception:
            self.window.clipboard_clear()
            self.window.clipboard_append(text)
            self.window.update()

    # ------------------------------------------------------------------ fechar

    def _on_close(self) -> None:
        if self.closing:
            return
        if self.running:
            if not messagebox.askyesno(
                "Conversão em andamento",
                "Há uma conversão em andamento.\n\nCancelar a conversão e fechar?",
            ):
                return
            if not self.running:  # o lote pode terminar enquanto o diálogo está aberto
                self._close()
                return
            self.closing = True
            self._cancel()
            self.status_var.set("Encerrando a conversão…")
            return
        self._close()

    def _close(self) -> None:
        self.closing = True
        if self.window.state() == "normal":
            self._persist_setting("window_geometry", self.window.geometry())
        self.window.destroy()


def _decode_drop_path(value: bytes | str) -> str:
    if isinstance(value, str):
        return value
    for encoding in ("utf-8", "mbcs"):
        try:
            return value.decode(encoding)
        except UnicodeDecodeError:
            continue
    return value.decode(errors="ignore")
