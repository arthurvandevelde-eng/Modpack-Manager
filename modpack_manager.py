#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Modpack Manager
Gestion de modpacks Minecraft (CurseForge) avec tests de lancement via Prism Launcher.
Aucune dépendance externe : Python 3.9+ avec Tkinter suffit.
"""
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

# --------------------------------------------------------------------------- #
# Constantes et configuration
# --------------------------------------------------------------------------- #
APP_DIR = Path.home() / "ModpackManager"
PACKS_DIR = APP_DIR / "packs"
CACHE_DIR = APP_DIR / "cache"
CONFIG_FILE = APP_DIR / "config.json"

CF_API = "https://api.curseforge.com/v1"
GAME_ID = 432          # Minecraft
CLASS_MODS = 6         # catégorie "Mods"
LOADERS = {"Forge": 1, "Fabric": 4, "Quilt": 5, "NeoForge": 6}
UA = "Mozilla/5.0 (compatible; ModpackManager/1.0)"
IS_WIN = platform.system() == "Windows"
NO_WINDOW = 0x08000000 if IS_WIN else 0

OK_MARKERS = ("Sound engine started", "OpenAL initialized")
FAIL_MARKERS = ("Crash report saved to", "Mod loading error has occurred",
                "Incompatible mod set", "Incompatible mods found",
                "Failed to start Minecraft", "FormattedException")
IGNORED_TOKENS = {"minecraft", "forge", "neoforge", "fabric", "fabricloader",
                  "java", "quilt", "mixin", "mod", "mods", "null"}


def default_prism_paths():
    if IS_WIN:
        local = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
        appdata = Path(os.environ.get("APPDATA", str(Path.home())))
        return (str(local / "Programs" / "PrismLauncher" / "prismlauncher.exe"),
                str(appdata / "PrismLauncher" / "instances"))
    if platform.system() == "Darwin":
        return ("/Applications/Prism Launcher.app/Contents/MacOS/prismlauncher",
                str(Path.home() / "Library/Application Support/PrismLauncher/instances"))
    return ("prismlauncher", str(Path.home() / ".local/share/PrismLauncher/instances"))


def default_config():
    exe, inst = default_prism_paths()
    return {
        "cf_api_key": "", "anthropic_key": "", "claude_model": "claude-haiku-5-5",
        "prism_exe": exe, "prism_instances": inst,
        "use_claude": False, "use_bisect": True,
        "max_attempts": 8, "max_claude_calls": 4, "test_timeout": 900,
    }


def load_config():
    cfg = default_config()
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


def save_config(cfg):
    APP_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------- #
# Utilitaires
# --------------------------------------------------------------------------- #
def slugify(s):
    return re.sub(r"[^A-Za-z0-9_-]+", "-", s).strip("-") or "pack"


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def http_json(url, headers=None, data=None, timeout=30):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        hint = " (clé API refusée ou invalide)" if e.code in (401, 403) else ""
        raise RuntimeError(f"HTTP {e.code}{hint} : {body}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Connexion impossible : {e.reason}") from None


def http_text(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8")


def tail_lines(path, n=600):
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-n:])
    except Exception:
        return ""


# --------------------------------------------------------------------------- #
# Packs (stockage)
# --------------------------------------------------------------------------- #
def list_packs():
    if not PACKS_DIR.exists():
        return []
    return sorted(p.name for p in PACKS_DIR.iterdir() if (p / "pack.json").exists())


def load_pack(slug):
    return json.loads((PACKS_DIR / slug / "pack.json").read_text(encoding="utf-8"))


def save_pack(pack):
    d = PACKS_DIR / slugify(pack["name"])
    d.mkdir(parents=True, exist_ok=True)
    (d / "pack.json").write_text(json.dumps(pack, indent=2, ensure_ascii=False), encoding="utf-8")


def new_pack(name, mc, loader):
    return {"name": name, "mc_version": mc, "loader": loader,
            "loader_version": "auto", "ram_mb": 6144, "mods": []}


def find_mod(pack, mod_id):
    return next((m for m in pack["mods"] if m["modId"] == mod_id), None)


def file_fields(f):
    return {"fileId": f["id"], "fileName": f["fileName"], "downloadUrl": f.get("downloadUrl"),
            "fileDate": f["fileDate"], "releaseType": f["releaseType"],
            "deps": [d["modId"] for d in f.get("dependencies", []) if d.get("relationType") == 3]}


def match_mod(pack, token):
    """Retrouve un mod du pack à partir d'un identifiant, d'un nom ou d'un nom de fichier."""
    t = norm(token)
    if len(t) < 3 or t in IGNORED_TOKENS:
        return None
    for m in pack["mods"]:
        if t in (norm(m["slug"]), norm(m["name"]), norm(m["fileName"])):
            return m
    for m in pack["mods"]:
        if len(t) >= 4 and (t in norm(m["fileName"]) or t in norm(m["slug"])):
            return m
    return None


# --------------------------------------------------------------------------- #
# API CurseForge
# --------------------------------------------------------------------------- #
class CurseForge:
    def __init__(self, cfg):
        self.cfg = cfg

    def _get(self, path, params=None):
        key = self.cfg.get("cf_api_key", "").strip().strip('"').strip("'").strip()
        if not key:
            raise RuntimeError("Clé API CurseForge manquante (onglet Paramètres).")
        url = CF_API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        return http_json(url, {"x-api-key": key, "Accept": "application/json"})["data"]

    def search(self, text, mc, loader):
        p = {"gameId": GAME_ID, "classId": CLASS_MODS, "gameVersion": mc,
             "modLoaderType": LOADERS[loader], "sortField": 2, "sortOrder": "desc", "pageSize": 40}
        if text:
            p["searchFilter"] = text
        return self._get("/mods/search", p)

    def mod(self, mod_id):
        return self._get(f"/mods/{mod_id}")

    def files(self, mod_id, mc, loader):
        data = self._get(f"/mods/{mod_id}/files",
                         {"gameVersion": mc, "modLoaderType": LOADERS[loader], "pageSize": 50})
        return sorted(data, key=lambda f: f["fileDate"], reverse=True)

    def best_file(self, mod_id, mc, loader):
        fl = self.files(mod_id, mc, loader)
        rel = [f for f in fl if f["releaseType"] == 1]
        return (rel or fl or [None])[0]

    def download_url(self, mod_id, file_id):
        try:
            return self._get(f"/mods/{mod_id}/files/{file_id}/download-url")
        except Exception:
            return None


def mc_versions():
    data = http_json("https://piston-meta.mojang.com/mc/game/version_manifest_v2.json")
    return [v["id"] for v in data["versions"] if v["type"] == "release"]


