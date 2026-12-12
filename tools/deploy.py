#!/usr/bin/env python3
"""Sube a la Qidi Q2 los archivos de config que cambiaste en esta rama, usando la API de Moonraker.

Uso (desde la carpeta del repo):
  python tools/deploy.py --host 192.168.1.50    la primera vez; la IP queda guardada en .git/q2-host
  python tools/deploy.py                         muestra que cambia, pide confirmacion, sube y ofrece reiniciar
  python tools/deploy.py --dry-run               solo muestra que subiria
  python tools/deploy.py printer.cfg KAMP/Adaptive_Meshing.cfg     solo esos archivos
  python tools/deploy.py --restore deploy-backups/20261212-203000  vuelve a subir un backup

Que sube: los archivos que difieren entre la rama base (main, la config de Qidi) y tu copia de trabajo,
incluidos cambios sin commitear. Los archivos que no tocaste no se suben, asi no se pisa lo que escribe la
impresora (box.cfg, saved_variables.cfg...). Nunca sube saved_variables.cfg, MCU_ID.cfg ni .bak/.bkp.
De printer.cfg conserva el bloque SAVE_CONFIG que tiene la impresora (mesh, input shaper).

Seguridades:
  - No hace nada si la impresora esta imprimiendo o en pausa.
  - Antes de pisar un archivo guarda la version de la impresora en deploy-backups/<fecha>/.
  - Si el archivo de la impresora no coincide con ninguna version de git (lo editaste desde Fluidd o hubo
    una actualizacion de firmware que todavia no pasaste a main), no lo pisa salvo que uses --force.
"""
import argparse
import datetime
import difflib
import hashlib
import json
import os
import posixpath
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOST_FILE = os.path.join(REPO, ".git", "q2-host")
DEPLOYED_FILE = os.path.join(REPO, ".git", "q2-deployed.json")
BACKUP_DIR = os.path.join(REPO, "deploy-backups")
MARKER = "#*# <---------------------- SAVE_CONFIG ---------------------->"
NEVER_FILES = {"saved_variables.cfg", "MCU_ID.cfg", ".gitattributes", ".gitignore"}
NEVER_PREFIXES = ("tools/", "deploy-backups/", ".")
NEVER_SUFFIXES = (".bak", ".bkp", ".md")


class PrinterError(Exception):
    pass


# ---------- utilidades ----------

def git(*args):
    return subprocess.run(["git", "-C", REPO, *args], check=True, capture_output=True,
                          text=True, encoding="utf-8").stdout


def norm(data):
    """bytes o str -> str con fin de linea LF."""
    if isinstance(data, bytes):
        data = data.decode("utf-8")
    return data.replace("\r\n", "\n")


def split_block(text):
    """Separa el contenido normal del bloque SAVE_CONFIG (que empieza en la linea del marcador)."""
    pos = text.find(MARKER)
    if pos < 0:
        return text, ""
    pos = text.rfind("\n", 0, pos) + 1
    return text[:pos], text[pos:]


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def excluded(path):
    name = posixpath.basename(path)
    return (name in NEVER_FILES or path.startswith(NEVER_PREFIXES)
            or path.endswith(NEVER_SUFFIXES))


def line_changes(old, new):
    plus = minus = 0
    for line in difflib.ndiff(old.splitlines(), new.splitlines()):
        if line.startswith("+ "):
            plus += 1
        elif line.startswith("- "):
            minus += 1
    return plus, minus


def ask(question, assume_yes):
    if assume_yes:
        print(question + " s")
        return True
    return input(question + " [s/N] ").strip().lower() in ("s", "si", "y", "yes")


# ---------- Moonraker ----------

