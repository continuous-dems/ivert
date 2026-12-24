"""Command-line interface for IVERT."""

import ast
import configparser
import contextlib
import datetime
import glob
import inspect
import logging
import os
import shlex
import shutil
import sys
import typing
import warnings
from pathlib import Path

# Set NUMEXPR_MAX_THREADS before any import loads NumExpr, to suppress the
# "safe limit" warning on machines with many cores.
if "NUMEXPR_MAX_THREADS" not in os.environ:
    from ivert.utils.parallel_funcs import physical_cpu_count as _physical_cpu_count

    os.environ["NUMEXPR_MAX_THREADS"] = str(_physical_cpu_count())

import click
from click.core import ParameterSource

from ivert import __version__ as ivert_version
from ivert import vdatum_lookup
from ivert.photon_classes import BUILDINGS, photon_classes
from ivert.utils import logging_config
from ivert.utils.bbox import BBox
from ivert.utils.configfile import Config, parse_option_descriptions
from ivert.utils.paths import absolute_path, make_output_folder
from ivert.utils.sizeof_format import sizeof_fmt

if typing.TYPE_CHECKING:
    import geopandas
    import pandas as pd
    import pyproj
    from shapely.geometry.base import BaseGeometry

    from ivert.bathy_filters import BathyFilterSettings
    from ivert.database_archive import RestoreResult
    from ivert.icesat2_database_v2 import DownloadSummary, IS2Database

# The heavier modules (IVERT's own and libraries such as pandas, geopandas and
# globato) are imported inside the commands that use them, so that `ivert --help`
# and the quick commands start in a fraction of a second. Those imports are marked
# "noqa: PLC0415".

logger = logging.getLogger(__name__)


class _FilePath(click.Path):
    """click.Path for a single file that also rejects a blank value.

    click.Path turns "" into Path("."), which its dir_okay=False check doesn't catch.
    """

    def __init__(self) -> None:
        super().__init__(dir_okay=False, path_type=Path)

    def convert(
        self,
        value: str | os.PathLike[str],
        param: click.Parameter | None,
        ctx: click.Context | None,
    ) -> str | bytes | os.PathLike[str]:
        if not os.fspath(value).strip():
            self.fail("A file path is required.", param, ctx)
        return super().convert(value, param, ctx)


@click.group()
@click.version_option(version=ivert_version, prog_name="ivert")
@click.option(
    "--config",
    "user_config",
    type=_FilePath(),
    default=None,
    metavar="PATH",
    help=(
        "Path to a user config file, overriding the default "
        "(~/.ivert/user_config.ini) and the IVERT_USER_CONFIG "
        "environment variable."
    ),
)
@click.option(
    "-v",
    "--verbosity",
    default=None,
    metavar="LEVEL",
    help=(
        "Logging verbosity: debug, info, warning, or error (case-insensitive). "
        "Overrides the 'verbosity' setting in ivert_defaults.ini for this run. "
        "Change the persistent default with 'ivert options verbosity=<level>'."
    ),
)
def ivert_cli(user_config: Path | None, verbosity: str | None) -> None:
    """IVERT: ICESat-2 Validation of Elevations Reporting Tool.

    Run 'ivert <command> --help' for detailed help on any command.
    """
    if user_config is not None:
        os.environ["IVERT_USER_CONFIG"] = str(absolute_path(user_config.expanduser()))

    if verbosity is None:
        # Reading the user config can itself emit warnings (an unparsable file, an
        # unrecognized setting), so install a handler at the default level before
        # asking it for the verbosity we actually want.
        logging_config.configure_logging(logging_config.DEFAULT_VERBOSITY)

        verbosity = Config().verbosity

    try:
        logging_config.configure_logging(verbosity)
    except KeyError:
        msg = (
            f"'{verbosity}' is not a valid verbosity level. "
            "Choose from: debug, info, warning, error."
        )
        raise click.BadParameter(
            msg,
            param_hint="--verbosity",
        ) from None


###############################################################
# setup
###############################################################

# NASA Earthdata Login host used for authenticating ICESat-2 data downloads.
_EARTHDATA_MACHINE = "urs.earthdata.nasa.gov"
# A bounding box on the command line is four "/"-separated numbers.
_CLI_BBOX_VALUES = 4
# WGS84 longitude/latitude, the CRS bounding boxes and region files default to.
_WGS84_EPSG = 4326
# Bytes in a kibibyte, for printing sizes.
_KIB = 1024


def _netrc_path() -> Path:
    """Return the path to the user's .netrc file."""
    return Path.home() / ".netrc"


def _has_earthdata_credentials(
    netrc_path: Path,
    machine: str = _EARTHDATA_MACHINE,
) -> bool:
    """Return True if netrc_path has a login and password for the given machine.

    Parses the .netrc token stream directly rather than using the stdlib netrc
    module, which raises on files that are group/world-readable and does not
    tolerate some entries that are otherwise valid for our purposes.
    """
    if not netrc_path.exists():
        return False

    try:
        with netrc_path.open(encoding="utf-8") as f:
            tokens = f.read().split()
    except OSError:
        return False

    i = 0
    while i < len(tokens):
        if tokens[i] == "machine" and i + 1 < len(tokens) and tokens[i + 1] == machine:
            login = password = None
            j = i + 2
            # Scan this entry until the next machine/default block.
            while j < len(tokens) and tokens[j] not in ("machine", "default"):
                if tokens[j] in ("login", "password", "account") and j + 1 < len(
                    tokens,
                ):
                    if tokens[j] == "login":
                        login = tokens[j + 1]
                    elif tokens[j] == "password":
                        password = tokens[j + 1]
                    j += 2
                else:
                    j += 1
            if login and password:
                return True
            i = j
            continue
        i += 1
    return False


def _append_earthdata_credentials(
    netrc_path: Path,
    username: str,
    password: str,
    machine: str = _EARTHDATA_MACHINE,
) -> None:
    """Append a machine entry for the given credentials to netrc_path.

    Existing content is preserved (the file is opened in append mode). The file
    permissions are tightened to owner-only, as .netrc requires.
    """
    prefix = ""
    if netrc_path.exists():
        with netrc_path.open(encoding="utf-8") as f:
            existing = f.read()
        if existing and not existing.endswith("\n"):
            prefix = "\n"

    entry = f"machine {machine}\n    login {username}\n    password {password}\n"
    with netrc_path.open("a", encoding="utf-8") as f:
        f.write(prefix + entry)

    # .netrc must be readable only by its owner or tools (and netrc parsers) reject it.
    with contextlib.suppress(OSError):
        netrc_path.chmod(0o600)


def _stdin_is_interactive() -> bool:
    """Return True if there is a terminal on stdin to prompt the user with."""
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _check_netrc_permissions(netrc_path: Path) -> None:
    """Warn, and offer to fix, if .netrc is readable by anyone but its owner.

    Downloads read credentials through the stdlib netrc module, which refuses
    to parse a group- or world-readable ~/.netrc and reports no credentials at
    all -- so the user would be prompted on every download despite having
    saved them.
    """
    try:
        mode = netrc_path.stat().st_mode
    except OSError:
        return
    if not (mode & 0o077):
        return

    click.echo(
        f"WARNING: {netrc_path} is readable by other users. Credentials in a "
        "file with these permissions are ignored when downloading, so you "
        "would still be asked for them every time.",
        err=True,
    )
    if not _stdin_is_interactive():
        return
    if not click.confirm(
        "Restrict it to owner-only (chmod 600) now?",
        default=True,
    ):
        return
    try:
        netrc_path.chmod(0o600)
        click.echo(f"Set {netrc_path} to owner-only (600).")
    except OSError as e:
        click.echo(f"Could not change the permissions on {netrc_path}: {e}", err=True)


def _setup_earthdata_credentials(
    *,
    announce_if_present: bool = True,
    prompt_note: str | None = None,
) -> bool:
    """Check for NASA Earthdata credentials in .netrc, offering to save them.

    Returns True if credentials are in place afterwards. Callers that only want
    to give the user the chance to save them can ignore the result and carry
    on: without a .netrc entry the download prompts for credentials itself,
    once per run. Nothing is prompted when stdin is not a terminal.
    """
    netrc_path = _netrc_path()

    if _has_earthdata_credentials(netrc_path):
        if announce_if_present:
            click.echo(
                "NASA Earthdata credentials are already set in your .netrc file.",
            )
        _check_netrc_permissions(netrc_path)
        return True

    # With no terminal there is no point explaining an offer we cannot make.
    if not _stdin_is_interactive():
        click.echo(
            "No NASA Earthdata credentials are saved in your .netrc file. "
            "Run 'ivert setup' from a terminal to save them.",
        )
        return False

    if netrc_path.exists():
        click.echo(f"No NASA Earthdata credentials were found in {netrc_path}.")
    else:
        click.echo(
            f"You have no {netrc_path} file, so IVERT has nowhere to save your "
            "NASA Earthdata credentials.",
        )
    click.echo(
        "IVERT needs NASA Earthdata Login credentials to download ICESat-2 data.\n"
        "Register for a free account at https://urs.earthdata.nasa.gov/ if you "
        "do not have one.",
    )
    if prompt_note:
        click.echo(prompt_note)

    if not click.confirm(
        "Would you like to enter and save your NASA Earthdata username and password "
        "now?",
        default=False,
    ):
        click.echo(
            "Skipped. Run 'ivert setup' again later to save your credentials.",
        )
        return False

    username = click.prompt("NASA Earthdata username")
    password = click.prompt("NASA Earthdata password", hide_input=True)

    _append_earthdata_credentials(netrc_path, username, password)
    click.echo(f"Saved NASA Earthdata credentials to {netrc_path}.")
    return True


@ivert_cli.command("classes")
def classes() -> None:
    """List the ICESat-2 photon classification codes and their meanings.

    These are the class codes assigned to ICESat-2 photons during
    classification and used when filtering photons for validation (e.g. the
    ``--classes`` option of ``ivert database download`` and ``ivert validate``).
    Definitions come from the globato ICESat-2 reader so they always match the
    classifier.
    """
    try:
        classes_list = photon_classes()
    except ImportError as e:
        msg = (
            "Could not import globato to read photon class definitions. "
            "Ensure the globato package is installed."
        )
        raise click.ClickException(msg) from e

    if not classes_list:
        click.echo("No photon class definitions found.")
        return

    code_w = max(len("Code"), *(len(str(c)) for c, _ in classes_list))
    header = click.style(f"{'Code':>{code_w}}  Description", bold=True)
    click.echo(f"\n  {header}")
    click.echo("  " + "-" * (code_w + 2 + 40))

    for code, desc in classes_list:
        colored_code = click.style(f"{code:>{code_w}}", fg="cyan", bold=True)
        click.echo(f"  {colored_code}  {desc}")

    click.echo(
        "\n  These codes are used with the --classes option of "
        "'ivert database download', 'ivert database convert', and 'ivert validate'.",
    )


@ivert_cli.command("setup")
def setup() -> None:
    """Create IVERT's local data directories and check NASA Earthdata credentials.

    Run once on a new machine. Creates the ~/.ivert data directories and verifies
    that NASA Earthdata Login credentials are stored in your ~/.netrc file, offering
    to save them if they are not.
    """
    config = Config()

    # Derived from the settings IVERT resolved as local paths, so a new path
    # setting is picked up here automatically. A `*_directory` setting names a
    # directory to create; any other path setting names a file, so its parent
    # directory is created instead. Settings that are not local paths -- S3
    # keys, URLs, and ivert_results_subdir, which is resolved against each DEM
    # at validation time -- are not included at all.
    dirs = []
    for key in config.path_options:
        # --config / IVERT_USER_CONFIG can move the config file independently
        # of every other setting, so take the location actually in use.
        path = (
            config.user_config_path
            if key == "user_configfile"
            else getattr(config, key, None)
        )
        if not path:
            continue
        path = Path(path)
        dirs.append(path if key.endswith("_directory") else path.parent)

    # Dedupe while preserving order.
    unique_dirs = []
    seen = set()
    for d in dirs:
        if d and d not in seen:
            seen.add(d)
            unique_dirs.append(d)

    click.echo("Setting up IVERT data directories...")
    for d in unique_dirs:
        existed = d.is_dir()
        d.mkdir(parents=True, exist_ok=True)
        status = "exists" if existed else "created"
        click.echo(f"  [{status}] {d}")

    click.echo()
    _setup_earthdata_credentials()


###############################################################
# options
###############################################################

# Keys that are read-only and hidden from the "ivert options" command.
_OPTIONS_EXCLUDED_KEYS: set[str] = set()

# Keys that "ivert options" lists but refuses to assign, mapped to the reason
# why, which is shown to the user when they try. Unlike _OPTIONS_EXCLUDED_KEYS
# these still appear in "options list" and "options info" -- their value is
# useful to see, just not settable here.
_OPTIONS_READONLY_KEYS: dict[str, str] = {
    "user_configfile": (
        "IVERT resolves this before it opens your config file, so a config file"
        " cannot move itself. To use a different config file, run"
        " 'ivert --config PATH ...' or set the IVERT_USER_CONFIG environment"
        " variable."
    ),
}


class _OptionsGroup(click.Group):
    """Click Group that also accepts 'key=value' arguments as config assignments.

    key=value args are captured in parse_args before Click's subcommand routing
    so that Click never attempts to resolve them as subcommand names.
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        assignment_positions = {
            i for i, a in enumerate(args) if not a.startswith("-") and "=" in a
        }
        if assignment_positions:
            # Flag this as a bare key=value assignment (not a subcommand) so
            # invoke() routes it to the group callback rather than a subcommand.
            # The group's own flags (e.g. -y) are still parsed by Click; only
            # the assignments are held back, so Click never tries to resolve
            # them as subcommand names.
            ctx.meta["options_passthrough"] = True
            flags = [a for i, a in enumerate(args) if i not in assignment_positions]
            super().parse_args(ctx, flags)
            ctx.args = [args[i] for i in sorted(assignment_positions)]
            return []
        return super().parse_args(ctx, args)

    def invoke(self, ctx: click.Context) -> None:
        # Only a key=value passthrough runs the group callback directly. A real
        # subcommand (e.g. "info <name>") also populates ctx.args with its
        # positional arguments, so those must route through normal dispatch.
        if ctx.meta.get("options_passthrough"):
            click.Command.invoke(self, ctx)
            return
        super().invoke(ctx)


@ivert_cli.group("options", cls=_OptionsGroup, invoke_without_command=True)
@click.option(
    "-y",
    "--yes",
    is_flag=True,
    default=False,
    help=(
        "Skip the confirmation prompt and also update any settings that are "
        "defined in terms of the ones being changed."
    ),
)
@click.pass_context
def options(ctx: click.Context, *, yes: bool) -> None:
    """Configure IVERT settings and local data directories.

    Typically, run once before using IVERT on a new machine, or when
    changing data directory paths or credentials.
    """
    if ctx.args:
        _options_set_values(ctx.args, assume_yes=yes)
    elif ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


def _option_display_value(config: Config, key: str) -> str:
    """Return the current value of a setting, as the user should see it."""
    if key == "user_configfile":
        # --config / IVERT_USER_CONFIG can point IVERT at a different file than
        # the one ivert_defaults.ini names, so report the file actually in use.
        return str(config.user_config_path or "")
    return str(getattr(config, key, ""))


def _option_source_label(config: Config, key: str) -> str:
    """Styled marker showing where a setting's current value came from."""
    if key == "user_configfile" and os.environ.get("IVERT_USER_CONFIG"):
        return click.style("[--config]", fg="yellow")
    if config.is_user_set(key):
        return click.style("[user]", fg="yellow")
    return click.style("[default]", fg="bright_black")


