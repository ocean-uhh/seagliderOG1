"""The ``process`` verb: convert basestation missions to OG1 files.

Resolves the raw-data directory (a mission directory, or a root of ``SN/DATE`` missions selected
with ``--all``/``--mission``), converts each with the mission config's contributors,
institutions, platform and global attributes, and writes ``<output_dir>/<id>.nc`` (plus ``<id>_conversion.html`` with ``--report``).
Each mission is attempted independently; one failure does not stop the run.
"""

import argparse
import fnmatch
import pathlib
import sys

from seagliderOG1 import mission as missionlib
from seagliderOG1.cli import _mission


def build_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Attach the ``process`` subparser.

    Parameters
    ----------
    subparsers : argparse._SubParsersAction
        The subparser registry from the top-level parser.

    Returns
    -------
    argparse.ArgumentParser
        The ``process`` subparser.

    """
    parser = subparsers.add_parser(
        "process", help="convert basestation missions to OG1 files"
    )
    parser.add_argument("config", help="path to mission.yaml")
    parser.add_argument(
        "--raw-dir",
        metavar="DIR_OR_ROOT",
        help="override the config raw_dir (a mission dir or a root of SN/DATE dirs)",
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--all", action="store_true", help="convert every SN/DATE mission under a root"
    )
    selection.add_argument(
        "--mission",
        metavar="GLOB",
        help="select missions by SN/DATE glob, e.g. 103/*",
    )
    parser.add_argument(
        "-o", "--output-dir", metavar="DIR", help="override the config output_dir"
    )
    parser.add_argument(
        "--mode", choices=("realtime", "delayed"), help="override the config data mode"
    )
    parser.add_argument(
        "--dives",
        nargs=2,
        type=int,
        metavar=("FIRST", "LAST"),
        help="dive range to convert (overrides the config dives)",
    )
    parser.add_argument(
        "--repair",
        action="store_true",
        help="repair basestation time metadata before loading (writes the raw_dir tree)",
    )
    existing = parser.add_mutually_exclusive_group()
    existing.add_argument(
        "--force", action="store_true", help="overwrite an existing output file"
    )
    existing.add_argument(
        "--skip-existing",
        action="store_true",
        help="skip a mission whose output file already exists",
    )
    parser.add_argument(
        "--files",
        choices=("both", "og1", "full"),
        default="both",
        help=(
            "which files to write: the OG1 file <id>.nc and the full file "
            "<id>_full.nc (default both), or one of them"
        ),
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help=(
            "also write the HTML pages <id>_full_conversion.html, "
            "<id>_full_variables.html, <id>_full_processing.html and "
            "<id>_full_phase.html beside each file (needs the full file)"
        ),
    )
    parser.add_argument(
        "--report-dir",
        metavar="ROOT",
        help="write the pages into ROOT/<id>/ instead (implies --report)",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="print what would be written; write nothing",
    )
    parser.set_defaults(func=run)
    return parser


def _select_missions(
    missions: list, root: pathlib.Path, args: argparse.Namespace
) -> tuple[list, str | None]:
    """Select missions for a single dir or a root, returning (selected, error).

    Parameters
    ----------
    missions : list
        All missions discovered under ``root``.
    root : pathlib.Path
        The resolved source directory.
    args : argparse.Namespace
        Parsed arguments (``all``, ``mission``).

    Returns
    -------
    tuple of (list, str or None)
        The selected missions and an error message (or None).

    """
    from seagliderOG1 import readers

    if not readers.is_root(missions):
        if args.all or args.mission:
            return [], (
                "--all/--mission apply to a root of SN/DATE missions, not a single "
                "mission directory"
            )
        return missions, None
    glob = "*/*" if args.all else args.mission
    if not glob:
        return [], "source is a root of missions; select with --all or --mission GLOB"
    selected = [
        mission
        for mission in missions
        if fnmatch.fnmatch(str(pathlib.Path(mission.path).relative_to(root)), glob)
    ]
    if not selected:
        return [], f"--mission {glob!r} matched no missions under {root}"
    return selected, None


def _print_presence(
    out_path: pathlib.Path, report: bool, report_dir: str | None = None
) -> None:
    """Print one line when the mission's input dives disagree on their variables.

    Parameters
    ----------
    out_path : pathlib.Path
        The OG1 file just written; its sidecar holds the per-dive presence.
    report : bool
        Whether the report pages were written: point at the Basestation page, else at
        ``report``.
    report_dir : str or None, optional
        The ``--report-dir`` root the pages were written under, if any.

    """
    from seagliderOG1 import writers
    from seagliderOG1.cli import report as report_cmd
    from seagliderOG1.reports import _record

    record = _record.conversion_sidecar(out_path)
    if not record or "presence" not in record:
        return
    summary = _record.presence_summary(record["presence"])
    if summary is None:
        return
    # The Basestation page draws the patterns: point at it, or at the command that writes it.
    if report:
        page = report_cmd.page_target(out_path, report_dir=report_dir)
        where = f"see {page.with_name(writers.page_path(out_path, 'basestation').name)}"
    else:
        where = f"see the Basestation page (seagliderOG1 report {out_path})"
    print(f"  {out_path.stem}: {summary} — {where}")


def run(args: argparse.Namespace) -> int:
    """Convert the selected missions and report a per-mission summary.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed arguments.

    Returns
    -------
    int
        0 when all selected missions convert, 1 on any failure, a resolution error,
        or a missing config file. Exit 2 is reserved for argparse-level usage errors
        (see the CLI family convention).

    """
    from seagliderOG1 import _convert, readers, writers

    config_path = pathlib.Path(args.config)
    if not config_path.is_file():
        print(f"error: config not found: {config_path}", file=sys.stderr)
        return 1

    # Validate the effective raw_dir (the --raw-dir override, if any), not the stale
    # config value, so an override can rescue a config whose own raw_dir is missing.
    issues = missionlib.check(config_path, raw_dir_override=args.raw_dir)
    if _mission.report_issues(issues):
        print("configuration invalid; not converting.", file=sys.stderr)
        return 1

    config = missionlib._load_raw(config_path)
    base = config_path.parent
    raw_dir = args.raw_dir if args.raw_dir else config.get("raw_dir")
    source_path = (base / str(raw_dir)).resolve()
    output_dir = (
        pathlib.Path(args.output_dir)
        if args.output_dir
        else (base / str(config.get("output_dir", "."))).resolve()
    )
    mode = args.mode or config.get("mode") or "realtime"
    config_dives = config.get("dives")
    dives = tuple(args.dives) if args.dives else config_dives
    first, last = (dives[0], dives[1]) if dives else (None, None)
    repair = bool(args.repair or config.get("repair", False))
    keep_variables = config.get("keep_variables")
    drop_variables = config.get("drop_variables")
    report = bool(args.report or args.report_dir or config.get("report", False))
    if report and args.files == "og1":
        print(
            "error: the report pages read the full file; use --files both with --report",
            file=sys.stderr,
        )
        return 1

    try:
        missions = readers.discover_missions(str(source_path))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not missions:
        print(
            f"error: no basestation missions found under {source_path}", file=sys.stderr
        )
        return 1

    selected, error = _select_missions(missions, source_path, args)
    if error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    # Plan: resolve mission -> dive range -> output target, purely. -n stops here.
    if args.dry_run:
        for mission in selected:
            lo = (
                first
                if first is not None
                else (min(mission.dives) if mission.dives else "?")
            )
            hi = (
                last
                if last is not None
                else (max(mission.dives) if mission.dives else "?")
            )
            page_dir = f"{args.report_dir}/<id>" if args.report_dir else output_dir
            page = f" + {page_dir}/<id>_full_conversion.html" if report else ""
            file_names = {"both": "<id>.nc, <id>_full.nc", "og1": "<id>.nc"}
            written = file_names.get(args.files, "<id>_full.nc")
            print(f"{mission.path} dives [{lo}, {hi}] -> {output_dir}/{written}{page}")
        print(f"{len(selected)} would convert, 0 skipped, 0 failed")
        return 0

    # Act: the exists/--force/--skip-existing checks belong here, not in the plan.
    converted = skipped = failed = 0
    for mission in selected:
        try:
            out_path = _convert._convert_mission(
                mission.path,
                output_dir,
                dives=dives,
                contributors=config.get("contributors"),
                institutions=config.get("institutions"),
                platform=config.get("platform"),
                deployment=missionlib._merge_sections(config),
                deployment_information=config.get("deployment_information"),
                global_attributes=config.get("global_attributes"),
                sensors=config.get("sensors"),
                unit_corrections=config.get("unit_corrections"),
                mode=mode,
                keep_variables=keep_variables,
                drop_variables=drop_variables,
                repair=repair,
                overwrite=args.force,
                report=report,
                report_dir=args.report_dir,
                files=args.files,
            )
        except FileExistsError as exc:
            if args.skip_existing:
                print(f"skip (exists): {exc.filename}")
                skipped += 1
                continue
            print(
                f"error: {exc.filename} exists; use --force or --skip-existing",
                file=sys.stderr,
            )
            failed += 1
            continue
        # One mission's failure is reported and the run continues to the next.
        except Exception as exc:  # noqa: BLE001
            print(
                f"FAILED {mission.path}: {type(exc).__name__}: {exc}", file=sys.stderr
            )
            failed += 1
            continue
        print(f"wrote {out_path}")
        # The record (and the pages) belong to the full file, when one is written.
        record_path = writers.full_path(out_path) if args.files == "both" else out_path
        if record_path != out_path:
            print(f"wrote {record_path}")
        _print_presence(record_path, report, args.report_dir)
        converted += 1

    print(f"{converted} converted, {skipped} skipped, {failed} failed")
    return 1 if failed else 0
