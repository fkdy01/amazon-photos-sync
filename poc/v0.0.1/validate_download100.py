import hashlib
import json
import sqlite3
from pathlib import Path
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data/amazon.db"
OUT = ROOT / "data/samples100"

COOKIE_FILE = (
    Path.home()
    / ".config/amazon-photos-sync/cookies.json"
)

BASE = "https://www.amazon.fr/drive/v1"

OUT.mkdir(mode=0o700, exist_ok=True)

cookies = json.loads(COOKIE_FILE.read_text())

jar = httpx.Cookies()

for name in ["session-id", "ubid-acbfr", "at-acbfr"]:
    jar.set(
        name,
        cookies[name],
        domain="www.amazon.fr",
        path="/"
    )

headers = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0 Safari/537.36",
    "x-amzn-sessionid": cookies["session-id"],
    "Accept": "application/json"
}

with sqlite3.connect(
    f"file:{DB}?mode=ro", uri=True
) as db:

    samples = db.execute("""
        SELECT amazon_id, filename, md5,
               size, mime_type, raw_json
        FROM assets
        WHERE size > 0
          AND size <= 100000000
        ORDER BY amazon_id
    """).fetchall()

    import random
    samples = random.Random(42).sample(
        samples, min(100, len(samples))
    )

    print(
        "Volume attendu :",
        round(sum(row[3] for row in samples)/1e6, 2),
        "Mo"
    )


print("Fichiers témoins :", len(samples))

def require_https(request):
    if request.url.scheme != "https":
        raise ValueError("Redirection non HTTPS")


success = 0

with httpx.Client(
    cookies=jar,
    headers=headers,
    timeout=120,
    follow_redirects=False,
    trust_env=False
) as client, httpx.Client(
    timeout=120,
    follow_redirects=True,
    max_redirects=5,
    event_hooks={"request": [require_https]},
    trust_env=False
) as download_client:

    import time

    for index, (aid, name, md5, size, mime, raw) in enumerate(samples, 1):
        time.sleep(1)
        print(f"\nProgression : {index}/{len(samples)}")

        owner = json.loads(raw)["ownerId"]
        safe_id = quote(aid, safe="")
        suffix = Path(name or "").suffix

        dest = OUT / (safe_id + suffix)
        part = OUT / (safe_id + ".part")

        if dest.is_file() and dest.stat().st_size == size:
            with dest.open("rb") as f:
                existing_md5 = hashlib.file_digest(f, "md5").hexdigest()

            if existing_md5.lower() == md5.lower():
                print("Déjà présent et validé :", name)
                success += 1
                continue

        url = f"{BASE}/nodes/{safe_id}/contentRedirection"

        print(f"\n--- {mime} ---")
        print("Fichier :", name)
        print("Taille attendue :", size)

        try:
            response = client.get(
                url,
                params={
                    "querySuffix": "?download=true",
                    "ownerId": owner
                }
            )

            if response.status_code in (401, 403):
                print("Authentification refusée.")
                break

            if not response.is_redirect:
                print("HTTP inattendu :", response.status_code)
                continue

            target = response.headers["location"]
            parsed = httpx.URL(target)

            if parsed.scheme != "https":
                raise ValueError("Redirection non HTTPS")

            # Le second client ne transmet pas les
            # cookies Amazon au serveur de téléchargement.
            h = hashlib.md5()
            received = 0

            with download_client.stream("GET", target) as r:
                r.raise_for_status()

                with part.open("wb") as f:
                    for chunk in r.iter_bytes():
                        f.write(chunk)
                        h.update(chunk)
                        received += len(chunk)

            actual = h.hexdigest()
            size_ok = received == size
            md5_ok = actual.lower() == md5.lower()

            print("Taille reçue :", received)
            print("MD5 Amazon   :", md5)
            print("MD5 local    :", actual)
            print("Taille :", "OK" if size_ok else "KO")
            print("MD5    :", "OK" if md5_ok else "KO")

            if size_ok and md5_ok:
                part.replace(dest)
                success += 1
            else:
                print("Fichier non validé")

        except httpx.HTTPStatusError as exc:
            print("Erreur HTTP :", exc.response.status_code)
            print("Serveur :", exc.request.url.host)
            print("Amazon ID :", aid)

        except Exception as exc:
            print("Erreur :", type(exc).__name__)

        finally:
            part.unlink(missing_ok=True)

print(f"\nBILAN : {success}/{len(samples)} fichiers validés")
