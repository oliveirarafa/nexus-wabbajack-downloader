"""
Testes unitários para o nexus_downloader.py (stdlib puro, sem dependência de frameworks).
Verifica parsing de Wabbajack, Nexus Collections, arquivos de links e identificação de jogos.
"""

import json
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nexus_downloader import (
    DownloadItem,
    HeadlessNexusDownloader,
    format_bytes,
    parse_collection_url,
    parse_links_file,
    parse_wabbajack,
)


@pytest.fixture(autouse=True)
def mock_chrome_discovery(monkeypatch):
    # Testes de parsing/download não dependem de navegador instalado no host.
    monkeypatch.setattr("nexus_downloader.find_chrome", lambda: "chrome-test")


def test_parse_collection_url():
    """Valida extração de domínio, slug e revisão de coleções do Nexus."""
    # Coleção sem revisão
    g1, s1, r1 = parse_collection_url("https://www.nexusmods.com/skyrimspecialedition/collections/abcd12")
    assert g1 == "skyrimspecialedition"
    assert s1 == "abcd12"
    assert r1 is None

    # Coleção com revisão e subdomínio next
    g2, s2, r2 = parse_collection_url("https://next.nexusmods.com/fallout4/collections/xyz999/revisions/3")
    assert g2 == "fallout4"
    assert s2 == "xyz999"
    assert r2 == 3

    # URL inválida
    with pytest.raises(ValueError):
        parse_collection_url("https://www.nexusmods.com/invalid/url")


def test_format_bytes():
    """Valida formatação amigável de tamanhos de arquivo."""
    assert format_bytes(512) == "512 B"
    assert format_bytes(2048) == "2.0 KB"
    assert format_bytes(1024 * 1024 * 5) == "5.0 MB"
    assert format_bytes(1024 * 1024 * 1024 * 2) == "2.00 GB"


def test_parse_wabbajack_archive(tmp_path: Path):
    """Cria um arquivo .wabbajack simulado e valida a extração dos itens."""
    wabba_file = tmp_path / "test_modlist.wabbajack"
    modlist_content = {
        "Name": "Minha Lista Teste",
        "Archives": [
            {
                "Name": "SkyUI_5_2_SE.7z",
                "Size": 2500000,
                "Hash": "abc123hash",
                "State": {
                    "$type": "NexusDownloader+State, Wabbajack.Downloaders.Nexus",
                    "GameName": "skyrimspecialedition",
                    "ModID": 12604,
                    "FileID": 98765,
                },
            },
            {
                "Name": "DirectPatch.zip",
                "Size": 150000,
                "State": {
                    "$type": "HttpDownloader+State, Wabbajack.Downloaders.Http",
                    "Url": "https://example.com/direct/patch.zip",
                },
            },
            {
                "Name": "PipeFormatMod.zip",
                "Size": 450000,
                "State": "NexusDownloader+State|fallout4|54321|112233",
            },
            {
                "Name": "OpenMW.zip",
                "Size": 86000000,
                "State": {
                    "$type": "NexusDownloader, Wabbajack.Lib",
                    "GameName": "Morrowind",
                    "ModID": 53437,
                    "FileID": 1000066296,
                },
            },
        ],
    }

    with zipfile.ZipFile(wabba_file, "w") as z:
        z.writestr("modlist", json.dumps(modlist_content))

    name, items = parse_wabbajack(str(wabba_file))
    assert name == "Minha Lista Teste"
    assert len(items) == 4

    # Item 1: Nexus SE
    assert items[0].name == "SkyUI_5_2_SE.7z"
    assert items[0].source_type == "nexus"
    assert items[0].game_domain == "skyrimspecialedition"
    assert items[0].mod_id == 12604
    assert items[0].file_id == 98765

    # Item 2: HTTP direto
    assert items[1].name == "DirectPatch.zip"
    assert items[1].source_type == "http"
    assert items[1].url == "https://example.com/direct/patch.zip"

    # Item 3: Formato pipe
    assert items[2].name == "PipeFormatMod.zip"
    assert items[2].source_type == "nexus"
    assert items[2].game_domain == "fallout4"
    assert items[2].mod_id == 54321
    assert items[2].file_id == 112233

    # Item 4: Morrowind normalizado
    assert items[3].name == "OpenMW.zip"
    assert items[3].source_type == "nexus"
    assert items[3].game_domain == "morrowind"
    assert items[3].game_id == 100
    assert items[3].mod_id == 53437
    assert items[3].file_id == 1000066296


