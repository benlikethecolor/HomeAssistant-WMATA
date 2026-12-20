"""Print the predicted bus arrivals at a stop from WMATA's GTFS-Realtime feed.

python scripts/get_next_buses.py 1001195
"""

import argparse
import importlib.util
import time
from pathlib import Path

from _api import download, show

# bus_feed.py only needs the standard library, so load it without Home Assistant.
_spec = importlib.util.spec_from_file_location(
    "bus_feed",
    Path(__file__).resolve().parents[1] / "custom_components/wmata/bus_feed.py",
)
bus_feed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bus_feed)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("stop", help="seven-digit stop ID from the sign at the stop")
    stop = parser.parse_args().stop
    arrivals = bus_feed.arrivals_by_stop(download("gtfs/bus-gtfsrt-tripupdates.pb"))
    show(bus_feed.predictions(arrivals.get(stop, []), {}, time.time()))


if __name__ == "__main__":
    main()
