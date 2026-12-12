import logging
import time

from paysplit_api.database import SessionLocal
from paysplit_api.transfers.providers.paystack import get_transfer_provider
from paysplit_api.transfers.service import process_next_transfer

logger = logging.getLogger(__name__)
IDLE_POLL_SECONDS = 2


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    provider = get_transfer_provider()
    logger.info("Starting PaySplit beneficiary transfer worker")
    while True:
        if not process_next_transfer(SessionLocal, provider):
            time.sleep(IDLE_POLL_SECONDS)


if __name__ == "__main__":
    main()