def test_parse_links_file(tmp_path: Path):
    """Valida leitura de arquivo txt com URLs avulsas do Nexus e links diretos."""
    links_file = tmp_path / "lista_mods.txt"
    content = """
    # Comentário que deve ser ignorado
    https://www.nexusmods.com/skyrimspecialedition/mods/12604?tab=files&file_id=54321
    https://www.nexusmods.com/cyberpunk2077/mods/107?tab=files&file_id=99999&nmm=1
    https://github.com/release/tool.zip
    """
    links_file.write_text(content)

    name, items = parse_links_file(str(links_file))
    assert len(items) == 3

    assert items[0].source_type == "nexus"
    assert items[0].game_domain == "skyrimspecialedition"
    assert items[0].mod_id == 12604
    assert items[0].file_id == 54321

    assert items[1].source_type == "nexus"
    assert items[1].game_domain == "cyberpunk2077"
    assert items[1].mod_id == 107
    assert items[1].file_id == 99999

    assert items[2].source_type == "http"
    assert items[2].url == "https://github.com/release/tool.zip"


def test_check_already_downloaded(tmp_path: Path):
    """Valida a detecção de arquivos já baixados para suporte a retomada (resume)."""
    output_dir = tmp_path / "downloads"
    output_dir.mkdir()
    sample_file = output_dir / "mod_existente.7z"
    sample_file.write_bytes(b"x" * 1024)

    downloader = HeadlessNexusDownloader(
        profile_dir=tmp_path / "profile",
        output_dir=output_dir,
    )

    item_same_size = DownloadItem(name="mod_existente.7z", size=1024, source_type="nexus")
    assert downloader._check_already_downloaded(item_same_size) is True

    item_diff_size = DownloadItem(name="mod_existente.7z", size=2048, source_type="nexus")
    assert downloader._check_already_downloaded(item_diff_size) is False

    item_not_found = DownloadItem(name="inexistente.7z", size=1024, source_type="nexus")
    assert downloader._check_already_downloaded(item_not_found) is False


def test_download_stream_resume(tmp_path: Path):
    """Testa download_stream com suporte a Range HTTP e continuidade de arquivos .part."""
    import http.server
    import socketserver
    import threading

    from nexus_downloader import download_stream

    half = 256 * 1024
    payload = b"A" * half + b"B" * half  # 512 KB (2 chunks de 256 KB)

    class RangeHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            range_header = self.headers.get("Range")
            if range_header and range_header.startswith("bytes="):
                parts = range_header[6:].split("-")
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if len(parts) > 1 and parts[1] else len(payload) - 1
                chunk = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), RangeHandler)
    server_port = server.server_port
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    url = f"http://127.0.0.1:{server_port}/test_file.bin"
    output_dir = tmp_path / "resume_test"
    output_dir.mkdir()

    downloader = HeadlessNexusDownloader(tmp_path, output_dir)
    total_len = len(payload)
    item = DownloadItem(name="test_file.bin", size=total_len, source_type="http", url=url)

    # 1. Simula interrupção / pausa após o primeiro chunk (256 KB)
    cancel_flag = False
    def cancel_after_half(downloaded, total, speed):
        nonlocal cancel_flag
        if downloaded >= half:
            cancel_flag = True

    download_stream(
        output_dir,
        url,
        "test_file.bin",
        total_size=total_len,
        progress_callback=cancel_after_half,
        cancel_check=lambda: cancel_flag,
    )

    part_file = output_dir / "test_file.bin.part"
    assert part_file.exists(), "O arquivo parcial .part deve existir após a pausa"
    assert part_file.stat().st_size == half, f"Deveria ter {half} bytes salvos, tem {part_file.stat().st_size}"
    assert downloader.get_partial_download_size(item) == half
    assert downloader._check_already_downloaded(item) is False

    # 2. Retoma o download a partir do ponto de pausa até a conclusão
    ok = download_stream(
        output_dir,
        url,
        "test_file.bin",
        total_size=total_len,
    )

    assert ok is True, "O download retomado deve retornar sucesso"
    dest_file = output_dir / "test_file.bin"
    assert not part_file.exists(), "O arquivo .part deve ter sido renomeado após conclusão"
    assert dest_file.exists(), "O arquivo final deve existir"
    assert dest_file.stat().st_size == total_len, f"O arquivo final deve ter {total_len} bytes"
    assert dest_file.read_bytes() == payload, "O conteúdo do arquivo final baixado em duas partes deve ser idêntico ao original"
    assert downloader._check_already_downloaded(item) is True

    server.shutdown()


