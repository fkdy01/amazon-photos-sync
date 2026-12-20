"""Parcours de telechargement reutilisable (extrait L6-06-M01).

Extraction de src/download_photos.py : ce module est importable
sans effet de bord (aucune execution au chargement, aucune lecture
de configuration, aucune entree/sortie au chargement). Les regles
de classement chronologique (D52=A), de nommage, de collisions, de
montage, de fichiers reguliers et de verification d'integrite sont
conservees a l'identique : ni seconde implementation, ni
derogation.

Fonctions :

- check_mount : montage attendu et repertoire photographique valide ;
- check_photo_name : nom de fichier simple et sans caracteres
  interdits ;
- load_md5_cache : cache MD5 de data/local.db en lecture seule ;
- scan_photos : inventaire physique strict du perimetre photographique
  (liens symboliques et fichiers non réguliers refuses, empreintes
  physiques verifiees) ;
- publish_photo : publication atomique sans ecrasement dans le mois
  chronologique, avec verification finale ;
- check_remote_item : coherence des metadonnées distantes attendues ;
- parse_date / classify : classement chronologique D52 dans l'ordre
  EXIF DateTimeOriginal, date de capture Amazon, nom de fichier,
  horodatage 13 chiffres dans le nom, puis date inconnue.
"""

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess

from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from collections import Counter

from amazon_sync.client import AmazonClient
from amazon_sync.inventory_qualification import require
from amazon_sync.local_inventory import fingerprint as file_fp


def check_mount(mount, photos):
    require(mount.is_mount(), "Seagate absent")
    require(
        photos.is_dir() and not photos.is_symlink(),
        "Photos totales absent or invalid",
    )


def check_photo_name(name):
    require(
        Path(name).name == name
        and not re.search(r'[<>:"/\\|?*\x00]', name),
        "Invalid filename",
    )


def load_md5_cache(data):
    """Cache MD5 du inventaire local publie, en lecture seule."""
    with closing(sqlite3.connect(
        (Path(data) / "local.db").as_uri() + "?mode=ro",
        uri=True,
    )) as db:
        return {
            row[0]: (tuple(row[1:6]), row[6])
            for row in db.execute("""
                SELECT path, size, mtime_ns, ctime_ns,
                       device, inode, md5
                FROM assets
                WHERE kind='PHOTO'
            """)
        }


def scan_photos(mount, photos, extensions, cache):
    """Inventaire physique strict du perimetre photographique.

    Retourne (contenus, chemins, stats) ou contenus est l'ensemble
    des identites (md5, taille) physiquement presentes. Les
    empreintes physiques invalides sont hashees, jamais supposees.
    """
    contents = set()
    paths = set()
    stats = Counter()

    def onerror(exc):
        raise exc

    for directory, dirs, files in os.walk(photos, onerror=onerror):

        for d in dirs:
            require(
                not (Path(directory) / d).is_symlink(),
                "Directory symlink refused",
            )

        for name in files:

            path = Path(directory) / name

            if path.suffix.lower() not in extensions:
                continue

            info = path.lstat()

            require(
                stat.S_ISREG(info.st_mode),
                "Non regular photo",
            )

            current = file_fp(info)
            cached = cache.get(str(path))

            if cached and cached[0] == current:
                md5 = cached[1]
                stats["cached"] += 1
            else:
                with path.open("rb") as f:
                    md5 = hashlib.file_digest(f, "md5").hexdigest()

                require(
                    file_fp(path.stat()) == current,
                    "Local photo changed during scan",
                )

                stats["hashed"] += 1

            contents.add((md5.lower(), info.st_size))
            paths.add(str(path))

    return contents, paths, stats


def parse_date(value):

    match = re.match(
        r"(\d{4})[-:](\d{2})[-:](\d{2})",
        value or "",
    )

    if match:
        try:
            d = date(*map(int, match.groups()))
            if 1900 <= d.year and d <= date.today():
                return d
        except ValueError:
            pass

    return None


def classify(path, captured):

    result = subprocess.run(
        [
            "exiftool", "-j",
            "-DateTimeOriginal",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    metadata = json.loads(result.stdout)[0]

    d = parse_date(metadata.get("DateTimeOriginal"))

    if d:
        return d.strftime("%Y-%m"), "EXIF"

    d = parse_date(captured)

    if d:
        return d.strftime("%Y-%m"), "AMAZON"

    match = re.search(
        r"(?<!\d)(19\d{2}|20\d{2})[-_]?(\d{2})[-_]?(\d{2})",
        path.name,
    )

    if match:
        d = parse_date("-".join(match.groups()))

        if d:
            return d.strftime("%Y-%m"), "FILENAME"

    if re.fullmatch(r"\d{13}", path.stem):

        d = datetime.fromtimestamp(
            int(path.stem) / 1000,
            tz=timezone.utc,
        ).date()

        if 2000 <= d.year and d <= date.today():
            return d.strftime("%Y-%m"), "TIMESTAMP"

    return "Date inconnue", "UNKNOWN"


def publish_photo(source, month, size, md5, photos, mount):
    """Publication atomique sans ecrasement.

    Retourne (destination, statut) ou statut vaut "already_present"
    (contenu deja present et verifie) ou "downloaded".
    """
    check_mount(mount, photos)

    folder = photos / month

    require(
        not folder.is_symlink(),
        "Invalid destination directory",
    )

    folder.mkdir(exist_ok=True)

    destination = folder / source.name
    n = 0

    while destination.exists() or destination.is_symlink():

        if not destination.is_symlink() and \
                AmazonClient.verify_file(destination, size, md5):
            return destination, "already_present"

        n += 1

        destination = folder / (
            f"{source.stem}_{n:02d}{source.suffix}"
        )

    # Publication sans ecrasement, sur le meme disque.
    os.link(source, destination)

    require(
        AmazonClient.verify_file(destination, size, md5),
        "Final integrity failure",
    )

    return destination, "downloaded"


def check_remote_item(item, amazon_id, owner_id, name, size, md5):
    """Coherence des metadonnées distantes attendues par le plan."""
    properties = item.get("contentProperties") or {}
    return bool(
        item.get("id") == amazon_id
        and item.get("ownerId") == owner_id
        and item.get("name") == name
        and properties.get("size") == size
        and properties.get("md5", "").lower() == md5
    )
