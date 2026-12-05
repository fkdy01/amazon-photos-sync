from amazon_sync.client import AmazonClient
from amazon_sync.exceptions import AmazonError

import time

KNOWN_MD5 = "5f8b5d2a916f92041a50e6063b4f2bc6"
UNKNOWN_MD5 = "00000000000000000000000000000000"

KNOWN_ID = "rGVqJAK0Swa3ddubDfiSlA"

filters = [
    "md5:{md5}",
    "contentProperties.md5:{md5}",
    "type:(PHOTOS OR VIDEOS) AND md5:{md5}",
    "type:(PHOTOS OR VIDEOS) AND contentProperties.md5:{md5}",
]

try:
    with AmazonClient(retries=0) as client:

        client.authenticate()
        print("Authentification : OK")

        for template in filters:

            print("\n--- Filtre :", template, "---")

            for label, md5 in [
                ("CONNU", KNOWN_MD5),
                ("INCONNU", UNKNOWN_MD5),
            ]:

                params = client.DEFAULT_PARAMS | {
                    "filters": template.format(md5=md5),
                    "searchContext": "customer",
                    "limit": 5,
                    "offset": 0,
                }

                response = client.api.get(
                    client.BASE_URL + "/search",
                    params=params,
                )

                print(label, "| HTTP :", response.status_code)

                if response.status_code in (401, 403):
                    raise SystemExit(
                        "Session refusee : arret des tests"
                    )

                if response.status_code == 429:
                    raise SystemExit(
                        "Limitation Amazon : arret des tests"
                    )

                if response.status_code == 200:

                    result = response.json()
                    items = result.get("data") or []

                    matches = [
                        item for item in items
                        if (item.get("contentProperties") or {})
                            .get("md5") == md5
                    ]

                    print("Total annonce :", result.get("count"))
                    print("Elements recus :", len(items))
                    print("MD5 conformes :", len(matches))

                    print(
                        "ID temoin trouve :",
                        any(
                            item.get("id") == KNOWN_ID
                            for item in matches
                        )
                    )

                time.sleep(2)

        print("\nBILAN : TESTS TERMINES")

except AmazonError as exc:
    raise SystemExit(
        f"{type(exc).__name__}: {exc}"
    )
