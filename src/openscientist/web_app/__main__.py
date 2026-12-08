"""``python -m openscientist.web_app``, the command the web container runs."""

import argparse
from pathlib import Path

from openscientist.web_app import main

parser = argparse.ArgumentParser(description="OpenScientist Web Interface")
parser.add_argument("--host", default="0.0.0.0", help="Host to bind to")
parser.add_argument("--port", type=int, default=8080, help="Port to bind to")
parser.add_argument("--jobs-dir", default="jobs", help="Jobs directory")

# Use parse_known_args so reload/watcher-injected flags do not cause
# "unrecognised arguments" crashes in wrapped launch contexts.
args, _ = parser.parse_known_args()

main(host=args.host, port=args.port, jobs_dir=Path(args.jobs_dir))
