#!/usr/bin/env python3

import sys
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).resolve().parent))

from adrive.cli import main

if __name__ == "__main__":
    main()
