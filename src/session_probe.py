from datetime import datetime, timezone
from amazon_sync.client import AmazonClient
from amazon_sync.exceptions import (
    AmazonError,
    AuthenticationError,
)

stamp = datetime.now(timezone.utc).isoformat()

try:
    with AmazonClient(retries=0) as client:
        client.authenticate()
        print(f"{stamp} | SESSION_OK")

except AuthenticationError:
    print(f"{stamp} | SESSION_REFUSED")
    raise SystemExit(2)

except AmazonError as exc:
    print(f"{stamp} | ERROR | {type(exc).__name__}")
    raise SystemExit(1)
