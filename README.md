# Nexus & Wabbajack Downloader (Free Tier)

Aplicativo desktop (**GUI em PyQt6**) e **CLI** para baixar modlists completas do **Wabbajack (`.wabbajack`)**, **Nexus Collections** e arquivos de links `.txt` usando conta gratuita do Nexus Mods — **100% em segundo plano (headless via Chrome/Brave/Chromium CDP)**, sem mover o cursor do mouse e sem roubar foco da tela.

---

## ✨ Recursos

- **Interface Gráfica moderna (PyQt6)** com modo escuro e barra de progresso em tempo real (geral e por arquivo, com velocidade em MB/s e console de log).
- **Login único integrado**: botão **"🔐 Fazer Login no Nexus"** abre um perfil isolado do navegador uma única vez; depois os downloads rodam totalmente em segundo plano.
- **Múltiplas fontes de listas**:
  - Arquivos `.wabbajack`
  - URLs de **Nexus Collections** (`nexusmods.com/<jogo>/collections/<slug>`)
  - Listas de links `.txt`
- **Skip / Resume inteligente**: escaneia a pasta de destino antes de baixar e pula automaticamente arquivos que já existem com o tamanho esperado (`⏭️ Já existe`).
- **Mesmo executável para GUI e CLI**: no desktop abre a interface gráfica automaticamente; no terminal aceita subcomandos (`login`, `download`, `--cli`, `--self-check`).
- **Empacotável em AppImage**: gera um `.AppImage` autocontido para Linux (compatível com **Gear Lever**).

---

## 📋 Pré-requisitos no Linux

- **Navegador baseado em Chromium** instalado (Google Chrome, Brave, Chromium ou Microsoft Edge) — usado via Chrome DevTools Protocol (CDP) em modo headless.
- Para rodar direto do código-fonte: **Python 3.10+** e **[`uv`](https://docs.astral.sh/uv/)** (recomendado) ou `PyQt6` + `websockets`.
- Para gerar o AppImage localmente: `squashfs-tools` (`mksquashfs`) ou `appimagetool`, `curl` e `uv` (ou `python3-venv`).

---

## 🚀 Como usar no Linux

### Opção 1 — AppImage (recomendado)

Baixe o `NexusDownloader-x86_64.AppImage` na página de [Releases](https://github.com/oliveirarafa/nexus-wabbajack-downloader/releases) ou gere localmente (veja abaixo):

```bash
chmod +x NexusDownloader-x86_64.AppImage

# Abrir a interface gráfica
./NexusDownloader-x86_64.AppImage

# Ou usar via CLI
./NexusDownloader-x86_64.AppImage login
./NexusDownloader-x86_64.AppImage download /caminho/modlist.wabbajack -o ~/Downloads/mods
```

> **Integração no menu (KDE Plasma / GNOME / Fedora):** use o **Gear Lever** (`flatpak run it.mijorus.gearlever`) para mover o AppImage para `~/AppImages` e registrar o atalho + ícone no menu de aplicativos.

### Opção 2 — Executar direto do código-fonte com `uv` (zero setup)

O arquivo `nexus_downloader.py` declara suas dependências via PEP 723 (`PyQt6` e `websockets`):

```bash
git clone https://github.com/oliveirarafa/nexus-wabbajack-downloader.git
cd nexus-wabbajack-downloader

# Interface gráfica (padrão em sessão Wayland/X11)
uv run --script nexus_downloader.py

# Login pelo terminal
uv run --script nexus_downloader.py login

# Baixar uma lista Wabbajack
uv run --script nexus_downloader.py download /caminho/modlist.wabbajack -o ./downloads

# Baixar uma Nexus Collection
uv run --script nexus_downloader.py download https://www.nexusmods.com/skyrimspecialedition/collections/rqhcxy -o ./downloads

# Menu interativo em modo texto
uv run --script nexus_downloader.py --cli
```

### Opção 3 — Usando `venv` + `pip`

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install "PyQt6>=6.5.0" "websockets>=12.0"
python3 nexus_downloader.py
```

---

## 🧭 Passo a passo na Interface Gráfica

1. Clique em **"🔐 Fazer Login no Nexus"** (necessário apenas na primeira vez), faça login no navegador que abrir e feche a janela. O indicador mudará para `🟢 Conectado ao Nexus`.
2. Escolha a **Pasta de Destino** (por exemplo, a pasta `downloads` do Wabbajack ou Mod Organizer 2).
3. Carregue sua lista na aba correspondente (*Lista Wabbajack*, *Nexus Collection* ou *Arquivo de Links*).
4. Os arquivos já presentes na pasta aparecem marcados como `⏭️ Já existe (Pulado)`.
5. Clique em **"▶️ Iniciar Downloads"**.

---

## 📦 Como gerar o AppImage localmente

No Fedora:

```bash
sudo dnf install -y squashfs-tools curl
bash build-appimage.sh
```

No Ubuntu/Debian:

```bash
sudo apt-get install -y squashfs-tools curl
bash build-appimage.sh
```

O script `build-appimage.sh`:
1. Cria um ambiente Python temporário (via `uv` ou `venv`) e empacota o app + `PyQt6` + `websockets` + ícones com **PyInstaller**.
2. Monta o `AppDir` com `AppRun`, `.desktop` e ícones em todas as resoluções (`16px` a `512px` + SVG).
3. Executa `--self-check` no bundle antes de empacotar.
4. Gera `dist/NexusDownloader-x86_64.AppImage` (ou o caminho passado como 1º argumento: `bash build-appimage.sh /caminho/saida.AppImage`) e o arquivo `.sha256`.

---

## 🧪 Testes

```bash
# Validação rápida embutida
uv run --script nexus_downloader.py --self-check

# Suíte completa de testes unitários
uv run --with pytest --with websockets --with PyQt6 pytest tests/ -v
```

---

## 🔧 Solução de Problemas

- **AppImage não abre por falta de FUSE2 (`libfuse.so.2`)**: execute com `--appimage-extract-and-run` ou instale `fuse` / `fuse-libs` (`sudo dnf install fuse-libs` no Fedora).
- **Erro ao encontrar navegador**: verifique se `google-chrome`, `brave-browser`, `chromium` ou `microsoft-edge` está no `PATH` (Flatpaks de navegadores isolam o perfil e podem exigir o navegador nativo).
- **Sessão do Nexus expirou**: clique novamente em **"🔐 Fazer Login no Nexus"** ou rode `nexus-dl login`.

---

## 📄 Licença

[MIT](LICENSE)