def _inherited_options(
    config: Config,
    user_config: configparser.ConfigParser,
    changed_keys: list[str],
) -> tuple[list[str], list[str]]:
    """Return the settings that keep their default value after 'changed_keys' change.

    A setting like "cache_directory = %(user_data_directory)s/cache" lives only
    in ivert_defaults.ini, so it keeps resolving against the *default*
    user_data_directory once the user overrides that setting in their own file.
    Returns (dependents, support): the settings to offer to copy, plus any
    further settings their raw values reference that must be copied alongside
    them so the user config file stays resolvable.

    Settings the user has already set by hand are excluded -- an explicit choice
    is never overwritten, and one that already embeds "%(changed_key)s" picks up
    the new value on its own.
    """
    already_defined = set(user_config["DEFAULT"].keys())

    dependents = [
        k
        for k in config.dependent_options(changed_keys)
        if k not in already_defined
        and k not in _OPTIONS_EXCLUDED_KEYS
        and k not in _OPTIONS_READONLY_KEYS
    ]
    if not dependents:
        return [], []

    support = config.interpolation_support_options(
        dependents,
        already_defined | set(dependents),
    )
    return dependents, support


def _confirm_inherited_copy(
    config: Config,
    dependents: list[str],
    changed_keys: list[str],
    *,
    assume_yes: bool,
) -> bool:
    """Ask whether settings inheriting a changed value should follow it."""
    # The warning exists to flag settings that would silently stay behind. With
    # --yes they are all updated, so there is nothing to warn about.
    if assume_yes:
        return True

    # Name only the changed settings something is actually inheriting from, so
    # unrelated assignments in the same command are not mentioned.
    offered = set(dependents)
    inherited_from = [
        k for k in changed_keys if offered & set(config.dependent_options([k]))
    ]
    changed_list = ", ".join(f"'{k}'" for k in inherited_from or changed_keys)

    click.echo("")
    click.echo(
        f"{click.style('Warning:', fg='yellow')} these settings use the value of"
        f" {changed_list} in their own values, and are still at IVERT's default:",
    )
    for key in dependents:
        click.echo(f"    {click.style(key, fg='cyan')} = {config.raw_default(key)}")

    if not sys.stdin.isatty():
        click.echo(
            "  Leaving them unchanged (no terminal available to ask at)."
            " Re-run with --yes to update them too, or set them individually.",
        )
        return False

    return click.confirm(
        f"  Update them to use the new value of {changed_list}?",
        default=True,
    )


def _parse_option_assignment(assignment: str, config: Config) -> tuple[str, str]:
    """Split a key=value argument of 'ivert options set' into (key, value).

    The key is lowercased and must name a setting the user is allowed to change.

    Raises:
        click.UsageError: if there is no '=', or the key is read-only or unknown.

    """
    if "=" not in assignment:
        msg = f"Invalid format '{assignment}'. Use option_name=value."
        raise click.UsageError(msg)
    key, _, value = assignment.partition("=")
    key = key.strip().lower()
    if key in _OPTIONS_EXCLUDED_KEYS:
        msg = f"'{key}' is a read-only setting and cannot be changed."
        raise click.UsageError(msg)
    if key in _OPTIONS_READONLY_KEYS:
        msg = (
            f"'{key}' is a read-only setting and cannot be changed.\n"
            f"  {_OPTIONS_READONLY_KEYS[key]}"
        )
        raise click.UsageError(msg)
    if key not in config.option_names():
        msg = (
            f"Unknown setting '{key}'. Run 'ivert options list' to see valid settings."
        )
        raise click.UsageError(msg)
    if not value.strip() and config.is_path_option(key):
        # An empty path is the folder IVERT is run from, wherever that is.
        msg = f"'{key}' is a path and can't be empty."
        raise click.UsageError(msg)
    if key == "nsidc_atl_version":
        _check_atl_version_option(value)
    return key, value


def _check_atl_version_option(value: str) -> None:
    """Refuse an nsidc_atl_version that downloads would refuse later.

    The value is read as the config file reads it, so the quoted "007" that
    ivert_defaults.ini uses is accepted, and so are 007 and 7.

    Raises:
        click.UsageError: if it isn't a version.

    """
    from ivert.icesat2_requests import (  # noqa: PLC0415 - slow import
        normalize_atl_version,
    )

    text = value.strip()
    try:
        parsed = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        # Not a Python literal, as 007 isn't (a leading zero); taken as text.
        parsed = text
    try:
        normalize_atl_version(parsed)
    except ValueError as e:
        raise click.UsageError(str(e)) from e


def _options_set_values(assignments: list[str], *, assume_yes: bool = False) -> None:
    """Write one or more key=value pairs to the user config file."""
    config = Config()
    parsed = [_parse_option_assignment(a, config) for a in assignments]

    user_path = config.user_config_path
    if user_path is None:
        msg = (
            "IVERT has no user config file to write to: set IVERT_USER_CONFIG, or "
            "pass --config."
        )
        raise click.ClickException(msg)
    user_config = configparser.ConfigParser()
    if user_path.exists():
        try:
            user_config.read(user_path)
        except configparser.Error as e:
            msg = (
                f"Could not parse the IVERT user config file {user_path}:\n  {e}\n"
                "Fix or delete that file, or run 'ivert options reset' to start over."
            )
            raise click.ClickException(msg) from e

    for key, value in parsed:
        user_config["DEFAULT"][key] = value
        click.echo(f"  {key} = {value}")

    changed_keys = [k for k, _ in parsed]
    dependents, support = _inherited_options(config, user_config, changed_keys)
    if dependents and _confirm_inherited_copy(
        config,
        dependents,
        changed_keys,
        assume_yes=assume_yes,
    ):
        # Copied raw, so they keep embedding "%(changed_key)s" and will follow
        # the changed setting again if it is ever changed a second time.
        copied = []
        for key in dependents + support:
            try:
                user_config["DEFAULT"][key] = config.raw_default(key)
            except ValueError as e:
                # A hand-edited default with a stray '%' that configparser
                # refuses to store. Skip it rather than losing the whole write.
                click.echo(f"  Skipped '{key}': {e}", err=True)
                continue
            copied.append(key)
        if copied:
            click.echo(f"  Updated: {', '.join(copied)}")

    user_path.parent.mkdir(parents=True, exist_ok=True)
    with user_path.open("w", encoding="utf-8") as f:
        user_config.write(f)

    click.echo(f"\nSaved to {user_path}")


@options.command("list")
@click.option(
    "-d",
    "--details",
    is_flag=True,
    default=False,
    help="Show a description of what each setting means.",
)
def options_list(*, details: bool) -> None:
    """List all configurable settings and their current values."""
    config = Config()
    keys = [k for k in config.option_names() if k not in _OPTIONS_EXCLUDED_KEYS]

    if not keys:
        click.echo("No configurable settings found.")
        return

    descriptions = parse_option_descriptions() if details else {}

    if details:
        click.echo("")
        for key in keys:
            value = _option_display_value(config, key)
            source = _option_source_label(config, key)
            click.echo(
                f"  {click.style(key, fg='cyan', bold=True)}  = {value}  {source}",
            )
            desc = descriptions.get(key)
            if desc:
                for line in desc.splitlines():
                    click.echo(f"      {line}")
            else:
                click.echo(
                    click.style("      (no description available)", fg="bright_black"),
                )
            click.echo("")
    else:
        col_w = max(len(k) for k in keys)
        header = click.style(f"{'Setting':<{col_w}}", bold=True)
        click.echo(f"\n  {header}  Value")
        click.echo("  " + "-" * (col_w + 2 + 56))

        for key in keys:
            value = _option_display_value(config, key)
            colored_key = click.style(f"{key:<{col_w}}", fg="cyan")
            source = _option_source_label(config, key)
            click.echo(f"  {colored_key}  {value:<52}  {source}")

    click.echo(
        "\n  To change a setting:  ivert options option_name=new_value"
        "\n  Add quotes around values containing spaces or special characters."
        "\n  For a description of each setting:  ivert options list --details"
        "\n  For one setting:  ivert options info <option_name>",
    )


@options.command("info")
@click.argument("option_name")
def options_info(option_name: str) -> None:
    """Show a description of a single setting, its current value, and default."""
    config = Config()
    key = option_name.strip().lower()

    if key in _OPTIONS_EXCLUDED_KEYS or key not in config.option_names():
        msg = (
            f"Unknown setting '{option_name}'. "
            "Run 'ivert options list' to see valid settings."
        )
        raise click.UsageError(msg)

    value = _option_display_value(config, key)
    default_value = config.default_value(key)
    is_user = config.is_user_set(key)
    descriptions = parse_option_descriptions()

    click.echo("")
    click.echo(f"  {click.style(key, fg='cyan', bold=True)}")
    desc = descriptions.get(key)
    if desc:
        for line in desc.splitlines():
            click.echo(f"      {line}")
    else:
        click.echo(
            click.style("      (no description available)", fg="bright_black"),
        )

    click.echo("")
    env_override = key == "user_configfile" and os.environ.get("IVERT_USER_CONFIG")
    if env_override:
        source = "set by --config / IVERT_USER_CONFIG"
    else:
        source = "user-set" if is_user else "default"
    click.echo(f"  Current value: {value}  ({source})")
    if is_user or env_override:
        click.echo(f"  IVERT default: {default_value}")

    if key in _OPTIONS_READONLY_KEYS:
        click.echo(
            f"\n  {click.style('Read-only.', fg='yellow')}"
            f" {_OPTIONS_READONLY_KEYS[key]}",
        )
    else:
        click.echo(f"\n  To change it:  ivert options {key}=<new_value>")


@options.command("reset")
@click.option(
    "-y",
    "--yes",
    is_flag=True,
    default=False,
    help="Skip confirmation prompt.",
)
def options_reset(*, yes: bool) -> None:
    """Reset all settings to IVERT defaults by deleting the user config file."""
    config = Config()
    user_path = config.user_config_path

    if not user_path or not Path(user_path).exists():
        click.echo("No user config file found — settings are already at defaults.")
        return

    if not yes:
        click.confirm(
            f"Delete {user_path} and reset all settings to defaults?",
            abort=True,
        )

    Path(user_path).unlink()
    click.echo(f"Deleted {user_path}. All settings reset to IVERT defaults.")


###############################################################
# database
###############################################################


@ivert_cli.group("database", invoke_without_command=True)
@click.pass_context
def database(ctx: click.Context) -> None:
    """Manage the local IVERT ICESat-2 photon database.

    Subcommands download new data, list, size, rebuild and delete what is
    stored, convert photons to GIS formats, and dump the database to or
    restore it from an archive.

    Run 'ivert database <subcommand> --help' for details.
    """
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@database.command("list")
@click.option(
    "-a",
    "--all",
    "show_all",
    is_flag=True,
    default=False,
    help="Show all fields for each granule instead of the default summary columns.",
)
@click.option(
    "-bo",
    "--boxes",
    is_flag=True,
    default=False,
    help=(
        "Print the unique query bounding boxes used to build the database. Overrides "
        "--all."
    ),
)
def database_list(*, show_all: bool, boxes: bool) -> None:
    """List granules currently in the IVERT ICESat-2 database."""
    import tabulate as tabulate_mod  # noqa: PLC0415 - slow import

    from ivert import icesat2_database_v2 as is2db_mod  # noqa: PLC0415 - slow import

    db = is2db_mod.IS2Database()
    gdf = db.open_gdf()

    if gdf is None:
        click.echo(f"No IVERT database found at: {db.db_fname}")
        click.echo("Run 'ivert database download <bbox>' to create one.")
        return

    # Empty-tile markers record coverage, so --boxes lists them; the granule views
    # leave them out and say how many there are.
    is_marker = db.empty_tile_rows(gdf)
    n_markers = int(is_marker.sum())
    markers_note = (
        f"\n{n_markers} storage tile(s) downloaded with no photons, recorded so "
        "later downloads skip them."
        if n_markers
        else ""
    )
    if len(gdf) == 0:
        click.echo("Database exists but contains no granules.")
        return

    if boxes:

        def _fmt_date(d: float) -> str:
            s = str(int(d))
            return f"{s[:4]}.{s[4:6]}.{s[6:]}"

        qcols = list(db.bbox_cols("query_bbox"))
        unique_boxes = sorted(
            {tuple(r) for r in gdf[qcols].itertuples(index=False)},
        )
        rows = [[*b[:4], _fmt_date(b[4]), _fmt_date(b[5])] for b in unique_boxes]
        headers = ["Xmin", "Xmax", "Ymin", "Ymax", "Date Start", "Date End"]
        click.echo(tabulate_mod.tabulate(rows, headers=headers, tablefmt="simple"))
        click.echo(f"\n{len(unique_boxes)} unique query box(es)  —  db: {db.db_fname}")
    elif show_all:
        gdf = gdf[~is_marker]
        cols = [c for c in gdf.columns if c != "geometry"]
        rows = []
        for _, row in gdf.iterrows():
            rows.append(
                [
                    str(row[c]) if isinstance(row[c], (list, tuple)) else row[c]
                    for c in cols
                ],
            )
        click.echo(tabulate_mod.tabulate(rows, headers=cols, tablefmt="simple"))
        click.echo(f"\n{len(gdf)} granule(s)  —  db: {db.db_fname}{markers_note}")
    else:
        gdf = gdf[~is_marker]
        rows = []
        for _, row in gdf.iterrows():
            rows.append(
                [
                    row["filename"],
                    row["numphotons"],
                    row["numphotons_ground"],
                    row["numphotons_bathy_floor"],
                    row["numphotons_bathy_surface"],
                ],
            )
        headers = ["File", "Total", "Ground", "BathyFloor", "BathySurf"]
        click.echo(
            tabulate_mod.tabulate(rows, headers=headers, tablefmt="simple", intfmt=","),
        )
        click.echo(f"\n{len(gdf)} granule(s)  —  db: {db.db_fname}{markers_note}")


@database.command("rebuild")
def database_rebuild() -> None:
    """Rebuild the database index from existing .nc granule files on disk."""
    from ivert import icesat2_database_v2 as is2db_mod  # noqa: PLC0415 - slow import

    db = is2db_mod.IS2Database()
    gdf = db.create_new_database(populate=True, overwrite=True)
    n = len(gdf)
    click.echo(f"Rebuilt ivert database index with {n} granule{'' if n == 1 else 's'}.")