class Moonraker:
    def __init__(self, host):
        self.base = "http://" + (host if ":" in host else host + ":7125")

    def request(self, method, path, body=None, headers=None, timeout=15):
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            raise PrinterError("No pude conectar con %s (%s)" % (self.base, getattr(e, "reason", e)))

    def json(self, method, path, **kw):
        status, body = self.request(method, path, **kw)
        if status >= 400:
            raise PrinterError("%s %s -> HTTP %d: %s" % (method, path, status, body[:300].decode("utf-8", "replace")))
        return json.loads(body)["result"]

    def get_file(self, path):
        status, body = self.request("GET", "/server/files/config/" + urllib.parse.quote(path))
        if status == 404:
            return None
        if status >= 400:
            raise PrinterError("No pude leer %s de la impresora (HTTP %d)" % (path, status))
        return norm(body)

    def upload(self, path, text):
        folder, name = posixpath.split(path)
        boundary = uuid.uuid4().hex
        parts = []
        for key, value in (("root", "config"), ("path", folder)):
            if value:
                parts.append(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                              % (boundary, key, value)).encode("utf-8"))
        parts.append(('--%s\r\nContent-Disposition: form-data; name="file"; filename="%s"\r\n'
                      'Content-Type: application/octet-stream\r\n\r\n' % (boundary, name)).encode("utf-8")
                     + text.encode("utf-8") + b"\r\n")
        parts.append(("--%s--\r\n" % boundary).encode("utf-8"))
        status, body = self.request("POST", "/server/files/upload", b"".join(parts),
                                    {"Content-Type": "multipart/form-data; boundary=" + boundary}, timeout=60)
        if status >= 400:
            raise PrinterError("Fallo la subida de %s (HTTP %d): %s"
                               % (path, status, body[:300].decode("utf-8", "replace")))

    def wait_ready(self, timeout=120):
        time.sleep(3)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                info = self.json("GET", "/printer/info", timeout=5)
                if info.get("state") == "ready":
                    return True, ""
                if info.get("state") in ("error", "shutdown"):
                    return False, info.get("state_message", "")
            except (PrinterError, ValueError, KeyError):
                pass  # Klipper reiniciando
            time.sleep(2)
        return False, "Klipper no quedo listo en %d s" % timeout


# ---------- que subir ----------

def changed_files(base):
    merge_base = git("merge-base", base, "HEAD").strip()
    out = git("diff", "--name-only", "--diff-filter=AMR", merge_base)
    return [p for p in out.splitlines() if p and not excluded(p)]


def known_digests(path):
    """Contenido (sin bloque SAVE_CONFIG) de todas las versiones de path en git y de lo ya subido."""
    known = set()
    for commit in git("log", "--all", "--format=%H", "--", path).split():
        try:
            known.add(digest(split_block(norm(git("show", "%s:%s" % (commit, path))))[0]))
        except subprocess.CalledProcessError:
            pass  # el archivo no existe en ese commit
    known.update(load_deployed().get(path, []))
    return known