def test_gui_typography_and_sizing():
    """Valida se a interface PyQt6 possui tipografia legível e tamanhos de fonte aumentados."""
    import os
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    try:
        from PyQt6.QtWidgets import QApplication

        from nexus_downloader_gui import MainWindow
    except ImportError:
        # PyQt6 pode não estar disponível em ambientes virtuais isolados
        return

    app = QApplication.instance() or QApplication([])
    win = MainWindow()
    stylesheet = win.styleSheet()

    # Valida tipografia base ampliada
    assert "font-size: 15px;" in stylesheet
    # Valida botões de ação e títulos destacados
    assert "font-size: 16px;" in stylesheet
    assert win.btn_start.height() >= 40
    # Valida ícone customizado do app
    from nexus_downloader_gui import get_app_icon
    app_icon = get_app_icon()
    assert not app_icon.isNull()
    assert not win.windowIcon().isNull()


def test_headless_chrome_args():
    """Valida se o downloader headless inicializa o Chrome com --headless=new e sem janela visível."""
    from unittest.mock import patch
    dl = HeadlessNexusDownloader(Path("/tmp/p"), Path("/tmp/o"), headless=True)
    with patch("subprocess.Popen") as mock_popen, patch("nexus_downloader.clean_chrome_profile_locks"), patch("urllib.request.urlopen") as mock_url:
        mock_url.return_value.__enter__.return_value.status = 200
        dl.start_chrome()
        args_passed = mock_popen.call_args[0][0]
        assert "--headless=new" in args_passed, "Deve incluir --headless=new para não abrir janela no desktop"
        assert "--window-position=-10000,-10000" not in args_passed, "Não deve usar janela fora da tela quando em modo headless real"


def test_gui_concurrency():
    """Valida se a interface e o worker suportam configuração de downloads concorrentes (padrão: 3)."""
    import os
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    try:
        from PyQt6.QtWidgets import QApplication

        from nexus_downloader_gui import DownloadWorker, MainWindow, load_settings
    except ImportError:
        return

    # Valida preferência padrão
    settings = load_settings()
    assert settings.get("concurrent_downloads") == 3, "Padrão de downloads simultâneos deve ser 3"

    app = QApplication.instance() or QApplication([])
    win = MainWindow()
    assert hasattr(win, "spn_concurrent"), "A interface deve ter o seletor de concorrência spn_concurrent"
    assert win.spn_concurrent.value() == 3, "O seletor deve iniciar com valor 3"
    assert win.spn_concurrent.minimum() == 1
    assert win.spn_concurrent.maximum() >= 5

    # Valida inicialização do worker com max_concurrent
    worker = DownloadWorker(
        items=[],
        item_row_indices=[],
        profile_dir=Path("/tmp/p"),
        output_dir=Path("/tmp/o"),
        max_concurrent=3,
    )
    assert worker.max_concurrent == 3, "Worker deve respeitar max_concurrent = 3"

    # Valida execução assíncrona concorrente real com 3 downloads simultâneos
    import asyncio
    import http.server
    import threading

    class MultiHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "262144")
            self.end_headers()
            self.wfile.write(b"y" * 262144)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), MultiHandler)
    port = server.server_port
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        items = [
            DownloadItem(name=f"part_{i}.bin", size=262144, source_type="http", url=f"http://127.0.0.1:{port}/part_{i}.bin")
            for i in range(6)
        ]
        test_worker = DownloadWorker(items, list(range(6)), tdp, tdp, skip_existing=False, max_concurrent=3)
        completed = []
        test_worker.sig_item_finished.connect(lambda r, f, ok, m: completed.append(f))
        asyncio.run(test_worker._run_async_downloads())
        assert len(completed) == 6, f"Esperado 6 downloads, obtido {len(completed)}"
        for i in range(6):
            assert (tdp / f"part_{i}.bin").stat().st_size == 262144

    server.shutdown()