@database.command("delete")
@click.option(
    "-a",
    "--all",
    "delete_all",
    is_flag=True,
    default=False,
    help="Also delete all .nc granule data files from the granules directory.",
)
@click.option(
    "-y",
    "--yes",
    is_flag=True,
    default=False,
    help="Skip confirmation prompt and delete immediately.",
)
def database_delete(*, delete_all: bool, yes: bool) -> None:
    """Delete the NetCDF database index file.

    The downloaded .nc granule files are kept unless --all is specified.
    """
    from ivert import icesat2_database_v2 as is2db_mod  # noqa: PLC0415 - slow import

    db = is2db_mod.IS2Database()
    granules_dir = _folder_to_clear(Path(db.granules_dir), "ivert_database_directory")

    # Collect what will actually be deleted before touching anything.
    index_files = [f for f in (Path(db.db_fname),) if f.exists()]

    nc_files = []
    if delete_all and granules_dir.is_dir():
        # The index is itself a .nc file in granules_dir; don't list it twice.
        index_realpaths = {f.resolve() for f in index_files}
        nc_files = sorted(
            fpath
            for fpath in granules_dir.iterdir()
            if fpath.suffix.lower() == ".nc" and fpath.resolve() not in index_realpaths
        )

    all_files = index_files + nc_files

    if not all_files:
        click.echo("Nothing to delete — no database files found.")
        return

    total_bytes = sum(f.stat().st_size for f in all_files)
    click.echo(
        "\n"
        f"  {len(all_files)} file(s) totaling {sizeof_fmt(total_bytes)} will be "
        "deleted:",
    )
    for fpath in all_files:
        click.echo(f"    {fpath}  ({sizeof_fmt(fpath.stat().st_size)})")

    if not yes:
        click.confirm("\nDelete these files?", default=False, abort=True)

    for fpath in index_files:
        fpath.unlink()
        click.echo(f"Deleted {fpath}")

    if nc_files:
        for fpath in nc_files:
            fpath.unlink()
        click.echo(
            f"Deleted {len(nc_files)} .nc granule file(s) from {granules_dir}",
        )
    elif delete_all:
        click.echo(f"No .nc files found in {granules_dir}")


@database.command("size")
def database_size() -> None:
    """Report the number of files and disk size for each part of the database."""
    from ivert import icesat2_database_v2 as is2db_mod  # noqa: PLC0415 - slow import

    db = is2db_mod.IS2Database()

    rows = []

    # NetCDF index
    index_path = Path(db.db_fname)
    if index_path.exists():
        rows.append(
            ("index", 1, sizeof_fmt(index_path.stat().st_size), db.db_fname),
        )
    else:
        rows.append(("index", 0, "—", db.db_fname))

    # .nc granule files (the index is also a .nc file in granules_dir)
    index_realpath = index_path.resolve()
    granules_dir = Path(db.granules_dir)
    nc_files = (
        [
            fpath
            for fpath in granules_dir.iterdir()
            if fpath.suffix.lower() == ".nc" and fpath.resolve() != index_realpath
        ]
        if granules_dir.is_dir()
        else []
    )
    markers = [f for f in nc_files if db.is_empty_tile(f)]
    nc_files = [f for f in nc_files if not db.is_empty_tile(f)]
    for label, files in ((".nc granules", nc_files), ("empty-tile markers", markers)):
        if label == "empty-tile markers" and not files:
            continue
        rows.append(
            (
                label,
                len(files),
                sizeof_fmt(sum(f.stat().st_size for f in files)) if files else "—",
                db.granules_dir,
            ),
        )

    import tabulate as tabulate_mod  # noqa: PLC0415 - slow import

    click.echo(
        tabulate_mod.tabulate(
            rows,
            headers=["Type", "Files", "Size", "Path"],
            tablefmt="simple",
        ),
    )


def _check_projection_option(projection: str) -> tuple["pyproj.CRS", str | None]:
    """Check a -p/--projection value; return (horizontal CRS, vertical part or None).

    The value may be a horizontal CRS ('EPSG:26910') or a compound one
    ('EPSG:6893', 'EPSG:4326+3855', 'EPSG:4326+vdatum:mllw').

    Raises:
        click.ClickException: if it can't be read or has no horizontal CRS.
    """
    import pyproj  # noqa: PLC0415 - slow import

    from ivert.utils import dem_geom  # noqa: PLC0415 - slow import

    try:
        horz_crs, vert = dem_geom.split_srs_string(projection)
    except pyproj.exceptions.CRSError as exc:
        msg = f"Unrecognised -p/--projection '{projection}': {exc}"
        raise click.ClickException(msg) from exc
    if horz_crs is None:
        msg = f"-p/--projection '{projection}' has no horizontal CRS."
        raise click.ClickException(msg)
    return horz_crs, vert


@database.command("download")
@click.argument("bbox_or_files", nargs=-1, required=True)
@click.option(
    "-ds",
    "--date-start",
    "date_start",
    default="one year and one week ago",
    show_default=True,
    help=(
        "Start date for the ICESat-2 data search. Accepts any format supported "
        "by Python's dateparser library (e.g., '2023.01.01', '1 year ago')."
    ),
)
@click.option(
    "-de",
    "--date-end",
    "date_end",
    default="one week ago",
    show_default=True,
    help=(
        "End date for the ICESat-2 data search. Must be after --date-start. "
        "The default one-week buffer accounts for processing delays in ICESat-2 "
        "derived products (ATL08, ATL24, etc.)."
    ),
)
@click.option(
    "-p",
    "--projection",
    default=None,
    help=(
        "CRS of the region. For a numeric bounding box, the CRS its coordinates are "
        "in (default EPSG:4326). For DEM files, the DEMs' CRS: required for a DEM "
        "with no CRS of its own, and it overrides a different CRS in the file, with "
        "a warning. A compound CRS ('EPSG:4326+3855', 'EPSG:4326+vdatum:mllw') is "
        "accepted; only its horizontal part is used here. Vector files always use "
        "their own CRS."
    ),
)
@click.option(
    "--variable",
    "variable",
    type=str,
    default=None,
    help=(
        "Variable to use from NetCDF (.nc, .nc4) or HDF5 (.h5, .hdf5) DEM files: a "
        "name ('elev') or, for HDF5, a path within the file ('grid/elev'). By default "
        "a file's only variable is used; a file with several is searched for 'elev', "
        "'elevation' and then 'z', and it is an error if none is found."
    ),
)
@click.option(
    "--wsen",
    is_flag=True,
    default=False,
    help=(
        "Treat BBOX as W/S/E/N order (lower-left, upper-right). "
        "Default order is W/E/S/N (Xmin/Xmax/Ymin/Ymax)."
    ),
)
@click.option(
    "-r",
    "--replace",
    is_flag=True,
    default=False,
    help=(
        "Replace any previously downloaded data that overlaps the requested "
        "region in space and time. Default: keep existing data and only fill gaps."
    ),
)
@click.option(
    "-c",
    "--classes",
    default="1/6/7/40/41/42/44",
    show_default=True,
    help=(
        "ICESat-2 photon classes to download, slash-separated. "
        "Run 'ivert classes' for the full list of codes and their meanings."
    ),
)
@click.option(
    "-cl",
    "--confidence-level",
    "confidence_level",
    type=click.IntRange(1, 4),
    default=1,
    show_default=True,
    help=(
        "Minimum ATL03 signal confidence level to save (1-4). Photons below this "
        "level are discarded before writing to the database. "
        "1=low (keep all), 2=medium, 3=high, 4=very-high. Not applied to "
        "bathy-floor (class 40) photons; see -bc."
    ),
)
@click.option(
    "-bc",
    "--bathy-confidence",
    "bathy_confidence",
    type=click.FloatRange(0.0, 1.0),
    default=0.01,
    show_default=True,
    help=(
        "Minimum ATL24 bathymetry confidence to save (0.0-1.0). "
        "Bathy-floor photons (class 40) below this confidence are discarded "
        "before writing to the database. Applies only to newly downloaded data; "
        "tiles already in the database are not filtered again."
    ),
)
@click.option(
    "-f",
    "--force",
    is_flag=True,
    default=False,
    help=(
        "Skip the interactive prompt when the requested date range extends beyond "
        "the ATL24 data cutoff date. A warning is still printed."
    ),
)
def database_download(
    bbox_or_files: tuple[str, ...],
    *,
    date_start: str,
    date_end: str,
    projection: str | None,
    variable: str | None,
    wsen: bool,
    replace: bool,
    classes: str,
    confidence_level: int,
    bathy_confidence: float,
    force: bool,
) -> None:
    """Download ICESat-2 photon data for a region of interest.

    BBOX_OR_FILES: A 4-value bounding box in W/E/S/N order (slash-separated,
    e.g., -74.0/-73.0/40.5/41.0), or one or more DEM files and/or polygon
    vector files (.gpkg, .shp, .geojson, .kml, ...) whose combined area defines
    the download region. Use --wsen to switch to W/S/E/N order.

    All of the files' footprints are dissolved into one area, which is then
    covered with as few rectangular requests as possible (2-degree squares over
    its bounding box, minus the squares the area does not reach, merged back
    together), so a vector file of many adjacent or scattered tiles is fetched in
    one pass without a request per tile and without covering the gaps between
    them. Vector files are read in their own coordinate system; -p applies to a
    numeric bounding box and to DEM files.

    Examples:
        ivert database download -- -74.0/-73.0/40.5/41.0

        ivert database download -ds 2023.01.01 -de 2024.01.01
        ../dems/oregon_coast_v1.tif

        ivert database download -ds "two years ago" -de "one year ago" `../dems/*.tif`

        ivert database download survey_tiles.gpkg

    (Note: Use the '--' delimiter to explicitly end your command-line options if
    coordinates begin with a negative '-')

    """
    from ivert import icesat2_database_v2 as is2db_mod  # noqa: PLC0415 - slow import

    projection_horz = None
    if projection is not None:
        projection_horz, _ = _check_projection_option(projection)

    wgs84_bbox, geometry = _download_region(
        bbox_or_files,
        projection_horz=projection_horz,
        variable=variable,
        wsen=wsen,
    )

    db = is2db_mod.IS2Database()
    tmin, tmax = _parse_date_range(
        db,
        date_start,
        date_end,
        start_option="--date-start",
        end_option="--date-end",
    )
    _confirm_past_atl24_cutoff(db, tmax, force=force)

    class_list = tuple(int(c) for c in classes.split("/"))

    full_bbox = (wgs84_bbox[0], wgs84_bbox[1], wgs84_bbox[2], wgs84_bbox[3], tmin, tmax)

    if not is2db_mod.IS2Database.bbox_valid(full_bbox):
        msg = (
            "Invalid bounding box: xmin < xmax, ymin < ymax required. Got "
            f"{full_bbox[:4]}."
        )
        raise click.ClickException(msg)

    # Offer to save credentials before the download asks for them. Declining is
    # fine -- the download prompts for them itself, just once per run.
    _setup_earthdata_credentials(
        announce_if_present=False,
        prompt_note=(
            "Saving them means you will not be asked again on every download "
            "while you build up your IVERT database."
        ),
    )

    summary = db.download_new_granules(
        full_bbox,
        classes_to_keep=class_list,
        min_confidence_level=confidence_level,
        min_bathy_confidence=bathy_confidence,
        replace=replace,
        geometry=geometry,
    )

    _raise_for_failed_parts(summary)


def _download_region(
    bbox_or_files: tuple[str, ...],
    *,
    projection_horz: "pyproj.CRS | None",
    variable: str | None,
    wsen: bool,
) -> "tuple[BBox, BaseGeometry | None]":
    """Return the WGS84 bbox, and the area if files gave one, of a download's region.

    The region is a 4-value bounding box (slash-separated or not), or files whose
    footprints together make the area.

    Raises:
        click.ClickException: if it's neither 4 numbers nor existing files.

    """
    values = [v for token in bbox_or_files for v in token.split("/")]
    bbox = _bbox_from_values(values, projection_horz or "EPSG:4326", wsen=wsen)
    if bbox is not None:
        return bbox, None

    # Treat tokens as file paths (glob-expand them).
    from ivert.utils import dem_source  # noqa: PLC0415 - slow import

    expanded = []
    for token in bbox_or_files:
        # A user-supplied pattern, possibly absolute, which Path.glob rejects.
        expanded.extend(glob.glob(token) or [token])  # noqa: PTH207
    missing = [f for f in expanded if not Path(dem_source.dem_file_path(f)).exists()]
    if missing:
        raise click.ClickException(
            "Files not found (and input is not a valid 4-value bbox): "
            + ", ".join(missing),
        )
    return _dissolve_region_files(
        expanded,
        variable=variable,
        projection_horz=projection_horz,
    )


def _parse_date_range(
    db: "IS2Database",
    date_start: str | None,
    date_end: str | None,
    *,
    start_option: str = "--start-date",
    end_option: str = "--end-date",
) -> tuple[int, int]:
    """Return two date options as YYYYMMDD (tmin, tmax); a date not given is open.

    The option names are the command's own, for the error messages.

    Raises:
        click.ClickException: if a date can't be read, or tmin isn't before tmax.

    """
    try:
        tmin = (
            _EXPORT_DATE_MIN
            if date_start is None
            else db.convert_date_to_yyyymmdd(date_start)
        )
        tmax = (
            _EXPORT_DATE_MAX
            if date_end is None
            else db.convert_date_to_yyyymmdd(date_end)
        )
    except Exception as exc:
        msg = f"Could not parse date: {exc}"
        raise click.ClickException(msg) from exc
    if tmin >= tmax:
        msg = f"{start_option} ({tmin}) must be before {end_option} ({tmax})."
        raise click.ClickException(msg)
    return tmin, tmax


def _confirm_past_atl24_cutoff(db: "IS2Database", tmax: int, *, force: bool) -> None:
    """Warn when a download runs past the ATL24 cutoff, and ask unless forced.

    Raises:
        click.Abort: if the user declines.

    """
    atl24_cutoff = int(db.config.atl24_date_cutoff)
    if tmax <= atl24_cutoff:
        return
    c = str(atl24_cutoff)
    cutoff_str = f"{c[:4]}-{c[4:6]}-{c[6:]}"
    t = str(tmax)
    tmax_str = f"{t[:4]}-{t[4:6]}-{t[6:]}"
    click.echo(
        "WARNING: As of this version of IVERT, ATL24 bathymetry data is not "
        f"available after {cutoff_str}. Data downloaded after that date will lack "
        "bathymetry classifications (photon classes 40/41).\n"
        f"Your current request ends at {tmax_str}.\n"
        "You may update this cutoff date via 'ivert options "
        "atl24_date_cutoff=YYYYMMDD' to suppress these warnings if a newer ATL24 "
        "version has been released.",
        err=True,
    )
    if not force and not click.confirm(
        "\nContinue with the download anyway?",
        default=False,
    ):
        raise click.Abort


