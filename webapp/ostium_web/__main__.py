"""Allows ``python -m ostium_web`` to start the control plane (delegates to ``main.run``)."""

from .main import run

if __name__ == "__main__":
    run()
