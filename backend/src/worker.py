import logging
import sys
import time

from psycopg import OperationalError
from redis import RedisError

from src.db import connect, migrate
from src.queueing import HEARTBEAT_KEY, WAKE_KEY, client
from src.services.candidates import calculate_one
from src.services.trials import calculate_one_trial

log = logging.getLogger("lexicon.worker")


def run():
    migrate()
    while True:
        try:
            with connect() as db:
                processed_scan = calculate_one(db)
                processed_trial = calculate_one_trial(db)
                processed = processed_scan or processed_trial
            client.set(HEARTBEAT_KEY, "ready", ex=12)
            if not processed:
                client.blpop(WAKE_KEY, timeout=2)
        except (RedisError, OperationalError):
            log.warning("后台连线暂时中断", exc_info=True)
            time.sleep(2)


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(0 if client.get(HEARTBEAT_KEY) == b"ready" else 1)
    logging.basicConfig(level=logging.INFO)
    run()
