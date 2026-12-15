"""Where the project's files are: $SCANNER_CONFIG_DIR and $SCANNER_DATA_DIR (the containers' mount points),
else the checkout's config/ and logs/trunk-recorder/. Read once, at import.

Standard library only: recorder/render_config.py runs in a stock Python image."""
import os

# The checkout, two directories above the package (src/tacn_scanner/). Only meaningful in a checkout.
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_DIR = os.environ.get("SCANNER_CONFIG_DIR") or os.path.join(ROOT, "config")
DATA_DIR = os.environ.get("SCANNER_DATA_DIR") or os.path.join(ROOT, "logs", "trunk-recorder")
