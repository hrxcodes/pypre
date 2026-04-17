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

_VALID_RELEASE = re.compile(r"^[a-zA-Z0-9()._-]+$")


@click.command(name="spread", short_help="Spread releases via cbftp spread jobs.")
@click.option(
    "-r",
    "--releases",
    type=click.Path(exists=False, file_okay=False, path_type=Path),
    multiple=True,
    help="Releases to be spread, relative to the working directory.",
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
    multiple=True,
    help="Site(s) to spread to.",
)
@click.option(
    "--sites-dlonly",
    type=click.Choice(cast("list[str]", config.sites.keys())),
    multiple=True,
    help="Download-only site(s).",
)
@click.option(
    "--sites-all",
    is_flag=True,
    default=False,
    help="Spread to all sites with the section configured in cbftp.",
)
@click.option(
    "-p",
    "--profile",
    type=click.Choice(["RACE", "DISTRIBUTE", "PREPARE"]),
    default=None,
    help="Spread profile.",
)
@click.option(
    "--section",
    type=str,
    default=None,
    help="Override auto-derived cbftp predir section (default: PRE-{GROUP}).",
)
@click.option(
    "--reset",
    is_flag=True,
    default=False,
    help="Reset the spread job if it already exists.",
)
@click.option(
    "-w",
    "--wait",
    is_flag=True,
    default=False,
    help="Poll and display progress until all spread jobs are done.",
)
@click.option(
    "--watch",
    is_flag=True,
    default=False,
    help="Continuously monitor predir for new releases and spread them.",
)
@click.option(
    "--interval",
    type=float,
    default=30.0,
    show_default=True,
    help="Polling interval in seconds for --watch mode.",
)
@click.pass_context
def spread(
    ctx: click.Context,
    releases: tuple[Path, ...],
    glob: tuple[list[Path], ...],
    file: io.TextIOWrapper | None,
    predir_site: tuple[str, ...],
    predir_path: tuple[str, ...],
    site: tuple[str, ...],
    sites_dlonly: tuple[str, ...],
    sites_all: bool,
    profile: str | None,
    section: str | None,
    reset: bool,
    wait: bool,
    watch: bool,
    interval: float,
) -> None:
    if len(predir_site) != len(predir_path):
        raise click.UsageError("--predir-site and --predir-path must be provided in equal numbers.")
    if watch and not predir_site:
        raise click.UsageError("--watch requires --predir-site/--predir-path.")
    if not site and not sites_all:
        raise click.UsageError("At least one of --site or --sites-all must be provided.")
    if site and sites_all:
        raise click.UsageError("--site and --sites-all are mutually exclusive.")

    ctx_obj: CtxObj = ctx.obj
    log = logging.getLogger("pypre.spread")

    site_ids = list(site)
    dlonly_ids = list(sites_dlonly) if sites_dlonly else None

    if watch:
        _watch_mode(
            ctx_obj=ctx_obj,
            log=log,
            predir_site=predir_site,
            predir_path=predir_path,
            site_ids=site_ids,
            dlonly_ids=dlonly_ids,
            sites_all=sites_all,
            profile=profile,
            section=section,
            reset=reset,
            wait=wait,
            interval=interval,
        )
        return

    releases_set = set(itertools.chain(releases, *glob))

    if file is not None:
        for line in file.read().splitlines():
            if line.strip():
                releases_set.add(Path(line))

    for site_key, path in zip(predir_site, predir_path):
        site_cfg = config.sites[site_key]
        entries = ctx_obj.manager.cbftp.list_path(site=site_cfg.id, path=path, type="DIR")
        for entry in entries:
            name = entry["name"]
            if not _VALID_RELEASE.match(name):
                log.debug("Skipping invalid release name: %s", name)
                continue
            releases_set.add(Path(name))

    release_names = [r.name for r in filter(None, releases_set)]

    reverse = ctx_obj.sort_order == "DSC"
    if ctx_obj.psort:
        release_names.sort(reverse=reverse)
    else:
        release_names = natsorted(release_names, reverse=reverse)

    job_names: list[str] = []
    for release_name in release_names:
        log.info("Spreading %s...", release_name)
        job = ctx_obj.manager.spread(
            release_name=release_name,
            sites=site_ids,
            sites_dlonly=dlonly_ids,
            sites_all=sites_all,
            reset=reset,
            profile=profile,
            section=section,
        )
        job_names.append(job["name"])

    if wait and job_names:
        ctx_obj.manager.show_spread_progress(job_names)


def _watch_mode(
    ctx_obj: CtxObj,
    log: logging.Logger,
    predir_site: tuple[str, ...],
    predir_path: tuple[str, ...],
    site_ids: list[str],
    dlonly_ids: list[str] | None,
    sites_all: bool,
    profile: str | None,
    section: str | None,
    reset: bool,
    wait: bool,
    interval: float,
) -> None:
    seen: set[str] = set()
    log.info("Watch mode active. Polling every %.1f seconds. Press Ctrl+C to stop.", interval)
    while True:
        job_names: list[str] = []
        for site_key, path in zip(predir_site, predir_path):
            site_cfg = config.sites[site_key]
            entries = ctx_obj.manager.cbftp.list_path(site=site_cfg.id, path=path, type="DIR")
            for entry in entries:
                name = entry["name"]
                if name in seen or not _VALID_RELEASE.match(name):
                    if name not in seen and not _VALID_RELEASE.match(name):
                        log.debug("Skipping invalid release name: %s", name)
                    continue
                seen.add(name)
                log.info("New release found: %s", name)
                job = ctx_obj.manager.spread(
                    release_name=name,
                    sites=site_ids,
                    sites_dlonly=dlonly_ids,
                    sites_all=sites_all,
                    reset=reset,
                    profile=profile,
                    section=section,
                )
                job_names.append(job["name"])

        if wait and job_names:
            ctx_obj.manager.show_spread_progress(job_names)

        sleep(interval)