def resolve_loader_version(pack):
    lv = pack.get("loader_version", "").strip()
    if lv and lv.lower() != "auto":
        return lv
    mc, loader = pack["mc_version"], pack["loader"]
    if loader == "Fabric":
        data = http_json("https://meta.fabricmc.net/v2/versions/loader")
        return next(x["version"] for x in data if x.get("stable"))
    if loader == "Quilt":
        data = http_json("https://meta.quiltmc.org/v3/versions/loader")
        return next(x["version"] for x in data if not re.search(r"beta|pre", x["version"]))
    if loader == "Forge":
        promos = http_json("https://files.minecraftforge.net/net/minecraftforge/forge/promotions_slim.json")["promos"]
        v = promos.get(f"{mc}-recommended") or promos.get(f"{mc}-latest")
        if not v:
            raise RuntimeError(f"Aucune version de Forge trouvée pour Minecraft {mc}.")
        return v
    if loader == "NeoForge":
        parts = mc.split(".")[1:]
        if len(parts) == 1:
            parts.append("0")
        prefix = ".".join(parts[:2]) + "."
        xml = http_text("https://maven.neoforged.net/releases/net/neoforged/neoforge/maven-metadata.xml")
        vers = [v.text for v in ET.fromstring(xml).iter("version") if v.text and v.text.startswith(prefix)]
        stable = [v for v in vers if "-" not in v]
        if not (stable or vers):
            raise RuntimeError(f"NeoForge introuvable pour Minecraft {mc} : renseigne la version à la main.")
        return (stable or vers)[-1]
    raise RuntimeError("Loader inconnu.")


# --------------------------------------------------------------------------- #
# Diagnostic des crashs (local, sans IA)
# --------------------------------------------------------------------------- #
def diagnose(text, pack):
    d = {"oom": "OutOfMemoryError" in text,
         "java": "UnsupportedClassVersionError" in text or "class file version" in text,
         "missing": [], "wrong": [], "suspects": [], "summary": ""}

    for m in re.finditer(r"Mod ID: '([^']+)', Requested by: '([^']+)', Expected range: '([^']*)', Actual version: '([^']*)'", text):
        modid, by, rng, actual = m.groups()
        (d["missing"] if "MISSING" in actual.upper() else d["wrong"]).append((modid, by))
    for m in re.finditer(r"requires (?:any version|version[^\n]*?) of ([A-Za-z0-9_\-]+), which is missing", text):
        d["missing"].append((m.group(1), ""))
    for m in re.finditer(r"of ([A-Za-z0-9_\-]+), but only the wrong version is present", text):
        d["wrong"].append((m.group(1), ""))

    def add(token=None, fname=None):
        e = find_by_file(pack, fname) if fname else match_mod(pack, token)
        if e and e not in d["suspects"]:
            d["suspects"].append(e)

    for modid, by in d["wrong"]:
        add(modid)
        if by:
            add(by)
    blk = re.search(r"Suspected Mods?:\s*\n((?:[ \t]+.+\n?)+)", text)
    if blk:
        for tok in re.findall(r"\(([A-Za-z0-9_\-]+)\)", blk.group(1)):
            add(tok)
    for tok in re.findall(r"from mod ([A-Za-z0-9_\-]+)", text):
        add(tok)
    for tok in re.findall(r"([A-Za-z0-9_\-]+)\.mixins?\.json", text):
        add(tok)
    jars = {}
    for j in re.findall(r"mods[\\/]+([^\\/\r\n:\"'<>|]+?\.jar)", text):
        jars[j] = jars.get(j, 0) + 1
    for j in sorted(jars, key=jars.get, reverse=True):
        add(fname=j)

    parts = []
    if d["oom"]:
        parts.append("Mémoire insuffisante (OutOfMemoryError).")
    if d["java"]:
        parts.append("Version de Java incompatible (à régler dans Prism > Paramètres > Java).")
    if d["missing"]:
        parts.append("Dépendances manquantes : " + ", ".join(sorted({x[0] for x in d["missing"]})))
    if d["wrong"]:
        parts.append("Mauvaise version de : " + ", ".join(sorted({x[0] for x in d["wrong"]})))
    if d["suspects"]:
        parts.append("Mods suspects : " + ", ".join(e["name"] for e in d["suspects"][:5]))
    d["summary"] = " | ".join(parts) or "Cause non identifiée automatiquement."
    return d


def find_by_file(pack, fname):
    return next((m for m in pack["mods"] if m["fileName"] == fname), None)


def trim_for_claude(text, limit=9000):
    lines = text.splitlines()
    keep = lines[:80]
    keep += [l for l in lines[80:] if re.search(r"Caused by|Failure message|Mod ID|requires|Suspected|ERROR|FATAL|mixin", l, re.I)]
    out = "\n".join(keep)
    return out[:limit]


def ask_claude(cfg, pack, crash_text):
    key = cfg.get("anthropic_key", "").strip()
    if not key:
        raise RuntimeError("Clé API Anthropic manquante (onglet Paramètres).")
    mods = "\n".join(f"- {m['name']} [{m['fileName']}]" for m in pack["mods"])[:8000]
    system = ("Tu es un expert du dépannage de modpacks Minecraft. Réponds UNIQUEMENT par un objet JSON : "
              '{"explication": "...", "action": "switch_version|remove|add|ram|none", '
              '"mod": "nom ou fichier du mod concerné", "terme_recherche": "nom du mod à ajouter", "ram_mb": 0}')
    prompt = (f"Minecraft {pack['mc_version']} / {pack['loader']}.\nMods installés :\n{mods}\n\n"
              f"Extrait du crash :\n{trim_for_claude(crash_text)}")
    body = json.dumps({"model": cfg.get("claude_model", "claude-haiku-5-5"), "max_tokens": 700,
                       "system": system, "messages": [{"role": "user", "content": prompt}]}).encode()
    resp = http_json("https://api.anthropic.com/v1/messages",
                     {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                     data=body, timeout=90)
    txt = "".join(b.get("text", "") for b in resp.get("content", []))
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise RuntimeError("Réponse de Claude illisible.")
    return json.loads(m.group(0))


# --------------------------------------------------------------------------- #
# Processus du jeu
# --------------------------------------------------------------------------- #
def game_pids(inst):
    try:
        if IS_WIN:
            p = str(inst).replace("'", "''")
            ps = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'java*' -and $_.CommandLine "
                  f"-and $_.CommandLine.Contains('{p}') }} | ForEach-Object {{ $_.ProcessId }}")
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True,
                                 text=True, creationflags=NO_WINDOW, timeout=30).stdout
        else:
            out = subprocess.run(["pgrep", "-f", str(inst)], capture_output=True, text=True, timeout=15).stdout
        return [int(x) for x in out.split() if x.isdigit()]
    except Exception:
        return []


