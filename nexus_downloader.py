#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "websockets>=12.0",
#     "PyQt6>=6.5.0",
# ]
# ///
"""
Nexus Mods & Wabbajack Automated Downloader (Free Tier).

Permite baixar listas do Wabbajack (.wabbajack) e Nexus Collections sem conta Premium,
de forma 100% automatizada em segundo plano (headless), sem mexer na posição do mouse
e sem roubar foco da tela.

Uso:
  python3 nexus_downloader.py login
  python3 nexus_downloader.py download <arquivo.wabbajack | URL da Collection | arquivo.txt> [-o ./downloads]
  python3 nexus_downloader.py --self-check
"""

import argparse
import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Garante que tanto o diretório de ferramentas quanto a raiz do repositório estejam no sys.path
CURRENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = CURRENT_DIR.parent
for p in (str(CURRENT_DIR), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

# ponytail: auto re-executa com uv se websockets não estiver instalado no ambiente atual
try:
    import websockets
except ImportError:
    if not os.environ.get("_NEXUS_DL_REEXEC") and shutil.which("uv"):
        os.environ["_NEXUS_DL_REEXEC"] = "1"
        os.execvp("uv", ["uv", "run", "--with", "websockets", "--with", "PyQt6", sys.executable, *sys.argv])
    else:
        sys.exit("Erro: pacote 'websockets' necessário. Execute com 'uv run' ou 'pip install websockets'.")

GRAPHQL_URL = "https://api.nexusmods.com/v2/graphql"
NEXUS_LOGIN_URL = "https://users.nexusmods.com/auth/sign_in?return_to=https://www.nexusmods.com/"
DEFAULT_PROFILE_DIR = Path.home() / ".local" / "share" / "nexus-downloader" / "chrome-profile"


def query_graphql(query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Executa consultas GraphQL públicas no Nexus usando apenas biblioteca padrão (urllib)."""
    payload: Dict[str, Any] = {"query": query}
    if variables:
        payload["variables"] = variables
    req = urllib.request.Request(
        GRAPHQL_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))

# Cache de IDs numéricos comuns de jogos do Nexus
COMMON_GAME_IDS: Dict[str, int] = {
    "skyrimspecialedition": 1704,
    "skyrim": 110,
    "fallout4": 1151,
    "falloutnv": 130,
    "newvegas": 130,
    "fallout3": 120,
    "cyberpunk2077": 3333,
    "witcher3": 952,
    "starfield": 4187,
    "oblivion": 101,
    "morrowind": 100,
    "dragonsdogma2": 6234,
    "baldursgate3": 3474,
}

# Mapeamento de nomes de jogos em Wabbajack para domínios do Nexus
WABBAJACK_GAME_DOMAINS: Dict[str, str] = {
    "morrowind": "morrowind",
    "oblivion": "oblivion",
    "skyrim": "skyrim",
    "skyrimspecialedition": "skyrimspecialedition",
    "skyrim special edition": "skyrimspecialedition",
    "skyrimse": "skyrimspecialedition",
    "fallout4": "fallout4",
    "fallout 4": "fallout4",
    "falloutnv": "newvegas",
    "fallout new vegas": "newvegas",
    "newvegas": "newvegas",
    "fallout3": "fallout3",
    "fallout 3": "fallout3",
    "starfield": "starfield",
    "witcher3": "witcher3",
    "the witcher 3": "witcher3",
    "cyberpunk2077": "cyberpunk2077",
    "cyberpunk 2077": "cyberpunk2077",
    "baldursgate3": "baldursgate3",
    "baldur's gate 3": "baldursgate3",
}


def normalize_game_domain(name: str) -> str:
    """Converte nome de jogo de Wabbajack para o domainName correspondente no Nexus."""
    cleaned = (name or "").lower().strip()
    return WABBAJACK_GAME_DOMAINS.get(cleaned, cleaned.replace(" ", ""))


@dataclass
class DownloadItem:
    name: str
    size: int
    source_type: str  # 'nexus' ou 'http'
    game_domain: str = ""
    mod_id: int = 0
    file_id: int = 0
    game_id: int = 0
    url: str = ""
    hash_str: str = ""


def find_chrome() -> str:
    """Localiza o binário do Google Chrome ou Chromium no sistema."""
    candidates = [
        "google-chrome-stable",
        "google-chrome",
        "chromium",
        "chromium-browser",
        "brave-origin",
        "brave-browser",
    ]
    for c in candidates:
        path = shutil.which(c)
        if path:
            return path
    raise RuntimeError("Nenhum navegador Chromium/Chrome encontrado no sistema (instale google-chrome-stable ou chromium).")


def clean_chrome_profile_locks(profile_dir: Path) -> None:
    """Remove travas residuais (SingletonLock/Socket) se o Chrome anterior tiver fechado incorretamente."""
    for lock_name in ["SingletonLock", "SingletonSocket", "SingletonCookie"]:
        lock_file = profile_dir / lock_name
        if lock_file.exists() or lock_file.is_symlink():
            try:
                lock_file.unlink()
            except Exception:
                pass


def get_free_port() -> int:
    """Encontra uma porta TCP livre para depuração remota do CDP."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return s.getsockname()[1]


def format_bytes(b: int) -> str:
    """Formata bytes em unidade legível."""
    if b < 1024:
        return f"{b} B"
    elif b < 1024 * 1024:
        return f"{b / 1024:.1f} KB"
    elif b < 1024 * 1024 * 1024:
        return f"{b / (1024 * 1024):.1f} MB"
    else:
        return f"{b / (1024 * 1024 * 1024):.2f} GB"


def get_game_id(domain: str) -> int:
    """Obtém o ID numérico do jogo no Nexus via cache ou GraphQL público."""
    domain = normalize_game_domain(domain)
    if domain in COMMON_GAME_IDS:
        return COMMON_GAME_IDS[domain]

    query = """
    query GetGameId($domainName: String!) {
        game(domainName: $domainName) {
            id
        }
    }
    """
    try:
        data = query_graphql(query, {"domainName": domain})
        gid = data.get("data", {}).get("game", {}).get("id")
        if gid:
            COMMON_GAME_IDS[domain] = int(gid)
            return int(gid)
    except Exception as e:
        print(f"[Aviso] Falha ao consultar ID para jogo '{domain}': {e}")
    return 0


# ==============================================================================
# 1. Login no Nexus Mods
# ==============================================================================

def is_nexus_logged_in(profile_dir: Path = DEFAULT_PROFILE_DIR) -> bool:
    """Verifica se existem cookies válidos de sessão do Nexus no perfil do Chrome."""
    cookie_paths = [
        profile_dir / "Default" / "Cookies",
        profile_dir / "Default" / "Network" / "Cookies",
    ]
    for db in cookie_paths:
        if db.exists():
            try:
                import sqlite3
                conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                cur = conn.cursor()
                cur.execute(
                    "SELECT 1 FROM cookies WHERE host_key LIKE '%nexusmods.com' AND name = 'nexusmods_session' LIMIT 1"
                )
                found = cur.fetchone() is not None
                conn.close()
                if found:
                    return True
            except Exception:
                pass
    return False


def do_nexus_login(profile_dir: Path = DEFAULT_PROFILE_DIR) -> None:
    """Abre o Chrome com o perfil dedicado e detecta automaticamente a conclusão do login."""
    chrome_bin = find_chrome()
    profile_dir.mkdir(parents=True, exist_ok=True)
    clean_chrome_profile_locks(profile_dir)

    print("\n" + "=" * 65)
    print("🔐 SESSÃO DO NEXUS MODS")
    print("=" * 65)
    print("O navegador Google Chrome foi aberto para login.")
    print("1. Entre com sua conta na janela do navegador.")
    print("2. O terminal detectará o login automaticamente!")
    print("   (Você também pode fechar o navegador quando terminar).\n")

    cmd = [
        chrome_bin,
        f"--user-data-dir={profile_dir}",
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
        NEXUS_LOGIN_URL,
    ]

    # Silencia stdout e stderr do Chrome para não poluir o terminal
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    logged_in = False
    try:
        while proc.poll() is None:
            time.sleep(1.5)
            if is_nexus_logged_in(profile_dir):
                logged_in = True
                print("🎉 Login no Nexus Mods detectado com sucesso!")
                time.sleep(1.5)
                break
    except KeyboardInterrupt:
        print("\nOperação interrompida pelo usuário.")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    if logged_in or is_nexus_logged_in(profile_dir):
        print("\n✅ Sessão do Nexus Mods salva com sucesso!")
        print("Você está conectado e pode realizar downloads sem precisar interagir mais.")
    else:
        print("\n⚠️ Janela fechada antes de completar o login.")


# ==============================================================================
# 2. Parsers: Wabbajack & Nexus Collections
# ==============================================================================

def parse_wabbajack(file_path: str) -> Tuple[str, List[DownloadItem]]:
    """Lê um arquivo .wabbajack (que é um ZIP com 'modlist' JSON) e extrai a lista de downloads."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Arquivo Wabbajack não encontrado: {file_path}")

    with zipfile.ZipFile(path, "r") as z:
        if "modlist" not in z.namelist():
            raise ValueError("Arquivo .wabbajack inválido: não contém o arquivo 'modlist'.")
        with z.open("modlist") as f:
            modlist_data = json.load(f)

    name = modlist_data.get("Name") or path.stem
    archives = modlist_data.get("Archives") or []
    items: List[DownloadItem] = []

    for arch in archives:
        arch_name = arch.get("Name") or ""
        arch_size = int(arch.get("Size") or 0)
        arch_hash = arch.get("Hash") or ""
        state = arch.get("State")

        if isinstance(state, dict):
            # Formato padrão Wabbajack NexusDownloader
            game = state.get("GameName") or state.get("gameName") or ""
            mod_id = int(state.get("ModID") or state.get("modID") or 0)
            file_id = int(state.get("FileID") or state.get("fileID") or 0)
            url = state.get("Url") or state.get("url") or ""

            if mod_id and file_id:
                domain = normalize_game_domain(game)
                items.append(
                    DownloadItem(
                        name=arch_name,
                        size=arch_size,
                        source_type="nexus",
                        game_domain=domain,
                        mod_id=mod_id,
                        file_id=file_id,
                        game_id=get_game_id(domain),
                        hash_str=arch_hash,
                    )
                )
            elif url:
                items.append(
                    DownloadItem(
                        name=arch_name,
                        size=arch_size,
                        source_type="http",
                        url=url,
                        hash_str=arch_hash,
                    )
                )
        elif isinstance(state, str):
            # Formato string serializado (ex: NexusDownloader+State|GameName|ModID|FileID)
            parts = state.split("|")
            if len(parts) >= 4 and "nexus" in parts[0].lower():
                game = parts[1]
                mod_id = int(parts[2]) if parts[2].isdigit() else 0
                file_id = int(parts[3]) if parts[3].isdigit() else 0
                domain = normalize_game_domain(game)
                items.append(
                    DownloadItem(
                        name=arch_name,
                        size=arch_size,
                        source_type="nexus",
                        game_domain=domain,
                        mod_id=mod_id,
                        file_id=file_id,
                        game_id=get_game_id(domain),
                        hash_str=arch_hash,
                    )
                )

    return name, items


def parse_collection_url(url: str) -> Tuple[str, str, Optional[int]]:
    """Extrai (game_domain, slug, revision) a partir de uma URL de coleção do Nexus."""
    # Ex: https://www.nexusmods.com/skyrimspecialedition/collections/abcde
    # ou  https://next.nexusmods.com/skyrimspecialedition/collections/abcde/revisions/1
    parsed = urllib.parse.urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 3 or parts[1] != "collections":
        raise ValueError(f"URL de coleção do Nexus inválida: {url}")

    game_domain = parts[0]
    slug = parts[2]
    revision = None
    if len(parts) >= 5 and parts[3] == "revisions" and parts[4].isdigit():
        revision = int(parts[4])

    return game_domain, slug, revision


def fetch_nexus_collection(url: str) -> Tuple[str, List[DownloadItem]]:
    """Consulta a API GraphQL do Nexus Mods para obter a lista de mods de uma Collection."""
    game_domain, slug, revision = parse_collection_url(url)

    if revision:
        query = """
        query GetCollectionRev($slug: String!, $domainName: String!, $revision: Int) {
          collectionRevision(slug: $slug, domainName: $domainName, revision: $revision, viewAdultContent: true) {
            revisionNumber
            collection {
              name
            }
            modFiles {
              fileId
              file {
                name
                sizeInBytes
                modId
                game {
                  id
                  domainName
                }
              }
            }
            externalResources {
              name
              resourceUrl
            }
          }
        }
        """
        vars_ = {"slug": slug, "domainName": game_domain, "revision": revision}
        res = query_graphql(query, vars_)
        data = res.get("data", {}).get("collectionRevision")
        if not data:
            raise RuntimeError(f"Não foi possível carregar a revisão {revision} da coleção '{slug}'.")
        name = data.get("collection", {}).get("name") or slug
        rev_data = data
    else:
        query = """
        query GetCollectionLatest($slug: String!, $domainName: String!) {
          collection(slug: $slug, domainName: $domainName, viewAdultContent: true) {
            name
            latestPublishedRevision {
              revisionNumber
              modFiles {
                fileId
                file {
                  name
                  sizeInBytes
                  modId
                  game {
                    id
                    domainName
                  }
                }
              }
              externalResources {
                name
                resourceUrl
              }
            }
          }
        }
        """
        vars_ = {"slug": slug, "domainName": game_domain}
        res = query_graphql(query, vars_)
        col = res.get("data", {}).get("collection")
        if not col:
            raise RuntimeError(f"Coleção do Nexus '{slug}' não encontrada para o jogo '{game_domain}'.")
        name = col.get("name") or slug
        rev_data = col.get("latestPublishedRevision")
        if not rev_data:
            raise RuntimeError(f"Coleção '{slug}' não possui revisão publicada.")

    items: List[DownloadItem] = []
    mod_files = rev_data.get("modFiles") or []
    for mf in mod_files:
        f = mf.get("file") or {}
        fid = mf.get("fileId")
        if not fid:
            continue
        mod_id = f.get("modId") or 0
        file_name = f.get("name") or f"mod_{mod_id}_file_{fid}"
        file_size = int(f.get("sizeInBytes") or 0)
        game_info = f.get("game") or {}
        g_id = int(game_info.get("id") or get_game_id(game_domain))
        g_domain = game_info.get("domainName") or game_domain

        items.append(
            DownloadItem(
                name=file_name,
                size=file_size,
                source_type="nexus",
                game_domain=g_domain,
                mod_id=mod_id,
                file_id=fid,
                game_id=g_id,
            )
        )

    # Recursos externos (ex: GitHub, Google Drive)
    for ext in rev_data.get("externalResources") or []:
        url_ext = ext.get("resourceUrl")
        if url_ext and url_ext.startswith("http"):
            items.append(
                DownloadItem(
                    name=ext.get("name") or os.path.basename(url_ext),
                    size=0,
                    source_type="http",
                    url=url_ext,
                )
            )

    return name, items


def parse_links_file(file_path: str) -> Tuple[str, List[DownloadItem]]:
    """Lê um arquivo de texto com links ou IDs de mods do Nexus."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Arquivo de links não encontrado: {file_path}")

    items: List[DownloadItem] = []
    # Expressão para extrair game, mod_id e file_id de links do Nexus
    pattern = re.compile(r"nexusmods\.com/([^/]+)/mods/(\d+).*?[?&]file_id=(\d+)", re.IGNORECASE)

    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = pattern.search(line)
        if m:
            game, mod_id, file_id = m.group(1), int(m.group(2)), int(m.group(3))
            items.append(
                DownloadItem(
                    name=f"{game}_{mod_id}_{file_id}",
                    size=0,
                    source_type="nexus",
                    game_domain=game,
                    mod_id=mod_id,
                    file_id=file_id,
                    game_id=get_game_id(game),
                )
            )
        elif line.startswith("http://") or line.startswith("https://"):
            items.append(
                DownloadItem(
                    name=os.path.basename(urllib.parse.urlparse(line).path) or "download",
                    size=0,
                    source_type="http",
                    url=line,
                )
            )

    return path.stem, items


# ==============================================================================
# 3. Execução Automatizada em Segundo Plano (Headless CDP & Stream Resume)
# ==============================================================================

def download_stream(
    output_dir: Path,
    url: str,
    filename: str,
    total_size: int = 0,
    progress_callback: Optional[Any] = None,
    cancel_check: Optional[Any] = None,
    log_callback: Optional[Any] = None,
    max_retries: int = 5,
) -> bool:
    """Baixa um arquivo via streaming com suporte completo a resumo HTTP Range, arquivos temporários .part e reconexão automática."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    dest_file = output_dir / filename
    part_file = output_dir / f"{filename}.part"

    # Se o arquivo final já existir e estiver completo, finaliza
    if dest_file.exists() and dest_file.is_file():
        actual_size = dest_file.stat().st_size
        if total_size > 0 and actual_size == total_size:
            if progress_callback:
                progress_callback(total_size, total_size, 0.0)
            return True
        elif total_size == 0 and actual_size > 0:
            return True

    for attempt in range(1, max_retries + 1):
        if cancel_check and cancel_check():
            return False

        existing_bytes = part_file.stat().st_size if part_file.exists() and part_file.is_file() else 0
        if total_size > 0 and existing_bytes == total_size:
            if dest_file.exists():
                dest_file.unlink()
            part_file.rename(dest_file)
            if progress_callback:
                progress_callback(total_size, total_size, 0.0)
            return True

        if total_size > 0 and existing_bytes > total_size:
            part_file.unlink(missing_ok=True)
            existing_bytes = 0

        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        }
        if existing_bytes > 0:
            headers["Range"] = f"bytes={existing_bytes}-"

        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                status = resp.status
                if status == 206:
                    mode = "ab"
                    downloaded = existing_bytes
                    cr = resp.headers.get("Content-Range", "")
                    if "/" in cr:
                        try:
                            total = int(cr.split("/")[-1])
                        except ValueError:
                            total = existing_bytes + int(resp.headers.get("Content-Length", 0))
                    else:
                        total = existing_bytes + int(resp.headers.get("Content-Length", 0))
                else:
                    mode = "wb"
                    downloaded = 0
                    total = int(resp.headers.get("Content-Length", 0)) or total_size

                start_time = time.time()
                bytes_this_session = 0
                with open(part_file, mode) as f:
                    while True:
                        if cancel_check and cancel_check():
                            return False
                        chunk = resp.read(1024 * 64)
                        if not chunk:
                            break
                        f.write(chunk)
                        downloaded += len(chunk)
                        bytes_this_session += len(chunk)
                        elapsed = time.time() - start_time or 0.001
                        speed = bytes_this_session / elapsed

                        if progress_callback:
                            progress_callback(downloaded, total, speed)
                        else:
                            pct = (downloaded / total * 100) if total else 0
                            resuming_info = f" [Retomando de {format_bytes(existing_bytes)}]" if (mode == "ab" and existing_bytes > 0) else ""
                            print(
                                f"\r    Progresso: {pct:5.1f}% | {format_bytes(downloaded)}/{format_bytes(total)} "
                                f"| {format_bytes(int(speed))}/s{resuming_info}",
                                end="",
                                flush=True,
                            )

                if not progress_callback:
                    print("")

                if total > 0 and downloaded < total:
                    raise ConnectionResetError(f"Conexão encerrada pelo servidor ({format_bytes(downloaded)} de {format_bytes(total)})")

                if dest_file.exists():
                    dest_file.unlink()
                part_file.rename(dest_file)
                return True

        except urllib.error.HTTPError as he:
            if he.code == 416:  # Range Not Satisfiable (possivelmente já completo)
                current_bytes = part_file.stat().st_size if part_file.exists() else 0
                if total_size > 0 and current_bytes >= total_size:
                    if dest_file.exists():
                        dest_file.unlink()
                    part_file.rename(dest_file)
                    if progress_callback:
                        progress_callback(total_size, total_size, 0.0)
                    return True
            if he.code in (401, 403, 404, 410):
                err_msg = f"HTTP {he.code} {he.reason}"
                if log_callback:
                    log_callback(f"   ⚠️ {filename}: {err_msg} (link expirado)")
                elif not progress_callback:
                    print(f"\n    [Erro {err_msg}] Link expirado")
                return False

            err_msg = f"HTTP {he.code} {he.reason}"
            if attempt < max_retries and not (cancel_check and cancel_check()):
                msg = f"   🔄 Conexão oscilou ({err_msg}). Retomando {filename} em {attempt * 2}s (tentativa {attempt}/{max_retries})..."
                if log_callback:
                    log_callback(msg)
                elif not progress_callback:
                    print(f"\n{msg}")
                time.sleep(attempt * 2)
                continue
            return False

        except Exception as e:
            if cancel_check and cancel_check():
                return False
            current_bytes = part_file.stat().st_size if part_file.exists() else 0
            err_msg = str(e) or type(e).__name__
            if attempt < max_retries:
                msg = f"   🔄 Conexão oscilou ({err_msg}). Retomando {filename} a partir de {format_bytes(current_bytes)} (tentativa {attempt}/{max_retries})..."
                if log_callback:
                    log_callback(msg)
                elif not progress_callback:
                    print(f"\n{msg}")
                time.sleep(min(attempt * 2, 5))
                continue
            else:
                msg = f"   ❌ Falha após {max_retries} tentativas em {filename}: {err_msg}"
                if log_callback:
                    log_callback(msg)
                elif not progress_callback:
                    print(f"\n{msg}")
                return False

    return False


class HeadlessNexusDownloader:
    """Gerencia a instância headless do Chrome e executa os downloads via CDP sem mover o mouse."""

    def __init__(self, profile_dir: Path, output_dir: Path, headless: bool = True):
        self.profile_dir = profile_dir
        self.output_dir = output_dir.resolve()
        self.headless = headless
        self.chrome_bin = find_chrome()
        self.port = get_free_port()
        self.proc: Optional[subprocess.Popen] = None
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def start_chrome(self) -> None:
        """Inicia o Chrome com a porta de depuração remota e perfil autenticado."""
        clean_chrome_profile_locks(self.profile_dir)
        args = [
            self.chrome_bin,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--disable-blink-features=AutomationControlled",
            "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-translate",
            "--metrics-recording-only",
            "--mute-audio",
            "--window-size=1280,800",
        ]
        if self.headless:
            args.extend([
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
            ])
        else:
            args.append("--window-position=-10000,-10000")

        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # Aguarda porta CDP responder
        for _ in range(30):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/version", timeout=1) as resp:
                    if resp.status == 200:
                        return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError(f"O Chrome não inicializou a porta de depuração {self.port} a tempo.")

    def stop_chrome(self) -> None:
        """Encerra o processo do Chrome."""
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None

    async def run_downloads(self, items: List[DownloadItem]) -> None:
        """Loop principal de downloads processando a fila de itens."""
        try:
            self.start_chrome()
        except Exception as e:
            print(f"[Erro crítico] Não foi possível iniciar o Chrome: {e}")
            return

        version_data = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/version").read())
        browser_ws_url = version_data["webSocketDebuggerUrl"]

        async with websockets.connect(browser_ws_url, ping_interval=None, ping_timeout=None, max_size=None) as ws_browser:
            # Configura diretório global de downloads no navegador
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

            # Cria nova aba de navegação
            await ws_browser.send(json.dumps({"id": 2, "method": "Target.createTarget", "params": {"url": "about:blank"}}))
            target_resp = json.loads(await ws_browser.recv())
            target_id = target_resp.get("result", {}).get("targetId")

            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list") as r:
                tabs = json.load(r)
            tab_ws_url = [t["webSocketDebuggerUrl"] for t in tabs if t["id"] == target_id][0]

            async with websockets.connect(tab_ws_url, ping_interval=None, ping_timeout=None, max_size=None) as ws_page:
                await ws_page.send(json.dumps({"id": 10, "method": "Page.enable"}))
                await ws_page.recv()
                await ws_page.send(json.dumps({"id": 11, "method": "Runtime.enable"}))
                await ws_page.recv()

                total_items = len(items)
                success_count = 0
                failed_items: List[DownloadItem] = []

                print("\n" + "=" * 65)
                print(f"🚀 INICIANDO DOWNLOADS AUTOMATIZADOS: {total_items} MODS NO TOTAL")
                print(f"📁 Pasta de destino: {self.output_dir}")
                print("⚡ Modo: 100% Segundo Plano (Mouse e foco intactos)")
                print("=" * 65 + "\n")

                for idx, item in enumerate(items, 1):
                    # 1. Verifica se já foi baixado previamente
                    if self._check_already_downloaded(item):
                        print(f"[{idx}/{total_items}] ⏭️  Já baixado: {item.name}")
                        success_count += 1
                        continue

                    part_bytes = self.get_partial_download_size(item)
                    if part_bytes > 0:
                        print(f"[{idx}/{total_items}] ⬇️  Retomando: {item.name} ({format_bytes(part_bytes)} / {format_bytes(item.size)})")
                    else:
                        print(f"[{idx}/{total_items}] ⬇️  Baixando: {item.name} ({format_bytes(item.size)})")

                    if item.source_type == "http":
                        # Download direto via HTTP com suporte a Range/.part
                        ok = self._download_http(item)
                    else:
                        # Download Nexus via automação CDP com suporte a Range/.part
                        ok = await self._download_nexus_file(ws_browser, ws_page, item)

                    if ok:
                        success_count += 1
                        print(f"[{idx}/{total_items}] ✅ Concluído: {item.name}")
                    else:
                        failed_items.append(item)
                        print(f"[{idx}/{total_items}] ❌ Falha: {item.name}")

                    # Pequena pausa de 2 segundos para respeitar limites do CDN
                    await asyncio.sleep(2)

                print("\n" + "=" * 65)
                print("🏁 RESUMO DA OPERAÇÃO:")
                print(f"   Total processado: {total_items}")
                print(f"   Sucessos: {success_count}")
                print(f"   Falhas: {len(failed_items)}")
                if failed_items:
                    fail_log = self.output_dir / "falhas_download.txt"
                    with open(fail_log, "w", encoding="utf-8") as f:
                        for it in failed_items:
                            f.write(f"{it.name} | ModID: {it.mod_id} | FileID: {it.file_id} | URL: {it.url}\n")
                    print(f"   Lista de falhas salva em: {fail_log}")
                print("=" * 65 + "\n")

    def get_partial_download_size(self, item: DownloadItem) -> int:
        """Verifica se há um arquivo parcial (.part) existente e retorna seu tamanho em bytes."""
        if not item.name:
            return 0

        candidates = [self.output_dir / f"{item.name}.part"]
        if not any(item.name.lower().endswith(ext) for ext in [".7z", ".zip", ".rar", ".tar", ".gz", ".bin"]):
            for ext in [".7z", ".zip", ".rar"]:
                candidates.append(self.output_dir / f"{item.name}{ext}.part")

        for part_file in candidates:
            if part_file.exists() and part_file.is_file():
                size = part_file.stat().st_size
                if item.size > 0:
                    if 0 < size <= item.size:
                        return size
                elif size > 0:
                    return size

        if item.file_id:
            for f in self.output_dir.glob(f"*{item.file_id}*.part"):
                if f.is_file() and f.stat().st_size > 0:
                    if item.size > 0 and f.stat().st_size <= item.size:
                        return f.stat().st_size
                    elif item.size == 0:
                        return f.stat().st_size

        return 0

    def _check_already_downloaded(self, item: DownloadItem) -> bool:
        """Verifica se o arquivo já existe no destino com tamanho compatível."""
        if not item.name:
            return False

        candidates = [self.output_dir / item.name]
        # Testa com extensões usuais se o nome não tiver extensão
        if not any(item.name.lower().endswith(ext) for ext in [".7z", ".zip", ".rar", ".tar", ".gz", ".bin"]):
            for ext in [".7z", ".zip", ".rar"]:
                candidates.append(self.output_dir / f"{item.name}{ext}")

        for dest_file in candidates:
            if dest_file.exists() and dest_file.is_file():
                actual_size = dest_file.stat().st_size
                if item.size > 0:
                    if actual_size == item.size:
                        return True
                elif actual_size > 0:
                    return True

        # Também busca por arquivos contendo o file_id e mesmo tamanho exato (excluindo .part)
        if item.file_id and item.size > 10240:
            for f in self.output_dir.glob(f"*{item.file_id}*"):
                if f.is_file() and not f.name.endswith(".part") and f.stat().st_size == item.size:
                    return True

        return False

    def _download_http(self, item: DownloadItem) -> bool:
        """Realiza download de links diretos via HTTP com suporte a resumo (Range/.part)."""
        filename = item.name or "download"
        return download_stream(self.output_dir, item.url, filename, item.size)

    async def _download_nexus_file(self, ws_browser, ws_page, item: DownloadItem) -> bool:
        """Navega até a página do mod, aciona o Slow Download, captura a URL do CDN e baixa com Range/.part."""
        target_url = f"https://www.nexusmods.com/{item.game_domain}/mods/{item.mod_id}?tab=files&file_id={item.file_id}"

        # 1. Navega para a página
        await ws_page.send(json.dumps({"id": 100, "method": "Page.navigate", "params": {"url": target_url}}))
        try:
            await asyncio.wait_for(ws_page.recv(), timeout=5)
        except Exception:
            pass

        # Aguarda carregamento do DOM e scripts
        await asyncio.sleep(4.0)

        # 2. Executa script na página para fechar consentimento e acionar o Slow Download
        script = f"""
        (async () => {{
            const fileId = {item.file_id};
            const gameId = {item.game_id};

            // Fecha Cookiebot / consentimento se estiver visível
            try {{
                const cb = document.querySelector('#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll') || document.querySelector('#CybotCookiebotDialogBodyButtonAccept');
                if (cb) cb.click();
            }} catch (e) {{}}

            // Tentativa 1: Endpoint interno direto do Nexus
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
                    return {{ success: true, method: 'generateUrl', url: data.url || data.downloadUrl }};
                }}
            }} catch (e) {{}}

            // Tentativa 2: Botão de Slow Download no Shadow DOM de mod-file-download ou slow-download-prompt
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

            // Tentativa 3: Evento customizado no web-component mod-file-download
            const modFileDl = document.querySelector('mod-file-download');
            if (modFileDl) {{
                modFileDl.dispatchEvent(new CustomEvent('slowDownload', {{ bubbles: true, cancelable: true, composed: true }}));
                return {{ success: true, method: 'customEvent' }};
            }}

            // Tentativa 4: Botão regular no DOM
            const allBtns = Array.from(document.querySelectorAll('button, a, [role="button"]'));
            const slowBtn = allBtns.find(el => (el.textContent || '').toLowerCase().includes('slow download'));
            if (slowBtn) {{
                slowBtn.click();
                return {{ success: true, method: 'domClick' }};
            }}

            return {{ success: false }};
        }})()
        """

        await ws_page.send(
            json.dumps(
                {
                    "id": 101,
                    "method": "Runtime.evaluate",
                    "params": {"expression": script, "awaitPromise": True, "returnByValue": True},
                }
            )
        )
        try:
            eval_resp = json.loads(await asyncio.wait_for(ws_page.recv(), timeout=5))
            eval_res = eval_resp.get("result", {}).get("result", {}).get("value", {})
        except Exception:
            eval_res = {}

        trigger_method = eval_res.get("method", "countdown")

        # 3. Monitora Browser.downloadWillBegin para capturar a URL final do CDN
        download_url = None
        suggested_name = None
        init_timeout = 30.0
        init_deadline = time.time() + init_timeout

        while True:
            try:
                raw_msg = await asyncio.wait_for(ws_browser.recv(), timeout=2.0)
                msg = json.loads(raw_msg)
                method = msg.get("method", "")

                if method == "Browser.downloadWillBegin":
                    guid = msg.get("params", {}).get("guid")
                    download_url = msg.get("params", {}).get("url")
                    suggested_name = msg.get("params", {}).get("suggestedFilename")
                    # Cancela imediatamente o download interno do Chrome para que o Python assuma com suporte a Range/.part
                    await ws_browser.send(json.dumps({"id": 200, "method": "Browser.cancelDownload", "params": {"guid": guid}}))
                    break

            except asyncio.TimeoutError:
                if time.time() > init_deadline:
                    print(f"\n    [Erro] Tempo limite excedido para iniciar o download ({target_url}).")
                    return False
                continue

        if not download_url:
            return False

        # Define nome de arquivo de destino
        dest_filename = item.name or suggested_name or f"mod_{item.mod_id}_{item.file_id}.7z"
        if suggested_name and "." in suggested_name and "." not in dest_filename:
            dest_filename += os.path.splitext(suggested_name)[1]

        part_bytes = self.get_partial_download_size(item)
        if part_bytes > 0:
            print(f"    Gatilho: {trigger_method} | Retomando a partir de: {format_bytes(part_bytes)}")
        else:
            print(f"    Gatilho: {trigger_method} | Arquivo: {dest_filename}")

        return await asyncio.to_thread(download_stream, self.output_dir, download_url, dest_filename, item.size)

    def _finalize_download(self, downloaded_filename: Optional[str], item: DownloadItem) -> None:
        """Garante que o arquivo salvo tenha o nome de arquivo correto esperado pelo modlist."""
        if not downloaded_filename:
            return
        actual_path = self.output_dir / downloaded_filename
        expected_path = self.output_dir / item.name if item.name else None

        if expected_path and actual_path.exists() and actual_path != expected_path:
            # ponytail: se o arquivo já existir com o nome esperado, remove para sobrescrever
            if expected_path.exists():
                expected_path.unlink()
            actual_path.rename(expected_path)


# ==============================================================================
# 4. Interface CLI & Menu Interativo
# ==============================================================================

def interactive_menu() -> None:
    """Exibe um menu interativo amigável caso nenhum argumento de linha de comando seja fornecido."""
    print("=" * 65)
    print("      NEXUS & WABBAJACK AUTO DOWNLOADER (FREE TIER)")
    print("=" * 65)
    print("1) 🔐 Fazer Login no Nexus Mods (abre o navegador uma única vez)")
    print("2) 📦 Baixar Lista do Wabbajack (.wabbajack)")
    print("3) 🌐 Baixar Nexus Collection (URL da coleção)")
    print("4) 📄 Baixar Lista de Links / Arquivo TXT")
    print("5) ❌ Sair\n")

    choice = input("Escolha uma opção (1-5): ").strip()

    if choice == "1":
        do_nexus_login()
    elif choice == "2":
        wabba_file = input("Caminho do arquivo .wabbajack: ").strip()
        out_dir = input("Pasta de destino dos downloads (padrão: ./downloads): ").strip() or "./downloads"
        name, items = parse_wabbajack(wabba_file)
        downloader = HeadlessNexusDownloader(DEFAULT_PROFILE_DIR, Path(out_dir))
        asyncio.run(downloader.run_downloads(items))
    elif choice == "3":
        col_url = input("URL da Nexus Collection: ").strip()
        out_dir = input("Pasta de destino dos downloads (padrão: ./downloads): ").strip() or "./downloads"
        name, items = fetch_nexus_collection(col_url)
        downloader = HeadlessNexusDownloader(DEFAULT_PROFILE_DIR, Path(out_dir))
        asyncio.run(downloader.run_downloads(items))
    elif choice == "4":
        txt_file = input("Caminho do arquivo TXT com os links: ").strip()
        out_dir = input("Pasta de destino dos downloads (padrão: ./downloads): ").strip() or "./downloads"
        name, items = parse_links_file(txt_file)
        downloader = HeadlessNexusDownloader(DEFAULT_PROFILE_DIR, Path(out_dir))
        asyncio.run(downloader.run_downloads(items))
    elif choice == "5":
        print("Até logo!")
        sys.exit(0)
    else:
        print("Opção inválida.")


def run_self_check() -> None:
    """Executa auto-testes sem dependência de fixtures ou frameworks externos."""
    print("Executando self-checks internos...")

    # 1. Teste de parser de URL da Coleção
    u1 = "https://www.nexusmods.com/skyrimspecialedition/collections/abcde"
    g1, s1, r1 = parse_collection_url(u1)
    assert g1 == "skyrimspecialedition" and s1 == "abcde" and r1 is None, f"Falha no parser u1: {g1}, {s1}, {r1}"

    u2 = "https://next.nexusmods.com/fallout4/collections/xyz123/revisions/4"
    g2, s2, r2 = parse_collection_url(u2)
    assert g2 == "fallout4" and s2 == "xyz123" and r2 == 4, f"Falha no parser u2: {g2}, {s2}, {r2}"

    # 2. Teste de format_bytes
    assert format_bytes(500) == "500 B"
    assert format_bytes(1024 * 1024) == "1.0 MB"

    # 3. Teste de identificação do Chrome
    chrome = find_chrome()
    assert os.path.exists(chrome), f"Chrome não encontrado no path: {chrome}"

    # 4. Teste de porta livre
    p = get_free_port()
    assert 1024 <= p <= 65535, f"Porta inválida: {p}"

    # 5. Teste de cache de ID do jogo e normalização de domínios
    assert get_game_id("skyrimspecialedition") == 1704
    assert get_game_id("fallout4") == 1151
    assert get_game_id("morrowind") == 100
    assert get_game_id("Morrowind") == 100
    assert get_game_id("oblivion") == 101
    assert normalize_game_domain("Fallout New Vegas") == "newvegas"

    # 6. Teste de detecção de arquivos parciais (.part) para suporte a resume
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        dl = HeadlessNexusDownloader(tdp, tdp)
        item = DownloadItem(name="exemplo_mod.7z", size=2048, source_type="nexus")
        assert dl.get_partial_download_size(item) == 0
        assert dl._check_already_downloaded(item) is False

        # Cria arquivo parcial
        part_file = tdp / "exemplo_mod.7z.part"
        part_file.write_bytes(b"x" * 1024)
        assert dl.get_partial_download_size(item) == 1024
        assert dl._check_already_downloaded(item) is False

        # Completa o arquivo
        dest_file = tdp / "exemplo_mod.7z"
        dest_file.write_bytes(b"x" * 2048)
        assert dl._check_already_downloaded(item) is True

    print("✅ Todos os self-checks internos passaram com sucesso!")


def main():
    parser = argparse.ArgumentParser(description="Nexus Mods & Wabbajack Automated Downloader (Free Tier)")
    subparsers = parser.add_subparsers(dest="command")

    # Comando login
    subparsers.add_parser("login", help="Abre o Chrome para autenticação única no Nexus Mods")

    # Comando download
    dl_parser = subparsers.add_parser("download", help="Inicia o download de uma lista")
    dl_parser.add_argument("source", help="Arquivo .wabbajack, URL de Nexus Collection, ou arquivo .txt com links")
    dl_parser.add_argument("-o", "--output", default="./downloads", help="Diretório de destino (padrão: ./downloads)")
    dl_parser.add_argument("--profile", default=str(DEFAULT_PROFILE_DIR), help="Diretório do perfil do Chrome")
    dl_parser.add_argument("--no-headless", action="store_true", help="Desativa modo headless (janela fora da tela)")

    # Opções de modo de interface
    parser.add_argument("--gui", action="store_true", help="Abre a interface gráfica (padrão no desktop)")
    parser.add_argument("--cli", action="store_true", help="Força execução do menu no terminal (modo texto)")
    parser.add_argument("--self-check", action="store_true", help="Executa testes internos de validação")

    args = parser.parse_args()

    if args.self_check:
        run_self_check()
        return

    if args.command == "login":
        do_nexus_login(Path(args.profile if hasattr(args, "profile") else DEFAULT_PROFILE_DIR))
        return

    if args.command == "download":
        source = args.source
        out_dir = Path(args.output)
        profile_dir = Path(args.profile)
        headless = not args.no_headless

        if source.endswith(".wabbajack") or zipfile.is_zipfile(source):
            list_name, items = parse_wabbajack(source)
        elif "nexusmods.com" in source and "collections" in source:
            list_name, items = fetch_nexus_collection(source)
        else:
            list_name, items = parse_links_file(source)

        downloader = HeadlessNexusDownloader(profile_dir, out_dir, headless=headless)
        try:
            asyncio.run(downloader.run_downloads(items))
        finally:
            downloader.stop_chrome()
        return

    # Se nenhum comando foi passado:
    # Se estiver em ambiente gráfico (Wayland/X11) e --cli não for solicitado, abre a GUI
    if args.gui or (not args.cli and (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))):
        try:
            from nexus_downloader_gui import main as gui_main
            gui_main()
            return
        except Exception as e:
            print(f"[Aviso] Falha ao abrir interface gráfica ({e}). Abrindo menu no terminal...")

    # Fallback para o menu interativo no terminal
    interactive_menu()


if __name__ == "__main__":
    main()