def _raise_for_failed_parts(summary: "DownloadSummary") -> None:
    """Fail the command if any part of the download failed.

    A part that failed left a hole in the region the user asked for, so the
    command has not done what it was told even when other parts succeeded.
    Anything already downloaded is saved and is not re-fetched on a re-run.

    Raises:
        click.ClickException: saying how much of the download failed.

    """
    if not summary.parts_failed:
        return
    if summary.parts_failed == summary.parts_attempted:
        msg = (
            "The download failed. No ICESat-2 data was retrieved. See the errors "
            "above; re-running the same command will retry."
        )
        raise click.ClickException(msg)
    msg = (
        f"{summary.parts_failed} of {summary.parts_attempted} parts of the "
        f"requested region failed to download. The {summary.granules_added} "
        "granule(s) that did download are saved; re-running the same command "
        "will retry only the parts that are still missing."
    )
    raise click.ClickException(msg)


# Formats offered by 'ivert database convert' (a subset of export_vector's
# SUPPORTED_FORMATS; csv is intentionally omitted in favour of the GIS formats).
_EXPORT_FORMATS = ("gpkg", "shp", "xyz")

# Wide YYYYMMDD bounds used to select every granule when no date range is given.
_EXPORT_DATE_MIN = 19000101
_EXPORT_DATE_MAX = 99991231

# Estimated-photon-count threshold above which 'ivert database convert' prompts
# for confirmation (unless -f/--force is given).
_EXPORT_WARN_PHOTON_THRESHOLD = 25_000_000

# Vector-file extensions whose extent can define an export region.
# Vector-file extensions that 'ivert database download', 'convert' and 'dump'
# accept as a polygon layer defining a region.
_REGION_VECTOR_EXTENSIONS = (
    ".shp",
    ".geojson",
    ".json",
    ".gpkg",
    ".gml",
    ".kml",
)


class _ExportTarget(typing.NamedTuple):
    """What the positional argument of 'ivert database convert' or 'dump' resolved to.

    kind is "all" (the whole database), "region" (a bounding box and/or a set of
    polygons), "granule" (one IVERT .nc photon granule file), or "index" (the
    IVERT database index .nc file).
    """

    kind: str
    # WGS84 (xmin, xmax, ymin, ymax), or None.
    bbox: BBox | None
    # A shapely (Multi)Polygon in WGS84 to clip photons to, or None.
    geometry: "BaseGeometry | None"
    # The input file, for the "granule" and "index" kinds.
    path: Path | None


def _region_from_vector_file(path: str) -> "tuple[BBox, BaseGeometry | None]":
    """Return (bbox, geometry) for a polygon-vector file defining a region.

    The bbox is the file's WGS84 total extent; the geometry is the union of the
    file's polygons (None if the file holds no polygonal geometry, in which case
    the extent alone defines the region).

    Raises:
        ValueError: If the file holds no features.
    """
    import geopandas  # noqa: PLC0415 - slow import

    gdf = geopandas.read_file(path)
    if len(gdf) == 0:
        msg = "the file holds no features"
        raise ValueError(msg)
    if gdf.crs is None:
        logger.warning(
            "'%s' has no coordinate reference system; assuming WGS84 (EPSG:4326).",
            path,
        )
    elif gdf.crs.to_epsg() != _WGS84_EPSG:
        gdf = gdf.to_crs(epsg=_WGS84_EPSG)

    minx, miny, maxx, maxy = (float(v) for v in gdf.total_bounds)
    bbox = (minx, maxx, miny, maxy)

    polygons = gdf[gdf.geom_type.isin(("Polygon", "MultiPolygon"))]
    geometry = polygons.geometry.union_all() if len(polygons) > 0 else None
    return bbox, geometry


def _region_from_file(
    path: str,
    variable: str | None = None,
    projection_horz: "pyproj.CRS | None" = None,
) -> "tuple[BBox, BaseGeometry | None]":
    """Return (bbox, geometry) for a raster or polygon-vector file.

    The geometry is None for a raster, and for a vector file with no polygons;
    the bbox alone defines the region then.

    For a raster, 'variable' picks the variable of a NetCDF or HDF5 file, and
    'projection_horz' (the horizontal part of -p/--projection) sets or overrides its
    CRS, as 'ivert validate' does. Both are ignored for vector files.
    """
    ext = Path(path).suffix.lower()
    if ext in _REGION_VECTOR_EXTENSIONS:
        return _region_from_vector_file(path)

    # Otherwise treat it as a raster.
    from ivert.utils import dem_geom, dem_source  # noqa: PLC0415 - slow import

    dem_name = dem_source.resolve_dem_source(path, variable)
    # Its extent would otherwise be in pixels, putting the region near 0°N, 0°E.
    dem_source.check_georeferenced(dem_name)
    horz_crs = dem_geom.resolve_horizontal_crs(
        dem_name,
        dem_geom.get_dem_reference_frame_from_file(dem_name, "horz"),
        projection_horz,
    )
    return dem_geom.get_wgs84_bounding_box(
        dem_name,
        dem_horz_reference_frame=horz_crs,
    ), None


def _dissolve_region_files(
    paths: list[str],
    variable: str | None = None,
    projection_horz: "pyproj.CRS | None" = None,
) -> "tuple[BBox, BaseGeometry]":
    """Dissolve the footprints of raster and polygon-vector files into one region.

    Each raster contributes its WGS84 extent as a rectangle, and each vector file
    the union of its polygons (or its extent, if it has no polygons), each already
    reprojected to WGS84 by :func:`_region_from_file`. The result is a single WGS84
    (Multi)Polygon that the download covers with a minimal set of rectangular
    requests, so a file of many tiles can be downloaded in one pass.

    Args:
        paths: Existing raster or vector files.
        variable: The variable to use from NetCDF or HDF5 rasters (see
            _region_from_file).
        projection_horz: The horizontal CRS to give rasters (see _region_from_file).

    Returns:
        (bbox, geometry): The WGS84 (xmin, xmax, ymin, ymax) bounds of the dissolved
        area, and the area itself as a shapely geometry.

    Raises:
        click.ClickException: If a file cannot be read as a region.
    """
    import shapely  # noqa: PLC0415 - slow import

    footprints = []
    for path in paths:
        try:
            bbox, geom = _region_from_file(path, variable, projection_horz)
        except Exception as exc:
            msg = f"Could not read a region from '{path}': {exc}"
            raise click.ClickException(msg) from exc
        if geom is None:
            xmin, xmax, ymin, ymax = bbox
            geom = shapely.box(xmin, ymin, xmax, ymax)
        footprints.append(geom)

    geometry = shapely.union_all(footprints)
    xmin, ymin, xmax, ymax = (float(v) for v in geometry.bounds)
    return (xmin, xmax, ymin, ymax), geometry


def _bbox_from_values(
    values: list[str],
    projection: "str | pyproj.CRS",
    *,
    wsen: bool,
) -> tuple | None:
    """Return 4 numeric values as a WGS84 (xmin, xmax, ymin, ymax) bounding box.

    The values are W/E/S/N, or W/S/E/N when 'wsen' is set, in 'projection'.
    Returns None when they aren't 4 numbers.
    """
    if len(values) != _CLI_BBOX_VALUES:
        return None
    try:
        nums = [float(v) for v in values]
    except ValueError:
        return None

    if wsen:
        # W/S/E/N → xmin, ymin, xmax, ymax
        xmin, ymin, xmax, ymax = nums
    else:
        # W/E/S/N → xmin, xmax, ymin, ymax
        xmin, xmax, ymin, ymax = nums

    if str(projection).upper() in ("EPSG:4326", "4326"):
        return (xmin, xmax, ymin, ymax)

    from ivert.utils import dem_geom  # noqa: PLC0415 - slow import

    return dem_geom.get_wgs84_bounding_box(
        (xmin, xmax, ymin, ymax),
        dem_horz_reference_frame=projection,
    )


def _resolve_export_target(
    tokens: list[str],
    projection: str,
    *,
    wsen: bool,
) -> _ExportTarget:
    """Resolve the positional argument of 'ivert database convert' or 'dump'.

    Tokens are one of: nothing (export the entire database), a 4-value
    slash-separated bounding box, or a single path to an IVERT .nc file (a photon
    granule or the database index, auto-detected by content) or to a georeferenced
    raster or polygon-vector file whose area defines the region to export.
    """
    if not tokens:
        return _ExportTarget("all", None, None, None)

    # Flatten slash-separated tokens into a flat list of values.
    values = []
    for token in tokens:
        values.extend(token.split("/"))

    # Try a 4-value numeric bounding box first.
    bbox = _bbox_from_values(values, projection, wsen=wsen)
    if bbox is not None:
        return _ExportTarget("region", bbox, None, None)

    # Otherwise the argument must be a single file.
    if len(tokens) != 1:
        msg = "Region must be a 4-value bounding box or a single file."
        raise click.ClickException(msg)

    path = Path(tokens[0])
    if not path.exists():
        msg = f"'{path}' is neither a valid 4-value bounding box nor an existing file."
        raise click.ClickException(msg)

    # An IVERT .nc file is exported directly; which kind it is comes from its contents.
    if path.suffix.lower() == ".nc":
        from ivert import export_vector as ev  # noqa: PLC0415 - slow import

        kind = ev.detect_nc_kind(path)
        if kind == ev.KIND_INDEX:
            return _ExportTarget("index", None, None, path)
        if kind == ev.KIND_PHOTONS:
            return _ExportTarget("granule", None, None, path)
        msg = f"'{path}' is not an IVERT photon granule or database index file."
        raise click.ClickException(msg)

    try:
        bbox, geometry = _region_from_file(str(path))
    except Exception as exc:
        msg = f"Could not read an export region from '{path}': {exc}"
        raise click.ClickException(msg) from exc

    return _ExportTarget("region", bbox, geometry, None)


def _echo_export_summary(written: list[Path], count: int, noun: str) -> None:
    """Report the files a conversion wrote (or that it wrote none)."""
    if not written:
        click.echo(
            "\n"
            "No files written (all target files already exist; use -ow to overwrite).",
        )
        return

    click.echo(f"\nWrote {count:,} {noun} to {len(written)} file(s):")
    for path in written:
        click.echo(f"  {path}")


def _convert_output_base(output: str | None, default_name: str) -> Path:
    """Return the base path 'ivert database convert' writes to, without extension.

    With no -o, it is default_name in the current directory. A -o that ends in a path
    separator or names an existing folder gets default_name inside that folder, which
    is created, with a warning, if it does not exist. Any other -o is used as given;
    export_vector.write_vector() creates its folder the same way.
    """
    if not output:
        return Path.cwd() / default_name
    if output.endswith(("/", os.sep)) or Path(output).is_dir():
        folder = Path(output)
        make_output_folder(folder)
        return folder / default_name
    return Path(output)


def _export_database_index(
    index_path: Path,
    fmt_keys: list[str],
    output: str | None,
    *,
    overwrite: bool,
    filters_given: bool,
) -> None:
    """Export an IVERT database index file as a polygon layer of granule footprints."""
    from ivert import export_vector as ev  # noqa: PLC0415 - slow import

    point_formats = [key for key in fmt_keys if key in ("xyz", "csv")]
    if point_formats:
        msg = (
            "The database index holds bounding-box polygons rather than points, so it "
            f"cannot be exported as '{', '.join(point_formats)}'. Use 'gpkg' and/or "
            "'shp' instead."
        )
        raise click.ClickException(msg)

    if filters_given:
        click.echo(
            "Note: the --classes and date options filter photons, so they do not apply "
            "to a database-index export. Exporting the whole index.",
            err=True,
        )

    gdf = ev.index_to_geodataframe(index_path)
    if len(gdf) == 0:
        msg = f"The database index is empty: {index_path}"
        raise click.ClickException(msg)

    out_base = _convert_output_base(output, "ivert_database_index")
    written = ev.write_vector_multi(
        gdf,
        out_base,
        fmt_keys,
        overwrite=overwrite,
        kind=ev.KIND_INDEX,
    )
    _echo_export_summary(written, len(gdf), "granule footprints")


def _export_single_granule(
    nc_path: Path,
    fmt_keys: list[str],
    output: str | None,
    *,
    overwrite: bool,
    class_list: list[int] | None,
    delta_time_range: tuple[float, float] | None,
) -> None:
    """Export one IVERT .nc photon granule file in its entirety."""
    from ivert import export_vector as ev  # noqa: PLC0415 - slow import

    gdf = ev.nc_to_geodataframe(nc_path, classes=class_list)
    if delta_time_range is not None:
        gdf = ev.subset_gdf_to_date_range(gdf, *delta_time_range)

    if len(gdf) == 0:
        msg = f"No photons left to export from {nc_path.name} after filtering."
        raise click.ClickException(msg)

    out_base = _convert_output_base(output, nc_path.stem)
    written = ev.write_vector_multi(gdf, out_base, fmt_keys, overwrite=overwrite)
    _echo_export_summary(written, len(gdf), "photons")


def _parse_class_codes(classes: str) -> list[int]:
    """Return the photon class codes in a -c/--classes value ('1/40/41' or '1,40,41').

    Raises:
        click.ClickException: if a code isn't an integer.

    """
    try:
        return [int(c) for c in classes.replace(",", "/").split("/") if c != ""]
    except ValueError as exc:
        msg = f"Invalid --classes value '{classes}': {exc}"
        raise click.ClickException(msg) from exc


def _granules_to_convert(
    db: "IS2Database",
    bbox: BBox | None,
    dates: tuple[int, int] | None,
) -> "pd.DataFrame":
    """Return the database index rows of the granules to convert.

    With neither a bbox nor YYYYMMDD 'dates', that is every granule holding photons.

    Raises:
        click.ClickException: if there is no database, or no granule matches.

    """
    gdf_index = db.open_gdf()
    if gdf_index is None or len(gdf_index) == 0:
        msg = (
            f"No IVERT database found (or it is empty) at: {db.db_fname}\n"
            "Run 'ivert database download <bbox>' to create one."
        )
        raise click.ClickException(msg)

    if bbox is None and dates is None:
        # Empty-tile markers hold no photons.
        granule_rows = gdf_index[~db.empty_tile_rows(gdf_index)]
    else:
        spatial = bbox if bbox is not None else (-180.0, 180.0, -90.0, 90.0)
        tmin, tmax = (
            dates if dates is not None else (_EXPORT_DATE_MIN, _EXPORT_DATE_MAX)
        )
        matches = db.query_granules((*spatial, tmin, tmax))
        granule_rows = gdf_index.iloc[0:0] if matches is None else matches

    if len(granule_rows) == 0:
        msg = "No granules found matching the requested region and/or date range."
        raise click.ClickException(msg)
    return granule_rows


def _confirm_large_convert(
    granule_rows: "pd.DataFrame",
    *,
    whole_database: bool,
    force: bool,
) -> None:
    """Warn, and ask before going on, if the granules hold a great many photons.

    Raises:
        click.Abort: if the user says not to go on.

    """
    est_photons = (
        int(granule_rows["numphotons"].sum())
        if "numphotons" in granule_rows.columns
        else 0
    )
    if est_photons < _EXPORT_WARN_PHOTON_THRESHOLD or force:
        return
    scope = "the entire database" if whole_database else "the requested region"
    click.echo(
        f"WARNING: Converting {scope} covers {len(granule_rows):,} granule(s) "
        f"with up to ~{est_photons:,} photons. This may produce very large output "
        "file(s) and take a while.",
        err=True,
    )
    if not click.confirm("\nContinue with the conversion anyway?", default=False):
        raise click.Abort


