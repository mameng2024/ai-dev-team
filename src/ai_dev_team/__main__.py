from .obs import setup_logging

setup_logging()

from .cli import app

app()