#!/usr/bin/env python3
"""
Interface Gráfica (PyQt6) para o Nexus & Wabbajack Automated Downloader.
Permite login, seleção de listas, escolha de diretório de download com
detecção automática de arquivos já existentes (skip/resume) e execução
100% em segundo plano sem mexer no mouse.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PyQt6.QtCore import QObject, QThread, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QIcon
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizeGrip,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

# Importa o motor de download e parsers
CURRENT_DIR = Path(__file__).resolve().parent
if str(CURRENT_DIR) not in sys.path:
    sys.path.insert(0, str(CURRENT_DIR))

from nexus_downloader import (
    COMMON_GAME_IDS,
    DEFAULT_PROFILE_DIR,
    NEXUS_LOGIN_URL,
    DownloadItem,
    HeadlessNexusDownloader,
    clean_chrome_profile_locks,
    download_stream,
    fetch_nexus_collection,
    find_chrome,
    format_bytes,
    is_nexus_logged_in,
    parse_links_file,
    parse_wabbajack,
)

SETTINGS_FILE = Path.home() / ".config" / "nexus-downloader" / "settings.json"


def load_settings() -> dict:
    """Carrega preferências salvas do usuário mesclando com valores padrão."""
    defaults = {
        "output_dir": str(Path.home() / "Downloads" / "NexusMods"),
        "skip_existing": True,
        "concurrent_downloads": 3,
        "last_collection_url": "",
        "last_wabbajack_file": "",
    }
    if SETTINGS_FILE.exists():
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                defaults.update(saved)
        except Exception:
            pass
    return defaults


def save_settings(settings: dict) -> None:
    """Salva preferências do usuário no disco."""
    try:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[Aviso] Falha ao salvar configurações: {e}")


# ==============================================================================
# Worker de Download em Segundo Plano (Thread Não-Bloqueante)
# ==============================================================================

class DownloadWorker(QThread):
    """Thread de download que executa o downloader CDP sem travar a interface Qt."""

    sig_log = pyqtSignal(str)
    sig_item_started = pyqtSignal(int, str, "qint64")  # (row_index, filename, total_size)
    sig_item_progress = pyqtSignal(int, "qint64", "qint64", float)  # (row_index, received, total, speed)
    sig_item_finished = pyqtSignal(int, str, bool, str)  # (row_index, filename, success, message)
    sig_overall_progress = pyqtSignal(int, int)  # (completed_count, total_count)
    sig_all_finished = pyqtSignal(int, int)  # (success_count, failed_count)

    def __init__(
        self,
        items: List[DownloadItem],
        item_row_indices: List[int],
        profile_dir: Path,
        output_dir: Path,
        skip_existing: bool = True,
        max_concurrent: int = 3,
    ):
        super().__init__()
        self.items = items
        self.item_row_indices = item_row_indices
        self.profile_dir = profile_dir
        self.output_dir = output_dir
        self.skip_existing = skip_existing
        self.max_concurrent = max(1, max_concurrent)
        self.downloader = HeadlessNexusDownloader(self.profile_dir, self.output_dir, headless=True)
        self._is_cancelled = False
        self._ws_browser = None
        self._ws_page = None

    def cancel(self):
        """Sinaliza para interromper os downloads imediatamente."""
        self._is_cancelled = True
        if self.downloader:
            self.downloader.stop_chrome()

    def run(self):
        """Executa a fila de downloads de forma assíncrona dentro da QThread."""
        has_nexus = any(it.source_type != "http" for it in self.items)
        if has_nexus:
            try:
                self.downloader.start_chrome()
            except Exception as e:
                self.sig_log.emit(f"❌ Erro ao iniciar o navegador em segundo plano: {e}")
                self.sig_all_finished.emit(0, len(self.items))
                return

        asyncio.run(self._run_async_downloads())

    @staticmethod
    def _is_ws_alive(ws) -> bool:
        """Verifica se o WebSocket está aberto de forma compatível com todas as versões do websockets."""
        if ws is None:
            return False
        if hasattr(ws, "state"):
            from websockets.protocol import State
            return ws.state == State.OPEN
        if hasattr(ws, "closed"):
            return not ws.closed
        return True

    async def _connect_cdp_session(self):
        """Estabelece ou restabelece as conexões WebSocket com o Chrome headless."""
        import urllib.request
        import websockets

        if not self.downloader or not self.downloader.proc or self.downloader.proc.poll() is not None:
            self.downloader = HeadlessNexusDownloader(self.profile_dir, self.output_dir, headless=True)
            self.downloader.start_chrome()

        version_data = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{self.downloader.port}/json/version").read())
        browser_ws_url = version_data["webSocketDebuggerUrl"]

        ws_browser = await websockets.connect(browser_ws_url, ping_interval=None, ping_timeout=None, max_size=None)
        await ws_browser.send(
            json.dumps(
                {
                    "id": 1,
                    "method": "Browser.setDownloadBehavior",
                    "params": {
                        "behavior": "allow",
                        "downloadPath": str(self.output_dir),
                        "eventsEnabled": True,
                    },
                }
            )
        )
        await ws_browser.recv()

        await ws_browser.send(json.dumps({"id": 2, "method": "Target.createTarget", "params": {"url": "about:blank"}}))
        target_resp = json.loads(await ws_browser.recv())
        target_id = target_resp.get("result", {}).get("targetId")

        with urllib.request.urlopen(f"http://127.0.0.1:{self.downloader.port}/json/list") as r:
            tabs = json.load(r)
        tab_ws_url = [t["webSocketDebuggerUrl"] for t in tabs if t["id"] == target_id][0]

        ws_page = await websockets.connect(tab_ws_url, ping_interval=None, ping_timeout=None, max_size=None)
        await ws_page.send(json.dumps({"id": 10, "method": "Page.enable"}))
        await ws_page.recv()
        await ws_page.send(json.dumps({"id": 11, "method": "Runtime.enable"}))
        await ws_page.recv()

        return ws_browser, ws_page

    async def _resolve_nexus_url(self, item: DownloadItem) -> Tuple[Optional[str], Optional[str]]:
        """Navega no Nexus Mods em segundo plano e captura a URL direta do CDN."""
        target_url = f"https://www.nexusmods.com/{item.game_domain}/mods/{item.mod_id}?tab=files&file_id={item.file_id}"

        await self._ws_page.send(json.dumps({"id": 100, "method": "Page.navigate", "params": {"url": target_url}}))
        try:
            await asyncio.wait_for(self._ws_page.recv(), timeout=5)
        except Exception:
            pass
        await asyncio.sleep(4.0)

        script = f"""
        (async () => {{
            const fileId = {item.file_id};
            const gameId = {item.game_id};

            try {{
                const cb = document.querySelector('#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll') || document.querySelector('#CybotCookiebotDialogBodyButtonAccept');
                if (cb) cb.click();
            }} catch (e) {{}}

            try {{
                const resp = await fetch('/Core/Libs/Common/Managers/Downloads?GenerateDownloadUrl', {{
                    method: 'POST',
                    headers: {{
                        'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                        'X-Requested-With': 'XMLHttpRequest'
                    }},
                    body: `fid=${{fileId}}&game_id=${{gameId}}`
                }});
                const data = await resp.json();
                if (data && (data.url || data.downloadUrl)) {{
                    window.location.href = data.url || data.downloadUrl;
                    return {{ success: true, method: 'generateUrl' }};
                }}
            }} catch (e) {{}}

            const hosts = [document.querySelector('mod-file-download'), document.querySelector('slow-download-prompt')].filter(Boolean);
            for (const h of hosts) {{
                if (h.shadowRoot) {{
                    const btn = Array.from(h.shadowRoot.querySelectorAll('button, a, [role="button"]'))
                        .find(el => (el.textContent || '').toLowerCase().includes('slow download'));
                    if (btn) {{
                        btn.click();
                        return {{ success: true, method: 'shadowClick' }};
                    }}
                }}
            }}

            const modFileDl = document.querySelector('mod-file-download');
            if (modFileDl) {{
                modFileDl.dispatchEvent(new CustomEvent('slowDownload', {{ bubbles: true, cancelable: true, composed: true }}));
                return {{ success: true, method: 'customEvent' }};
            }}

            const allBtns = Array.from(document.querySelectorAll('button, a, [role="button"]'));
            const slowBtn = allBtns.find(el => (el.textContent || '').toLowerCase().includes('slow download'));
            if (slowBtn) {{
                slowBtn.click();
                return {{ success: true, method: 'domClick' }};
            }}

            return {{ success: false }};
        }})()
        """

        await self._ws_page.send(
            json.dumps(
                {
                    "id": 101,
                    "method": "Runtime.evaluate",
                    "params": {"expression": script, "awaitPromise": True, "returnByValue": True},
                }
            )
        )
        try:
            await asyncio.wait_for(self._ws_page.recv(), timeout=5)
        except Exception:
            pass

        download_url = None
        suggested_name = None
        deadline = time.time() + 30.0

        while not self._is_cancelled:
            try:
                raw_msg = await asyncio.wait_for(self._ws_browser.recv(), timeout=1.5)
                msg = json.loads(raw_msg)
                method = msg.get("method", "")

                if method == "Browser.downloadWillBegin":
                    guid = msg.get("params", {}).get("guid")
                    download_url = msg.get("params", {}).get("url")
                    suggested_name = msg.get("params", {}).get("suggestedFilename")
                    # Cancela download nativo do Chrome para assumir no Python com Range/.part
                    await self._ws_browser.send(json.dumps({"id": 200, "method": "Browser.cancelDownload", "params": {"guid": guid}}))
                    break

            except asyncio.TimeoutError:
                if time.time() > deadline:
                    self.sig_log.emit(f"   [Tempo limite] Nenhum download iniciado para {item.name}")
                    return None, None
                continue

        return download_url, suggested_name

    async def _resolve_nexus_url_with_retry(self, item: DownloadItem) -> Tuple[Optional[str], Optional[str]]:
        """Resolve a URL do mod no Nexus com tolerância a quedas de conexão do Chrome."""
        import websockets.exceptions
        for attempt in range(2):
            if self._is_cancelled:
                return None, None
            try:
                if not self._is_ws_alive(self._ws_browser) or not self._is_ws_alive(self._ws_page):
                    self.sig_log.emit("   🔄 Restabelecendo motor de download em segundo plano...")
                    self._ws_browser, self._ws_page = await self._connect_cdp_session()
                return await self._resolve_nexus_url(item)
            except Exception as e:
                if attempt == 0 and isinstance(e, (websockets.exceptions.ConnectionClosed, OSError)):
                    self.sig_log.emit(f"   🔄 Reconectando após oscilação da conexão ({e})...")
                    try:
                        self._ws_browser, self._ws_page = await self._connect_cdp_session()
                        continue
                    except Exception:
                        pass
                self.sig_log.emit(f"   [Erro no item] {e}")
                return None, None
        return None, None

    async def _stream_download(self, item: DownloadItem, row_idx: int, download_url: str, suggested_name: Optional[str]) -> bool:
        """Executa o stream do arquivo com suporte a resumo HTTP Range/.part."""
        dest_name = item.name or suggested_name or f"mod_{item.mod_id}_{item.file_id}.7z"
        if suggested_name and "." in suggested_name and "." not in dest_name:
            dest_name += os.path.splitext(suggested_name)[1]

        part_bytes = self.downloader.get_partial_download_size(item)
        if part_bytes > 0:
            self.sig_log.emit(f"   ▶️ Retomando {item.name} a partir de {format_bytes(part_bytes)} ({format_bytes(part_bytes)}/{format_bytes(item.size)})")

        return await asyncio.to_thread(
            download_stream,
            self.output_dir,
            download_url,
            dest_name,
            item.size,
            lambda cur, tot, spd: self.sig_item_progress.emit(row_idx, cur, tot, spd),
            lambda: self._is_cancelled,
            lambda msg: self.sig_log.emit(msg),
            5,
        )

    async def _async_download_http(self, item: DownloadItem, row_idx: int) -> bool:
        """Download de link direto HTTP com suporte a Range/.part reportando progresso para a GUI."""
        dest_name = item.name or "download"
        return await asyncio.to_thread(
            download_stream,
            self.output_dir,
            item.url,
            dest_name,
            item.size,
            lambda cur, tot, spd: self.sig_item_progress.emit(row_idx, cur, tot, spd),
            lambda: self._is_cancelled,
            lambda msg: self.sig_log.emit(msg),
            5,
        )

    async def _run_async_downloads(self):
        success_count = 0
        failed_count = 0
        completed_count = 0

        total = len(self.items)
        if total == 0:
            self.sig_all_finished.emit(0, 0)
            return

        has_nexus_items = any(it.source_type != "http" for it in self.items)
        if has_nexus_items:
            try:
                self._ws_browser, self._ws_page = await self._connect_cdp_session()
            except Exception as e:
                self.sig_log.emit(f"❌ Erro ao conectar ao Chrome CDP: {e}")
                self.sig_all_finished.emit(0, total)
                return

        queue = asyncio.Queue()
        for idx, (item, row_idx) in enumerate(zip(self.items, self.item_row_indices), 1):
            queue.put_nowait((idx, item, row_idx))

        nexus_lock = asyncio.Lock()
        progress_lock = asyncio.Lock()
        num_workers = min(self.max_concurrent, total)

        async def worker_loop(worker_id: int):
            nonlocal success_count, failed_count, completed_count

            while not self._is_cancelled:
                try:
                    idx, item, row_idx = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

                if self.skip_existing and self.downloader._check_already_downloaded(item):
                    self.sig_log.emit(f"⏭️ Pulando mod já existente: {item.name}")
                    self.sig_item_finished.emit(row_idx, item.name, True, "Já existe no disco (Pulado)")
                    async with progress_lock:
                        success_count += 1
                        completed_count += 1
                        self.sig_overall_progress.emit(completed_count, total)
                    queue.task_done()
                    continue

                part_bytes = self.downloader.get_partial_download_size(item)
                if part_bytes > 0:
                    self.sig_log.emit(f"⬇️ Retomando download ({idx}/{total}): {item.name} a partir de {format_bytes(part_bytes)}")
                else:
                    self.sig_log.emit(f"⬇️ Iniciando download ({idx}/{total}): {item.name}")
                self.sig_item_started.emit(row_idx, item.name, item.size)

                ok = False
                try:
                    if item.source_type == "http":
                        ok = await self._async_download_http(item, row_idx)
                    else:
                        async with nexus_lock:
                            if self._is_cancelled:
                                download_url, suggested_name = None, None
                            else:
                                download_url, suggested_name = await self._resolve_nexus_url_with_retry(item)
                                if not self._is_cancelled:
                                    for _ in range(15):
                                        if self._is_cancelled:
                                            break
                                        await asyncio.sleep(0.1)

                        if download_url and not self._is_cancelled:
                            ok = await self._stream_download(item, row_idx, download_url, suggested_name)
                            # Se o stream falhou (ex: link expirou após longo download), tenta renovar o link 1x
                            if not ok and not self._is_cancelled:
                                self.sig_log.emit(f"   🔄 Renovando link e retomando download: {item.name}...")
                                async with nexus_lock:
                                    download_url, suggested_name = await self._resolve_nexus_url_with_retry(item)
                                if download_url and not self._is_cancelled:
                                    ok = await self._stream_download(item, row_idx, download_url, suggested_name)
                        else:
                            ok = False
                except Exception as e:
                    self.sig_log.emit(f"   [Erro no item] {e}")
                    ok = False

                if ok:
                    msg = "Concluído com sucesso"
                    self.sig_log.emit(f"✅ Download finalizado: {item.name}")
                else:
                    msg = "Falha no download"
                    if not self._is_cancelled:
                        self.sig_log.emit(f"❌ Falha ao baixar: {item.name}")

                self.sig_item_finished.emit(row_idx, item.name, ok, msg)

                async with progress_lock:
                    if ok:
                        success_count += 1
                    else:
                        failed_count += 1
                    completed_count += 1
                    self.sig_overall_progress.emit(completed_count, total)

                queue.task_done()

        try:
            tasks = [asyncio.create_task(worker_loop(i)) for i in range(num_workers)]
            await asyncio.gather(*tasks)
            if self._is_cancelled:
                self.sig_log.emit("⏹️ Downloads interrompidos pelo usuário.")
            self.sig_all_finished.emit(success_count, failed_count)
        except Exception as e:
            self.sig_log.emit(f"❌ Erro durante o processo de download: {e}")
            self.sig_all_finished.emit(success_count, failed_count if failed_count > 0 else total)
        finally:
            if self._ws_page:
                try:
                    await self._ws_page.close()
                except Exception:
                    pass
            if self._ws_browser:
                try:
                    await self._ws_browser.close()
                except Exception:
                    pass
            if self.downloader:
                self.downloader.stop_chrome()


# ==============================================================================
# Janela Principal da Aplicação
# ==============================================================================

class MainWindow(QWidget):
    """Interface principal moderna para gerenciamento e download de modlists."""

    def __init__(self):
        super().__init__()
        self.settings = load_settings()
        self.items: List[DownloadItem] = []
        self.worker: Optional[DownloadWorker] = None
        self.active_downloads: Dict[int, str] = {}
        self.active_speeds: Dict[int, float] = {}
        self.active_progress: Dict[int, Tuple[int, int]] = {}
        self.init_ui()
        self.update_auth_status()

    def init_ui(self):
        """Inicializa componentes visuais da janela."""
        self.setWindowTitle("Nexus Mods & Wabbajack Auto Downloader (Free Tier)")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinMaxButtonsHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        saved_w = self.settings.get("window_width", 1150)
        saved_h = self.settings.get("window_height", 850)
        self.resize(saved_w, saved_h)
        self.setMinimumSize(720, 460)
        self.setWindowIcon(get_app_icon())
        self.setStyleSheet(self._get_stylesheet())

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(14, 12, 14, 12)
        main_layout.setSpacing(10)

        # 1. Top Header com Título e Status de Autenticação
        header_frame = QFrame()
        header_frame.setObjectName("HeaderFrame")
        header_layout = QHBoxLayout(header_frame)
        header_layout.setContentsMargins(12, 8, 12, 8)

        self.lbl_app_icon = QLabel()
        app_icon = get_app_icon()
        if not app_icon.isNull():
            self.lbl_app_icon.setPixmap(app_icon.pixmap(28, 28))
            header_layout.addWidget(self.lbl_app_icon)

        title_label = QLabel("Nexus & Wabbajack Downloader")
        title_font = QFont()
        title_font.setPointSize(17)
        title_font.setBold(True)
        title_label.setFont(title_font)
        header_layout.addWidget(title_label)

        header_layout.addStretch()

        self.auth_badge = QLabel("🔍 Verificando status...")
        self.auth_badge.setObjectName("AuthBadge")
        self.auth_badge.setStyleSheet("font-weight: bold; font-size: 14px;")
        header_layout.addWidget(self.auth_badge)

        self.btn_login = QPushButton("🔐 Fazer Login no Nexus")
        self.btn_login.setObjectName("BtnLogin")
        self.btn_login.clicked.connect(self.on_login_clicked)
        header_layout.addWidget(self.btn_login)

        main_layout.addWidget(header_frame)

        # 2. Caixa de Destino dos Downloads
        dest_frame = QFrame()
        dest_frame.setObjectName("DestFrame")
        dest_layout = QHBoxLayout(dest_frame)
        dest_layout.setContentsMargins(12, 8, 12, 8)

        lbl_dest = QLabel("📁 Pasta de Destino:")
        lbl_dest.setStyleSheet("font-weight: bold; font-size: 14px;")
        dest_layout.addWidget(lbl_dest)

        self.txt_dest = QLineEdit(self.settings.get("output_dir", ""))
        self.txt_dest.textChanged.connect(self.on_output_dir_changed)
        dest_layout.addWidget(self.txt_dest)

        btn_browse_dest = QPushButton("📂 Escolher Pasta...")
        btn_browse_dest.clicked.connect(self.on_browse_dest)
        dest_layout.addWidget(btn_browse_dest)

        self.chk_skip_existing = QCheckBox("Pular arquivos já baixados (Resume)")
        self.chk_skip_existing.setChecked(self.settings.get("skip_existing", True))
        self.chk_skip_existing.toggled.connect(self.on_toggle_skip_existing)
        dest_layout.addWidget(self.chk_skip_existing)

        lbl_concurrent = QLabel("⚡ Simultâneos:")
        lbl_concurrent.setStyleSheet("font-weight: bold; font-size: 14px;")
        dest_layout.addWidget(lbl_concurrent)

        self.spn_concurrent = QSpinBox()
        self.spn_concurrent.setRange(1, 10)
        self.spn_concurrent.setValue(self.settings.get("concurrent_downloads", 3))
        self.spn_concurrent.setFixedWidth(65)
        self.spn_concurrent.setFixedHeight(34)
        self.spn_concurrent.setToolTip("Número de arquivos para baixar simultaneamente (recomendado: 3)")
        self.spn_concurrent.valueChanged.connect(self.on_concurrent_changed)
        dest_layout.addWidget(self.spn_concurrent)

        main_layout.addWidget(dest_frame)

        # 3. Abas de Origem (Wabbajack / Nexus Collection / TXT)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("SourceTabs")

        # Aba 1: Wabbajack
        tab_wabba = QWidget()
        wabba_layout = QHBoxLayout(tab_wabba)
        self.txt_wabba_path = QLineEdit(self.settings.get("last_wabbajack_file", ""))
        self.txt_wabba_path.setPlaceholderText("Selecione um arquivo .wabbajack...")
        btn_browse_wabba = QPushButton("📦 Procurar Arquivo .wabbajack...")
        btn_browse_wabba.clicked.connect(self.on_browse_wabbajack)
        btn_load_wabba = QPushButton("Carregar Lista")
        btn_load_wabba.clicked.connect(self.on_load_wabbajack)
        wabba_layout.addWidget(self.txt_wabba_path)
        wabba_layout.addWidget(btn_browse_wabba)
        wabba_layout.addWidget(btn_load_wabba)
        self.tabs.addTab(tab_wabba, "📦 Lista Wabbajack (.wabbajack)")

        # Aba 2: Nexus Collection
        tab_col = QWidget()
        col_layout = QHBoxLayout(tab_col)
        self.txt_col_url = QLineEdit(self.settings.get("last_collection_url", ""))
        self.txt_col_url.setPlaceholderText("Ex: https://www.nexusmods.com/skyrimspecialedition/collections/rqhcxy")
        btn_load_col = QPushButton("🌐 Buscar Coleção")
        btn_load_col.clicked.connect(self.on_load_collection)
        col_layout.addWidget(self.txt_col_url)
        col_layout.addWidget(btn_load_col)
        self.tabs.addTab(tab_col, "🌐 Nexus Collection (URL)")

        # Aba 3: Arquivo de Links TXT
        tab_txt = QWidget()
        txt_layout = QHBoxLayout(tab_txt)
        self.txt_links_path = QLineEdit()
        self.txt_links_path.setPlaceholderText("Selecione um arquivo .txt com links do Nexus...")
        btn_browse_txt = QPushButton("📄 Procurar TXT...")
        btn_browse_txt.clicked.connect(self.on_browse_txt)
        btn_load_txt = QPushButton("Carregar TXT")
        btn_load_txt.clicked.connect(self.on_load_txt)
        txt_layout.addWidget(self.txt_links_path)
        txt_layout.addWidget(btn_browse_txt)
        txt_layout.addWidget(btn_load_txt)
        self.tabs.addTab(tab_txt, "📄 Arquivo de Links (.txt)")

        main_layout.addWidget(self.tabs)

        # 4. Banner de Estatísticas da Lista Carregada
        self.lbl_stats = QLabel("Nenhuma lista carregada ainda. Escolha uma origem acima para começar.")
        self.lbl_stats.setObjectName("StatsBanner")
        main_layout.addWidget(self.lbl_stats)

        # 5. Tabela de Mods
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["#", "Nome do Arquivo / Mod", "Jogo", "Tamanho", "Status"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 56)
        self.table.setColumnWidth(2, 140)
        self.table.setColumnWidth(3, 110)
        self.table.setColumnWidth(4, 210)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)

        # Splitter vertical dividindo a Tabela de Mods e a área de Log
        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.setObjectName("MainSplitter")
        self.splitter.addWidget(self.table)

        # Container de Log
        self.log_container = QWidget()
        log_layout = QVBoxLayout(self.log_container)
        log_layout.setContentsMargins(0, 2, 0, 0)
        log_layout.setSpacing(4)

        log_top_layout = QHBoxLayout()
        lbl_log_title = QLabel("📜 Histórico & Logs:")
        lbl_log_title.setStyleSheet("color: #9ca3af; font-size: 13px; font-weight: bold;")
        log_top_layout.addWidget(lbl_log_title)
        log_top_layout.addStretch()

        btn_clear_log = QPushButton("Limpar")
        btn_clear_log.setStyleSheet("padding: 4px 10px; font-size: 12px; background-color: #374151;")
        btn_clear_log.clicked.connect(lambda: self.txt_log.clear())
        log_top_layout.addWidget(btn_clear_log)
        log_layout.addLayout(log_top_layout)

        self.txt_log = QTextEdit()
        self.txt_log.setObjectName("LogBox")
        self.txt_log.setMinimumHeight(50)
        self.txt_log.setReadOnly(True)
        log_layout.addWidget(self.txt_log)

        self.splitter.addWidget(self.log_container)
        self.splitter.setStretchFactor(0, 5)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([550, 110])

        main_layout.addWidget(self.splitter, stretch=1)

        # 6. Painel de Progresso
        progress_frame = QFrame()
        progress_frame.setObjectName("ProgressFrame")
        prog_layout = QVBoxLayout(progress_frame)
        prog_layout.setContentsMargins(12, 8, 12, 8)
        prog_layout.setSpacing(6)

        # Barra Geral
        prog_header_layout = QHBoxLayout()
        self.lbl_overall = QLabel("Progresso Geral: 0/0 mods")
        self.lbl_overall.setStyleSheet("font-weight: bold; font-size: 14px;")
        prog_header_layout.addWidget(self.lbl_overall)
        prog_header_layout.addStretch()
        self.lbl_speed = QLabel("Velocidade: 0.0 MB/s")
        self.lbl_speed.setStyleSheet("font-weight: bold; font-size: 14px;")
        prog_header_layout.addWidget(self.lbl_speed)
        prog_layout.addLayout(prog_header_layout)

        self.bar_overall = QProgressBar()
        self.bar_overall.setRange(0, 100)
        self.bar_overall.setValue(0)
        prog_layout.addWidget(self.bar_overall)

        # Barra do Arquivo Atual
        self.lbl_current_file = QLabel("Arquivo atual: Aguardando início...")
        self.lbl_current_file.setStyleSheet("color: #9ca3af; font-size: 13px;")
        prog_layout.addWidget(self.lbl_current_file)

        self.bar_current = QProgressBar()
        self.bar_current.setRange(0, 100)
        self.bar_current.setValue(0)
        prog_layout.addWidget(self.bar_current)

        main_layout.addWidget(progress_frame)

        # 7. Controles de Execução (Iniciar / Parar / Ocultar Log)
        action_layout = QHBoxLayout()
        action_layout.setSpacing(10)

        self.btn_start = QPushButton("▶️ Iniciar Downloads")
        self.btn_start.setObjectName("BtnStart")
        self.btn_start.setFixedHeight(44)
        self.btn_start.clicked.connect(self.on_start_downloads)
        action_layout.addWidget(self.btn_start, stretch=3)

        self.btn_stop = QPushButton("⏹️ Parar / Cancelar")
        self.btn_stop.setObjectName("BtnStop")
        self.btn_stop.setFixedHeight(44)
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.on_stop_downloads)
        action_layout.addWidget(self.btn_stop, stretch=2)

        self.btn_toggle_log = QPushButton("📋 Ocultar Logs")
        self.btn_toggle_log.setObjectName("BtnToggleLog")
        self.btn_toggle_log.setFixedHeight(44)
        self.btn_toggle_log.clicked.connect(self.on_toggle_log)
        action_layout.addWidget(self.btn_toggle_log, stretch=1)

        main_layout.addLayout(action_layout)

        # 8. Barra inferior com SizeGrip para redimensionamento
        bottom_bar = QHBoxLayout()
        bottom_bar.setContentsMargins(0, 0, 0, 0)
        bottom_bar.addStretch()
        grip = QSizeGrip(self)
        bottom_bar.addWidget(grip)
        main_layout.addLayout(bottom_bar)

    def log(self, message: str):
        """Adiciona mensagem à caixa de log da interface."""
        timestamp = time.strftime("%H:%M:%S")
        self.txt_log.append(f"[{timestamp}] {message}")
        self.txt_log.verticalScrollBar().setValue(self.txt_log.verticalScrollBar().maximum())

    def on_toggle_log(self):
        """Alterna visibilidade da caixa de log para dar mais espaço à lista."""
        is_visible = not self.log_container.isVisible()
        self.log_container.setVisible(is_visible)
        self.btn_toggle_log.setText("📋 Ocultar Logs" if is_visible else "📋 Mostrar Logs")

    def closeEvent(self, event):
        """Salva dimensões da janela ao fechar."""
        self.settings["window_width"] = self.width()
        self.settings["window_height"] = self.height()
        save_settings(self.settings)
        super().closeEvent(event)

    # ==========================================================================
    # Autenticação e Perfil
    # ==========================================================================

    def update_auth_status(self):
        """Verifica se o perfil do usuário possui cookies/sessão configurados."""
        if is_nexus_logged_in(DEFAULT_PROFILE_DIR):
            self.auth_badge.setText("🟢 Conectado ao Nexus")
            self.auth_badge.setStyleSheet("color: #4CAF50; font-weight: bold; font-size: 14px;")
            self.btn_login.setText("🔄 Trocar Conta Nexus")
        else:
            self.auth_badge.setText("🔴 Não autenticado")
            self.auth_badge.setStyleSheet("color: #FF5252; font-weight: bold; font-size: 14px;")
            self.btn_login.setText("🔐 Fazer Login no Nexus")

    def on_login_clicked(self):
        """Abre o Chrome no modo interativo para login com detecção automática."""
        self.btn_login.setEnabled(False)
        self.log("Abrindo navegador para login no Nexus Mods...")

        chrome_bin = find_chrome()
        DEFAULT_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        clean_chrome_profile_locks(DEFAULT_PROFILE_DIR)

        cmd = [
            chrome_bin,
            f"--user-data-dir={DEFAULT_PROFILE_DIR}",
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            NEXUS_LOGIN_URL,
        ]

        def run_browser():
            # Silencia stderr/stdout do Chrome para evitar poluição e travamentos
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            while proc.poll() is None:
                time.sleep(1.5)
                if is_nexus_logged_in(DEFAULT_PROFILE_DIR):
                    self.log("🎉 Login no Nexus Mods detectado com sucesso!")
                    time.sleep(1.5)
                    proc.terminate()
                    break

            # Ao finalizar, reatualiza o status na UI principal
            time.sleep(0.5)
            self.update_auth_status()
            self.btn_login.setEnabled(True)
            if is_nexus_logged_in(DEFAULT_PROFILE_DIR):
                self.log("✅ Sessão do Nexus Mods salva com sucesso! Você já pode baixar listas.")
            else:
                self.log("Navegador de login fechado.")

        t = threading.Thread(target=run_browser, daemon=True)
        t.start()

    # ==========================================================================
    # Carregamento de Origens & Verificação de Arquivos Existentes
    # ==========================================================================

    def on_browse_dest(self):
        """Abre seletor de pasta de destino."""
        folder = QFileDialog.getExistingDirectory(self, "Selecionar Pasta de Destino dos Downloads", self.txt_dest.text())
        if folder:
            self.txt_dest.setText(folder)

    def on_output_dir_changed(self, text: str):
        """Salva a nova pasta e re-escaneia os arquivos existentes."""
        self.settings["output_dir"] = text
        save_settings(self.settings)
        self.rescan_existing_files()

    def on_toggle_skip_existing(self, checked: bool):
        """Alterna a flag de pular arquivos já baixados."""
        self.settings["skip_existing"] = checked
        save_settings(self.settings)
        self.rescan_existing_files()

    def on_concurrent_changed(self, val: int):
        """Salva a preferência de downloads simultâneos."""
        self.settings["concurrent_downloads"] = val
        save_settings(self.settings)

    def on_browse_wabbajack(self):
        """Abre seletor para arquivo .wabbajack."""
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Selecionar Modlist Wabbajack",
            str(Path.home() / "Downloads"),
            "Arquivos Wabbajack (*.wabbajack *.zip);;Todos os Arquivos (*)",
        )
        if file_path:
            self.txt_wabba_path.setText(file_path)
            self.on_load_wabbajack()

    def on_load_wabbajack(self):
        """Lê e processa o arquivo Wabbajack."""
        path = self.txt_wabba_path.text().strip()
        if not path or not Path(path).exists():
            QMessageBox.warning(self, "Aviso", "Por favor, selecione um arquivo .wabbajack válido.")
            return

        self.log(f"Carregando arquivo Wabbajack: {path}...")
        try:
            name, items = parse_wabbajack(path)
            self.items = items
            self.settings["last_wabbajack_file"] = path
            save_settings(self.settings)
            self.populate_table(name)
            self.log(f"Lista '{name}' carregada com sucesso! Total de {len(items)} arquivos.")
        except Exception as e:
            QMessageBox.critical(self, "Erro", f"Falha ao ler o arquivo Wabbajack:\n{e}")

    def on_load_collection(self):
        """Consulta a API do Nexus para carregar uma coleção."""
        url = self.txt_col_url.text().strip()
        if not url:
            QMessageBox.warning(self, "Aviso", "Insira a URL da coleção do Nexus Mods.")
            return

        self.log(f"Consultando coleção no Nexus GraphQL: {url}...")
        self.lbl_stats.setText("⏳ Carregando dados da coleção no Nexus... Aguarde...")
        QApplication.processEvents()

        try:
            name, items = fetch_nexus_collection(url)
            self.items = items
            self.settings["last_collection_url"] = url
            save_settings(self.settings)
            self.populate_table(name)
            self.log(f"Coleção '{name}' carregada com sucesso! Total de {len(items)} arquivos.")
        except Exception as e:
            QMessageBox.critical(self, "Erro", f"Falha ao carregar a coleção do Nexus:\n{e}")
            self.lbl_stats.setText("Erro ao carregar a coleção.")

    def on_browse_txt(self):
        """Abre seletor para arquivo txt."""
        file_path, _ = QFileDialog.getOpenFileName(self, "Selecionar Arquivo de Links TXT", "", "Arquivos de Texto (*.txt)")
        if file_path:
            self.txt_links_path.setText(file_path)
            self.on_load_txt()

    def on_load_txt(self):
        """Lê arquivo TXT de links."""
        path = self.txt_links_path.text().strip()
        if not path or not Path(path).exists():
            QMessageBox.warning(self, "Aviso", "Selecione um arquivo de links válido.")
            return

        try:
            name, items = parse_links_file(path)
            self.items = items
            self.populate_table(name)
            self.log(f"Arquivo '{name}' carregado com sucesso! Total de {len(items)} links.")
        except Exception as e:
            QMessageBox.critical(self, "Erro", f"Falha ao ler o arquivo de links:\n{e}")

    def populate_table(self, list_name: str):
        """Preenche a tabela com os itens e verifica arquivos já presentes no disco."""
        self.table.setRowCount(len(self.items))
        for row, it in enumerate(self.items):
            # 0. Índice
            it_idx = QTableWidgetItem(str(row + 1))
            it_idx.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 0, it_idx)

            # 1. Nome
            it_name = QTableWidgetItem(it.name or f"Mod_{it.mod_id}")
            self.table.setItem(row, 1, it_name)

            # 2. Jogo
            it_game = QTableWidgetItem(it.game_domain or ("HTTP" if it.source_type == "http" else "Nexus"))
            it_game.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 2, it_game)

            # 3. Tamanho
            it_size = QTableWidgetItem(format_bytes(it.size) if it.size > 0 else "--")
            it_size.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 3, it_size)

            # 4. Status inicial
            it_status = QTableWidgetItem("Aguardando verificação...")
            self.table.setItem(row, 4, it_status)

        self.rescan_existing_files(list_name)

    def rescan_existing_files(self, list_name: Optional[str] = None):
        """Verifica se os arquivos já existem na pasta de destino e atualiza a UI."""
        if not self.items:
            return

        out_dir = Path(self.txt_dest.text().strip() or "./downloads")
        skip_mode = self.chk_skip_existing.isChecked()
        checker = HeadlessNexusDownloader(DEFAULT_PROFILE_DIR, out_dir)

        already_count = 0
        remaining_count = 0
        remaining_bytes = 0

        for row, it in enumerate(self.items):
            file_exists = checker._check_already_downloaded(it)
            part_size = checker.get_partial_download_size(it)

            status_item = self.table.item(row, 4)
            if not status_item:
                status_item = QTableWidgetItem()
                self.table.setItem(row, 4, status_item)

            if file_exists and skip_mode:
                already_count += 1
                status_item.setText("⏭️ Já existe (Pulado)")
                status_item.setForeground(QColor("#4CAF50"))
            elif part_size > 0:
                remaining_count += 1
                remaining_bytes += max(0, it.size - part_size)
                pct = (part_size / it.size * 100) if it.size > 0 else 0
                status_item.setText(f"⏸️ Pausado ({format_bytes(part_size)} / {pct:.0f}%)")
                status_item.setForeground(QColor("#FFA726"))
            else:
                remaining_count += 1
                remaining_bytes += it.size
                status_item.setText("⏳ Pendente")
                status_item.setForeground(QColor("#B0BEC5"))

        name_display = list_name or "Lista Atual"
        self.lbl_stats.setText(
            f"📋 <b>{name_display}</b> | Total de mods: <b>{len(self.items)}</b> | "
            f"⏭️ Já baixados: <b>{already_count}</b> | "
            f"⏳ Restantes para baixar: <b>{remaining_count}</b> ({format_bytes(remaining_bytes)})"
        )
        self.lbl_overall.setText(f"Progresso Geral: {already_count}/{len(self.items)} mods")
        if len(self.items) > 0:
            self.bar_overall.setValue(int(already_count / len(self.items) * 100))

    # ==========================================================================
    # Controle de Download
    # ==========================================================================

    def on_start_downloads(self):
        """Inicia a execução dos downloads em segundo plano."""
        if not self.items:
            QMessageBox.warning(self, "Aviso", "Nenhuma lista foi carregada para download.")
            return

        out_dir = Path(self.txt_dest.text().strip() or "./downloads")
        out_dir.mkdir(parents=True, exist_ok=True)
        skip_mode = self.chk_skip_existing.isChecked()
        checker = HeadlessNexusDownloader(DEFAULT_PROFILE_DIR, out_dir)

        # Filtra os índices que realmente precisam ser baixados
        queue_items = []
        queue_indices = []

        for row, it in enumerate(self.items):
            exists = checker._check_already_downloaded(it)

            if exists and skip_mode:
                continue
            queue_items.append(it)
            queue_indices.append(row)

        if not queue_items:
            QMessageBox.information(self, "Tudo Pronto!", "Todos os arquivos da lista já foram baixados e existem no destino!")
            return

        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.tabs.setEnabled(False)
        self.spn_concurrent.setEnabled(False)

        self.active_downloads.clear()
        self.active_speeds.clear()
        self.active_progress.clear()

        simul = self.spn_concurrent.value()
        self.log(f"Iniciando fila de {len(queue_items)} downloads em segundo plano (simultâneos: {simul})...")

        self.worker = DownloadWorker(
            items=queue_items,
            item_row_indices=queue_indices,
            profile_dir=DEFAULT_PROFILE_DIR,
            output_dir=out_dir,
            skip_existing=skip_mode,
            max_concurrent=simul,
        )

        self.worker.sig_log.connect(self.log)
        self.worker.sig_item_started.connect(self.on_worker_item_started)
        self.worker.sig_item_progress.connect(self.on_worker_item_progress)
        self.worker.sig_item_finished.connect(self.on_worker_item_finished)
        self.worker.sig_overall_progress.connect(self.on_worker_overall_progress)
        self.worker.sig_all_finished.connect(self.on_worker_all_finished)
        self.worker.start()

    def on_stop_downloads(self):
        """Interrompe a thread de download."""
        if self.worker and self.worker.isRunning():
            self.btn_stop.setEnabled(False)
            self.log("Solicitando interrupção dos downloads... Aguarde o encerramento do processo.")
            self.worker.cancel()

    def on_worker_item_started(self, row: int, filename: str, total_size: int):
        """Atualiza a UI quando um item começa a ser baixado."""
        out_dir = Path(self.txt_dest.text().strip() or "./downloads")
        checker = HeadlessNexusDownloader(DEFAULT_PROFILE_DIR, out_dir)
        part_bytes = checker.get_partial_download_size(self.items[row]) if row < len(self.items) else 0

        self.active_downloads[row] = filename
        self.active_speeds[row] = 0.0
        self.active_progress[row] = (part_bytes, total_size)

        cell = self.table.item(row, 4)
        if cell:
            if part_bytes > 0:
                cell.setText(f"⬇️ Retomando ({format_bytes(part_bytes)})...")
            else:
                cell.setText("⬇️ Baixando...")
            cell.setForeground(QColor("#FFB74D"))

        self.table.scrollToItem(self.table.item(row, 1))
        self._update_status_display()

    def on_worker_item_progress(self, row: int, received: int, total: int, speed: float):
        """Atualiza barras de progresso, velocidade agregada e status da linha."""
        self.active_speeds[row] = speed
        self.active_progress[row] = (received, total)

        cell = self.table.item(row, 4)
        if cell:
            pct = max(0, min(100, int(received / total * 100))) if (total and total > 0 and received >= 0) else 0
            cell.setText(f"⬇️ {pct}% ({format_bytes(int(speed))}/s)")

        self._update_status_display()

    def on_worker_item_finished(self, row: int, filename: str, success: bool, message: str):
        """Atualiza a linha da tabela quando o download conclui ou falha."""
        self.active_downloads.pop(row, None)
        self.active_speeds.pop(row, None)
        self.active_progress.pop(row, None)

        st_item = self.table.item(row, 4)
        if st_item:
            if success:
                st_item.setText("✅ Concluído")
                st_item.setForeground(QColor("#4CAF50"))
            else:
                out_dir = Path(self.txt_dest.text().strip() or "./downloads")
                checker = HeadlessNexusDownloader(DEFAULT_PROFILE_DIR, out_dir)
                part_bytes = checker.get_partial_download_size(self.items[row]) if row < len(self.items) else 0
                if part_bytes > 0:
                    pct = (part_bytes / self.items[row].size * 100) if (row < len(self.items) and self.items[row].size > 0) else 0
                    pct = max(0, min(100, int(pct)))
                    st_item.setText(f"⏸️ Pausado ({format_bytes(part_bytes)} / {pct}%)")
                    st_item.setForeground(QColor("#FFA726"))
                else:
                    st_item.setText("❌ Falhou")
                    st_item.setForeground(QColor("#FF5252"))

        self._update_status_display()

    def _update_status_display(self):
        """Atualiza velocidade total e resumo dos downloads em andamento."""
        total_speed = sum(self.active_speeds.values())
        self.lbl_speed.setText(f"Velocidade: {format_bytes(int(total_speed))}/s")

        count = len(self.active_downloads)
        if count == 0:
            if not (self.worker and self.worker.isRunning()):
                self.lbl_current_file.setText("Arquivo atual: Aguardando início...")
                self.bar_current.setValue(0)
            return

        if count == 1:
            row, fname = next(iter(self.active_downloads.items()))
            rec, tot = self.active_progress.get(row, (0, 0))
            pct = max(0, min(100, int(rec / tot * 100))) if (tot and tot > 0 and rec >= 0) else 0
            self.lbl_current_file.setText(f"Arquivo atual: {fname} ({format_bytes(tot)})")
            self.bar_current.setValue(pct)
        else:
            names = list(self.active_downloads.values())
            display_str = ", ".join(names[:3])
            if len(names) > 3:
                display_str += f" (+{len(names) - 3})"
            elif len(display_str) > 75:
                display_str = display_str[:72] + "..."

            tot_rec = sum(max(0, p[0]) for p in self.active_progress.values())
            tot_tot = sum(max(0, p[1]) for p in self.active_progress.values())
            pct = max(0, min(100, int(tot_rec / tot_tot * 100))) if tot_tot > 0 else 0
            self.lbl_current_file.setText(f"Baixando ({count} simultâneos): {display_str}")
            self.bar_current.setValue(pct)

    def on_worker_overall_progress(self, completed: int, total: int):
        """Atualiza a barra de progresso geral."""
        pct = int(completed / total * 100) if total else 0
        self.bar_overall.setValue(pct)
        self.lbl_overall.setText(f"Progresso Geral: {completed}/{total} mods")

    def on_worker_all_finished(self, success_count: int, failed_count: int):
        """Finaliza a operação e reabilita os botões."""
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.tabs.setEnabled(True)
        self.spn_concurrent.setEnabled(True)
        self.active_downloads.clear()
        self.active_speeds.clear()
        self.active_progress.clear()
        self.lbl_speed.setText("Velocidade: 0.0 MB/s")
        self.lbl_current_file.setText("Downloads finalizados.")
        self.bar_current.setValue(100)
        self.rescan_existing_files()

        self.log(f"🏁 Fila concluída! Sucessos: {success_count} | Falhas: {failed_count}")
        QMessageBox.information(
            self,
            "Concluído!",
            f"O processo de download foi finalizado!\n\n"
            f"✅ Sucessos: {success_count}\n"
            f"❌ Falhas: {failed_count}\n\n"
            f"Os arquivos estão disponíveis na pasta:\n{self.txt_dest.text()}",
        )

    # ==========================================================================
    # Estilização Moderna (Dark Theme)
    # ==========================================================================

    def _get_stylesheet(self) -> str:
        return """
        QWidget {
            background-color: #1e1e24;
            color: #f0f0f0;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            font-size: 15px;
        }
        #HeaderFrame {
            background-color: #272730;
            border-radius: 8px;
            border: 1px solid #363642;
        }
        #DestFrame {
            background-color: #272730;
            border-radius: 8px;
            border: 1px solid #363642;
        }
        #StatsBanner {
            background-color: #1c2b36;
            color: #7ecef4;
            padding: 10px 14px;
            border-radius: 6px;
            border-left: 4px solid #00bcd4;
            font-size: 14px;
            line-height: 1.4;
        }
        #ProgressFrame {
            background-color: #272730;
            border-radius: 8px;
            border: 1px solid #363642;
        }
        QTabWidget::pane {
            border: 1px solid #363642;
            background-color: #272730;
            border-radius: 6px;
        }
        QTabBar::tab {
            background: #202026;
            color: #a0a0a8;
            padding: 10px 18px;
            border-top-left-radius: 6px;
            border-top-right-radius: 6px;
            margin-right: 4px;
            font-size: 14px;
        }
        QTabBar::tab:selected {
            background: #272730;
            color: #ffffff;
            font-weight: bold;
            border-bottom: 2px solid #3b82f6;
        }
        QLineEdit {
            background-color: #18181c;
            border: 1px solid #3e3e4a;
            border-radius: 6px;
            padding: 8px 12px;
            color: #ffffff;
            font-size: 14px;
        }
        QLineEdit:focus {
            border: 1px solid #3b82f6;
        }
        QSpinBox {
            background-color: #18181c;
            border: 1px solid #3e3e4a;
            border-radius: 6px;
            padding: 4px 8px;
            color: #ffffff;
            font-size: 14px;
            font-weight: bold;
        }
        QSpinBox:focus {
            border: 1px solid #3b82f6;
        }
        QPushButton {
            background-color: #3b82f6;
            color: #ffffff;
            border: none;
            border-radius: 6px;
            padding: 8px 16px;
            font-size: 14px;
            font-weight: 500;
        }
        QPushButton:hover {
            background-color: #2563eb;
        }
        QPushButton:pressed {
            background-color: #1d4ed8;
        }
        QPushButton:disabled {
            background-color: #3f3f46;
            color: #71717a;
        }
        #BtnLogin {
            background-color: #4b5563;
            font-size: 14px;
        }
        #BtnLogin:hover {
            background-color: #374151;
        }
        #BtnToggleLog {
            background-color: #374151;
            font-size: 14px;
            font-weight: 500;
        }
        #BtnToggleLog:hover {
            background-color: #4b5563;
        }
        #BtnStart {
            background-color: #10b981;
            font-size: 16px;
            font-weight: bold;
        }
        #BtnStart:hover {
            background-color: #059669;
        }
        #BtnStop {
            background-color: #ef4444;
            font-size: 16px;
            font-weight: bold;
        }
        #BtnStop:hover {
            background-color: #dc2626;
        }
        QTableWidget {
            background-color: #18181c;
            border: 1px solid #363642;
            border-radius: 6px;
            gridline-color: #2a2a34;
            font-size: 14px;
        }
        QHeaderView::section {
            background-color: #22222a;
            color: #d1d5db;
            padding: 8px;
            border: none;
            border-bottom: 1px solid #363642;
            font-weight: bold;
            font-size: 14px;
        }
        QProgressBar {
            background-color: #18181c;
            border: 1px solid #363642;
            border-radius: 5px;
            text-align: center;
            height: 22px;
            color: #ffffff;
            font-size: 12px;
            font-weight: bold;
        }
        QProgressBar::chunk {
            background-color: #3b82f6;
            border-radius: 4px;
        }
        #LogBox {
            background-color: #121214;
            border: 1px solid #2a2a34;
            border-radius: 6px;
            font-family: "JetBrains Mono", "Fira Code", monospace;
            font-size: 13px;
            color: #a1a1aa;
        }
        QCheckBox {
            spacing: 10px;
            font-size: 14px;
        }
        QCheckBox::indicator {
            width: 18px;
            height: 18px;
            border-radius: 3px;
            border: 1px solid #3e3e4a;
            background: #18181c;
        }
        QCheckBox::indicator:checked {
            background: #3b82f6;
            border: 1px solid #3b82f6;
        }
        QSplitter::handle:vertical {
            background-color: #272730;
            height: 6px;
            border-radius: 3px;
            margin: 2px 0;
        }
        QSplitter::handle:vertical:hover {
            background-color: #3b82f6;
        }
        QSizeGrip {
            width: 14px;
            height: 14px;
        }
        """


def get_assets_dir() -> Path:
    """Localiza o diretório assets tanto no código-fonte quanto em bundle PyInstaller/AppImage."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    candidate = base / "assets"
    if candidate.is_dir():
        return candidate
    return Path(__file__).resolve().parent / "assets"


