import hashlib
import json
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://www.amazon.fr/drive/v1"

AID = "rGVqJAK0Swa3ddubDfiSlA"

original = (
    ROOT / "data/upload-test"
    / "AMAZON_SYNC_TEST_20261205_203826.jpg"
)

destination = original.with_suffix(".returned.jpg")

cookies = json.loads(
    (Path.home()
     / ".config/amazon-photos-sync/cookies.json"
    ).read_text()
)

jar = httpx.Cookies()

for key in ["session-id", "ubid-acbfr", "at-acbfr"]:
    jar.set(
        key, cookies[key],
        domain="www.amazon.fr",
        path="/"
    )

headers = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "x-amzn-sessionid": cookies["session-id"],
    "Accept": "application/json"
}

params = {
    "asset": "ALL",
    "tempLink": "false",
    "resourceVersion": "V2",
    "ContentType": "JSON"
}


def require_https(request):
    if request.url.scheme != "https":
        raise ValueError("HTTPS obligatoire")


with httpx.Client(
    cookies=jar,
    headers=headers,
    timeout=60,
    follow_redirects=False,
    trust_env=False
) as client:

    r = client.get(
        f"{BASE}/nodes/{AID}",
        params=params
    )

    r.raise_for_status()

    item = r.json()

    print("Metadonnees Amazon : OK")

    r = client.get(
        f"{BASE}/nodes/{AID}/contentRedirection",
        params={
            "querySuffix": "?download=true",
            "ownerId": item["ownerId"]
        }
    )

    if not r.is_redirect:
        raise RuntimeError(
            f"HTTP inattendu : {r.status_code}"
        )

    target = r.headers["location"]


with httpx.Client(
    timeout=120,
    follow_redirects=True,
    max_redirects=5,
    event_hooks={"request": [require_https]},
    trust_env=False
) as downloader:

    r = downloader.get(target)
    r.raise_for_status()

    returned = r.content

original_bytes = original.read_bytes()

md5_original = hashlib.md5(original_bytes).hexdigest()
md5_returned = hashlib.md5(returned).hexdigest()

identical = original_bytes == returned

print("Taille originale :", len(original_bytes))
print("Taille retour    :", len(returned))
print("MD5 original     :", md5_original)
print("MD5 retour       :", md5_returned)
print("Egalite binaire  :", identical)

if identical:
    destination.write_bytes(returned)
    print("BILAN : ROUNDTRIP VALIDE")
else:
    raise SystemExit("BILAN : ECHEC INTEGRITE")
