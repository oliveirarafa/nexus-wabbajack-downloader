#!/usr/bin/env bash
# Empacota o Nexus & Wabbajack Downloader como AppImage autocontido (Linux x86_64/aarch64).
# Uso: ./build-appimage.sh [caminho_de_saida.AppImage]
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
arch="$(uname -m)"
case "$arch" in
  x86_64|amd64) appimage_arch="x86_64" ;;
  aarch64|arm64) appimage_arch="aarch64" ;;
  *)
    echo "[build-appimage] ERRO: arquitetura não suportada: $arch" >&2
    exit 1
    ;;
esac

output="${1:-$repo_dir/dist/NexusDownloader-${appimage_arch}.AppImage}"
mkdir -p "$(dirname "$output")"
output="$(cd "$(dirname "$output")" && pwd)/$(basename "$output")"

work_dir="$(mktemp -d "${TMPDIR:-/tmp}/nexus-dl-appimage.XXXXXX")"
cleanup() { rm -rf "$work_dir"; }
trap cleanup EXIT

echo "[build-appimage] Preparando ambiente de build temporário em $work_dir..."
venv_dir="$work_dir/venv"
if command -v uv >/dev/null 2>&1; then
  uv venv "$venv_dir" --python 3.12 >/dev/null 2>&1 || uv venv "$venv_dir" >/dev/null
  uv pip install --python "$venv_dir/bin/python" "PyQt6>=6.5.0" "websockets>=12.0" "pyinstaller>=6.0" >/dev/null
else
  python3 -m venv "$venv_dir"
  "$venv_dir/bin/pip" install --quiet --upgrade pip
  "$venv_dir/bin/pip" install --quiet "PyQt6>=6.5.0" "websockets>=12.0" "pyinstaller>=6.0"
fi

echo "[build-appimage] Compilando bundle com PyInstaller..."
"$venv_dir/bin/pyinstaller" \
  --onedir \
  --noconfirm \
  --clean \
  --name nexus-downloader \
  --distpath "$work_dir/pyi-dist" \
  --workpath "$work_dir/pyi-work" \
  --specpath "$work_dir" \
  --add-data "$repo_dir/assets:assets" \
  --hidden-import nexus_downloader_gui \
  --hidden-import PyQt6 \
  --hidden-import websockets \
  "$repo_dir/nexus_downloader.py"

echo "[build-appimage] Montando AppDir..."
appdir="$work_dir/AppDir"
mkdir -p "$appdir/usr/lib" "$appdir/usr/bin" \
         "$appdir/usr/share/applications" \
         "$appdir/usr/share/icons/hicolor/scalable/apps"

cp -a "$work_dir/pyi-dist/nexus-downloader" "$appdir/usr/lib/nexus-downloader"
ln -s "../lib/nexus-downloader/nexus-downloader" "$appdir/usr/bin/nexus-downloader"
install -m 0755 "$repo_dir/packaging/AppRun" "$appdir/AppRun"
install -m 0644 "$repo_dir/packaging/nexus-downloader.desktop" "$appdir/nexus-downloader.desktop"
install -m 0644 "$repo_dir/packaging/nexus-downloader.desktop" "$appdir/usr/share/applications/nexus-downloader.desktop"

for sz in 16 24 32 48 64 128 256 512; do
  src_png="$repo_dir/assets/nexus-downloader-${sz}.png"
  [[ "$sz" == "512" ]] && src_png="$repo_dir/assets/nexus-downloader.png"
  if [[ -f "$src_png" ]]; then
    install -Dm644 "$src_png" "$appdir/usr/share/icons/hicolor/${sz}x${sz}/apps/nexus-downloader.png"
  fi
done
install -m 0644 "$repo_dir/assets/nexus-downloader.svg" "$appdir/usr/share/icons/hicolor/scalable/apps/nexus-downloader.svg"
install -m 0644 "$repo_dir/assets/nexus-downloader-256.png" "$appdir/nexus-downloader.png"
ln -s "nexus-downloader.png" "$appdir/.DirIcon"

echo "[build-appimage] Validando bundle (self-check)..."
"$appdir/AppRun" --self-check

echo "[build-appimage] Empacotando AppImage (${appimage_arch})..."
if command -v mksquashfs >/dev/null 2>&1; then
  cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/nexus-wabbajack-downloader"
  mkdir -p "$cache_dir"
  runtime_file="$cache_dir/runtime-${appimage_arch}"
  runtime_url="https://github.com/AppImage/type2-runtime/releases/download/continuous/runtime-${appimage_arch}"
  if [[ ! -s "$runtime_file" ]]; then
    curl --fail --location --silent --show-error "$runtime_url" -o "${runtime_file}.part"
    mv -f "${runtime_file}.part" "$runtime_file"
  fi
  mksquashfs "$appdir" "$work_dir/app.squashfs" -noappend -comp zstd -root-owned -no-xattrs >/dev/null 2>&1 \
    || mksquashfs "$appdir" "$work_dir/app.squashfs" -noappend -comp gzip -root-owned -no-xattrs >/dev/null
  cat "$runtime_file" "$work_dir/app.squashfs" > "${output}.part"
  chmod 0755 "${output}.part"
  mv -f "${output}.part" "$output"
elif command -v appimagetool >/dev/null 2>&1; then
  ARCH="$appimage_arch" appimagetool --no-appstream "$appdir" "$output"
else
  echo "[build-appimage] ERRO: instale 'squashfs-tools' (mksquashfs) ou 'appimagetool'." >&2
  exit 1
fi

magic="$(dd if="$output" bs=1 skip=8 count=2 2>/dev/null || true)"
if [[ "$magic" != "AI" ]]; then
  echo "[build-appimage] ERRO: AppImage gerado inválido (magic='$magic')." >&2
  exit 1
fi

sha256sum "$output" > "${output}.sha256"
echo "[build-appimage] AppImage gerado com sucesso: $output"
echo "[build-appimage] SHA-256: $(awk '{print $1}' "${output}.sha256")"
