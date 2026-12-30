"""RC-Astro tool integration (BlurXTerminator, NoiseXTerminator, ...)."""

import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import Any

from starbash.cancel import CancelToken
from starbash.tool.base import (
    ExternalTool,
    ToolSeverity,
    publish_tool_progress,
    quote_executable,
    tool_run_streaming,
)
from starbash.tool.context import expand_context_unsafe
from starbash.tool.ranges import _input_range, _restore_scaled_output, _write_scaled_input

logger = logging.getLogger(__name__)

__all__ = ["RCAstroTool", "parse_json_line"]

_PLACEHOLDER_RE = re.compile(r"^\s*\{[^{}]+\}\s*$")


def _is_placeholder(s: str) -> bool:
    """True if s is a single ``{...}`` template placeholder (no surrounding literal text)."""
    return bool(_PLACEHOLDER_RE.match(s))


def _is_unset(expanded: str) -> bool:
    """True if an expanded value represents an unset parameter (empty or ``None``)."""
    return expanded == "" or expanded == "None"


def _first_json_object(text: str) -> dict | None:
    """Parse the first JSON object in ``text`` (rc-astro may print a banner first)."""
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        obj = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def parse_json_line(line: str) -> dict | None:
    """Parse a single line of rc-astro ``--json`` output.

    Returns the decoded JSON object, or ``None`` for blank lines or lines that are
    not valid JSON objects (rc-astro may interleave non-JSON diagnostic text).
    """
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    return obj


def _parse_single_input_output(args: list[str]) -> tuple[str | None, str | None]:
    """Return ``(input, output)`` paths for a single-input rc-astro subcommand.

    The recipe stages wrap ``bxt``/``nxt`` with exactly one positional FITS input
    and one ``--output`` path (plus ``--flag`` options).  Anything else returns
    ``(None, None)`` so the caller runs it unwrapped.
    """
    if not any(tok in ("bxt", "nxt") for tok in args):
        return None, None
    output_path: str | None = None
    try:
        out_idx = args.index("--output")
        output_path = args[out_idx + 1]
    except (ValueError, IndexError):
        return None, None
    input_path: str | None = None
    for token in args:
        if token.startswith("--") or token in ("bxt", "nxt") or token == output_path:
            continue
        input_path = token
        break
    return input_path, output_path


