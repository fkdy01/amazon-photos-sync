import logging
from pathlib import Path

from amazon_sync.client import AmazonClient
from amazon_sync.exceptions import AmazonError


logging.basicConfig(
    level=logging.WARNING,
    format="%(levelname)s %(message)s",
)

ROOT = Path(__file__).resolve().parents[1]

TEST_ID = "rGVqJAK0Swa3ddubDfiSlA"

ORIGINAL = (
    ROOT / "data/upload-test"
    / "AMAZON_SYNC_TEST_20261205_203826.jpg"
)

DESTINATION = (
    ROOT / "data/client-test/roundtrip.jpg"
)


def main():

    with AmazonClient() as client:

        print("\n--- TEST 1 : Authentification ---")

        client.authenticate()
        print("Authentification : OK")

        print("\n--- TEST 2 : Inventaire ---")

        result = client.search(
            offset=0,
            limit=5,
        )

        print("Total Amazon :", result["count"])
        print("Elements :", len(result["data"]))

        assert len(result["data"]) == 5

        print("Inventaire : OK")

        print("\n--- TEST 3 : Metadonnees ---")

        item = client.get_node(TEST_ID)

        cp = item["contentProperties"]

        print("Nom :", item["name"])
        print("MD5 :", cp["md5"])
        print("Taille :", cp["size"])

        print("\n--- TEST 4 : Download ---")

        result = client.download(
            TEST_ID,
            DESTINATION,
            metadata=item,
        )

        print(result)

        assert (
            ORIGINAL.read_bytes()
            == DESTINATION.read_bytes()
        )

        print("Egalite binaire : OK")

        print("\n--- TEST 5 : Idempotence ---")

        result = client.download(
            TEST_ID,
            DESTINATION,
            metadata=item,
        )

        print(result)

        assert (
            result["status"]
            == "already_present"
        )

        print("Idempotence : OK")

        print("\n--- TEST 6 : Upload dry-run ---")

        result = client.upload(ORIGINAL)

        print(result)

        assert result["status"] == "dry_run"

        print("\nBILAN : 6/6 TESTS VALIDES")


if __name__ == "__main__":

    try:
        main()

    except AmazonError as exc:

        raise SystemExit(
            f"{type(exc).__name__}: {exc}"
        )
