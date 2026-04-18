from __future__ import annotations

import io
import itertools
import logging
import re
from pathlib import Path, PurePosixPath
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
@click.option(
    "--check",
    is_flag=True,
    default=False,
    help="After spreading, verify all files exist on each destination with non-zero size. Requires --predir-site.",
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
    check: bool,
) -> None:
    if len(predir_site) != len(predir_path):
        raise click.UsageError("--predir-site and --predir-path must be provided in equal numbers.")
    if watch and not predir_site:
        raise click.UsageError("--watch requires --predir-site/--predir-path.")
    if not site and not sites_all:
        raise click.UsageError("At least one of --site or --sites-all must be provided.")
    if site and sites_all:
        raise click.UsageError("--site and --sites-all are mutually exclusive.")
    if check and not predir_site:
        raise click.UsageError("--check requires --predir-site/--predir-path.")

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
            check=check,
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
        if check:
            ctx_obj.manager.show_spread_progress([job["name"]])
            _verify_spread(
                ctx_obj.manager, release_name, predir_site, predir_path, site_ids, dlonly_ids, sites_all, log
            )
        else:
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
    check: bool,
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
                if check:
                    ctx_obj.manager.show_spread_progress([job["name"]])
                    _verify_spread(
                        ctx_obj.manager, name, predir_site, predir_path, site_ids, dlonly_ids, sites_all, log,
                        warn_source_incomplete=False,
                    )
                else:
                    job_names.append(job["name"])

        if wait and job_names:
            ctx_obj.manager.show_spread_progress(job_names)

        sleep(interval)


_FIX_PATTERN = re.compile(r"NFOFIX|NFO[\.\-]?FIX|DIR[\.\-]?FIX|DIRFIX", re.IGNORECASE)
_EXACT_SIZE_SUBDIRS = frozenset({"sample", "proof"})


def _is_complete(entries: list[dict], release_name: str) -> bool:
    names = [e["name"] for e in entries]
    if _FIX_PATTERN.search(release_name):
        return any(n.lower().endswith(".nfo") for n in names)
    return (
        any(n.lower().endswith(".sfv") for n in names)
        and not any(n.lower().endswith("-missing") for n in names)
    )


def _list_files_with_subdirs(
    manager: CBFTPManager,
    site_id: str,
    release_path: str | PurePosixPath,
    entries: list[dict],
) -> dict[str, int]:
    """Return {relative_path: size} for all FILEs at top level and Sample/Proof subdirs."""
    files: dict[str, int] = {}
    for entry in entries:
        if entry.get("type") == "FILE":
            files[entry["name"]] = entry.get("size", 0)
    for entry in entries:
        if entry.get("type") == "DIR" and entry["name"].lower() in _EXACT_SIZE_SUBDIRS:
            subdir_name = entry["name"]
            try:
                sub_entries = manager.cbftp.list_path(
                    site=site_id, path=f"{str(release_path).rstrip('/')}/{subdir_name}"
                )
                for f in sub_entries:
                    if f.get("type") == "FILE":
                        files[f"{subdir_name}/{f['name']}"] = f.get("size", 0)
            except Exception:
                pass
    return files


def _verify_spread(
    manager: CBFTPManager,
    release_name: str,
    predir_site: tuple[str, ...],
    predir_path: tuple[str, ...],
    site_ids: list[str],
    dlonly_ids: list[str] | None,
    sites_all: bool,
    log: logging.Logger,
    warn_source_incomplete: bool = True,
) -> None:
    """Verify spread completed successfully: source complete, all files on destinations."""
    # 1. Check source COMPLETE flag and collect source file inventory
    src_files: dict[str, int] = {}
    for site_key, path in zip(predir_site, predir_path):
        site_cfg = config.sites[site_key]
        release_path = f"{path.rstrip('/')}/{release_name}"
        try:
            contents = manager.cbftp.list_path(site=site_cfg.id, path=release_path)
        except Exception as e:
            log.warning("%s: could not list source %s: %s", release_name, site_key, e)
            continue
        if warn_source_incomplete and not _is_complete(contents, release_name):
            log.warning("%s: incomplete on source %s", release_name, site_key)
        if not src_files:
            src_files = _list_files_with_subdirs(manager, site_cfg.id, release_path, contents)

    if not src_files:
        log.warning("%s: could not build source file inventory, skipping destination check.", release_name)
        return

    # 2. Check destinations (skip if --sites-all since site list is unknown)
    if sites_all:
        log.debug("%s: skipping destination file check (--sites-all).", release_name)
        return

    all_dst_keys = list(site_ids) + (list(dlonly_ids) if dlonly_ids else [])
    ok = True
    for dst_key in all_dst_keys:
        dst_site_cfg = config.sites[dst_key]
        try:
            dst_release_dir = manager._get_dst_path(dst_site_cfg, release_name) / release_name
            dst_entries = manager.cbftp.list_path(site=dst_site_cfg.id, path=dst_release_dir)
        except Exception as e:
            log.warning("%s: could not list destination %s: %s", release_name, dst_key, e)
            ok = False
            continue
        dst_files = _list_files_with_subdirs(manager, dst_site_cfg.id, dst_release_dir, dst_entries)

        # Check all source files exist on destination
        for rel_path in src_files:
            if rel_path not in dst_files:
                log.warning("%s: missing file %s on %s", release_name, rel_path, dst_key)
                ok = False

        # Check no 0-byte files on destination
        for rel_path, size in dst_files.items():
            if size == 0:
                log.warning("%s: 0-byte file %s on %s", release_name, rel_path, dst_key)
                ok = False

        # Check Sample/Proof file sizes match source
        for rel_path, dst_size in dst_files.items():
            if "/" in rel_path and rel_path.split("/")[0].lower() in _EXACT_SIZE_SUBDIRS:
                src_size = src_files.get(rel_path)
                if src_size is not None and dst_size != src_size:
                    log.warning(
                        "%s: size mismatch %s on %s (src=%d dst=%d)",
                        release_name, rel_path, dst_key, src_size, dst_size,
                    )
                    ok = False

    if ok:
        log.info("%s: all destination checks passed.", release_name)
