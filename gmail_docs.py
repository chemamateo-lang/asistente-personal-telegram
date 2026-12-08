#!/usr/bin/env python3
"""
gmail_docs.py — Guarda en el disco de la Raspberry los adjuntos de los correos
de Gmail que tengan ciertas etiquetas.

Funciona solo, aparte del bot (no toca su código). Cada pocos minutos:
  1. Entra en Gmail por IMAP con una "contraseña de aplicación".
  2. Busca correos con adjuntos y con las etiquetas configuradas
     (por defecto: Serventia, SEPE, SEPE Maribel y Docs Raspberry).
  3. Guarda cada adjunto en DOCS_DIR/<carpeta>/, la misma carpeta que usa
     el comando /docs del bot, con la fecha delante del nombre.
  4. Opcional: te avisa por Telegram de lo que ha guardado.

Solo usa librerías que ya trae Python: no hay que instalar nada.

Configuración (en el .env del bot o en un .env junto a este archivo):
  GMAIL_USER=chemamateo@gmail.com
  GMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx
  DOCS_DIR=/mnt/disco/documentos
  # Opcionales:
  GMAIL_ETIQUETAS=Serventia=serventia,SEPE=sepe_mateo,SEPE Maribel=sepe_maribel,Docs Raspberry=otros
  GMAIL_INTERVALO=300          # segundos entre revisiones
  TELEGRAM_TOKEN=...           # para avisarte (el mismo del bot)
  ADMIN_USER_ID=...            # tu id de Telegram

Uso:
  python3 gmail_docs.py --env /ruta/al/.env           # se queda vigilando
  python3 gmail_docs.py --env /ruta/al/.env --una-vez # una pasada y sale
"""

from __future__ import annotations

import argparse
import email
import email.header
import email.utils
import hashlib
import imaplib
import json
import logging
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("gmail_docs")

ETIQUETAS_DEFECTO = (
    "Serventia=serventia,SEPE=sepe_mateo,SEPE Maribel=sepe_maribel,Docs Raspberry=otros"
)
# Imágenes pequeñas suelen ser logos o firmas del correo, no documentos.
MIN_IMAGEN = 30 * 1024
ESTADO = ".gmail_docs_estado.json"


# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------

def cargar_env(ruta: Path) -> None:
    """Lee un .env sencillo (CLAVE=valor) sin pisar variables ya definidas."""
    if not ruta.is_file():
        return
    for linea in ruta.read_text(encoding="utf-8", errors="ignore").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        valor = valor.strip().strip('"').strip("'")
        os.environ.setdefault(clave.strip(), valor)


def leer_etiquetas(texto: str) -> dict[str, str]:
    etiquetas = {}
    for par in texto.split(","):
        if "=" in par:
            etiqueta, carpeta = par.split("=", 1)
            if etiqueta.strip() and carpeta.strip():
                etiquetas[etiqueta.strip()] = carpeta.strip()
    return etiquetas


# ---------------------------------------------------------------------------
# Utilidades de archivos
# ---------------------------------------------------------------------------

def decodificar(texto: str | None) -> str:
    if not texto:
        return ""
    partes = []
    for trozo, cod in email.header.decode_header(texto):
        if isinstance(trozo, bytes):
            partes.append(trozo.decode(cod or "utf-8", errors="replace"))
        else:
            partes.append(trozo)
    return "".join(partes)


def nombre_seguro(nombre: str) -> str:
    """Mismo criterio que documentos.py del bot."""
    nombre = os.path.basename(nombre or "").strip()
    nombre = unicodedata.normalize("NFKD", nombre).encode("ascii", "ignore").decode()
    nombre = re.sub(r"[^A-Za-z0-9._ -]", "_", nombre).strip(" .")
    return nombre[:120] or "documento"


def ya_existe(carpeta: Path, datos: bytes) -> Path | None:
    """¿Hay ya en la carpeta un archivo idéntico (p. ej. reenviado por el bot)?"""
    huella = hashlib.sha256(datos).hexdigest()
    for p in carpeta.iterdir():
        if p.is_file() and p.stat().st_size == len(datos):
            if hashlib.sha256(p.read_bytes()).hexdigest() == huella:
                return p
    return None


def ruta_libre(carpeta: Path, nombre: str) -> Path:
    destino = carpeta / nombre
    base, ext = os.path.splitext(nombre)
    n = 2
    while destino.exists():
        destino = carpeta / f"{base}_{n}{ext}"
        n += 1
    return destino


def adjuntos(mensaje: email.message.Message):
    """Devuelve (nombre, bytes) de cada adjunto que merece guardarse."""
    for parte in mensaje.walk():
        if parte.is_multipart():
            continue
        nombre = decodificar(parte.get_filename())
        if not nombre:
            continue
        datos = parte.get_payload(decode=True)
        if not datos:
            continue
        tipo = parte.get_content_type()
        if tipo.startswith("image/") and len(datos) < MIN_IMAGEN:
            continue  # logos y firmas
        yield nombre, datos


def fecha_correo(mensaje: email.message.Message) -> str:
    try:
        fecha = email.utils.parsedate_to_datetime(mensaje.get("Date"))
        return fecha.strftime("%Y-%m-%d")
    except Exception:
        return time.strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Telegram (opcional)
# ---------------------------------------------------------------------------