def _read_granule_photons(
    db: "IS2Database",
    granule_rows: "pd.DataFrame",
    target: _ExportTarget,
    *,
    class_list: list[int] | None,
    delta_time_range: tuple[float, float] | None,
) -> "geopandas.GeoDataFrame":
    """Read the granules' photons in the target region, classes and time range.

    Granule files missing from disk are skipped with a message.

    Raises:
        click.ClickException: if no photon is left.

    """
    import geopandas  # noqa: PLC0415 - slow import
    import pandas as pd  # noqa: PLC0415 - slow import

    from ivert import export_vector as ev  # noqa: PLC0415 - slow import

    total = len(granule_rows)
    click.echo(f"Reading {total:,} granule(s) ...")

    gdfs = []
    for i, (_, row) in enumerate(granule_rows.iterrows(), start=1):
        fpath = Path(db.granules_dir) / row["filename"]
        if not fpath.exists():
            click.echo(f"  Skipping missing granule file: {row['filename']}", err=True)
            continue

        gdf = ev.nc_to_geodataframe(fpath, classes=class_list)
        if target.bbox is not None:
            gdf = ev.subset_gdf_to_bbox(gdf, target.bbox)
        if target.geometry is not None:
            gdf = ev.subset_gdf_to_geometry(gdf, target.geometry)
        if delta_time_range is not None:
            gdf = ev.subset_gdf_to_date_range(gdf, *delta_time_range)

        if len(gdf) > 0:
            gdfs.append(gdf)

        logger.info(
            "  [%s/%s] %s: %s photons",
            i,
            total,
            row["filename"],
            f"{len(gdf):,}",
        )

    if not gdfs:
        msg = "No photons found to convert after filtering."
        raise click.ClickException(msg)

    return geopandas.GeoDataFrame(
        pd.concat(gdfs, ignore_index=True),
        crs=ev.WGS84_EPSG,
    )


@database.command("convert")
@click.argument("bbox_or_file", nargs=-1, required=False)
@click.option(
    "-of",
    "--output-format",
    "output_format",
    default="gpkg",
    show_default=True,
    metavar="FORMATS",
    help=(
        "Vector format(s) to export, drawn from 'gpkg', 'shp', 'xyz'. Pass a single "
        "format or a comma-separated combination (e.g. 'gpkg,shp')."
    ),
)
# A str, not a click.Path: a trailing separator ("-o mydir/") names a folder to
# create, and Path would drop it.
@click.option(
    "-o",
    "--output",
    "output",
    default=None,
    metavar="PATH",
    help=(
        "Output file path. The correct extension is added per format, so multiple "
        "formats share this base name. A folder (an existing one, or a path ending "
        "in '/') gets the default name inside it. Default: 'ivert_photons' in the "
        "current directory, or the input file's name when exporting a single .nc file."
    ),
)
@click.option(
    "-c",
    "--classes",
    "classes",
    default=None,
    metavar="CLASSES",
    help=(
        "Slash-separated photon class codes to include (e.g. '1/40/41'). "
        "Default: all classes. Run 'ivert classes' for the full list of codes."
    ),
)
@click.option(
    "-ds",
    "--start-date",
    "--start_date",
    "date_start",
    default=None,
    metavar="DATE",
    help=(
        "Only export photons on or after this date. Accepts any format supported by "
        "Python's dateparser library (e.g. '2023.01.01', '1 year ago'). "
        "Default: no lower date bound."
    ),
)
@click.option(
    "-de",
    "--end-date",
    "--end_date",
    "date_end",
    default=None,
    metavar="DATE",
    help=(
        "Only export photons before this date. Accepts any format supported by "
        "Python's dateparser library. Default: no upper date bound."
    ),
)
@click.option(
    "-p",
    "--projection",
    default="EPSG:4326",
    show_default=True,
    help="Horizontal projection (EPSG code) that the bounding-box coordinates are in.",
)
@click.option(
    "--wsen",
    is_flag=True,
    default=False,
    help=(
        "Treat the bounding box as W/S/E/N order (lower-left, upper-right). "
        "Default order is W/E/S/N (Xmin/Xmax/Ymin/Ymax)."
    ),
)
@click.option(
    "-ow",
    "--overwrite",
    is_flag=True,
    default=False,
    help=(
        "Overwrite existing output files. Default: skip formats whose file already "
        "exists."
    ),
)
@click.option(
    "-f",
    "--force",
    is_flag=True,
    default=False,
    help="Skip the confirmation prompt when the export is estimated to be large.",
)
def database_convert(
    bbox_or_file: tuple[str, ...],
    *,
    output_format: str,
    output: str | None,
    classes: str | None,
    date_start: str | None,
    date_end: str | None,
    projection: str,
    wsen: bool,
    overwrite: bool,
    force: bool,
) -> None:
    """Convert IVERT ICESat-2 photons to GIS vector formats.

    BBOX_OR_FILE (optional) says what to convert. It is one of:

    \b
      * nothing — convert every photon in the database
      * a 4-value bounding box in W/E/S/N order (slash-separated,
        e.g. -74/-73/40.5/41)
      * a georeferenced raster file, whose extent defines the region
      * a polygon-vector file, whose polygon(s) define the area(s) to convert
      * a single IVERT .nc photon granule, converted in its entirety
      * the IVERT database index .nc file, converted to a polygon layer of
        granule footprints (one rectangle per granule, from its data_bbox)

    The last two are auto-detected from the contents of the .nc file.

    Photon outputs carry the same per-photon fields as 'ivert database' stores
    (x, y, z, class_code, class_name, confidence, delta_time, granule_id, and
    bathy_confidence where present). The database index converts every field it
    holds per granule, and cannot be written as 'xyz' since it holds polygons
    rather than points.

    Examples:
        ivert database convert

        ivert database convert -of gpkg,shp -o bahamas_photons

        ivert database convert -- -74/-73/40.5/41 -c 40/41 -ds 2023.01.01 -de 2024.01.01

        ivert database convert coastline.gpkg -of xyz

        ivert database convert granules/ATL24_20230101_x-74y40.nc

        ivert database convert granules/_ivert_database_index.nc -of gpkg,shp

    (Note: Use the '--' delimiter to end command-line options if coordinates begin
    with a negative '-')

    """  # noqa: D301  (\b is click's no-rewrap marker; r""" would break it)
    from ivert import export_vector as ev  # noqa: PLC0415 - slow import
    from ivert import icesat2_database_v2 as is2db_mod  # noqa: PLC0415 - slow import
    from ivert.icesat2_database_v2 import (  # noqa: PLC0415 - slow import
        _yyyymmdd_to_delta_time,
    )

    # --- Parse output formats. ---
    try:
        fmt_keys = ev.normalize_format_keys(output_format, allowed=_EXPORT_FORMATS)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    # --- Parse class filter. ---
    class_list = _parse_class_codes(classes) if classes else None

    # --- Work out what was asked for. ---
    target = _resolve_export_target(list(bbox_or_file), projection, wsen=wsen)

    db = is2db_mod.IS2Database()

    # --- Parse the optional date range. ---
    dates = None
    if date_start is not None or date_end is not None:
        dates = _parse_date_range(db, date_start, date_end)
    delta_time_range = (
        None
        if dates is None
        else (_yyyymmdd_to_delta_time(dates[0]), _yyyymmdd_to_delta_time(dates[1]))
    )

    # --- A single .nc file is read straight off disk, with no database lookup. ---
    # Only the "index" and "granule" kinds have a path.
    if target.path is not None:
        if target.kind == "index":
            _export_database_index(
                target.path,
                fmt_keys,
                output,
                overwrite=overwrite,
                filters_given=bool(classes) or dates is not None,
            )
        else:
            _export_single_granule(
                target.path,
                fmt_keys,
                output,
                overwrite=overwrite,
                class_list=class_list,
                delta_time_range=delta_time_range,
            )
        return

    granule_rows = _granules_to_convert(db, target.bbox, dates)
    _confirm_large_convert(
        granule_rows,
        whole_database=target.bbox is None,
        force=force,
    )
    merged = _read_granule_photons(
        db,
        granule_rows,
        target,
        class_list=class_list,
        delta_time_range=delta_time_range,
    )

    # --- Write the requested format(s). ---
    out_base = _convert_output_base(output, "ivert_photons")
    written = ev.write_vector_multi(merged, out_base, fmt_keys, overwrite=overwrite)
    _echo_export_summary(written, len(merged), "photons")


_EXPORT_DEPRECATION = (
    "'ivert database export' is deprecated and will be removed in a later IVERT "
    "release; use 'ivert database convert' instead."
)


def _database_export_deprecated(**kwargs: object) -> None:
    """Run 'ivert database convert' under its old name, with a deprecation warning."""
    # Python hides DeprecationWarning by default, so say it on stderr as well.
    warnings.warn(_EXPORT_DEPRECATION, DeprecationWarning, stacklevel=2)
    click.echo(f"Warning: {_EXPORT_DEPRECATION}", err=True)
    callback = database_convert.callback
    if callback is None:
        msg = "'ivert database convert' has no callback."
        raise RuntimeError(msg)
    callback(**kwargs)


# 'export' was renamed 'convert', since it converts photons into other formats rather
# than exporting the database as it is (that is 'dump'). The old name still works,
# with the same options, until a later release removes it.
database.add_command(
    click.Command(
        name="export",
        callback=_database_export_deprecated,
        params=database_convert.params,
        help=(
            "Deprecated alias for 'ivert database convert', to be removed in a later "
            "IVERT release.\n\n" + inspect.cleandoc(database_convert.help or "")
        ),
        short_help="Deprecated alias for 'convert'.",
    ),
)


@database.command("dump")
@click.argument("bbox_or_file", nargs=-1, required=False)
@click.option(
    "-o",
    "--output",
    "output",
    type=click.Path(path_type=Path),
    default=None,
    metavar="PATH",
    help=(
        "The archive to write ('.zip' is added if missing), or an existing directory "
        "to write 'ivert_database_<YYYYMMDD>.zip' into. Default: that name in the "
        "current directory."
    ),
)
@click.option(
    "-ds",
    "--start-date",
    "date_start",
    default=None,
    metavar="DATE",
    help=(
        "Only dump photons on or after this date. Accepts any format supported by "
        "Python's dateparser library (e.g. '2023.01.01', '1 year ago')."
    ),
)
@click.option(
    "-de",
    "--end-date",
    "date_end",
    default=None,
    metavar="DATE",
    help="Only dump photons before this date.",
)
@click.option(
    "-p",
    "--projection",
    default="EPSG:4326",
    show_default=True,
    help="Horizontal projection (EPSG code) that the bounding-box coordinates are in.",
)
@click.option(
    "--wsen",
    is_flag=True,
    default=False,
    help=(
        "Treat the bounding box as W/S/E/N order (lower-left, upper-right). "
        "Default order is W/E/S/N (Xmin/Xmax/Ymin/Ymax)."
    ),
)
@click.option(
    "-ow",
    "--overwrite",
    is_flag=True,
    default=False,
    help="Overwrite the archive if it already exists.",
)
@click.option(
    "-f",
    "--force",
    is_flag=True,
    default=False,
    help="Skip the confirmation prompt when the dump is estimated to be large.",
)
def database_dump(
    bbox_or_file: tuple[str, ...],
    *,
    output: Path | None,
    date_start: str | None,
    date_end: str | None,
    projection: str,
    wsen: bool,
    overwrite: bool,
    force: bool,
) -> None:
    """Pack the IVERT database, or part of it, into a zip archive.

    The archive holds the database's ICESat-2 photon granule files and its
    landmasks, as they are, with a summary of what is inside. Restore it on this
    or another machine with 'ivert database restore'.

    BBOX_OR_FILE (optional) limits the dump to a region. It is one of:

    \b
      * nothing — dump the whole database
      * a 4-value bounding box in W/E/S/N order (slash-separated,
        e.g. -74/-73/40.5/41)
      * a georeferenced raster file, whose extent defines the region
      * a polygon-vector file, whose polygons are covered with rectangles
        that define the region

    Granule files and landmasks reaching outside the region (or the dates given
    with -ds/-de) are cut to it.

    Examples:
        ivert database dump -o my_database.zip

        ivert database dump -o monterey.zip -- -122.5/-121.5/36/37.2

        ivert database dump study_area.gpkg -ds 2022.01.01 -de 2023.01.01

    (Note: Use the '--' delimiter to end command-line options if coordinates begin
    with a negative '-')
    """  # noqa: D301  (\b is click's no-rewrap marker; r""" would break it)
    from ivert import database_archive  # noqa: PLC0415 - slow import
    from ivert import icesat2_database_v2 as is2db_mod  # noqa: PLC0415 - slow import

    target = _resolve_export_target(list(bbox_or_file), projection, wsen=wsen)
    if target.kind in ("granule", "index"):
        msg = (
            "'ivert database dump' takes a region (a bounding box, raster or polygon "
            "file), not a single .nc file."
        )
        raise click.UsageError(msg)

    db = is2db_mod.IS2Database()

    rects = None
    if target.geometry is not None:
        rects = is2db_mod.tile_geometry_into_bboxes(target.geometry)
    elif target.bbox is not None:
        rects = [target.bbox]

    date_range = None
    if date_start is not None or date_end is not None:
        date_range = _parse_date_range(db, date_start, date_end)

    archive_path = _dump_archive_path(output, overwrite=overwrite)
    if rects is None and not force:
        _confirm_large_dump(db)

    try:
        result = database_archive.dump(archive_path, rects, date_range, db=db)
    except database_archive.ArchiveError as exc:
        raise click.ClickException(str(exc)) from exc

    logger.info("%s", result.summary)
    size_mb = Path(result.path).stat().st_size / 1e6
    click.echo(f"Wrote {result.path} ({size_mb:,.1f} MB).")


def _dump_archive_path(output: Path | None, *, overwrite: bool) -> Path:
    """Return the archive 'ivert database dump -o' names, made absolute.

    No -o, or a directory, means ivert_database_<YYYYMMDD>.zip there, and '.zip'
    is added to a name without a suffix.

    Raises:
        click.ClickException: if the archive exists and overwrite isn't set.

    """
    default_name = (
        f"ivert_database_{datetime.datetime.now(datetime.UTC).strftime('%Y%m%d')}.zip"
    )
    if output is None:
        archive_path = Path.cwd() / default_name
    elif output.is_dir():
        archive_path = output / default_name
    elif not output.suffix:
        archive_path = output.with_name(output.name + ".zip")
    else:
        archive_path = output
    archive_path = absolute_path(archive_path)
    if archive_path.exists() and not overwrite:
        msg = f"{archive_path} already exists. Use -ow/--overwrite to replace it."
        raise click.ClickException(msg)
    return archive_path


