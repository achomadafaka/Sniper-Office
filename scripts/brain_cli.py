#!/usr/bin/env python3
"""The Office's project brain CLI: runs project-brain (~/Desktop/project-brain, or $BRAIN_PACKAGE) against this repo's .brain/.
Usage: python3 scripts/brain_cli.py boot alpha | ask ... | write --role alpha ... (see --help)."""
import os, subprocess, sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
package = os.environ.get('BRAIN_PACKAGE', str(Path.home() / 'Desktop' / 'project-brain'))
env = dict(os.environ, PYTHONPATH=package)
sys.exit(subprocess.call([sys.executable, '-m', 'brain', *sys.argv[1:]], cwd=root, env=env))
