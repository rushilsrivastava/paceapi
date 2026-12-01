"""Rate limiting, caching and traffic management for Starlette and FastAPI."""

from importlib.metadata import version

__all__ = ["__version__"]

__version__: str = version("paceapi")