def kill_game(inst):
    for pid in game_pids(inst):
        try:
            if IS_WIN:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, creationflags=NO_WINDOW)
            else:
                os.kill(pid, 9)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Moteur : synchronisation, test, réparation
# --------------------------------------------------------------------------- #
class Engine:
    def __init__(self, cfg, cf, log, ask, stop_event):
        self.cfg, self.cf, self.log, self.ask, self.stop = cfg, cf, log, ask, stop_event

    # ---- gestion des mods ------------------------------------------------- #
    def add_mod(self, pack, mod_id, info=None, explicit=True, seen=None):
        seen = seen if seen is not None else set()
        if mod_id in seen:
            return True
        seen.add(mod_id)
        ex = find_mod(pack, mod_id)
        if ex:
            ex["explicit"] = ex.get("explicit", False) or explicit
            return True
        f = self.cf.best_file(mod_id, pack["mc_version"], pack["loader"])
        if not f:
            self.log(f"  ✗ Aucun fichier compatible ({pack['mc_version']} / {pack['loader']}) pour le mod {mod_id}")
            return False
        info = info or self.cf.mod(mod_id)
        e = {"modId": mod_id, "name": info.get("name", str(mod_id)), "slug": info.get("slug", ""),
             "explicit": explicit}
        e.update(file_fields(f))
        pack["mods"].append(e)
        self.log(f"  + {e['name']} ({e['fileName']})" + ("" if explicit else "  [dépendance]"))
        for dep in e["deps"]:
            self.add_mod(pack, dep, None, False, seen)
        return True

    def needed_ids(self, pack):
        needed, stack = set(), [m["modId"] for m in pack["mods"] if m.get("explicit")]
        while stack:
            i = stack.pop()
            if i in needed:
                continue
            needed.add(i)
            e = find_mod(pack, i)
            if e:
                stack += e["deps"]
        return needed

    def prune(self, pack):
        needed = self.needed_ids(pack)
        for m in [m for m in pack["mods"] if m["modId"] not in needed]:
            self.log(f"  − dépendance orpheline retirée : {m['name']}")
            pack["mods"].remove(m)

    def remove_mod(self, pack, mod_id):
        e = find_mod(pack, mod_id)
        if e:
            pack["mods"].remove(e)
            self.prune(pack)

    def set_version(self, pack, entry, f):
        entry.update(file_fields(f))
        for dep in entry["deps"]:
            self.add_mod(pack, dep, None, False)
        self.prune(pack)

    def try_other_version(self, pack, entry, tried):
        tried.setdefault(entry["modId"], set()).add(entry["fileId"])
        files = [f for f in self.cf.files(entry["modId"], pack["mc_version"], pack["loader"]) if f["releaseType"] <= 2]
        order = files[:1] + [f for f in files if f["fileDate"] < entry["fileDate"]]
        for f in order:
            if f["id"] in tried[entry["modId"]]:
                continue
            tried[entry["modId"]].add(f["id"])
            self.log(f"  ↻ {entry['name']} : {entry['fileName']} → {f['fileName']}")
            self.set_version(pack, entry, f)
            return True
        return False

    def add_by_search(self, pack, term):
        res = self.cf.search(term, pack["mc_version"], pack["loader"])
        t = norm(term)
        exact = next((r for r in res if t in (norm(r["slug"]), norm(r["name"]))), None)
        pick = exact
        if not pick and res and self.ask(f"Ajouter « {res[0]['name']} » (recherche : {term}) ?"):
            pick = res[0]
        if not pick:
            self.log(f"  ✗ Aucun mod correspondant à « {term} »")
            return False
        return self.add_mod(pack, pick["id"], pick, explicit=False)

    # ---- instance Prism --------------------------------------------------- #
    def instance_dir(self, pack):
        return Path(self.cfg["prism_instances"]) / slugify(pack["name"])

    def write_instance_files(self, pack, inst):
        mc, loader = pack["mc_version"], pack["loader"]
        lv = resolve_loader_version(pack)
        comps = [{"uid": "net.minecraft", "version": mc, "important": True}]
        if loader in ("Fabric", "Quilt"):
            comps.append({"uid": "net.fabricmc.intermediary", "version": mc})
        comps.append({"uid": {"Fabric": "net.fabricmc.fabric-loader", "Quilt": "org.quiltmc.quilt-loader",
                              "Forge": "net.minecraftforge", "NeoForge": "net.neoforged"}[loader], "version": lv})
        (inst / "mmc-pack.json").write_text(json.dumps({"components": comps, "formatVersion": 1}, indent=2))
        cfgf, kv = inst / "instance.cfg", {}
        if cfgf.exists():
            for line in cfgf.read_text(encoding="utf-8").splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    kv[k] = v
        kv.update({"InstanceType": "OneSix", "name": pack["name"], "OverrideMemory": "true",
                   "MaxMemAlloc": str(pack["ram_mb"]), "MinMemAlloc": str(min(2048, pack["ram_mb"]))})
        cfgf.write_text("[General]\n" + "\n".join(f"{k}={v}" for k, v in kv.items()) + "\n", encoding="utf-8")
        self.log(f"Instance Prism : {inst.name} ({loader} {lv})")

    def download(self, entry):
        dest = CACHE_DIR / f"{entry['fileId']}_{entry['fileName']}"
        if dest.exists() and dest.stat().st_size > 0:
            return dest
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        fid = entry["fileId"]
        urls = [entry.get("downloadUrl"), self.cf.download_url(entry["modId"], fid),
                f"https://edge.forgecdn.net/files/{fid // 1000}/{fid % 1000}/{urllib.parse.quote(entry['fileName'])}"]
        for u in [u for u in urls if u]:
            try:
                req = urllib.request.Request(u, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=60) as r, open(str(dest) + ".part", "wb") as out:
                    shutil.copyfileobj(r, out)
                os.replace(str(dest) + ".part", dest)
                return dest
            except Exception:
                continue
        raise RuntimeError(f"Téléchargement impossible : {entry['name']} (l'auteur interdit peut-être "
                           f"le téléchargement par des outils tiers). Télécharge-le à la main sur CurseForge.")

    def sync(self, pack, enabled_ids=None):
        inst = self.instance_dir(pack)
        mods_dir = inst / "minecraft" / "mods"
        mods_dir.mkdir(parents=True, exist_ok=True)
        self.write_instance_files(pack, inst)
        mods = [m for m in pack["mods"] if enabled_ids is None or m["modId"] in enabled_ids]
        self.log(f"Téléchargement/synchronisation de {len(mods)} mod(s)…")
        with ThreadPoolExecutor(max_workers=4) as ex:
            paths = list(ex.map(self.download, mods))
        wanted = {p.name.split("_", 1)[1]: p for p in paths}
        for f in mods_dir.iterdir():
            if f.suffix in (".jar", ".disabled") and f.name not in wanted:
                f.unlink()
        for name, src in wanted.items():
            dst = mods_dir / name
            if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                shutil.copy2(src, dst)
        self.log("Synchronisation terminée.")

    # ---- test de lancement ------------------------------------------------ #
    def test(self, pack):
        inst = self.instance_dir(pack)
        mc = inst / "minecraft"
        latest, crash_dir = mc / "logs" / "latest.log", mc / "crash-reports"
        exe = self.cfg["prism_exe"]
        if shutil.which(exe) is None and not Path(exe).exists():
            raise RuntimeError("Prism Launcher introuvable : vérifie le chemin dans Paramètres.")
        kill_game(inst)
        before = set(crash_dir.glob("*.txt")) if crash_dir.exists() else set()
        t0 = time.time()
        self.log("Lancement du jeu via Prism… (ferme Prism avant, sinon la commande peut être ignorée)")
        subprocess.Popen([exe, "--launch", slugify(pack["name"])], creationflags=NO_WINDOW)
        status, ok_at, fail_at, last_java, last_report = None, None, None, t0, t0
        timeout = int(self.cfg.get("test_timeout", 900))
        while time.time() - t0 < timeout:
            if self.stop.is_set():
                status = "stopped"
                break
            time.sleep(3)
            text = tail_lines(latest, 2000) if latest.exists() and latest.stat().st_mtime >= t0 - 5 else ""
            new_crash = [p for p in (crash_dir.glob("*.txt") if crash_dir.exists() else []) if p not in before]
            if new_crash:
                time.sleep(2)
                status = "crash"
                break
            if text:
                if fail_at is None and any(m in text for m in FAIL_MARKERS):
                    fail_at = time.time()
                if ok_at is None and any(m in text for m in OK_MARKERS):
                    ok_at = time.time()
                    self.log("Menu principal atteint, vérification de la stabilité (15 s)…")
            if ok_at and time.time() - ok_at >= 15:
                status = "ok"
                break
            if fail_at and not ok_at and time.time() - fail_at > 10:
                status = "crash"
                break
            if time.time() - t0 > 150 and time.time() - last_java > 15:
                last_java = time.time()
                if not ok_at and not game_pids(inst):
                    status = "closed"
                    break
            if time.time() - last_report > 60:
                last_report = time.time()
                self.log(f"  … en attente ({int(time.time() - t0)} s)")
        kill_game(inst)
        status = status or "timeout"
        text = ""
        new_crash = sorted((p for p in (crash_dir.glob("*.txt") if crash_dir.exists() else []) if p not in before))
        if new_crash:
            text += new_crash[-1].read_text(encoding="utf-8", errors="replace") + "\n"
        text += tail_lines(latest, 600)
        self.log({"ok": "✔ Le jeu démarre correctement.", "crash": "✘ Crash détecté.",
                  "closed": "✘ Le jeu s'est fermé sans atteindre le menu.", "timeout": "✘ Délai dépassé.",
                  "stopped": "Test arrêté."}[status])
        return {"status": status, "text": text}

    # ---- réparation ------------------------------------------------------- #
    def repair(self, pack):
        tried, claude_calls = {}, 0
        max_attempts = int(self.cfg.get("max_attempts", 8))
        for attempt in range(1, max_attempts + 1):
            if self.stop.is_set():
                return False
            self.log(f"\n===== Essai {attempt}/{max_attempts} =====")
            self.sync(pack)
            res = self.test(pack)
            if res["status"] == "ok":
                self.log("\n🎉 Pack fonctionnel. Instance prête dans Prism.")
                return True
            if res["status"] == "stopped":
                return False
            diag = diagnose(res["text"], pack)
            self.log("Diagnostic : " + diag["summary"])
            changed = self.local_fix(pack, diag, tried)
            if not changed and self.cfg.get("use_claude") and claude_calls < int(self.cfg.get("max_claude_calls", 4)):
                claude_calls += 1
                self.log(f"Consultation de Claude ({claude_calls}/{self.cfg.get('max_claude_calls', 4)})…")
                try:
                    changed = self.apply_claude(pack, ask_claude(self.cfg, pack, res["text"]), tried)
                except Exception as e:
                    self.log(f"  Claude indisponible : {e}")
            if not changed and self.cfg.get("use_bisect") and len(pack["mods"]) > 1:
                culprit = self.bisect(pack)
                if culprit:
                    changed = self.try_other_version(pack, culprit, tried)
                    if not changed and self.ask(f"Aucune autre version de « {culprit['name']} » ne convient. "
                                                f"Le retirer du pack ?"):
                        self.remove_mod(pack, culprit["modId"])
                        changed = True
            if not changed:
                self.log("Aucune correction automatique possible. Regarde les logs dans l'instance Prism "
                         f"({self.instance_dir(pack) / 'minecraft' / 'logs'}).")
                return False
            save_pack(pack)
        self.log("Nombre maximum d'essais atteint.")
        return False

    def local_fix(self, pack, diag, tried):
        changed = False
        if diag["oom"] and pack["ram_mb"] < 16384:
            pack["ram_mb"] += 2048
            self.log(f"  RAM augmentée à {pack['ram_mb']} Mo")
            changed = True
        for modid, _by in diag["missing"]:
            e = match_mod(pack, modid)
            if not e and self.add_by_search(pack, modid):
                changed = True
        if changed:
            return True
        for e in diag["suspects"][:3]:
            if self.try_other_version(pack, e, tried):
                return True
        return False

    def apply_claude(self, pack, ans, tried):
        self.log("Claude : " + str(ans.get("explication", "")))
        act, mod = ans.get("action"), ans.get("mod", "")
        e = match_mod(pack, mod) if mod else None
        if act == "switch_version" and e:
            return self.try_other_version(pack, e, tried)
        if act == "add" and ans.get("terme_recherche"):
            return self.add_by_search(pack, ans["terme_recherche"])
        if act == "ram" and ans.get("ram_mb"):
            pack["ram_mb"] = max(pack["ram_mb"], min(int(ans["ram_mb"]), 24576))
            return True
        if act == "remove" and e and self.ask(f"Claude suggère de retirer « {e['name']} ». Confirmer ?"):
            self.remove_mod(pack, e["modId"])
            return True
        return False

    def bisect(self, pack):
        """Cherche par dichotomie le mod (ou groupe) responsable du crash."""
        self.log("Recherche par dichotomie (chaque étape relance le jeu, ça peut être long)…")
        roots = [m["modId"] for m in pack["mods"] if m.get("explicit")]

        def closure(ids):
            out, stack = set(), list(ids)
            while stack:
                i = stack.pop()
                if i in out:
                    continue
                out.add(i)
                e = find_mod(pack, i)
                if e:
                    stack += e["deps"]
            return out

        def passes(ids):
            self.sync(pack, enabled_ids=closure(ids))
            return self.test(pack)["status"] == "ok"

        cand = roots
        try:
            while len(cand) > 1 and not self.stop.is_set():
                half = len(cand) // 2
                a, b = cand[:half], cand[half:]
                self.log(f"  Test du groupe A ({len(a)} mods)")
                if not passes(a):
                    cand = a
                    continue
                self.log(f"  Test du groupe B ({len(b)} mods)")
                if not passes(b):
                    cand = b
                    continue
                self.log("  Chaque moitié fonctionne seule : conflit entre deux mods de groupes différents.")
                return None
        finally:
            self.sync(pack)
        if len(cand) == 1:
            e = find_mod(pack, cand[0])
            self.log(f"  Coupable probable : {e['name']} (ou l'une de ses dépendances)")
            return e
        return None


