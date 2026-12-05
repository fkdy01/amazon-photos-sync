from datetime import datetime, timezone

from amazon_sync.client import AmazonClient
from amazon_sync.exceptions import AmazonError


def inspect_response(response):

    print("\n--- Reponse HTTP ---")

    print("Date :", datetime.now(timezone.utc).isoformat())
    print("HTTP :", response.status_code)

    headers = response.headers.get_list("set-cookie")

    print("Nombre de Set-Cookie :", len(headers))

    for header in headers:
        name = header.split("=", 1)[0].strip()
        print("Cookie concerne :", name)


def snapshot(client):

    return {
        (c.domain, c.path, c.name): c.value
        for c in client.api.cookies.jar
    }


try:

    with AmazonClient() as client:

        client.api.event_hooks["response"].append(
            inspect_response
        )

        before = snapshot(client)

        print("--- Authentification ---")
        client.authenticate()

        print("\n--- Recherche page 1 ---")
        client.search(offset=0, limit=5)

        print("\n--- Recherche page 2 ---")
        client.search(offset=5, limit=5)

        after = snapshot(client)

        print("\n--- Evolution des cookies ---")

        changes = 0

        for key in sorted(before.keys() | after.keys()):

            domain, path, name = key

            if key not in before:
                status = "AJOUTE"

            elif key not in after:
                status = "SUPPRIME"

            elif before[key] != after[key]:
                status = "MODIFIE"

            else:
                status = "INCHANGE"

            if status != "INCHANGE":
                changes += 1

            print(name, ":", status)

        print("\nNombre de changements :", changes)

        print("\n--- Informations de session ---")

        for c in client.api.cookies.jar:

            expiration = (
                datetime.fromtimestamp(
                    c.expires, timezone.utc
                ).isoformat()
                if c.expires is not None
                else "Non renseignee"
            )

            print(
                c.name,
                "| domaine :", c.domain,
                "| expiration :", expiration
            )

        print("\nBILAN : DIAGNOSTIC TERMINE")

except AmazonError as exc:

    raise SystemExit(
        f"{type(exc).__name__}: {exc}"
    )