def test_download_stream_auto_retry_on_disconnect(tmp_path: Path):
    """Valida se o download_stream reconecta e retoma automaticamente quando a conexão é cortada prematuramente."""
    import http.server
    import threading

    total_data = b"D" * (256 * 1024)  # 256 KB
    call_count = 0

    class DropHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                self.send_response(200)
                self.send_header("Content-Length", str(len(total_data)))
                self.end_headers()
                self.wfile.write(total_data[: 128 * 1024])
                self.close_connection = True
                return

            range_header = self.headers.get("Range", "")
            if range_header.startswith("bytes="):
                start = int(range_header.replace("bytes=", "").split("-")[0])
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(total_data)-1}/{len(total_data)}")
                self.send_header("Content-Length", str(len(total_data) - start))
                self.end_headers()
                self.wfile.write(total_data[start:])
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(total_data)))
                self.end_headers()
                self.wfile.write(total_data)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), DropHandler)
    port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()

    from nexus_downloader import download_stream
    test_file = tmp_path / "dropped_file.bin"
    log_messages = []
    ok = download_stream(
        tmp_path,
        f"http://127.0.0.1:{port}/dropped_file.bin",
        "dropped_file.bin",
        len(total_data),
        log_callback=lambda m: log_messages.append(m),
        max_retries=3,
    )
    assert ok is True, "download_stream deve completar o arquivo mesmo após corte prematuro"
    assert test_file.exists(), "O arquivo final deve existir"
    assert test_file.stat().st_size == len(total_data)
    assert test_file.read_bytes() == total_data
    assert call_count >= 2, "Deve ter realizado ao menos 2 requisições (retomada automática)"
    assert any("Conexão oscilou" in m for m in log_messages), "Deve ter registrado a oscilação nos logs"
    server.shutdown()


def test_large_file_progress_no_negative_overflow():
    """Valida se tamanhos de arquivo superiores a 2 GB (ex: 2.38 GB) não causam overflow de 32-bit nem porcentagem negativa."""
    import os
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    try:
        from PyQt6.QtWidgets import QApplication

        from nexus_downloader_gui import DownloadWorker, MainWindow
    except ImportError:
        return

    app = QApplication.instance() or QApplication([])
    win = MainWindow()
    worker = DownloadWorker([], [], Path("/tmp/p"), Path("/tmp/o"))

    file_size_3gb = 3 * 1024 * 1024 * 1024
    received_1_5gb = int(1.5 * 1024 * 1024 * 1024)

    captured = []
    worker.sig_item_progress.connect(lambda r, rec, tot, spd: captured.append((rec, tot)))
    worker.sig_item_progress.emit(0, received_1_5gb, file_size_3gb, 1048576.0)

    assert len(captured) == 1
    rec, tot = captured[0]
    assert rec == received_1_5gb, f"Received deve ser positivo e exato: {rec}"
    assert tot == file_size_3gb, f"Total deve preservar 64-bit e ser positivo: {tot}"
    assert tot > 2**31 - 1, "Total deve ser maior que limite de 32-bit"

    # Testa renderização no status da tabela
    win.table.setRowCount(1)
    for col in range(5):
        from PyQt6.QtWidgets import QTableWidgetItem
        win.table.setItem(0, col, QTableWidgetItem(""))
    win.active_downloads[0] = "large_mod.zip"
    win.on_worker_item_progress(0, received_1_5gb, file_size_3gb, 1048576.0)
    status_text = win.table.item(0, 4).text()
    assert "⬇️ 50%" in status_text, f"Status deve conter 50% positivo: {status_text}"
    assert "-" not in status_text.split("%")[0], f"Porcentagem não pode ser negativa: {status_text}"


if __name__ == "__main__":
    print("Iniciando testes unitários do nexus_downloader...")
    test_parse_collection_url()
    test_format_bytes()
    test_headless_chrome_args()
    test_gui_typography_and_sizing()
    test_gui_concurrency()
    test_large_file_progress_no_negative_overflow()

    with tempfile.TemporaryDirectory() as td:
        t_path = Path(td)
        test_parse_wabbajack_archive(t_path)
        test_parse_links_file(t_path)
        test_check_already_downloaded(t_path)
        test_download_stream_resume(t_path)
        test_download_stream_auto_retry_on_disconnect(t_path)

    print("✅ Todos os testes unitários passaram com sucesso!")