# --------------------------------------------------------------------------- #
# Interface
# --------------------------------------------------------------------------- #
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.apply_theme()
        self.title("Modpack Manager")
        self.geometry("1150x740")
        APP_DIR.mkdir(parents=True, exist_ok=True)
        self.cfg = load_config()
        self.cf = CurseForge(self.cfg)
        self.pack = None
        self.results = []
        self.q = queue.Queue()
        self.stop = threading.Event()
        self.busy = False
        self.engine = Engine(self.cfg, self.cf, self.log, self.ask, self.stop)

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=6, pady=6)
        self.t_packs, self.t_mods, self.t_test, self.t_set = (ttk.Frame(nb) for _ in range(4))
        for f, t in ((self.t_packs, "Modpacks"), (self.t_mods, "Mods"), (self.t_test, "Test & Réparation"),
                     (self.t_set, "Paramètres")):
            nb.add(f, text=t)
        self.build_packs()
        self.build_mods()
        self.build_test()
        self.build_settings()
        self.refresh_pack_list()
        self.after(100, self.poll)
        threading.Thread(target=self.load_versions, daemon=True).start()
        if not self.cfg["cf_api_key"]:
            nb.select(self.t_set)

    def apply_theme(self):
        """Thème sombre explicite : évite le texte blanc sur fond blanc avec le mode sombre de Windows."""
        BG, FG, FIELD, BTN, SEL = "#1e1e1e", "#e6e6e6", "#2b2b2b", "#3a3a3a", "#2f6fbd"
        self.configure(bg=BG)
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=FG, fieldbackground=FIELD, bordercolor="#444444",
                     lightcolor=BG, darkcolor=BG, troughcolor=FIELD, insertcolor=FG)
        st.configure("TLabelframe", background=BG, bordercolor="#555555")
        st.configure("TLabelframe.Label", background=BG, foreground=FG)
        st.configure("TButton", background=BTN, foreground=FG, padding=5)
        st.map("TButton", background=[("active", "#4a4a4a"), ("pressed", SEL)])
        st.configure("TCheckbutton", background=BG, foreground=FG)
        st.map("TCheckbutton", background=[("active", BG)])
        st.configure("TNotebook", background=BG)
        st.configure("TNotebook.Tab", background=BTN, foreground=FG, padding=(12, 5))
        st.map("TNotebook.Tab", background=[("selected", SEL)], foreground=[("selected", "#ffffff")])
        for w in ("TEntry", "TCombobox", "TSpinbox"):
            st.configure(w, fieldbackground=FIELD, foreground=FG, insertcolor=FG, arrowcolor=FG)
        st.map("TCombobox", fieldbackground=[("readonly", FIELD)], foreground=[("readonly", FG)],
               selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", FG)])
        st.configure("Treeview", background=FIELD, fieldbackground=FIELD, foreground=FG, rowheight=24)
        st.map("Treeview", background=[("selected", SEL)], foreground=[("selected", "#ffffff")])
        st.configure("Treeview.Heading", background=BTN, foreground=FG)
        st.configure("Vertical.TScrollbar", background=BTN, arrowcolor=FG)
        for pat, opts in (("*Listbox", {"background": FIELD, "foreground": FG, "selectBackground": SEL,
                                         "selectForeground": "#ffffff"}),
                          ("*Text", {"background": FIELD, "foreground": FG, "insertBackground": FG}),
                          ("*Toplevel", {"background": BG}),
                          ("*TCombobox*Listbox", {"background": FIELD, "foreground": FG,
                                                   "selectBackground": SEL, "selectForeground": "#ffffff"})):
            for k, v in opts.items():
                self.option_add(f"{pat}.{k}", v)

    # ---- infrastructure thread/UI ---------------------------------------- #
    def log(self, msg):
        self.q.put(("log", msg))

    def ui(self, fn):
        self.q.put(("ui", fn))

    def ask(self, msg):
        ev, res = threading.Event(), [False]

        def f():
            res[0] = messagebox.askyesno("Modpack Manager", msg)
            ev.set()
        self.ui(f)
        ev.wait()
        return res[0]

    def poll(self):
        try:
            while True:
                kind, v = self.q.get_nowait()
                if kind == "log":
                    self.logbox.configure(state="normal")
                    self.logbox.insert("end", v + "\n")
                    self.logbox.see("end")
                    self.logbox.configure(state="disabled")
                else:
                    v()
        except queue.Empty:
            pass
        self.after(100, self.poll)

    def run_bg(self, fn, *args, exclusive=True):
        if exclusive and self.busy:
            messagebox.showinfo("Modpack Manager", "Une tâche est déjà en cours.")
            return
        if exclusive:
            self.busy = True
            self.stop.clear()

        def work():
            try:
                fn(*args)
            except Exception as e:
                self.log(f"ERREUR : {e}")
                self.ui(lambda msg=str(e): messagebox.showerror("Modpack Manager", msg))
                (APP_DIR / "erreurs.log").open("a", encoding="utf-8").write(traceback.format_exc() + "\n")
            finally:
                if exclusive:
                    self.busy = False
                self.ui(self.refresh_mods)
        threading.Thread(target=work, daemon=True).start()

    def need_pack(self):
        if not self.pack:
            messagebox.showinfo("Modpack Manager", "Sélectionne ou crée d'abord un modpack.")
            return False
        return True

    # ---- onglet Modpacks -------------------------------------------------- #
    def build_packs(self):
        f = self.t_packs
        left = ttk.Frame(f)
        left.pack(side="left", fill="y", padx=8, pady=8)
        ttk.Label(left, text="Mes modpacks").pack(anchor="w")
        self.lb = tk.Listbox(left, width=28, height=22, exportselection=False)
        self.lb.pack(fill="y", expand=True)
        self.lb.bind("<<ListboxSelect>>", lambda e: self.select_pack())
        for t, c in (("Nouveau", self.pack_new), ("Dupliquer", self.pack_dup), ("Supprimer", self.pack_del)):
            ttk.Button(left, text=t, command=c).pack(fill="x", pady=2)

        right = ttk.LabelFrame(f, text="Réglages du modpack")
        right.pack(side="left", fill="both", expand=True, padx=8, pady=8)
        self.v_name, self.v_mc, self.v_loader = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.v_lv, self.v_ram = tk.StringVar(value="auto"), tk.IntVar(value=6144)
        ttk.Label(right, text="Nom").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Label(right, textvariable=self.v_name, font=("", 10, "bold")).grid(row=0, column=1, sticky="w")
        ttk.Label(right, text="Version de Minecraft").grid(row=1, column=0, sticky="w", pady=4)
        self.cb_mc = ttk.Combobox(right, textvariable=self.v_mc, width=14)
        self.cb_mc.grid(row=1, column=1, sticky="w")
        ttk.Label(right, text="Modloader").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Combobox(right, textvariable=self.v_loader, values=list(LOADERS), state="readonly", width=14).grid(row=2, column=1, sticky="w")
        ttk.Label(right, text="Version du loader").grid(row=3, column=0, sticky="w", pady=4)
        ttk.Entry(right, textvariable=self.v_lv, width=16).grid(row=3, column=1, sticky="w")
        ttk.Label(right, text="« auto » = dernière version stable", foreground="gray").grid(row=3, column=2, sticky="w")
        ttk.Label(right, text="RAM (Mo)").grid(row=4, column=0, sticky="w", pady=4)
        ttk.Spinbox(right, from_=2048, to=24576, increment=512, textvariable=self.v_ram, width=10).grid(row=4, column=1, sticky="w")
        self.lbl_count = ttk.Label(right, text="")
        self.lbl_count.grid(row=5, column=0, columnspan=3, sticky="w", pady=8)
        ttk.Button(right, text="Enregistrer les réglages", command=self.pack_save_settings).grid(row=6, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Button(right, text="Revalider les mods pour cette version", command=lambda: self.run_bg(self.revalidate)).grid(row=7, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Button(right, text="Ouvrir le dossier de l'instance", command=self.open_instance).grid(row=8, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Label(right, text="Astuce : si tu changes de version de Minecraft ou de loader,\nclique sur « Revalider » pour chercher les versions compatibles de chaque mod.",
                  foreground="gray").grid(row=9, column=0, columnspan=3, sticky="w", pady=10)

    def load_versions(self):
        try:
            v = mc_versions()
            self.ui(lambda: self.cb_mc.configure(values=v))
        except Exception:
            self.ui(lambda: self.cb_mc.configure(values=["1.21.1", "1.20.1", "1.19.2", "1.18.2", "1.16.5"]))

    def refresh_pack_list(self, select=None):
        self.lb.delete(0, "end")
        names = list_packs()
        for n in names:
            self.lb.insert("end", n)
        if select in names:
            self.lb.selection_set(names.index(select))
            self.select_pack()

    def select_pack(self):
        sel = self.lb.curselection()
        if not sel:
            return
        self.pack = load_pack(self.lb.get(sel[0]))
        p = self.pack
        self.v_name.set(p["name"])
        self.v_mc.set(p["mc_version"])
        self.v_loader.set(p["loader"])
        self.v_lv.set(p.get("loader_version", "auto"))
        self.v_ram.set(p["ram_mb"])
        self.refresh_mods()

    def pack_new(self):
        win = tk.Toplevel(self)
        win.title("Nouveau modpack")
        win.grab_set()
        n, mc, ld = tk.StringVar(), tk.StringVar(value="1.21.1"), tk.StringVar(value="NeoForge")
        for i, (lbl, w) in enumerate((("Nom", ttk.Entry(win, textvariable=n)),
                                      ("Minecraft", ttk.Combobox(win, textvariable=mc, values=list(self.cb_mc["values"]))),
                                      ("Modloader", ttk.Combobox(win, textvariable=ld, values=list(LOADERS), state="readonly")))):
            ttk.Label(win, text=lbl).grid(row=i, column=0, padx=8, pady=6, sticky="w")
            w.grid(row=i, column=1, padx=8, pady=6)

        def ok():
            if not n.get().strip():
                return
            if slugify(n.get()) in list_packs():
                messagebox.showwarning("Modpack Manager", "Un modpack porte déjà ce nom.")
                return
            p = new_pack(n.get().strip(), mc.get().strip(), ld.get())
            save_pack(p)
            win.destroy()
            self.refresh_pack_list(slugify(p["name"]))
        ttk.Button(win, text="Créer", command=ok).grid(row=3, column=0, columnspan=2, pady=8)

    def pack_dup(self):
        if not self.need_pack():
            return
        p = json.loads(json.dumps(self.pack))
        p["name"] = p["name"] + " copie"
        save_pack(p)
        self.refresh_pack_list(slugify(p["name"]))

    def pack_del(self):
        if not self.need_pack():
            return
        if messagebox.askyesno("Supprimer", f"Supprimer « {self.pack['name']} » ? (l'instance Prism n'est pas touchée)"):
            shutil.rmtree(PACKS_DIR / slugify(self.pack["name"]), ignore_errors=True)
            self.pack = None
            self.refresh_pack_list()
            self.refresh_mods()

    def pack_save_settings(self):
        if not self.need_pack():
            return
        self.pack.update(mc_version=self.v_mc.get().strip(), loader=self.v_loader.get(),
                         loader_version=self.v_lv.get().strip() or "auto", ram_mb=int(self.v_ram.get()))
        save_pack(self.pack)
        messagebox.showinfo("Modpack Manager", "Réglages enregistrés.")

    def revalidate(self):
        self.ui(self.pack_save_settings_silent)
        time.sleep(0.5)
        p = self.pack
        self.log(f"Revalidation des mods pour Minecraft {p['mc_version']} / {p['loader']}…")
        broken = []
        for m in list(p["mods"]):
            f = self.cf.best_file(m["modId"], p["mc_version"], p["loader"])
            if f:
                m.update(file_fields(f))
            else:
                broken.append(m)
        for m in broken:
            self.log(f"  ✗ Pas de version compatible : {m['name']}")
        if broken and self.ask(f"{len(broken)} mod(s) n'ont pas de version compatible. Les retirer du pack ?"):
            for m in broken:
                if m in p["mods"]:
                    p["mods"].remove(m)
        for m in [m for m in p["mods"] if m.get("explicit")]:
            for dep in m["deps"]:
                self.engine.add_mod(p, dep, None, False)
        self.engine.prune(p)
        save_pack(p)
        self.log("Revalidation terminée.")

    def pack_save_settings_silent(self):
        if self.pack:
            self.pack.update(mc_version=self.v_mc.get().strip(), loader=self.v_loader.get(),
                             loader_version=self.v_lv.get().strip() or "auto", ram_mb=int(self.v_ram.get()))
            save_pack(self.pack)

    def open_instance(self):
        if not self.need_pack():
            return
        d = self.engine.instance_dir(self.pack)
        d.mkdir(parents=True, exist_ok=True)
        if IS_WIN:
            os.startfile(d)
        else:
            subprocess.Popen(["xdg-open" if platform.system() != "Darwin" else "open", str(d)])

    # ---- onglet Mods ------------------------------------------------------ #
    def build_mods(self):
        f = self.t_mods
        top = ttk.LabelFrame(f, text="Chercher des mods (filtrés selon la version et le loader du modpack)")
        top.pack(fill="both", expand=True, padx=8, pady=6)
        bar = ttk.Frame(top)
        bar.pack(fill="x", padx=6, pady=4)
        self.v_search = tk.StringVar()
        e = ttk.Entry(bar, textvariable=self.v_search)
        e.pack(side="left", fill="x", expand=True)
        e.bind("<Return>", lambda ev: self.do_search())
        ttk.Button(bar, text="Rechercher", command=self.do_search).pack(side="left", padx=4)
        ttk.Button(bar, text="Ajouter au pack", command=self.add_selected).pack(side="left")
        ttk.Button(bar, text="Page CurseForge", command=self.open_cf_page).pack(side="left", padx=4)
        self.lbl_status = ttk.Label(top, text="", foreground="gray")
        self.lbl_status.pack(anchor="w", padx=8)
        self.tv_res = ttk.Treeview(top, columns=("name", "dl", "desc"), show="headings", height=9, selectmode="extended")
        for c, t, w in (("name", "Mod", 220), ("dl", "Téléchargements", 110), ("desc", "Description", 650)):
            self.tv_res.heading(c, text=t)
            self.tv_res.column(c, width=w, anchor="w")
        self.tv_res.pack(fill="both", expand=True, padx=6, pady=4)
        self.tv_res.bind("<Double-1>", lambda e: self.add_selected())

        bot = ttk.LabelFrame(f, text="Mods du modpack")
        bot.pack(fill="both", expand=True, padx=8, pady=6)
        bar2 = ttk.Frame(bot)
        bar2.pack(fill="x", padx=6, pady=4)
        for t, c in (("Retirer", self.remove_selected), ("Changer de version…", self.change_version),
                     ("Mettre à jour la sélection", lambda: self.update_mods(False)),
                     ("Tout mettre à jour", lambda: self.update_mods(True))):
            ttk.Button(bar2, text=t, command=c).pack(side="left", padx=2)
        self.tv_mods = ttk.Treeview(bot, columns=("name", "file", "role", "date"), show="headings", height=9, selectmode="extended")
        for c, t, w in (("name", "Mod", 220), ("file", "Fichier", 400), ("role", "Type", 100), ("date", "Date", 130)):
            self.tv_mods.heading(c, text=t)
            self.tv_mods.column(c, width=w, anchor="w")
        self.tv_mods.pack(fill="both", expand=True, padx=6, pady=4)

    def refresh_mods(self):
        self.tv_mods.delete(*self.tv_mods.get_children())
        if not self.pack:
            self.lbl_count.configure(text="")
            return
        for m in sorted(self.pack["mods"], key=lambda m: m["name"].lower()):
            self.tv_mods.insert("", "end", iid=str(m["modId"]),
                                values=(m["name"], m["fileName"], "choisi" if m.get("explicit") else "dépendance", m["fileDate"][:10]))
        n = len(self.pack["mods"])
        self.lbl_count.configure(text=f"{n} mod(s) dans ce modpack ({sum(1 for m in self.pack['mods'] if m.get('explicit'))} choisis).")

    def do_search(self):
        if not self.need_pack():
            return
        p, text = self.pack, self.v_search.get().strip()
        self.log(f"Recherche « {text} » ({p['mc_version']} / {p['loader']})…")
        self.lbl_status.configure(text="Recherche en cours…")

        def work():
            res = self.cf.search(text, p["mc_version"], p["loader"])
            self.results = res

            def fill():
                self.tv_res.delete(*self.tv_res.get_children())
                for r in res:
                    mark = "✓ " if find_mod(p, r["id"]) else ""
                    self.tv_res.insert("", "end", iid=str(r["id"]),
                                       values=(mark + r["name"], f"{r['downloadCount']:,}".replace(",", " "), r["summary"][:200]))
                self.lbl_status.configure(text=f"{len(res)} résultat(s)" if res else
                                          "Aucun résultat pour cette version / ce loader.")
            self.ui(fill)
        self.run_bg(work, exclusive=False)

    def open_cf_page(self):
        sel = self.tv_res.selection()
        r = next((r for r in self.results if str(r["id"]) == (sel[0] if sel else "")), None)
        if r and r.get("links", {}).get("websiteUrl"):
            webbrowser.open(r["links"]["websiteUrl"])

    def add_selected(self):
        if not self.need_pack():
            return
        ids = [int(i) for i in self.tv_res.selection()]
        infos = {r["id"]: r for r in self.results}

        def work():
            for i in ids:
                self.engine.add_mod(self.pack, i, infos.get(i), True)
            self.engine.prune(self.pack)
            save_pack(self.pack)
            self.ui(self.do_search)
        self.run_bg(work)

    def remove_selected(self):
        if not self.need_pack():
            return
        ids = [int(i) for i in self.tv_mods.selection()]
        for i in ids:
            users = [m["name"] for m in self.pack["mods"] if i in m["deps"]]
            if users and not messagebox.askyesno("Dépendance", f"Requis par : {', '.join(users)}.\nRetirer quand même ?"):
                return
        for i in ids:
            self.engine.remove_mod(self.pack, i)
        save_pack(self.pack)
        self.refresh_mods()

    def change_version(self):
        sel = self.tv_mods.selection()
        if not self.need_pack() or len(sel) != 1:
            messagebox.showinfo("Modpack Manager", "Sélectionne un seul mod.")
            return
        entry = find_mod(self.pack, int(sel[0]))

        def work():
            files = self.cf.files(entry["modId"], self.pack["mc_version"], self.pack["loader"])
            self.ui(lambda: self.version_dialog(entry, files))
        self.run_bg(work, exclusive=False)

    def version_dialog(self, entry, files):
        win = tk.Toplevel(self)
        win.title(f"Versions de {entry['name']}")
        win.geometry("700x380")
        lb = tk.Listbox(win, exportselection=False)
        lb.pack(fill="both", expand=True, padx=8, pady=8)
        rt = {1: "release", 2: "beta", 3: "alpha"}
        for f in files:
            lb.insert("end", f"{f['fileDate'][:10]}  [{rt.get(f['releaseType'], '?')}]  {f['fileName']}"
                             + ("   ← actuelle" if f["id"] == entry["fileId"] else ""))

        def ok():
            if lb.curselection():
                f = files[lb.curselection()[0]]
                win.destroy()
                self.run_bg(lambda: (self.engine.set_version(self.pack, entry, f), save_pack(self.pack)))
        ttk.Button(win, text="Utiliser cette version", command=ok).pack(pady=6)

    def update_mods(self, everything):
        if not self.need_pack():
            return
        ids = [m["modId"] for m in self.pack["mods"]] if everything else [int(i) for i in self.tv_mods.selection()]

        def work():
            n = 0
            for i in ids:
                m = find_mod(self.pack, i)
                f = self.cf.best_file(i, self.pack["mc_version"], self.pack["loader"])
                if m and f and f["id"] != m["fileId"] and f["fileDate"] > m["fileDate"]:
                    self.log(f"  ↑ {m['name']} : {m['fileName']} → {f['fileName']}")
                    self.engine.set_version(self.pack, m, f)
                    n += 1
            save_pack(self.pack)
            self.log(f"{n} mod(s) mis à jour." if n else "Tout est déjà à jour.")
        self.run_bg(work)

    # ---- onglet Test ------------------------------------------------------ #
    def build_test(self):
        f = self.t_test
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=8, pady=6)
        ttk.Button(bar, text="1. Synchroniser avec Prism", command=lambda: self.run_bg(self.do_sync)).pack(side="left", padx=2)
        ttk.Button(bar, text="2. Lancer un test", command=lambda: self.run_bg(self.do_test)).pack(side="left", padx=2)
        ttk.Button(bar, text="3. Réparation automatique", command=lambda: self.run_bg(self.do_repair)).pack(side="left", padx=2)
        ttk.Button(bar, text="Arrêter", command=self.stop.set).pack(side="left", padx=8)
        bar2 = ttk.Frame(f)
        bar2.pack(fill="x", padx=8)
        self.v_claude, self.v_bisect = tk.BooleanVar(value=self.cfg["use_claude"]), tk.BooleanVar(value=self.cfg["use_bisect"])
        ttk.Checkbutton(bar2, text="Demander à Claude (API) si le crash n'est pas résolu en local",
                        variable=self.v_claude, command=self.save_flags).pack(side="left")
        ttk.Checkbutton(bar2, text="Dichotomie en dernier recours (long)", variable=self.v_bisect,
                        command=self.save_flags).pack(side="left", padx=12)
        self.logbox = ScrolledText(f, state="disabled", wrap="word", font=("Consolas", 10) if IS_WIN else ("Monospace", 10))
        self.logbox.pack(fill="both", expand=True, padx=8, pady=8)

    def save_flags(self):
        self.cfg["use_claude"], self.cfg["use_bisect"] = self.v_claude.get(), self.v_bisect.get()
        save_config(self.cfg)

    def do_sync(self):
        if self.pack:
            self.engine.sync(self.pack)
            self.log("Ouvre Prism : l'instance est dans ta liste.")
        else:
            self.log("Sélectionne un modpack d'abord.")

    def do_test(self):
        if self.pack:
            self.engine.sync(self.pack)
            res = self.engine.test(self.pack)
            if res["status"] != "ok":
                self.log("Diagnostic : " + diagnose(res["text"], self.pack)["summary"])
        else:
            self.log("Sélectionne un modpack d'abord.")

    def do_repair(self):
        if self.pack:
            self.engine.repair(self.pack)
        else:
            self.log("Sélectionne un modpack d'abord.")

    # ---- onglet Paramètres ------------------------------------------------ #
    def build_settings(self):
        f = self.t_set
        self.sv = {k: tk.StringVar(value=str(self.cfg[k])) for k in
                   ("cf_api_key", "anthropic_key", "claude_model", "prism_exe", "prism_instances",
                    "max_attempts", "max_claude_calls", "test_timeout")}
        rows = [("Clé API CurseForge", "cf_api_key", True, "Gratuite : console.curseforge.com"),
                ("Chemin de Prism Launcher", "prism_exe", False, "prismlauncher.exe"),
                ("Dossier des instances Prism", "prism_instances", False, "Prism > Dossiers > Instances"),
                ("Clé API Anthropic (optionnel)", "anthropic_key", True, "console.anthropic.com"),
                ("Modèle Claude", "claude_model", False, "ex. claude-haiku-5-5 (économique)"),
                ("Essais max (réparation)", "max_attempts", False, ""),
                ("Appels Claude max par réparation", "max_claude_calls", False, ""),
                ("Délai max d'un test (s)", "test_timeout", False, "")]
        for i, (lbl, k, secret, hint) in enumerate(rows):
            ttk.Label(f, text=lbl).grid(row=i, column=0, sticky="w", padx=10, pady=6)
            ttk.Entry(f, textvariable=self.sv[k], width=60, show="•" if secret else "").grid(row=i, column=1, sticky="w")
            ttk.Label(f, text=hint, foreground="gray").grid(row=i, column=2, sticky="w", padx=8)
        ttk.Button(f, text="Parcourir…", command=lambda: self.browse("prism_exe", False)).grid(row=1, column=3)
        ttk.Button(f, text="Parcourir…", command=lambda: self.browse("prism_instances", True)).grid(row=2, column=3)
        bf = ttk.Frame(f)
        bf.grid(row=len(rows), column=1, sticky="w", pady=14)
        ttk.Button(bf, text="Enregistrer", command=self.save_settings).pack(side="left")
        ttk.Button(bf, text="Tester la clé CurseForge", command=self.test_cf_key).pack(side="left", padx=8)

    def test_cf_key(self):
        for k, v in self.sv.items():
            val = v.get().strip()
            self.cfg[k] = int(val) if k in ("max_attempts", "max_claude_calls", "test_timeout") and val.isdigit() else val
        save_config(self.cfg)

        def work():
            res = self.cf.search("jei", "1.20.1", "Forge")
            self.ui(lambda: messagebox.showinfo("Modpack Manager", f"Clé CurseForge valide ({len(res)} résultats de test)."))
        self.run_bg(work, exclusive=False)

    def browse(self, key, folder):
        p = filedialog.askdirectory() if folder else filedialog.askopenfilename()
        if p:
            self.sv[key].set(p)

    def save_settings(self):
        for k, v in self.sv.items():
            val = v.get().strip()
            self.cfg[k] = int(val) if k in ("max_attempts", "max_claude_calls", "test_timeout") and val.isdigit() else val
        save_config(self.cfg)
        messagebox.showinfo("Modpack Manager", "Paramètres enregistrés.")


if __name__ == "__main__":
    App().mainloop()