def get_app_icon() -> QIcon:
    """Retorna o ícone customizado do aplicativo carregando de assets ou do sistema."""
    icon = QIcon()
    assets_dir = get_assets_dir()

    # Adiciona resoluções específicas
    for sz in (16, 24, 32, 48, 64, 128, 256, 512):
        sz_png = assets_dir / (f"nexus-downloader-{sz}.png" if sz != 512 else "nexus-downloader.png")
        if sz_png.exists():
            icon.addFile(str(sz_png))

    svg_file = assets_dir / "nexus-downloader.svg"
    if svg_file.exists():
        icon.addFile(str(svg_file))

    # Tenta sistema de temas
    if icon.isNull():
        icon = QIcon.fromTheme("nexus-downloader")

    return icon


def ensure_desktop_integration() -> None:
    """Garante que os arquivos de ícone e a entrada .desktop estejam configurados no sistema."""
    # Quando rodando via AppImage, a integração de menu/ícone é feita pelo Gear Lever / usuário.
    if os.environ.get("APPIMAGE"):
        return
    try:
        assets_dir = get_assets_dir()
        svg_file = assets_dir / "nexus-downloader.svg"
        if not svg_file.exists():
            return

        svg_bytes = svg_file.read_bytes()

        # Copia ícones para a árvore freedesktop hicolor
        for sz in (16, 24, 32, 48, 64, 128, 256, 512):
            src_png = assets_dir / (f"nexus-downloader-{sz}.png" if sz != 512 else "nexus-downloader.png")
            if src_png.exists():
                dest_dir = Path.home() / ".local" / "share" / "icons" / "hicolor" / f"{sz}x{sz}" / "apps"
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest_file = dest_dir / "nexus-downloader.png"
                if not dest_file.exists() or dest_file.stat().st_size != src_png.stat().st_size:
                    shutil.copyfile(str(src_png), str(dest_file))

        # Copia SVG escalável
        scalable_dir = Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps"
        scalable_dir.mkdir(parents=True, exist_ok=True)
        (scalable_dir / "nexus-downloader.svg").write_bytes(svg_bytes)

        # Fallback de pixmaps
        pixmaps_dir = Path.home() / ".local" / "share" / "pixmaps"
        pixmaps_dir.mkdir(parents=True, exist_ok=True)
        (pixmaps_dir / "nexus-downloader.svg").write_bytes(svg_bytes)
        main_png = assets_dir / "nexus-downloader.png"
        if main_png.exists():
            shutil.copyfile(str(main_png), str(pixmaps_dir / "nexus-downloader.png"))

        # Atualiza a entrada .desktop do usuário
        desktop_file = Path.home() / ".local" / "share" / "applications" / "nexus-downloader.desktop"
        desktop_file.parent.mkdir(parents=True, exist_ok=True)
        launcher_path = Path.home() / ".local" / "bin" / "nexus-dl"

        desktop_content = f"""[Desktop Entry]
Name=Nexus & Wabbajack Downloader
GenericName=Modlist Downloader
Comment=Downloader automatizado para Nexus Mods e Wabbajack (Free Tier)
Exec={launcher_path} --gui
Icon=nexus-downloader
Terminal=false
Type=Application
Categories=Game;Utility;Network;
StartupNotify=true
StartupWMClass=nexus-downloader
"""
        if not desktop_file.exists() or desktop_file.read_text(encoding="utf-8") != desktop_content:
            desktop_file.write_text(desktop_content, encoding="utf-8")
    except Exception:
        # Falha silenciosa para não impedir a execução do app
        pass


def main():
    # Define a identidade da aplicação para Wayland e X11 antes de instanciar a UI
    QApplication.setDesktopFileName("nexus-downloader")
    QApplication.setApplicationName("nexus-downloader")
    QApplication.setOrganizationName("NexusDownloader")
    QApplication.setOrganizationDomain("nexus-downloader.local")

    app = QApplication(sys.argv)
    app.setDesktopFileName("nexus-downloader")
    app.setApplicationName("nexus-downloader")

    # Garante ícone e integração com a barra de tarefas
    icon = get_app_icon()
    app.setWindowIcon(icon)
    ensure_desktop_integration()

    window = MainWindow()
    window.setWindowIcon(icon)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
