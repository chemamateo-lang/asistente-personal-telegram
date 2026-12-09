#!/usr/bin/env bash
# Instala gmail_docs.py en la Raspberry: guarda en el disco los adjuntos de
# Gmail con etiqueta. Uso (dentro de la Raspberry):
#   bash <(curl -fsSL https://raw.githubusercontent.com/chemamateo-lang/asistente-personal-telegram/main/instalar_gmail_docs.sh)
set -e

BOT_DIR="${BOT_DIR:-$HOME/bot}"
URL="https://raw.githubusercontent.com/chemamateo-lang/asistente-personal-telegram/main/gmail_docs.py"

echo "== Instalando el guardado de documentos desde Gmail =="
if [ ! -d "$BOT_DIR" ]; then
  echo "No encuentro la carpeta del bot en $BOT_DIR."
  read -rp "Escribe la ruta de la carpeta del bot: " BOT_DIR
fi
cd "$BOT_DIR"
touch .env
chmod 600 .env

curl -fsSLo gmail_docs.py "$URL"
echo "✔ Programa descargado en $BOT_DIR/gmail_docs.py"

# --- Carpeta de documentos en el disco externo ---
DOCS_DIR=$(grep -E '^DOCS_DIR=' .env | tail -1 | cut -d= -f2-)
if [ -z "$DOCS_DIR" ]; then
  echo
  echo "Discos montados:"
  df -h --output=target,size,avail | grep -E '^/(mnt|media)' || true
  PROPUESTA=$(df --output=target,size -B1 | grep -E '^/(mnt|media)' | sort -k2 -n | tail -1 | awk '{print $1}')
  PROPUESTA="${PROPUESTA:-$HOME}/documentos"
  read -rp "¿Dónde guardo los documentos? [Enter = $PROPUESTA]: " RESP
  DOCS_DIR="${RESP:-$PROPUESTA}"
  echo "DOCS_DIR=$DOCS_DIR" >> .env
fi
mkdir -p "$DOCS_DIR"
echo "✔ Los documentos irán a $DOCS_DIR"

# --- Cuenta de Gmail ---
if ! grep -qE '^GMAIL_USER=' .env; then
  read -rp "Tu correo de Gmail [Enter = chemamateo@gmail.com]: " CORREO
  echo "GMAIL_USER=${CORREO:-chemamateo@gmail.com}" >> .env
fi
if ! grep -qE '^GMAIL_APP_PASSWORD=' .env; then
  echo
  echo "Pega la contraseña de aplicación de Google (16 letras)."
  echo "No se verá en pantalla mientras la escribes o pegas."
  read -rsp "Contraseña de aplicación: " CLAVE; echo
  CLAVE="${CLAVE// /}"
  echo "GMAIL_APP_PASSWORD=$CLAVE" >> .env
fi
echo "✔ Datos de Gmail guardados en .env"

# --- Prueba ---
echo
echo "== Prueba: primera revisión de Gmail =="
python3 gmail_docs.py --env "$BOT_DIR/.env" --una-vez

# --- Dejarlo funcionando siempre ---
pm2 delete gmail-docs >/dev/null 2>&1 || true
pm2 start "$BOT_DIR/gmail_docs.py" --name gmail-docs --interpreter python3 -- --env "$BOT_DIR/.env"
pm2 save
echo
echo "✔ Listo. Gmail se revisa cada 5 minutos. Ver registro: pm2 logs gmail-docs"
