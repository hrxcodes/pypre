from __future__ import annotations

import io
import itertools
import logging
import re
from pathlib import Path
from time import sleep
from typing import cast

import click
from natsort import natsorted

from pypre.config import config
from pypre.manager import CBFTPManager
from pypre.utils.click import CtxObj, GlobPaths


@click.command(name="pre", short_help="Pre releases to site(s).")
@click.option(
    "-r",
    "--releases",
    type=click.Path(exists=False, file_okay=False, path_type=Path),
    multiple=True,
    help="Releases to be transferred, relative to the working directory.",
)
@click.option(
    "-g",
    "--glob",
    type=GlobPaths(at_least_one=False, readable_only=False, files_okay=False),
    multiple=True,
    help="Process releases matching the provided pattern(s).",
)
@click.option("--file", type=click.File(), help="Process releases from a file list.")
@click.option(
    "--predir-site",
    type=click.Choice(cast("list[str]", config.sites.keys())),
    multiple=True,
    help="Site key to list releases from (paired with --predir-path).",
)
@click.option(
    "--predir-path",
    type=str,
    multiple=True,
    help="Remote path to list releases from (paired with --predir-site).",
)
@click.option(
    "-s",
    "--site",
    type=click.Choice(cast("list[str]", config.sites.keys())),
    required=True,
    multiple=True,
    help="Site(s) to pre.",
)
@click.option(
    "-c",
    "--cooldown",
    type=click.FloatRange(min=1.0),
    default=5.0,
    show_default=True,
    help="Cooldown between each pre.",
)
@click.option(
    "--check",
    is_flag=True,
    default=False,
    help="Skip releases that are not complete on the predir source site (requires --predir-site). Not reliable for .zip releases.",
)
@click.pass_context
def pre(
    ctx: click.Context,
    releases: tuple[Path, ...],
    glob: tuple[list[Path], ...],
    file: io.TextIOWrapper | None,
    predir_site: tuple[str, ...],
    predir_path: tuple[str, ...],
    site: tuple[str, ...],
    cooldown: float,
    check: bool,
) -> None:
    if len(predir_site) != len(predir_path):
        raise click.UsageError("--predir-site and --predir-path must be provided in equal numbers.")
    if check and not predir_site:
        raise click.UsageError("--check requires --predir-site/--predir-path.")

    sites = set(site)

    ctx_obj: CtxObj = ctx.obj

    releases_set = set(itertools.chain(releases, *glob))

    if file is not None:
        file_list = file.read().splitlines()
        for rel in file_list:
            if rel.strip():
                releases_set.add(Path(rel))

    log = logging.getLogger("pypre.pre")
    for site_key, path in zip(predir_site, predir_path):
        site_cfg = config.sites[site_key]
        entries = ctx_obj.manager.cbftp.list_path(site=site_cfg.id, path=path, type="DIR")
        remote_names = [entry["name"] for entry in entries]
        log.debug("Found %d releases in %s:%s", len(remote_names), site_key, path)
        for name in remote_names:
            if check:
                release_path = f"{path.rstrip('/')}/{name}"
                contents = ctx_obj.manager.cbftp.list_path(site=site_cfg.id, path=release_path)
                if not _is_complete(contents, name):
                    log.warning("%s is incomplete on %s, skipping.", name, site_key)
                    continue
            releases_set.add(Path(name))

    release_names = [release.name for release in filter(None, releases_set)]

    reverse = ctx_obj.sort_order == "DSC"
    if ctx_obj.psort:
        release_names.sort(reverse=reverse)
    else:
        release_names = natsorted(release_names, reverse=reverse)

    pre_releases(ctx_obj.manager, release_names, sites, cooldown)


_FIX_PATTERN = re.compile(r"NFOFIX|NFO[\.\-]?FIX|DIR[\.\-]?FIX|DIRFIX", re.IGNORECASE)


def _is_complete(entries: list[dict], release_name: str) -> bool:
    names = [e["name"] for e in entries]
    if _FIX_PATTERN.search(release_name):
        return any(n.lower().endswith(".nfo") for n in names)
    return (
        any(n.lower().endswith(".sfv") for n in names)
        and not any(n.lower().endswith("-missing") for n in names)
    )


def pre_releases(manager: CBFTPManager, releases: list[str], sites_keys: set[str], cooldown: float) -> None:
    log = logging.getLogger("pypre.pre")

    sites = [config.sites[site] for site in sites_keys]

    for release_name in releases:
        log.info("Preing %s...", release_name)
        manager.pre(release_name, sites)
        if release_name != releases[-1]:
            sleep(cooldown)
