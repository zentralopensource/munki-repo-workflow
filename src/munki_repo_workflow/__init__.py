"""Run a Munki repository with the installers in a bucket and the metadata in git."""

import os

__version__ = "0.1.0.dev0"


def autopkg_recipes_dir():
    """The folder to add to AutoPkg's RECIPE_SEARCH_DIRS for our shared processors
    (com.zentral.autopkg.SharedProcessors/…)."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "autopkg_recipes")