class RCAstroTool(ExternalTool):
    """Expose the rc-astro CLI (BlurXTerminator etc.) as a tool.

    Always passes ``--json`` so the streaming output can drive a live progress bar.
    """

    #: The rc-astro products Starbash's recipes drive (see starbash-recipes/rc-astro).
    #: One availability flag covers them all: if *any* is unlicensed the whole tool
    #: reports unavailable, so the free (GraXpert) alternatives of the
    #: 'deblur'/'denoise' roles take over.  Splitting them per product would need a
    #: per-stage product key that the stage-role system does not have today.
    PRODUCTS: tuple[str, ...] = ("bxt", "nxt")

    #: Longest the licence probe waits for the CLI to answer (it only reads config).
    _LICENSE_PROBE_TIMEOUT = 30.0

    def __init__(self) -> None:
        super().__init__(
            "rc-astro",
            ["rc-astro"],
            "https://www.rc-astro.com/stand-alone-rc-astro-tools/",
            # Optional: BlurXTerminator/NoiseXTerminator are a paid add-on, and
            # plenty of workflows never use them.
            ToolSeverity.OPTIONAL,
        )
        if sys.platform == "win32":
            self.commands.append(r"C:\Program Files\RC-Astro\CLI\rc-astro.exe")
        #: None until probed; the products this CLI cannot run because they are not
        #: licensed on this computer (see :meth:`is_available`).
        self._products_licensed: bool | None = None
        self._unlicensed_products: tuple[str, ...] = ()

    def set_defaults(self) -> None:
        super().set_defaults()
        self.timeout = 2 * 60 * 60.0  # 2 hours - CPU deconvolution can be slow

    @property
    def is_available(self) -> bool:
        """Whether the CLI is installed *and* the products Starbash uses are licensed.

        The executable alone is not enough: the ``blur_exterminator`` /
        ``noise_exterminator`` stages are the *preferred* (higher-priority) members
        of the 'deblur'/'denoise' roles, so a present-but-unlicensed CLI is selected
        over the free GraXpert alternatives and then fails at run time - which
        abandons the whole target instead of falling back.  Reporting unavailable
        here makes the role selection pick the free implementation instead, exactly
        as it does when the CLI is not installed at all.
        """
        if not super().is_available:
            return False
        if self._products_licensed is None:
            self._unlicensed_products = tuple(
                product for product in self.PRODUCTS if not self._product_licensed(product)
            )
            self._products_licensed = not self._unlicensed_products
            if self._unlicensed_products:
                logger.warning(
                    "rc-astro is installed but %s %s not licensed on this computer; "
                    "using the free alternatives for the '%s' steps",
                    "/".join(self._unlicensed_products),
                    "is" if len(self._unlicensed_products) == 1 else "are",
                    "deblur/denoise",
                )
        return self._products_licensed

    def invalidate_availability(self) -> None:
        """Forget the cached availability *and* licence probes, so both re-run.

        ``is_available`` caches its own answer in ``_products_licensed`` (the base's
        ``_is_available`` only records whether the executable was found), so a GUI
        *Re-check* after the user activates a licence must drop both.
        """
        self._products_licensed = None
        self._unlicensed_products = ()
        super().invalidate_availability()

    def missing_message(self) -> str:
        """Explain whether the CLI is missing or merely unlicensed."""
        if self._products_licensed is False:
            products = "/".join(self._unlicensed_products)
            return textwrap.dedent(f"""\
                The {self.name} CLI is installed, but {products} {"is" if len(self._unlicensed_products) == 1 else "are"} not licensed on this computer.
                Starbash will use the free (GraXpert) alternatives for those steps instead.
                Activate your products with 'rc-astro license', or buy a licence at {self.install_url}.""")
        return super().missing_message()

    def _product_licensed(self, product: str) -> bool:
        """Whether rc-astro reports ``product`` as licensed on this computer.

        Runs ``rc-astro --json <product>`` with no input file: that only reads the
        CLI's stored licence (no model load, no network) and prints a JSON report
        whose ``license.valid`` says whether the product can actually run.  Any
        failure to get a positive answer counts as unlicensed, so a broken probe
        falls back to the free tools rather than aborting a target.
        """
        try:
            completed = subprocess.run(
                [self.executable_path, "--no-banner", "--json", product],
                capture_output=True,
                text=True,
                timeout=self._LICENSE_PROBE_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Could not probe rc-astro %s licence: %s", product, exc)
            return False
        report = _first_json_object(completed.stdout)
        if report is None:
            return False
        license_info = report.get("license")
        return bool(isinstance(license_info, dict) and license_info.get("valid"))

    def build_args(self, commands: str | list[str], context: dict) -> list[str]:
        """Expand recipe arguments and ensure ``--json`` is pnresent.

        A ``--flag {parameters.x}`` pair whose value comes from an *unset* parameter
        (no default and no user override, so it expands to ``None``) is dropped
        entirely, so rc-astro falls back to its own built-in default for that option.
        """
        if not isinstance(commands, list):
            args = expand_context_unsafe(commands, context).split()
            if "--json" not in args:
                args = ["--json", *args]
            return args

        raw = [str(s) for s in commands]
        args: list[str] = []
        i = 0
        while i < len(raw):
            token = raw[i]
            expanded = expand_context_unsafe(token, context)
            # Treat "--flag <value>" as a pair (rc-astro flags always take a value).
            if token.startswith("--") and i + 1 < len(raw) and not raw[i + 1].startswith("--"):
                value_raw = raw[i + 1]
                value = expand_context_unsafe(value_raw, context)
                if _is_placeholder(value_raw) and _is_unset(value):
                    i += 2  # unset parameter -> omit the flag and its value
                    continue
                args.append(expanded)
                args.append(value)
                i += 2
                continue
            args.append(expanded)
            i += 1

        if "--json" not in args:
            args = ["--json", *args]
        return args

    def _stream(
        self,
        args: list[str],
        cwd: str,
        log_out: io.TextIOWrapper | None,
        cancel: CancelToken | None = None,
    ) -> None:
        """Run one rc-astro command line, publishing JSON progress on the bus."""
        cmd = f"{quote_executable(self.executable_path)} " + " ".join(args)

        # rc-astro refuses to run if the output already exists; remove it first.
        try:
            out_idx = args.index("--output")
            out_path = args[out_idx + 1]
            if os.path.exists(out_path):
                logger.debug(f"Removing existing output file: {out_path}")
                os.remove(out_path)
        except (ValueError, IndexError):
            pass

        def on_line(line: str) -> None:
            obj = parse_json_line(line)
            if obj is None:
                return
            event = obj.get("event")
            if event == "progress":
                done = float(obj.get("done", 0.0))
                publish_tool_progress(cmd, percent=done, message="Processing")
            elif event == "status":
                message = obj.get("message") or obj.get("phase") or ""
                if message:
                    # No percentage in a status line, so this is a phase-only
                    # update; consumers must not reset their bar to zero.
                    publish_tool_progress(cmd, message=message)
            elif event == "info":
                logger.debug(f"[rc-astro] {obj}")

        # ``--json`` makes stdout a structured event stream, so declare it:
        # log renderers then skip these protocol frames (the useful parts are
        # already published as tool.progress) while log_out keeps them raw.
        tool_run_streaming(
            cmd,
            cwd,
            on_line=on_line,
            timeout=self.timeout,
            log_out=log_out,
            stdout_mime="json",
            cancel=cancel,
        )

    def _run(
        self,
        cwd: str,
        commands: str | list[str],
        context: dict = {},
        log_out: io.TextIOWrapper | None = None,
        **kwargs: Any,
    ) -> None:
        """Execute rc-astro with the specified command line arguments.

        Progress is published on the event bus rather than drawn here: the CLI's
        ``ProcessingView`` and the GUI both render it, and a tool-owned Rich
        ``Live``/``Progress`` would fight the observer's display for the console.

        With ``preserve_input_range = "true"`` (the bxt/nxt recipe stages), a
        duo-stack OIII/Sii channel whose max exceeds 1 is mapped into [0, 1]
        before the run and remapped back afterwards: rc-astro's FITS loader
        otherwise silently min/max-rescales out-of-range images and never
        restores the scale, leaving OIII at ~1/3 of Ha's intensity
        (see doc/plans/duo-palette-orange.md).
        """
        args = self.build_args(commands, context)

        if kwargs.pop("preserve_input_range", None) == "true":
            input_path, output_path = _parse_single_input_output(args)
            if input_path and output_path:
                minimum, maximum = _input_range(Path(input_path))
                offset = min(0.0, minimum)
                scale = max(1.0, maximum - offset)
                if scale != 1.0 or offset != 0.0:
                    # rc-astro writes the final result itself; its temporary files
                    # must be distinct per task and removed even if it fails.
                    with tempfile.TemporaryDirectory(prefix="starbash-rca-", dir=cwd) as tmp:
                        scaled_input = Path(tmp) / "input.fits"
                        scaled_output = Path(tmp) / "output.fits"
                        _write_scaled_input(Path(input_path), scaled_input, offset, scale)
                        rewritten = [a if a != input_path else str(scaled_input) for a in args]
                        rewritten = [
                            a if a != output_path else str(scaled_output) for a in rewritten
                        ]
                        self._stream(rewritten, cwd, log_out, cancel=context.get("cancel_token"))
                        _restore_scaled_output(scaled_output, Path(output_path), offset, scale)
                    return

        self._stream(args, cwd, log_out, cancel=context.get("cancel_token"))