def avisar(texto: str) -> None:
    token = os.getenv("TELEGRAM_TOKEN")
    chat = os.getenv("ADMIN_USER_ID")
    if not token or not chat:
        return
    try:
        datos = urllib.parse.urlencode({"chat_id": chat, "text": texto}).encode()
        urllib.request.urlopen(
            f"https://api.telegram.org/bot{token}/sendMessage", datos, timeout=20
        )
    except Exception as e:
        log.warning("No pude avisar por Telegram: %s", e)


# ---------------------------------------------------------------------------
# Gmail
# ---------------------------------------------------------------------------

def carpeta_todos(imap: imaplib.IMAP4_SSL) -> str:
    """Nombre de 'Todos' en el idioma de la cuenta ([Gmail]/All Mail, [Gmail]/Todos...)."""
    _, lineas = imap.list()
    for linea in lineas or []:
        texto = linea.decode(errors="ignore")
        if "\\All" in texto:
            return texto.rsplit(' "/" ', 1)[-1].strip()
    return '"[Gmail]/All Mail"'


def revisar(docs_dir: Path, etiquetas: dict[str, str]) -> int:
    usuario = os.getenv("GMAIL_USER", "")
    clave = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if not usuario or not clave:
        raise SystemExit("Faltan GMAIL_USER o GMAIL_APP_PASSWORD en el .env")

    estado_ruta = docs_dir / ESTADO
    try:
        hechos: set[str] = set(json.loads(estado_ruta.read_text()))
    except Exception:
        hechos = set()

    guardados: list[str] = []
    imap = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        imap.login(usuario, clave)
        imap.select(carpeta_todos(imap), readonly=True)  # no marca nada como leído

        for etiqueta, carpeta in etiquetas.items():
            destino = docs_dir / carpeta
            destino.mkdir(parents=True, exist_ok=True)
            # "SEPE Maribel" -> label:sepe-maribel (forma de Gmail sin comillas)
            nombre_label = re.sub(r"[\s/]+", "-", etiqueta.strip().lower())
            typ, datos = imap.uid("SEARCH", "X-GM-RAW", f'"label:{nombre_label} has:attachment"')
            if typ != "OK":
                log.warning("Búsqueda fallida para la etiqueta %s", etiqueta)
                continue
            uids = (datos[0] or b"").split()
            for uid in uids:
                typ, resp = imap.uid("FETCH", uid, "(X-GM-MSGID BODY.PEEK[])")
                if typ != "OK" or not resp or not isinstance(resp[0], tuple):
                    continue
                cabecera = resp[0][0].decode(errors="ignore")
                m = re.search(r"X-GM-MSGID (\d+)", cabecera)
                msgid = m.group(1) if m else uid.decode()
                clave_hecho = f"{msgid}:{carpeta}"
                if clave_hecho in hechos:
                    continue
                mensaje = email.message_from_bytes(resp[0][1])
                fecha = fecha_correo(mensaje)
                for nombre, contenido in adjuntos(mensaje):
                    previo = ya_existe(destino, contenido)
                    if previo:
                        log.info("Ya estaba: %s", previo.name)
                        continue
                    nombre = nombre_seguro(nombre)
                    if not re.match(r"\d{4}-\d{2}-\d{2}_", nombre):
                        nombre = f"{fecha}_{nombre}"
                    ruta = ruta_libre(destino, nombre)
                    ruta.write_bytes(contenido)
                    guardados.append(f"{carpeta}/{ruta.name}")
                    log.info("Guardado %s", ruta)
                hechos.add(clave_hecho)
    finally:
        try:
            imap.logout()
        except Exception:
            pass
        tmp = estado_ruta.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(hechos)))
        tmp.replace(estado_ruta)

    if guardados:
        lista = "\n".join(f"• {g}" for g in guardados[:20])
        extra = f"\n…y {len(guardados) - 20} más" if len(guardados) > 20 else ""
        avisar(f"📥 Guardado desde Gmail en el disco:\n{lista}{extra}")
    return len(guardados)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout
    )
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--env", default=None, help="ruta del archivo .env")
    ap.add_argument("--una-vez", action="store_true", help="una sola revisión")
    args = ap.parse_args()

    if args.env:
        cargar_env(Path(args.env).expanduser())
    cargar_env(Path(__file__).resolve().parent / ".env")

    docs_dir = Path(os.getenv("DOCS_DIR", str(Path.home() / "documentos_bot"))).expanduser()
    docs_dir.mkdir(parents=True, exist_ok=True)
    etiquetas = leer_etiquetas(os.getenv("GMAIL_ETIQUETAS", ETIQUETAS_DEFECTO))
    intervalo = max(60, int(os.getenv("GMAIL_INTERVALO", "300")))
    log.info("Vigilando %s -> %s", ", ".join(etiquetas), docs_dir)

    while True:
        try:
            n = revisar(docs_dir, etiquetas)
            log.info("Revisión hecha: %d archivo(s) nuevo(s)", n)
        except imaplib.IMAP4.error as e:
            log.error("Gmail rechazó la conexión: %s (¿contraseña de aplicación correcta?)", e)
            if args.una_vez:
                raise SystemExit(1)
        except SystemExit:
            raise
        except Exception:
            log.exception("Error en la revisión")
        if args.una_vez:
            break
        time.sleep(intervalo)


if __name__ == "__main__":
    main()