def _confirm_large_dump(db: "IS2Database") -> None:
    """Warn before dumping a very large database whole, from its photon counts.

    Raises:
        click.Abort: if the user declines.

    """
    gdf = db.open_gdf()
    if gdf is None or len(gdf) == 0:
        return
    n_photons = int(gdf["numphotons"].sum())
    if n_photons < _EXPORT_WARN_PHOTON_THRESHOLD:
        return
    click.echo(
        f"WARNING: The database holds ~{n_photons:,} photons in "
        f"{len(gdf):,} granule files; the archive may be very large.",
        err=True,
    )
    if not click.confirm("\nContinue with the dump anyway?", default=False):
        raise click.Abort


_OVERLAP_CHOICES = {
    1: ("all", "Import everything, even where it duplicates photons already stored."),
    2: ("keep", "Keep the existing data; import only what lies outside it."),
    3: ("replace", "Import everything, and remove the existing data it overlaps."),
    4: ("cancel", "Import nothing and exit."),
}
# Overlapping boxes listed one by one before the rest are summed up in one line.
_MAX_OVERLAPS_LISTED = 20


@database.command("restore")
@click.argument("archive", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "-oo",
    "--on-overlap",
    "on_overlap",
    type=click.Choice(["all", "keep", "replace", "cancel"]),
    default=None,
    help=(
        "What to do where the archive overlaps data already in the database, "
        "instead of asking: 'all' imports everything (possibly duplicating photons), "
        "'keep' keeps the existing data and imports only what lies outside it, "
        "'replace' imports everything and removes the existing data it overlaps, "
        "'cancel' imports nothing."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help=(
        "Show what the archive holds and where it overlaps the database; change "
        "nothing."
    ),
)
def database_restore(archive: Path, *, on_overlap: str | None, dry_run: bool) -> None:
    """Unpack an 'ivert database dump' archive into the IVERT database.

    ARCHIVE is a zip written by 'ivert database dump'. Its photon granule files
    and landmasks are added to the local database, and the database index is
    rebuilt.

    If the archive covers places and dates the database already holds, IVERT
    lists the overlap and asks what to do, unless -oo/--on-overlap says. The
    archive must use the same vertical datum as the database.
    """
    from ivert import database_archive  # noqa: PLC0415 - slow import

    try:
        plan = database_archive.plan_restore(archive)
    except database_archive.ArchiveError as exc:
        raise click.ClickException(str(exc)) from exc

    logger.info("%s", plan.summary)

    mode = on_overlap
    if plan.overlaps:
        _echo_overlaps(plan.overlaps)
    elif not dry_run:
        mode = "all"

    if dry_run:
        click.echo("\nDry run: nothing was changed.")
        return

    if mode is None:
        mode = _ask_overlap_mode()
    if mode == "cancel":
        click.echo("Nothing was imported.")
        return

    try:
        result = database_archive.restore(plan, mode)
    except database_archive.ArchiveError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(_restore_report(archive, mode, result))


def _echo_overlaps(overlaps: list) -> None:
    """List where an archive overlaps the database, the first few in full."""
    click.echo(
        f"\n{len(overlaps):,} of the archive's query boxes overlap data "
        "already in the database:",
    )
    for c in overlaps[:_MAX_OVERLAPS_LISTED]:
        click.echo(
            f"  W {c[0]:g} to E {c[1]:g}, S {c[2]:g} to N {c[3]:g}, "
            f"dates {c[4]} to {c[5]}",
        )
    if len(overlaps) > _MAX_OVERLAPS_LISTED:
        click.echo(f"  ... and {len(overlaps) - _MAX_OVERLAPS_LISTED:,} more")


def _ask_overlap_mode() -> str:
    """Ask the user what 'ivert database restore' should do where data overlaps.

    Raises:
        click.UsageError: if there is no terminal to ask on.

    """
    if not _stdin_is_interactive():
        msg = (
            "The archive overlaps data already in the database. Rerun with "
            "-oo/--on-overlap all|keep|replace|cancel to say what to do."
        )
        raise click.UsageError(msg)
    click.echo("\nWhat should be done where they overlap?")
    for number, (name, text) in _OVERLAP_CHOICES.items():
        click.echo(f"  {number}) {name}: {text}")
    choice = click.prompt(
        "Choose",
        type=click.IntRange(1, len(_OVERLAP_CHOICES)),
        default=4,
    )
    return _OVERLAP_CHOICES[choice][0]


def _restore_report(archive: Path, mode: str, result: "RestoreResult") -> str:
    """Return the line saying what 'ivert database restore' did."""
    parts = [f"{result.granules_added:,} granule files added"]
    if result.granules_clipped:
        parts.append(f"{result.granules_clipped:,} clipped to what the database lacked")
    if result.granules_skipped:
        parts.append(f"{result.granules_skipped:,} skipped as already present")
    if result.existing_removed:
        parts.append(
            f"{result.existing_removed:,} existing files replaced "
            f"({result.existing_clipped:,} of them kept outside the archive's area)",
        )
    parts.append(f"{result.landmasks_added:,} landmask tiles added")
    return (
        f"Restored {Path(archive).name} ({mode}): {'; '.join(parts)}. "
        f"The database index now lists {result.n_index_records:,} granule files."
    )


###############################################################
# cache
###############################################################


def _folder_to_clear(folder: Path, setting: str) -> Path:
    """Return the full path of a folder a delete command is about to clear.

    Refuses a folder that is the home folder or a filesystem root, or that depends
    on where IVERT is run: an empty, '.' or other relative setting, which a user
    config file can hold, names a folder under the current one.

    Raises:
        click.ClickException: if the folder is one of those.

    """
    if not folder.is_absolute():
        msg = (
            f"'{setting}' is set to '{folder}', a folder relative to wherever IVERT is "
            f"run, so IVERT won't clear it. Set it to a full path with 'ivert "
            f"options {setting}=<path>'."
        )
        raise click.ClickException(msg)
    resolved = folder.resolve()
    if resolved in (Path.home().resolve(), Path(resolved.anchor)):
        msg = (
            f"'{setting}' is set to {resolved}, so IVERT won't clear it. Set it "
            f"to IVERT's own folder with 'ivert options {setting}=<path>'."
        )
        raise click.ClickException(msg)
    return resolved


def _cache_dir() -> Path:
    """Return the configured cache directory path."""
    return Path(Config().cache_directory)


def _fmt_size(nbytes: float) -> str:
    """Format a byte count as a human-readable string."""
    for unit in ("B", "KB", "MB", "GB"):
        if nbytes < _KIB:
            return f"{nbytes:.1f} {unit}"
        nbytes /= _KIB
    return f"{nbytes:.1f} TB"


@ivert_cli.group("cache", invoke_without_command=True)
@click.pass_context
def cache(ctx: click.Context) -> None:
    """Manage the IVERT local file cache.

    Run 'ivert cache <subcommand> --help' for details.
    """
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@cache.command("list")
def cache_list() -> None:
    """Show the number of files and total size of the cache."""
    import tabulate as tabulate_mod  # noqa: PLC0415 - slow import

    cache_dir = _cache_dir()
    if not cache_dir.is_dir():
        click.echo(f"Cache directory does not exist: {cache_dir}")
        return

    # Collect per-top-level-subdir stats, plus a bucket for loose root files.
    subdir_stats = {}  # name -> [file_count, total_bytes]
    for entry in sorted(cache_dir.iterdir(), key=lambda e: e.name):
        if entry.is_dir() and not entry.is_symlink():
            count, size = 0, 0
            for dirpath, _, filenames in entry.walk():
                for fn in filenames:
                    count += 1
                    size += (dirpath / fn).stat().st_size
            subdir_stats[entry.name] = [count, size]
        elif entry.is_file() and not entry.is_symlink():
            subdir_stats.setdefault("(root)", [0, 0])
            subdir_stats["(root)"][0] += 1
            subdir_stats["(root)"][1] += entry.stat().st_size

    if not subdir_stats:
        click.echo(f"Cache is empty: {cache_dir}")
        return

    total_files = sum(v[0] for v in subdir_stats.values())
    total_bytes = sum(v[1] for v in subdir_stats.values())

    rows = [
        [name, f"{stats[0]:,}", _fmt_size(stats[1])]
        for name, stats in subdir_stats.items()
    ]
    rows.append(["TOTAL", f"{total_files:,}", _fmt_size(total_bytes)])
    click.echo(
        tabulate_mod.tabulate(
            rows,
            headers=["Subdirectory", "Files", "Size"],
            tablefmt="simple",
        ),
    )
    click.echo(f"\nCache directory: {cache_dir}")


@cache.command("delete")
@click.option(
    "-y",
    "--yes",
    "-f",
    "--force",
    "force",
    is_flag=True,
    default=False,
    help="Skip the confirmation prompt.",
)
def cache_delete(*, force: bool) -> None:
    """Delete all files in the IVERT cache directory."""
    cache_dir = _folder_to_clear(_cache_dir(), "cache_directory")
    if not cache_dir.is_dir():
        click.echo(f"Cache directory does not exist: {cache_dir}")
        return

    if not force:
        click.confirm(f"Delete all contents of {cache_dir}?", abort=True)

    deleted_files, deleted_dirs = 0, 0
    for entry in cache_dir.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            deleted_files += sum(len(files) for _, _, files in entry.walk())
            shutil.rmtree(entry)
            deleted_dirs += 1
        else:
            entry.unlink()
            deleted_files += 1

    click.echo(
        f"Deleted {deleted_files} file(s) in {deleted_dirs} subfolder(s) and the "
        f"top level of {cache_dir}",
    )


###############################################################
# validate
###############################################################

_EXCLUDE_VECTOR_EXTENSIONS = (".shp", ".geojson", ".gpkg")


def _parse_exclude_spec(value: str, *, wsen: bool = False) -> BBox | Path:
    """Parse one -ex/--exclude value into a (minx, miny, maxx, maxy) box or a path.

    Accepts either a 4-value slash-separated bounding box or a path to a
    .shp/.geojson/.gpkg vector file of polygons. Bounding-box coordinates are in the
    DEM's own horizontal CRS. By default the four values are given in W/E/S/N order
    (minx/maxx/miny/maxy); pass wsen=True to interpret them in W/S/E/N order
    (minx/miny/maxx/maxy). Either way, a (minx, miny, maxx, maxy) tuple is returned.
    """
    parts = value.split("/")
    if len(parts) == _CLI_BBOX_VALUES:
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            pass
        else:
            if wsen:
                # W/S/E/N → minx, miny, maxx, maxy
                minx, miny, maxx, maxy = nums
            else:
                # W/E/S/N → minx, maxx, miny, maxy
                minx, maxx, miny, maxy = nums
            return (minx, miny, maxx, maxy)

    path = Path(value)
    if not path.exists():
        msg = (
            f"Invalid --exclude value '{value}': not a 4-value bounding box "
            "and not an existing file path."
        )
        raise click.ClickException(msg)
    ext = path.suffix.lower()
    if ext not in _EXCLUDE_VECTOR_EXTENSIONS:
        msg = (
            f"Invalid --exclude file '{value}': expected one of "
            f"{', '.join(_EXCLUDE_VECTOR_EXTENSIONS)}."
        )
        raise click.ClickException(msg)
    return path


def _manifest_option_values(
    ctx: click.Context,
    manifest_file: Path,
) -> dict[str, object]:
    """Return manifest values for the tracked options not given on the command line.

    Options the manifest lacks take their command-line values, or else their defaults
    with a warning for each; unrecognized options in the manifest are warned about and
    asked about before going on (see manifest.reconcile_options()).
    """
    from ivert import manifest as manifest_module  # noqa: PLC0415 - slow import

    manifest_version, manifest_options = manifest_module.read_manifest(manifest_file)
    params = manifest_module.tracked_params(ctx.command)
    manifest_options = manifest_module.reconcile_options(
        manifest_file,
        manifest_version,
        manifest_options,
        params,
        ivert_version,
        interactive=_stdin_is_interactive(),
        current_values=ctx.params,
        command_line={
            name
            for name in params
            if ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE
        },
    )
    logger.info("Using settings from manifest %s", manifest_file)
    return {
        name: manifest_module.parse_option(ctx, params[name], raw, manifest_file)
        for name, raw in manifest_options.items()
        if ctx.get_parameter_source(name) != ParameterSource.COMMANDLINE
    }


def _real_dem_path(dem_name: str) -> str:
    """Return a DEM path, or a subdataset string's file, as the real path on disk.

    Symlinks are followed, so a symlinked folder followed by '..' gives the folder the
    system actually used rather than the one the text names. A subdataset string keeps
    its driver and variable around the resolved file ('NETCDF:"/abs/dem.nc":elev').
    """
    from ivert.utils import dem_source  # noqa: PLC0415 - slow import

    file_part = dem_source.dem_file_path(dem_name)
    real = str(Path(file_part).resolve())
    return real if file_part == dem_name else dem_name.replace(file_part, real, 1)


def _write_run_manifest(
    path: Path,
    options: dict[str, object],
    inputs: list[str],
    outdir: Path,
    *,
    num_reused: int = 0,
    num_dems: int = 1,
) -> None:
    """Write a run's manifest, warning first if it replaces one with different settings.

    Without --overwrite, DEMs that already have results are reused rather than
    re-validated, so their results still reflect the old manifest's settings. The
    warning is only given when 'num_reused' of the run's 'num_dems' DEMs are reused.
    """
    from ivert import manifest as manifest_module  # noqa: PLC0415 - slow import

    if num_reused and Path(path).exists():
        old_options = manifest_module.read_manifest_options(path)
        new_options = {k: manifest_module.format_value(v) for k, v in options.items()}
        if old_options is not None and old_options != new_options:
            changed = sorted(
                k
                for k in set(old_options) | set(new_options)
                if old_options.get(k) != new_options.get(k)
            )
            logger.warning(
                "The settings of this run differ from those in %s (%s). %d of %d DEMs "
                "already have results, which will be reused, not re-validated with the "
                "new settings; use -ow/--overwrite to redo them.",
                path,
                ", ".join(changed),
                num_reused,
                num_dems,
            )

    # The real paths, symlinks followed: what the system used, which a path collapsed as
    # text can miss when a symlinked folder is followed by '..'.
    run_info = {
        "command": shlex.join(["ivert", *sys.argv[1:]]),
        "inputs": [_real_dem_path(f) for f in inputs],
        "outdir": str(Path(outdir).resolve()),
    }
    manifest_module.write_manifest(path, ivert_version, options, run_info)
    logger.info("Wrote run manifest %s", path)


def _check_projection_vdatum(projection: str) -> None:
    """Check a -p/--projection value, and the vertical datum it may carry.

    It is checked once, rather than failing on every DEM. It may carry a vertical datum
    ('EPSG:6893', 'EPSG:4326+3855', 'EPSG:4326+vdatum:mllw'); -V/--vdatum, if given,
    overrides that part when each DEM is validated.

    Raises:
        click.ClickException: if the projection or its vertical datum can't be used.

    """
    _, proj_vert = _check_projection_option(projection)
    if proj_vert is None:
        return
    resolved_proj_vert = vdatum_lookup.resolve_vdatum(proj_vert)
    if resolved_proj_vert is None:
        msg = (
            f"The vertical datum '{proj_vert}' in -p/--projection "
            f"'{projection}' is not recognised."
        )
        raise click.ClickException(msg)
    try:
        vdatum_lookup.check_vdatum(resolved_proj_vert)
    except ValueError as exc:
        msg = (
            f"The vertical datum '{proj_vert}' in -p/--projection "
            f"'{projection}' can't be used: {exc}"
        )
        raise click.ClickException(msg) from exc


def _resolve_vdatum_option(vdatum: str) -> str | None:
    """Return a -V/--vdatum value as a reference transformez takes; None if not given.

    Common datum names ('navd88', 'mllw') become references such as 'EPSG:5703' and
    'vdatum:mllw'.

    Raises:
        click.ClickException: if the datum isn't recognised or transformez can't use it.

    """
    if vdatum == "NONE_PROVIDED":
        return None
    resolved = vdatum_lookup.resolve_vdatum(vdatum)
    if resolved is None:
        msg = (
            f"Unrecognised vertical datum '{vdatum}'. "
            "Provide an EPSG code (e.g. 'EPSG:5703', '5703') or a known short name "
            "(e.g. 'navd88', 'egm2008', 'mllw'). "
            "Run 'ivert validate --list-vdatums' to see all recognised names."
        )
        raise click.ClickException(msg)
    try:
        vdatum_lookup.check_vdatum(resolved)
    except ValueError as exc:
        msg = f"Vertical datum '{vdatum}' can't be used: {exc}"
        raise click.ClickException(msg) from exc
    return resolved


def _parse_ndv(ndv: str | None) -> float | None:
    """Return an --ndv value as a float ('nan' is NaN), or None if not given.

    Raises:
        click.ClickException: if it isn't a number.

    """
    if ndv is None:
        return None
    if str(ndv).lower() == "nan":
        return float("nan")
    try:
        return float(ndv)
    except ValueError:
        msg = f"Invalid --ndv value '{ndv}'. Provide a number or 'nan'."
        raise click.ClickException(msg) from None


def _export_formats_override(export_formats: str | None) -> str | list[str] | None:
    """Return an --export-formats value as validate_dem's export_error_formats.

    None means "use the config default"; an explicit 'none' or empty value is [], for
    "skip error exports for this run".
    """
    if export_formats is None:
        return None
    if str(export_formats).strip().lower() in ("none", ""):
        return []
    return export_formats


def _expand_inputs(files_or_directory: tuple[str, ...]) -> list[str]:
    """Expand any glob patterns the shell left unexpanded (e.g., quoted patterns).

    A pattern matching nothing is kept as it is.

    Raises:
        click.ClickException: if there are no inputs.

    """
    expanded = []
    for f in files_or_directory:
        # A user-supplied pattern, possibly absolute, which Path.glob rejects.
        matches = glob.glob(f)  # noqa: PTH207
        expanded.extend(matches or [f])

    if not expanded:
        msg = "No input files or directory found."
        raise click.ClickException(msg)
    return expanded


def _check_single_input_exists(expanded: list[str]) -> None:
    """Stop with a clear error if the only input given doesn't exist.

    Several inputs are left to the collection, which skips any it can't read.

    Raises:
        click.ClickException: if the one input, or the file a subdataset string
            names, doesn't exist.

    """
    from ivert.utils import dem_source  # noqa: PLC0415 - slow import

    if len(expanded) == 1 and not Path(dem_source.dem_file_path(expanded[0])).exists():
        msg = f"{expanded[0]} does not exist."
        raise click.ClickException(msg)


def _validation_classes(classes: str, *, buildings: bool) -> list[int]:
    """Return the sorted photon class codes to validate with, buildings added if asked.

    Raises:
        click.ClickException: if a code isn't an integer, or there are none.

    """
    class_list = _parse_class_codes(str(classes))
    if not class_list:
        msg = (
            "--classes must name at least one photon class code. "
            "Run 'ivert classes' for the full list of codes."
        )
        raise click.ClickException(msg)
    if buildings:
        class_list.append(BUILDINGS)
    return sorted(set(class_list))


def _ensure_photon_database() -> None:
    """Fail early, and legibly, if there is no photon database to validate against.

    If the granules are on disk but the index file isn't, this rebuilds it.

    Raises:
        click.ClickException: if there is no database.

    """
    from ivert import icesat2_database_v2 as is2db_mod  # noqa: PLC0415 - slow import

    try:
        is2db_mod.IS2Database().ensure_index_exists()
    except is2db_mod.DatabaseNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc


def _results_dir(dem_input: str | list[str], outdir: Path) -> Path:
    """Return the output directory, a relative one resolved against the DEMs' directory.

    That is the folder of a DEM file (or a subdataset string's file), the directory
    itself, or for a list the folder of its first DEM, rather than the current working
    directory.
    """
    from ivert.utils import dem_source  # noqa: PLC0415 - slow import

    if Path(outdir).is_absolute():
        return outdir
    if isinstance(dem_input, list):
        dem_dir = absolute_path(dem_source.dem_file_path(dem_input[0])).parent
    elif Path(dem_input).is_dir():
        dem_dir = absolute_path(dem_input)
    else:
        dem_dir = absolute_path(dem_source.dem_file_path(dem_input)).parent
    return dem_dir / outdir


def _run_validate(
    files_or_directory: tuple[str, ...],
    *,
    vdatum: str,
    region_name: str | None,
    include_photons: bool,
    measure_coverage: bool,
    band_num: int,
    outlier_sd_threshold: float,
    classes: str,
    min_photons: int,
    buildings: bool,
    confidence_level: int,
    bathy_confidence: float,
    outdir: Path | None = None,
    ndv: str | None = None,
    export_formats: str | None = None,
    overwrite: bool = False,
    exclude_zones: list[BBox | Path] | None = None,
    minimum_coverage_pct: float | None = None,
    minimum_coverage_pct_land: float | None = None,
    minimum_coverage_pct_bathy: float | None = None,
    bathy_filter_settings: "BathyFilterSettings | None" = None,
    manifest_options: dict[str, object] | None = None,
    variable: str | None = None,
    projection: str | None = None,
) -> None:
    """Run validate_dem for one input file, or validate_list_of_dems for several.

    'manifest_options' maps each tracked option to its value for this run. It is written
    out as the run's manifest, with the values resolved here filled in, but only if
    there is validation work to do.
    """
    from ivert import manifest as manifest_module  # noqa: PLC0415 - slow import
    from ivert import validate_dem as vd_module  # noqa: PLC0415 - slow import
    from ivert import (  # noqa: PLC0415 - slow import
        validate_dem_collection as vdc_module,
    )
    from ivert.utils import dem_source  # noqa: PLC0415 - slow import

    if projection is not None:
        _check_projection_vdatum(projection)
    # None lets the DEMs' own metadata give their vertical datum.
    dem_vdatum = _resolve_vdatum_option(vdatum)
    ndv_float = _parse_ndv(ndv)
    export_error_formats = _export_formats_override(export_formats)

    if outdir is None:
        # Config keeps this setting relative, so it resolves against each DEM's
        # directory rather than the config file's.
        outdir = Path(Config().ivert_results_subdir)

    expanded = _expand_inputs(files_or_directory)
    _check_single_input_exists(expanded)
    class_list = _validation_classes(classes, buildings=buildings)

    if manifest_options is not None:
        if export_error_formats is None:
            export_error_formats_resolved = Config().export_error_formats
        else:
            export_error_formats_resolved = export_error_formats
        manifest_options = {
            **manifest_options,
            "vdatum": dem_vdatum,
            "classes": "/".join(str(c) for c in class_list),
            "export_formats": ",".join(
                vd_module.normalize_export_formats(export_error_formats_resolved),
            )
            or "none",
        }

    _ensure_photon_database()

    if len(expanded) == 1 and Path(dem_source.dem_file_path(expanded[0])).is_file():
        # A multi-variable file (e.g. NetCDF) becomes the subdataset string of the
        # variable to validate. Raises DEMVariableError if there isn't one, and
        # DEMNotGeoreferencedError if GDAL finds no geotransform for it.
        dem_name = dem_source.resolve_dem_source(expanded[0], variable)
        dem_source.check_georeferenced(dem_name)
        # validate_dem uses output_dir as-is, so resolve it here.
        single_outdir = _results_dir(dem_name, outdir)
        if manifest_options is not None and vd_module.dem_needs_validation(
            dem_name,
            single_outdir,
            include_photons=include_photons,
            overwrite=overwrite,
        ):
            _write_run_manifest(
                manifest_module.manifest_path(single_outdir, dem_name=dem_name),
                manifest_options,
                expanded,
                single_outdir,
            )
        vd_module.validate_dem(
            dem_name,
            output_dir=single_outdir,
            dem_vertical_datum=dem_vdatum,
            dem_projection=projection,
            dem_ndv=ndv_float,
            classes=class_list,
            band_num=band_num,
            outliers_sd_threshold=outlier_sd_threshold,
            include_photon_level_validation=include_photons,
            location_name=region_name,
            measure_coverage=measure_coverage,
            min_coverage_pct=minimum_coverage_pct,
            min_coverage_pct_land=minimum_coverage_pct_land,
            min_coverage_pct_bathy=minimum_coverage_pct_bathy,
            min_photons_per_cell=min_photons,
            min_confidence_level=confidence_level,
            min_bathy_confidence=bathy_confidence,
            bathy_filter_settings=bathy_filter_settings,
            overwrite=overwrite,
            export_error_formats=export_error_formats,
            exclude_zones=exclude_zones,
        )
    else:
        dem_input = expanded[0] if len(expanded) == 1 else expanded
        multi_outdir = _results_dir(dem_input, outdir)
        if manifest_options is not None:
            to_validate, reused = vdc_module.dems_needing_validation(
                dem_input,
                multi_outdir,
                include_photons=include_photons,
                overwrite=overwrite,
                variable=variable,
            )
            if to_validate:
                _write_run_manifest(
                    manifest_module.manifest_path(multi_outdir),
                    manifest_options,
                    expanded,
                    multi_outdir,
                    num_reused=len(reused),
                    num_dems=len(to_validate) + len(reused),
                )
        try:
            vdc_module.validate_list_of_dems(
                dem_input,
                output_dir=multi_outdir,
                input_vdatum=dem_vdatum,
                dem_projection=projection,
                dem_ndv=ndv_float,
                classes=class_list,
                band_num=band_num,
                variable=variable,
                place_name=region_name,
                include_photon_validation=include_photons,
                measure_coverage=measure_coverage,
                min_coverage_pct=minimum_coverage_pct,
                min_coverage_pct_land=minimum_coverage_pct_land,
                min_coverage_pct_bathy=minimum_coverage_pct_bathy,
                min_photons_per_cell=min_photons,
                outliers_sd_threshold=outlier_sd_threshold,
                min_confidence_level=confidence_level,
                min_bathy_confidence=bathy_confidence,
                bathy_filter_settings=bathy_filter_settings,
                overwrite=overwrite,
                export_error_formats=export_error_formats,
                exclude_zones=exclude_zones,
            )
        except vdc_module.DEMsFailedError:
            # The failed DEMs were already logged, each as it failed and all at the end.
            sys.exit(1)


@ivert_cli.command("validate")
@click.argument("files_or_directory", nargs=-1, required=False)
@click.option(
    "-m",
    "--manifest",
    "manifest",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    metavar="FILE",
    help=(
        "Run with the settings recorded in an IVERT manifest, the "
        "'ivert_manifest.ini' (or '<dem>_ivert_manifest.ini') file that every "
        "validation writes into its output directory. Options given on the command "
        "line override the manifest's values. The manifest's input files and output "
        "directory are not used: name the DEMs (and -o) as usual."
    ),
)
@click.option(
    "-V",
    "--vdatum",
    default="NONE_PROVIDED",
    show_default=False,
    help=(
        "Vertical datum of the input DEM(s). Accepts an EPSG code "
        "('EPSG:5703', '5703'), a common short name ('navd88', 'egm2008', "
        "'mllw', …), or a transformez reference ID ('vdatum:mllw'). Tidal names "
        "are passed to transformez as its own IDs. If omitted, IVERT reads the datum "
        "from the DEM metadata header. Use --list-vdatums to see all "
        "recognised names."
    ),
)
@click.option(
    "--list-vdatums",
    is_flag=True,
    default=False,
    help=(
        "Print all recognised vertical datum names and what they resolve to, then exit."
    ),
)
@click.option(
    "-n",
    "--name",
    "--region-name",
    "region_name",
    default=None,
    show_default=False,
    help=(
        "Name of the region being validated. For a single DEM, appears on its "
        "plot (defaults to the DEM filename). For a collection, appears only on "
        "the collection-level summary plot; individual DEM plots always use "
        "their filenames."
    ),
)
@click.option(
    "-ph",
    "--include-photons",
    "include_photons",
    is_flag=True,
    default=False,
    help=(
        "Return a point database of individual ICESat-2 photons used to validate "
        "each DEM, in addition to the normal .h5 and .tif results outputs."
    ),
)
@click.option(
    "-mc",
    "--measure-coverage",
    "measure_coverage",
    is_flag=True,
    default=False,
    help=(
        "Measure relative photon coverage per grid cell (fraction of 15x15 "
        "sub-regions containing photons). Useful for post-processing "
        "coarse-resolution DEMs where sampling bias may matter."
    ),
)
@click.option(
    "-mcp",
    "--minimum-coverage-pct",
    "minimum_coverage_pct",
    type=click.FloatRange(0, 100),
    default=None,
    help=(
        "Only validate grid cells whose measured coverage is at or above this "
        "percentage (0-100); lower-coverage cells are dropped from the results, "
        "statistics, and plots. Applies to every cell unless -mcpl or -mcpb sets "
        "a threshold for that type of cell. Turns on -mc/--measure-coverage."
    ),
)
@click.option(
    "-mcpl",
    "--minimum-coverage-pct-land",
    "minimum_coverage_pct_land",
    type=click.FloatRange(0, 100),
    default=None,
    help=(
        "Like -mcp, but only for land cells (cells with no bathymetry photons), "
        "overriding -mcp for them. Turns on -mc/--measure-coverage."
    ),
)
@click.option(
    "-mcpb",
    "--minimum-coverage-pct-bathy",
    "minimum_coverage_pct_bathy",
    type=click.FloatRange(0, 100),
    default=None,
    help=(
        "Like -mcp, but only for bathymetry cells (cells with any bathymetry "
        "photons), overriding -mcp for them. Bathymetry cells are usually far "
        "sparser than land cells, so they often need a lower threshold. "
        "Turns on -mc/--measure-coverage."
    ),
)
@click.option(
    "-bn",
    "--band-num",
    "band_num",
    type=int,
    default=1,
    show_default=True,
    help="Raster band to validate in each DEM (1-indexed). Other bands are ignored.",
)
@click.option(
    "-p",
    "--projection",
    "projection",
    type=str,
    default=None,
    help=(
        "CRS of the DEM(s): horizontal ('EPSG:26910'), or compound to give the "
        "vertical datum too ('EPSG:6893', 'EPSG:4326+3855', 'EPSG:4326+vdatum:mllw'). "
        "Required for a DEM with no CRS of its own. Overrides the DEM's own CRS, with "
        "a warning, if it differs. -V/--vdatum overrides its vertical part, with a "
        "warning."
    ),
)
@click.option(
    "--variable",
    "variable",
    type=str,
    default=None,
    help=(
        "Variable to validate in a NetCDF (.nc, .nc4) or HDF5 (.h5, .hdf5) DEM file: "
        "a name ('elev') or, for HDF5, a path within the file ('grid/elev'). By "
        "default a file's only variable is used; a file with several is searched for "
        "'elev', 'elevation' and then 'z'. A file without the variable is an error: a "
        "single-DEM run stops, and a multi-DEM run skips that file. Ignored for other "
        "formats."
    ),
)
@click.option(
    "-sd",
    "--outlier-sd",
    "outlier_sd_threshold",
    type=float,
    default=2.5,
    show_default=True,
    help=(
        "Standard-deviation threshold for outlier filtering. Errors more than "
        "this many SDs from the mean are treated as noise and removed. "
        "Use -1 to disable outlier filtering."
    ),
)
@click.option(
    "-c",
    "--classes",
    "classes",
    default="1/6/40",
    show_default=True,
    metavar="CLASSES",
    help=(
        "ICESat-2 photon classes to validate against, slash-separated (e.g. "
        "'1/40'). Photons in any other class are excluded before the elevation "
        "statistics are computed. Run 'ivert classes' for the full list of codes."
    ),
)
@click.option(
    "-mp",
    "--min-photons",
    "min_photons",
    type=click.IntRange(1, None),
    default=3,
    show_default=True,
    help=(
        "Minimum number of photons a grid cell must contain to be validated. "
        "Cells with fewer photons are omitted from the results entirely. Cells "
        "with 5 or more photons have their outliers trimmed to the interdecile "
        "range; cells below that use every photon they contain."
    ),
)
@click.option(
    "-b",
    "--buildings",
    is_flag=True,
    default=False,
    help=(
        "Include building-class photons (class 7) in validation, on top of "
        "-c/--classes."
    ),
)
@click.option(
    "-cl",
    "--confidence-level",
    "confidence_level",
    type=click.IntRange(1, 4),
    default=4,
    show_default=True,
    help=(
        "Minimum ATL03 signal confidence level to use (1-4). Photons below this "
        "level are excluded from validation. "
        "1=low (keep all), 2=medium, 3=high, 4=very-high. Not applied to "
        "bathy-floor (class 40) photons; see -bc."
    ),
)
@click.option(
    "-bc",
    "--bathy-confidence",
    "bathy_confidence",
    type=click.FloatRange(0.0, 1.0),
    default=0.90,
    show_default=True,
    help=(
        "Minimum ATL24 bathymetry confidence to use (0.0-1.0). "
        "Bathy-floor photons (class 40) below this confidence are excluded "
        "from validation."
    ),
)
@click.option(
    "-bf",
    "--bathy-filters",
    "bathy_filters",
    default=None,
    metavar="RULES",
    help=(
        "Comma-separated filters that remove misclassified bathy-floor (class 40) "
        "photons: 'deep' (reference bathymetry too deep for ICESat-2), 'offshore' "
        "(near-surface returns far from the coast), 'reference' (much shallower than "
        "the reference bathymetry), 'land' (below sea level on land). 'none' turns "
        "them off. Overrides the 'bathy_filters' setting (default: all four)."
    ),
)
@click.option(
    "--bathy-max-depth",
    type=click.FloatRange(min=0),
    default=None,
    metavar="M",
    help="'deep' filter: depth past which ICESat-2 cannot see the seafloor. "
    "Overrides 'bathy_max_depth_m'.",
)
@click.option(
    "--bathy-ref-window",
    type=click.FloatRange(min=0),
    default=None,
    metavar="M",
    help="'deep' filter: radius searched for the shallowest reference cell. "
    "Overrides 'bathy_ref_window_m'.",
)
@click.option(
    "--bathy-near-surface",
    type=click.FloatRange(min=0),
    default=None,
    metavar="M",
    help="'offshore' filter: photons less than this far below sea level (the EGM2008 "
    "geoid, which ignores the tide) are near-surface. Raise in macrotidal areas. "
    "Overrides 'bathy_near_surface_m'.",
)
@click.option(
    "--bathy-min-coast-dist",
    type=click.FloatRange(min=0),
    default=None,
    metavar="M",
    help="'offshore' filter: only photons farther than this from the coastline. "
    "Overrides 'bathy_min_coast_dist_m'.",
)
@click.option(
    "--bathy-ref-tolerance",
    type=click.FloatRange(min=0),
    default=None,
    metavar="M",
    help="'reference' filter: how much shallower than the reference a photon may be. "
    "Overrides 'bathy_ref_tolerance_m'.",
)
@click.option(
    "--bathy-land-max-below-sl",
    type=click.FloatRange(min=0),
    default=None,
    metavar="M",
    help="'land' filter: how far below sea level a photon on land may be. "
    "Overrides 'bathy_land_max_below_sl_m'.",
)
@click.option(
    "--bathy-offshore-min-ref-depth",
    default=None,
    metavar="M",
    help="'offshore' filter: apply only where the reference is also deeper than this, "
    "to protect shallow shelves and banks. 'none' applies it at any depth. "
    "Overrides 'bathy_offshore_min_ref_depth_m' (default: 10).",
)
@click.option(
    "--bathy-ref-raster",
    default=None,
    metavar="FILE",
    help="Reference bathymetry raster for the filters, in metres relative to EGM2008, "
    "instead of ETOPO 2022. 'none' uses ETOPO. Overrides 'bathy_ref_raster'.",
)
@click.option(
    "-o",
    "--outdir",
    type=click.Path(path_type=Path),
    default=None,
    metavar="DIR",
    help=(
        "Output directory for validation results. Relative paths are resolved "
        "relative to the input DEM's directory. Defaults to the "
        "'ivert_results_subdir' setting (run 'ivert options list' to view)."
    ),
)
@click.option(
    "--ndv",
    default=None,
    metavar="VALUE",
    help=(
        "No-data value to exclude from DEM pixels before validation. "
        "Accepts a number (e.g. -9999) or 'nan' for IEEE floating-point NaN. "
        "Overrides any no-data value in the DEM file header. "
        "If not set, the header value for the band being validated is used, "
        "falling back to the config default (dem_default_ndv). For packed "
        "(scale/offset) DEMs, give the value as stored in the file."
    ),
)
@click.option(
    "-ef",
    "--export-formats",
    "export_formats",
    default=None,
    metavar="FORMATS",
    help=(
        "Comma-separated GIS formats to export the per-cell errors into, drawn from "
        "'tif', 'gpkg', 'shp', 'xyz'. Overrides the 'export_error_formats' setting "
        "for this run only. Pass 'none' (or an empty string) to skip error exports."
    ),
)
@click.option(
    "-ow",
    "--overwrite",
    is_flag=True,
    default=False,
    help=(
        "Redo the validation and overwrite existing output files, even if the "
        "validation has already completed (or partially completed) for this DEM. "
        "Default: reuse existing interim/output files and skip work that's already "
        "done."
    ),
)
@click.option(
    "-ex",
    "--exclude",
    "exclude",
    multiple=True,
    metavar="BBOX_OR_FILE",
    help=(
        "Exclude ICESat-2 photons falling within a zone before validation. Repeatable "
        "(use multiple times to combine zones). Each use takes either a 4-value "
        "slash-separated bounding box in the DEM's own projection (W/E/S/N order, "
        "minx/maxx/miny/maxy; use --wsen for W/S/E/N order), or a path to a vector "
        "file (.shp, .geojson, .gpkg) containing exclusion polygon(s)."
    ),
)
@click.option(
    "--wsen",
    is_flag=True,
    default=False,
    help=(
        "Treat -ex/--exclude bounding boxes as W/S/E/N order (minx/miny/maxx/maxy). "
        "Default order is W/E/S/N (minx/maxx/miny/maxy)."
    ),
)
def validate(
    files_or_directory: tuple[str, ...],
    *,
    vdatum: str,
    list_vdatums: bool,
    region_name: str | None,
    include_photons: bool,
    measure_coverage: bool,
    minimum_coverage_pct: float | None,
    minimum_coverage_pct_land: float | None,
    minimum_coverage_pct_bathy: float | None,
    band_num: int,
    variable: str | None,
    projection: str | None,
    outlier_sd_threshold: float,
    classes: str,
    min_photons: int,
    buildings: bool,
    confidence_level: int,
    bathy_confidence: float,
    bathy_filters: str | None,
    bathy_max_depth: float | None,
    bathy_ref_window: float | None,
    bathy_near_surface: float | None,
    bathy_min_coast_dist: float | None,
    bathy_ref_tolerance: float | None,
    bathy_land_max_below_sl: float | None,
    bathy_offshore_min_ref_depth: str | None,
    bathy_ref_raster: str | None,
    outdir: Path | None,
    ndv: str | None,
    export_formats: str | None,
    overwrite: bool,
    exclude: tuple[str, ...],
    wsen: bool,
    manifest: Path | None,
) -> None:
    """Validate one or more DEMs against ICESat-2 photon data.

    FILES_OR_DIRECTORY can be one or more DEM raster paths, a directory, or a
    glob pattern (e.g., `data/ncei*.tif`). With a directory or several files,
    only rasters ending in .tif, .tiff, .vrt, .nc, .nc4, .img, .asc, .bag, .grd,
    .flt, .h5 or .hdf5 are used (any case), so sidecar files and IVERT's own
    results files are skipped.

    Example: ivert validate mydem.tif -V navd88 -n "Oregon Coast"

    Each run that validates anything writes a manifest of its settings into the
    output directory; pass it back with -m/--manifest to repeat them.

    The exit status is 0 only if every DEM was validated, in this run or an
    earlier one. If any DEM failed, in this run or an earlier one that left an
    error marker, the others are still validated and summarized, and the exit
    status is 1.
    """
    # Snapshot the option values before anything below changes them.
    option_values = dict(locals())

    if list_vdatums:
        click.echo(
            "Recognised vertical datum names (reference → common names, "
            "description):\n",
        )
        for reference, names in vdatum_lookup.list_vdatums().items():
            aliases = ", ".join(f"'{a}'" for a in sorted(names, key=len))
            description = vdatum_lookup.describe_vdatum(reference)
            desc_str = f"  — {description}" if description else ""
            click.echo(f"  {reference:<12}  {aliases}{desc_str}")
        return

    if not files_or_directory:
        msg = "Missing argument 'FILES_OR_DIRECTORY'."
        raise click.UsageError(msg)

    if manifest is not None:
        # Re-run with the manifest's values filled in under the command-line ones.
        ctx = click.get_current_context()
        option_values.update(_manifest_option_values(ctx, manifest))
        option_values["manifest"] = None
        callback = validate.callback
        if callback is None:
            msg = "'ivert validate' has no callback."
            raise RuntimeError(msg)
        ctx.invoke(callback, **option_values)
        return

    # A coverage threshold needs coverage measured, so any of them implies -mc.
    if any(
        pct is not None
        for pct in (
            minimum_coverage_pct,
            minimum_coverage_pct_land,
            minimum_coverage_pct_bathy,
        )
    ):
        measure_coverage = True

    exclude_zones = (
        [_parse_exclude_spec(value, wsen=wsen) for value in exclude]
        if exclude
        else None
    )
    # Record exclusion files by absolute path so the manifest works from anywhere.
    option_values["exclude"] = tuple(
        str(absolute_path(zone)) if isinstance(zone, Path) else value
        for value, zone in zip(exclude, exclude_zones or [], strict=True)
    )

    from ivert import (  # noqa: PLC0415 - slow import
        bathy_filters as bathy_filters_module,
    )

    try:
        bathy_filter_settings = bathy_filters_module.BathyFilterSettings.from_config(
            rules=bathy_filters,
            max_depth_m=bathy_max_depth,
            ref_window_m=bathy_ref_window,
            near_surface_m=bathy_near_surface,
            min_coast_dist_m=bathy_min_coast_dist,
            ref_tolerance_m=bathy_ref_tolerance,
            land_max_below_sl_m=bathy_land_max_below_sl,
            offshore_min_ref_depth_m=bathy_offshore_min_ref_depth,
            ref_raster=bathy_ref_raster,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    if (
        bathy_filter_settings.ref_raster
        and not Path(bathy_filter_settings.ref_raster).is_file()
    ):
        msg = (
            f"Bathymetry reference raster not found: {bathy_filter_settings.ref_raster}"
        )
        raise click.UsageError(msg)

    # Record the settings actually in effect, config fallbacks included, so the
    # manifest doesn't depend on the config of whoever re-runs it. 'none' (rather than
    # blank) keeps an unset filter setting from picking up that user's config value.
    option_values.update(
        {
            "measure_coverage": measure_coverage,
            "bathy_filters": ",".join(bathy_filter_settings.rules) or "none",
            "bathy_max_depth": bathy_filter_settings.max_depth_m,
            "bathy_ref_window": bathy_filter_settings.ref_window_m,
            "bathy_near_surface": bathy_filter_settings.near_surface_m,
            "bathy_min_coast_dist": bathy_filter_settings.min_coast_dist_m,
            "bathy_ref_tolerance": bathy_filter_settings.ref_tolerance_m,
            "bathy_land_max_below_sl": bathy_filter_settings.land_max_below_sl_m,
            "bathy_offshore_min_ref_depth": (
                "none"
                if bathy_filter_settings.offshore_min_ref_depth_m is None
                else bathy_filter_settings.offshore_min_ref_depth_m
            ),
            "bathy_ref_raster": bathy_filter_settings.ref_raster or "none",
        },
    )
    from ivert import manifest as manifest_module  # noqa: PLC0415 - slow import

    manifest_options = {
        name: option_values[name] for name in manifest_module.tracked_params(validate)
    }

    from ivert.utils.dem_source import DEMSourceError  # noqa: PLC0415 - slow import

    try:
        _run_validate(
            files_or_directory,
            vdatum=vdatum,
            region_name=region_name,
            include_photons=include_photons,
            measure_coverage=measure_coverage,
            band_num=band_num,
            outlier_sd_threshold=outlier_sd_threshold,
            classes=classes,
            min_photons=min_photons,
            buildings=buildings,
            confidence_level=confidence_level,
            bathy_confidence=bathy_confidence,
            outdir=outdir,
            ndv=ndv,
            export_formats=export_formats,
            overwrite=overwrite,
            exclude_zones=exclude_zones,
            minimum_coverage_pct=minimum_coverage_pct,
            minimum_coverage_pct_land=minimum_coverage_pct_land,
            minimum_coverage_pct_bathy=minimum_coverage_pct_bathy,
            bathy_filter_settings=bathy_filter_settings,
            manifest_options=manifest_options,
            variable=variable,
            projection=projection,
        )
    except DEMSourceError as exc:
        # Not logger.exception: the message says everything a traceback would.
        logger.error(str(exc))  # noqa: TRY400
        sys.exit(1)


if __name__ == "__main__":
    ivert_cli()