def load_deployed():
    try:
        with open(DEPLOYED_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def remember_deployed(path, text):
    data = load_deployed()
    entries = data.setdefault(path, [])
    d = digest(split_block(text)[0])
    if d not in entries:
        entries.append(d)
    with open(DEPLOYED_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)


def read_local(root, path):
    full = os.path.join(root, *path.split("/"))
    if not os.path.isfile(full):
        return None
    with open(full, "rb") as f:
        return norm(f.read())


# ---------- principal ----------

def main():
    parser = argparse.ArgumentParser(description="Sube a la Qidi Q2 los archivos de config cambiados.")
    parser.add_argument("files", nargs="*", help="archivos a subir (por defecto, los cambiados respecto de --base)")
    parser.add_argument("--host", help="IP de la impresora, o IP:puerto si Moonraker no usa el 7125 (queda guardada)")
    parser.add_argument("--base", default="main", help="rama con la config de Qidi (por defecto: main)")
    parser.add_argument("--dry-run", action="store_true", help="solo mostrar que se subiria")
    parser.add_argument("--yes", action="store_true", help="no preguntar (sube y reinicia)")
    parser.add_argument("--force", action="store_true", help="pisar tambien archivos con cambios que no estan en git")
    parser.add_argument("--restore", metavar="CARPETA", help="subir los archivos de un backup de deploy-backups/")
    args = parser.parse_args()

    host = args.host
    if host:
        with open(HOST_FILE, "w", encoding="utf-8") as f:
            f.write(host.strip())
    elif os.path.isfile(HOST_FILE):
        with open(HOST_FILE, encoding="utf-8") as f:
            host = f.read().strip()
    if not host:
        parser.error("indica la IP de la impresora con --host (la primera vez)")
    printer = Moonraker(host)

    # 1. No tocar nada si esta imprimiendo
    klippy = printer.json("GET", "/server/info").get("klippy_state")
    if klippy == "ready":
        state = printer.json("GET", "/printer/objects/query?print_stats")["status"]["print_stats"]["state"]
        if state in ("printing", "paused"):
            raise PrinterError("La impresora esta %s. No subo nada hasta que termine." % state)
    else:
        print("Aviso: Klipper esta en estado '%s'. Se puede subir igual (sirve para arreglar un error de config)." % klippy)

    # 2. Que archivos y de donde
    if args.restore:
        root = os.path.abspath(args.restore)
        files = sorted(os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/")
                       for d, _, names in os.walk(root) for n in names)
    else:
        root = REPO
        files = args.files or changed_files(args.base)
        skipped = [p for p in files if excluded(p)]
        for p in skipped:
            print("  - %s: nunca se sube (lo escribe la impresora o no es config)" % p)
        files = [p.replace("\\", "/") for p in files if not excluded(p)]

    plan, unknown = [], []
    for path in files:
        local = read_local(root, path)
        if local is None:
            print("  ? %s: no existe en la copia local, lo salteo" % path)
            continue
        remote = printer.get_file(path)
        new, note = local, ""
        if remote is not None:
            remote_top, remote_block = split_block(remote)
            local_top, local_block = split_block(local)
            if remote_block:
                new = local_top + remote_block
            elif local_block:
                note = " (la impresora no tiene bloque SAVE_CONFIG: se sube el del repo)"
        if remote == new:
            print("  = %s: ya esta igual en la impresora" % path)
            continue
        plus, minus = line_changes(remote or "", new)
        item = {"path": path, "remote": remote, "new": new}
        if (not args.restore and remote is not None
                and digest(split_block(remote)[0]) not in known_digests(path)):
            unknown.append(item)
            label = "  ! %s: +%d -%d  CAMBIOS EN LA IMPRESORA QUE NO ESTAN EN GIT" % (path, plus, minus)
            if not args.force:
                print(label + " -> lo salteo")
                continue
            print(label + " -> se pisa (--force)")
        else:
            print("  %s %s: +%d -%d lineas%s" % ("+" if remote is None else "~", path, plus, minus, note))
        plan.append(item)

    if unknown and not args.force:
        print("\nLos archivos marcados con ! tienen en la impresora un contenido que no esta en ninguna version de git.")
        print("Puede ser una edicion desde Fluidd o una actualizacion de firmware que todavia no pasaste a main.")
        print("Diferencias (impresora -> lo que se subiria):")
        for item in unknown:
            diff = list(difflib.unified_diff(split_block(item["remote"])[0].splitlines(),
                                             split_block(item["new"])[0].splitlines(),
                                             "impresora/" + item["path"], "repo/" + item["path"], lineterm="", n=1))
            print("\n".join(diff[:60]) + ("\n  ... (%d lineas mas)" % (len(diff) - 60) if len(diff) > 60 else ""))
        print("Si igual queres pisarlos, volve a correr con --force (queda backup).")

    if not plan:
        print("\nNada para subir.")
        return 0
    if args.dry_run:
        print("\n--dry-run: no se subio nada.")
        return 0
    if not ask("\nSubir %d archivo(s) a %s?" % (len(plan), host), args.yes):
        print("Cancelado.")
        return 1

    # 3. Backup de lo que hay en la impresora y subida
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_root = os.path.join(BACKUP_DIR, stamp)
    for item in plan:
        if item["remote"] is not None:
            dest = os.path.join(backup_root, *item["path"].split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8", newline="\n") as f:
                f.write(item["remote"])
    for item in plan:
        printer.upload(item["path"], item["new"])
        remember_deployed(item["path"], item["new"])
        print("  subido %s" % item["path"])
    if os.path.isdir(backup_root):
        print("Backup de la version anterior: %s" % os.path.relpath(backup_root, REPO))

    # 4. Reinicio para que Klipper lea la config nueva
    if not ask("Reiniciar Klipper (FIRMWARE_RESTART) para aplicar los cambios?", args.yes):
        print("Sin reiniciar: los cambios se aplican en el proximo reinicio.")
        return 0
    printer.json("POST", "/printer/firmware_restart")
    print("Reiniciando...")
    ok, message = printer.wait_ready()
    if ok:
        print("Klipper listo. Config nueva cargada sin errores.")
        return 0
    print("Klipper NO arranco bien:\n  %s" % message)
    if os.path.isdir(backup_root):
        print("Para volver atras: python tools/deploy.py --restore %s" % os.path.relpath(backup_root, REPO))
    return 2


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(errors="replace")
        sys.exit(main())
    except PrinterError as e:
        print("Error: %s" % e)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nCancelado.")
        sys.exit(1)
