# pyright: reportUndefinedVariable=false


import logging
import os
import shutil
from pathlib import Path
from typing import Any

from starbash.doit import _sequence_member_files
from starbash.exception import NotEnoughFilesError
from starbash.fits import read_dimensions, resolve_fits_variant
from starbash.tool import tools

siril = tools["siril"]

# ('context' and 'logger' are normally injected by the starbash runtime)
context: dict[str, Any] = {}
logger: logging.Logger = None  # type: ignore


def fix_sequence_name(path: str) -> str:
    """sequence files often have a _.seq suffix, if present we remove that to make siril happy"""
    base = os.path.basename(path)
    if base.endswith("_.seq"):
        base = base[: -len("_.seq")]
    return base


def _get_param(name: str, default: str) -> str:
    """Read a stage parameter (resolved into context["parameters"] by the runtime).

    Falls back to ``default`` when the parameter isn't defined (e.g. unit tests
    or stages that haven't declared ``[[stages.parameters]]``).
    """
    params = context.get("parameters")
    value = getattr(params, name, None) if params is not None else None
    if value is None:
        return default  # parameter not declared/overridden
    return str(value)  # an explicitly empty override is meaningful (e.g. disable drizzle)


def register_and_stack_commands(
    sequence: str,
    output_file: str,
    *,
    drizzle: str = "",
    framing: str = "cog",
    filtering: str = "",
    rejection: str = "rej w 3 3",
    stack_options: str = "-norm=addscale -output_norm -32b",
    reference_index: int | None = None,
    stack_filter: str = "",
) -> str:
    """Siril commands that register ``sequence`` and stack the registered result.

    ``reference_index`` is Siril's 1-based sequence member. Passing it pins the
    registration to that member (``setref``) instead of letting ``-2pass`` choose
    one. ``-2pass`` and an explicit reference are mutually exclusive: two-pass
    registration replaces the reference it was given.

    ``stack_filter`` is how a caller keeps a pinned reference out of the stack.
    ``setref`` forces its member back to included, so stacking "included" frames
    would put the reference in the result.
    """
    pin_reference = ""
    two_pass = "-2pass"
    if reference_index is not None:
        if reference_index < 1:
            raise ValueError(f"Siril reference indexes start at 1, got {reference_index}")
        # The caller has already put the reference in the sequence. setref only
        # chooses a member; it cannot name a file that is not one. It also has to
        # precede register: setref after register rewrites the reference member's
        # registration data, and seqapplyreg then aborts on that null matrix.
        # unselect follows it and clears the reference, so a caller that stacks
        # without the plate re-issues setref after that unselect.
        pin_reference = f"setref {sequence} {reference_index}\n"
        # Siril strips each script line, so a bare "register <name>" has no
        # argument and is rejected. -noclamp is a no-op here (these frames are
        # already inside the range) and it keeps the command valid without
        # -2pass, which would replace the reference we are about to pin.
        two_pass = "-noclamp"
    return f"""
        {pin_reference}
        register {sequence} {two_pass}
        {f"unselect {sequence} {reference_index} {reference_index}" if reference_index else ""}

        # Stack the OUTPUT of seqapplyreg (r_{sequence}), not the pre-registration
        # sequence. Siril's stack only accepts shift-only registration data;
        # multi-session sequences contain rotation, i.e. full homographies, which
        # stack rejects. The applied output has identity H matrices. framing=cog/min
        # gives every frame one shared output size; framing=max sizes each frame
        # independently and the stack then aborts on a one-pixel difference.
        seqapplyreg {sequence} {drizzle} -framing={framing} {filtering}

        # Winsorized sigma clipping rejects a pixel that is bright in one frame and
        # sky in the others, which is what an airplane or satellite trail is.
        stack r_{sequence} {rejection} {stack_options} {stack_filter} -out={output_file}

        mirrorx_single {output_file}
        """


def _age_sequences(sequences: list[str], merged: str) -> None:
    """Bump the mtimes of the sequences this stage read, before the stack writes.

    Siril's ``seqapplyreg`` rewrites the sequence it is given - it stores the applied
    registration data in it - and that sequence file is this task's ``file_dep``.  doit
    compares mtimes, so without this the dependency ends up newer than the stacked
    picture and the stage, with everything downstream, re-runs on every single run.
    The sequence is a derived index, not the data: the frames it lists are untouched, so
    its mtime is bumped here, between the two halves of the script.
    """
    process_dir = Path(context["process_dir"])
    for name in [*sequences, merged]:
        sequence_file = process_dir / f"{name}_.seq"
        if sequence_file.exists():
            os.utime(sequence_file, None)


def make_stacked(
    inputs_to_use: list[Any], variant: str | None, output_file: str, output_band: str = "any"
) -> None:
    """
    Registers and stacks all pre-processed light frames for a given filter configuration
    across all sessions.
    """
    commands = """
        """

    # If we are being invoked for simple/non duo filter we won't have variants generated by prior steps in the workflow
    seqs_to_merge: list[str] = []
    merged_seq_base: str | None = None
    if variant is None:
        input_base = "in"  # Starbash has premerged for us
        registration_input = input_base
        commands += f"""
        cd {input_base}
        link {input_base} -out=..
        cd ..
        """
    else:
        input_base = f"r_{variant}_bkg_pp_light"

        # The sequence name for all frames of this variant across all sessions
        # e.g. Ha_bkg_pp_light_cHaOiii
        merged_seq_base = f"all_{output_band}"

        # Absolute path for the output stacked file
        stacked_output_path = f"{context['output'].base}/{output_file}.fit"

        # Merge all frames (from multiple sessions and configs) use those for stacking
        seqs_to_merge = []
        for input_name in inputs_to_use:
            ci = context["input"]
            cur_seq = ci.get(input_name)
            if cur_seq:
                seqs_to_merge.extend(cur_seq.short_paths)

        # We only want to process seqs_to_merge for our CURRENT variant.  So drop any files that don't start with that
        seqs_to_merge = [fix_sequence_name(s) for s in seqs_to_merge if s.startswith(input_base)]

        logger.info(f"Registering and stacking for {variant} -> {stacked_output_path}")
        if len(seqs_to_merge) < 1:
            raise NotEnoughFilesError("Need at least one sequence to merge")

        if len(seqs_to_merge) == 1:
            registration_input = seqs_to_merge[0]
            commands += """
            """
        else:
            registration_input = merged_seq_base  # we want later stages to use our merged output
            commands += f"""
            merge {" ".join(seqs_to_merge)} {merged_seq_base}
            """

    # Options come from stage parameters (see [[stages.parameters]] in the recipe
    # toml), overridable per-target via [[stages.overrides]].
    drizzle = _get_param("drizzle", "")
    # Note: framing must NOT be "max" here. Siril's `stack` can only consume
    # shift-only registration data (see test_regdata_is_valid_and_shift in
    # Siril's io/sequence.c), so we must stack the seqapplyreg output (r_...),
    # which has identity H matrices. That only works if all output frames have
    # identical sizes. With framing=max, Siril's compute_Hmax() sizes each
    # output frame independently from its warped corners, giving ±1px size
    # differences -> stack aborts with "different image sizes but no
    # registration data". framing=cog/min use a single shared roi_out for all
    # frames -> uniform sizes -> stack succeeds. cog is the sweet spot (no FOV
    # loss, no dependence on the first frame).
    framing = _get_param("framing", "cog")
    filtering = _get_param("filtering", "")

    commands += register_and_stack_commands(
        registration_input,
        output_file,
        drizzle=drizzle,
        framing=framing,
        filtering=filtering,
    )

    # Siril's seqapplyreg rewrites the sequence it is given, and that sequence file is
    # this task's file_dep.  Run as one script, the dependency ends up newer than the
    # stacked picture, so doit re-runs this stage - and everything downstream - on every
    # single run.  Splitting the script at the stack command lets us bump the sequence's
    # mtime in between, so the manifest always looks older than the picture it produced.
    # (The broadband path splits the same string the same way.)
    register_and_apply, stack = commands.split("\n        stack ", 1)
    siril.run(register_and_apply, context=context, cwd=context["process_dir"])
    _age_sequences(seqs_to_merge, registration_input)
    siril.run(f"\n        stack {stack}", context=context, cwd=context["process_dir"])

    # The recipe declares r_all_<band>.seq as this stage's output: it keeps the
    # registered sequence alive in the shared process directory for the report stage, and
    # lets doit regenerate it if it is ever missing.  A single sequence is never merged
    # (Siril's `merge` needs two), so nothing would create that name - and a declared
    # output that is never produced makes doit treat the task as out of date *forever*,
    # which is why this stage re-stacked on every single run.  The applied sequence is
    # the same thing under another name, so give the declared name a copy of it.
    if merged_seq_base is not None and len(seqs_to_merge) == 1:
        applied = Path(context["process_dir"]) / f"r_{registration_input}_.seq"
        declared = Path(context["process_dir"]) / f"r_{merged_seq_base}_.seq"
        if applied.exists():
            shutil.copy2(applied, declared)


def make_renormalize(
    channel_num: int,
    ha_base: str | None,
    oiii_base: str | None,
    sii_base: str | None,
) -> None:
    """
    Aligns the stacked images (Sii, Ha, OIII) and renormalizes Sii and OIII
    to match the flux of the Ha channel.

    The ``*_base`` arguments are the ``results_NNNNN`` basenames produced by
    :func:`osc_process`. The layout depends on which filters were processed:

    - dual-duo (SiiOiii + HaOiii): ``00001=Sii, 00002=Ha, 00003=OIII``
    - single-duo (HaOiii only): ``00001=Ha, 00002=OIII``
    - single channel: ``00001`` is the only channel
    """
    logger.info("Aligning and renormalizing stacked images.")

    # Define final output paths. The 'results' directory is a symlink in the work dir.
    results_dir = context["output"].base
    os.makedirs(results_dir, exist_ok=True)

    commands = ""
    # Basename for the registered Ha file (output of 'register' command),
    # reused by the Sii renormalization below when channel_num >= 3.
    r_ha = f"r_{ha_base}"

    if channel_num == 1:
        # Only one channel - just copy it - eventually we'll add other metadata
        final_path = f"{results_dir}/stacked.fits"
        commands += f"""
            load {ha_base}
            save "{final_path}"
            """

    if channel_num >= 2:
        r_oiii = f"r_{oiii_base}"
        # Do pixelmath to fixup channel brightness
        logger.info("Doing renormalisation of extra Ha/Oiii channels")

        ha_final_path = f"{results_dir}/stacked_Ha.fits"
        oiii_final_path = f"{results_dir}/stacked_OIII.fits"

        # Pixel math formula for renormalization.
        # It matches the median and spread (MAD) of a channel to a reference channel (Ha).
        # Formula: new = old * (MAD(ref)/MAD(old)) - (MAD(ref)/MAD(old)) * MEDIAN(old) + MEDIAN(ref)
        pm_oiii = f'"${r_oiii}$*mad(${r_ha}$)/mad(${r_oiii}$)-mad(${r_ha}$)/mad(${r_oiii}$)*median(${r_oiii}$)+median(${r_ha}$)"'

        # Siril commands to be executed in the 'process' directory
        commands += f"""
            # -transf=shift fails sometimes, which I guess is possible because we have multiple sessions with possible different camera rotation
            # -interp=none also fails sometimes, so let default interp happen
            # -drizzle is required for success on many images
            # FIXME - I don't thing this register is required anymore
            # we do it in earlier stages.  But leaving now until I can test
            register results -drizzle
            pm {pm_oiii}
            update_key FILTER Oiii "OSC Duo filter extracted"
            save "{oiii_final_path}"
            load {r_ha}
            update_key FILTER Ha "OSC Duo filter extracted"
            save "{ha_final_path}"
            """

    if channel_num >= 3:
        logger.info("Doing renormalisation of extra Sii channel")

        sii_final_path = f"{results_dir}/stacked_Sii.fits"
        r_sii = f"r_{sii_base}"
        pm_sii = f'"${r_sii}$*mad(${r_ha}$)/mad(${r_sii}$)-mad(${r_ha}$)/mad(${r_sii}$)*median(${r_sii}$)+median(${r_ha}$)"'
        commands += f"""
            pm {pm_sii}
            update_key FILTER Sii "OSC dual Duo filter extracted"
            save "{sii_final_path}"
            """

    siril.run(commands, context=context, cwd=context["process_dir"])
    logger.info(f"Saved final renormalized images to {results_dir}")


def osc_process(has_ha_oiii: bool, has_sii_oiii: bool) -> None:
    """Shared code for use by OSC processing scripts"""

    logger.info(f"Running osc_process(has_ha_oiii={has_ha_oiii}, has_sii_oiii={has_sii_oiii})")
    logger.debug("Using context: %s", context)

    channel_num = 0
    sii_base: str | None = None
    ha_base: str | None = None
    oiii_base: str | None = None
    if has_sii_oiii:
        # red output channel - from the SiiOiii filter Sii is on the 672nm red channel (mistakenly called Ha by siril)
        channel_num += 1
        sii_base = f"results_{channel_num:05d}"
        make_stacked(["sii"], "Ha", sii_base, "sii")

    if has_ha_oiii:
        # green output channel - from the HaOiii filter Ha is on the 656nm red channel
        channel_num += 1
        ha_base = f"results_{channel_num:05d}"
        make_stacked(["ha"], "Ha", ha_base, "ha")

    if has_ha_oiii or has_sii_oiii:
        # blue output channel - both filters have Oiii on the 500nm blue channel.  Note the case here is uppercase to match siril output
        channel_num += 1
        oiii_base = f"results_{channel_num:05d}"
        make_stacked(["ha", "sii"], "OIII", oiii_base, "oiii")

    # if we haven't already processed some other way - just do a single channel process
    # FIXME in this case we want to use a siril line like "stack r_bkg_pp_light rej g 0.3 0.05 -filter-wfwhm=3k -norm=addscale -output_norm -rgb_equal -32b -out=result"
    if channel_num == 0:
        # single channel - just stack all Ha frames together
        channel_num += 1
        # Use the default/anonymous 0 input name
        ha_base = f"results_{channel_num:05d}"
        make_stacked([0], None, ha_base)

    # There might be an old/state autogenerated .seq file, delete it so it doesn't confuse renormalize
    results_seq_path = f"{context['process_dir']}/results_.seq"
    if os.path.exists(results_seq_path):
        os.remove(results_seq_path)

    assert channel_num >= 1, "At least one channel should have been processed"
    make_renormalize(channel_num, ha_base=ha_base, oiii_base=oiii_base, sii_base=sii_base)


# A duo night is rewritten by seqextract_haoiii into these two sequences. A
# broadband night is not, so its calibrated sequence keeps the light name.
_DUO_SEQUENCE_MARKERS = ("Ha_bkg", "OIII_bkg")
_BROADBAND_SEQUENCE_MARKER = "bkg_pp_light"

# The duo stack's registration options. A broadband plate has to use the same
# ones or seqapplyreg gives it a different canvas than stacked_Ha.fits.
# The duo stack drizzles, and every member of that sequence is CFA. This one
# pins a debayered Ha plate, which has no Bayer pattern. Siril 1.4.4 then
# crashes in seqapplyreg -drizzle (do_kernel_square / free(): corrupted
# unsorted chunks) after logging a CFA mismatch against the plate. Framing
# still has to match the duo stack; drizzle must not.
_DUO_DRIZZLE = "-drizzle"
_DUO_FRAMING = "cog"
_DUO_FILTERING = "-filter-wfwhm=80% -filter-round=80% -filter-bkg=80%"


def _input_paths(name: str, suffix: str) -> list[Path]:
    """Full paths of one named stage input whose filename ends with ``suffix``."""
    file_info = context.get("input", {}).get(name)
    if file_info is None:
        return []
    return [path for path in file_info.full_paths if path.name.endswith(suffix)]


def _duo_plate() -> bool:
    """Whether the plate came from a duo stack rather than a plain OSC stack.

    The two stacks register differently, and this plate has to copy the one
    that produced it. The producing task is recorded while the input is
    imported; its name is ``stack_dual_duo`` or ``stack_single_duo``.
    """
    file_info = context.get("input", {}).get("ha")
    producers = getattr(file_info, "producers", {}) if file_info is not None else {}
    return any("duo" in name for name in producers.values())


def write_reference_identity(sequence_file: Path) -> None:
    """Give the reference member the identity matrix its alignment actually is.

    A frame used as the reference is not aligned to anything, so Siril records an
    identity for it and then will not export it while the reference index is
    unset. Once ``setref`` has named the member, that identity is a legal matrix
    (it is what an accepted registration writes for its own reference). This
    records it so the export can include the plate and the shape check can
    compare it. The reference is the last member, which is the last ``R0`` row.
    """
    lines = sequence_file.read_text().splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].startswith("R0 "):
            parts = lines[index].split()
            # The row is statistics, then "H", then the nine matrix coefficients.
            marker = parts.index("H")
            parts[marker + 1 : marker + 10] = ["1", "0", "0", "0", "1", "0", "0", "0", "1"]
            lines[index] = " ".join(parts)
            sequence_file.write_text("\n".join(lines) + "\n")
            return
    raise ValueError(f"Sequence '{sequence_file.name}' has no registration row to fix")


def _prepare_broadband_sequence(sequence_file: Path, plate: Path) -> tuple[Path, str, int]:
    """Copy one sequence into a directory that contains nothing else.

    ``convert`` reads every FITS file in its working directory. The shared
    process directory holds every night, so converting there turns 89 Tri
    frames into thousands and then fails while registering a frame from another
    night. The copy is what ``convert`` rewrites; the original sequence stays
    as the stage found it.

    The ``.seq`` header is not the membership. A previous convert rewrote
    ``bkg_pp_light_s233_.seq`` to claim 4832 frames and left dangling links
    under that stem. The members are the numbered files of one extension.
    """
    sequence = fix_sequence_name(sequence_file.name)
    frames = _sequence_member_files(sequence_file.parent, sequence_file)
    if not frames:
        raise NotEnoughFilesError(
            f"Broadband sequence {sequence_file.name} has no frames", [sequence_file.name]
        )
    work = sequence_file.parent / "broadband"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir()
    for index, frame in enumerate(frames, start=1):
        # Number from the member order, not the source suffix. A rewritten
        # sequence can leave gaps, and convert needs a contiguous run.
        # Always copy as .fit, never keep the source suffix: convert names its
        # output <name>.fits, and when a source already has that name Siril
        # replaces the file with a link to itself -- the frame is then
        # unreadable and setref cannot load image 0. The calibrated lights are
        # .fits, so the suffix must not be carried over.
        shutil.copy(frame, work / f"{sequence}_{index:05d}.fit")
    reference = len(frames) + 1
    # The plate joins as .fit for the same reason: it has to survive convert
    # to be the reference member register reads.
    plate_frame = work / f"{sequence}_{reference:05d}.fit"
    shutil.copy(plate, plate_frame)
    return work, sequence, len(frames)


def broadband_stack_commands(
    sequence: str,
    frame_count: int,
    plate: Path,
    lights_dir: Path,
    output_file: Path,
    *,
    drizzle: str = "",
    framing: str = _DUO_FRAMING,
    filtering: str = _DUO_FILTERING,
) -> tuple[str, str, str]:
    """Register ``sequence`` against ``plate`` and stack every other member.

    The plate is copied in as the last member and pinned with ``setref``. Siril
    numbers members from 1, so a sequence of ``frame_count`` lights has its
    reference at ``frame_count + 1``. ``unselect`` clears that pin, so the second
    script sets it again after the plate has been dropped from the selection.
    ``setref`` forces its member included; stacking the included members of the
    *applied* sequence is what keeps the plate out of the result.

    ``convert`` writes the sequence ``setref`` loads, and it reads every FITS file
    in the working directory, which is why the plate is copied in here rather
    than the sequence being built in the shared process directory. The first
    script stops after ``register``: the reference's own matrix is an identity,
    and ``seqapplyreg`` aborts on it until :func:`write_reference_identity` has
    recorded that identity. The caller then runs the second script.
    """
    if frame_count < 1:
        raise ValueError(f"Broadband sequence '{sequence}' has no frames to stack")
    reference = frame_count + 1
    plate_frame = lights_dir / f"{sequence}_{reference:05d}.fit"
    if not plate_frame.exists():
        shutil.copy(plate, plate_frame)
    register, apply = register_and_stack_commands(
        sequence,
        "bb_stack",
        drizzle=drizzle,
        framing=framing,
        filtering=filtering,
        reference_index=reference,
        stack_filter="-filter-included",
    ).split("\n        seqapplyreg", 1)
    # The plate is a member while the lights are aligned to it. unselect clears
    # the reference, so it is pinned again before the apply. The third script
    # stacks. It does not unselect the plate: seqapplyreg keeps the original
    # file numbers and drops rejected frames, so the plate's image index is
    # only known once that sequence exists. The caller reads it and unselects
    # before stacking.
    return (
        f"""
        convert {sequence} -out=.
        {register.split("unselect", 1)[0]}
        """,
        f"""
        unselect {sequence} {reference} {reference}
        setref {sequence} {reference}
        seqapplyreg{apply.split("\n        stack ", 1)[0]}
        """,
        f"""
        stack {apply.split("\n        stack ", 1)[1]}
        load bb_stack
        update_key FILTER Broadband "Broadband stars registered to the narrowband plate"
        save "{output_file}"
        """,
    )


def applied_member_index(sequence_file: Path, file_number: int) -> int:
    """1-based image index of ``file_number`` in an applied Siril sequence.

    ``seqapplyreg`` keeps the source file number in each ``I`` row and omits
    rejected frames, so the image index is the row's position, not the file
    number. ``unselect`` wants that index.
    """
    indexes = [
        int(parts[1])
        for line in sequence_file.read_text().splitlines()
        if (parts := line.split()) and parts[0] == "I" and len(parts) >= 2
    ]
    try:
        return indexes.index(file_number) + 1
    except ValueError as error:
        raise ValueError(
            f"Applied sequence '{sequence_file.name}' has no image {file_number}"
        ) from error


def assert_reference_kept_shape(plate: Path, applied_reference: Path) -> None:
    """Fail before saving when registration exported the plate at a new size.

    The applied reference is the plate itself, warped onto the registration
    framing. A different shape means the broadband stack is not on the plate the
    crop stage will line the other channels up to.
    """
    expected = read_dimensions(plate)
    actual = read_dimensions(applied_reference)
    if actual != expected:
        raise ValueError(
            f"Registered reference {applied_reference.name} is {actual[0]}x{actual[1]}, "
            f"but the plate {plate.name} is {expected[0]}x{expected[1]}. "
            "The broadband stack would not match the narrowband plates."
        )


def stack_broadband() -> None:
    """Stack broadband lights onto the narrowband plate as ``stacked_bb.fits``.

    The stage is skipped, rather than failed, when a target has no broadband
    sequence: an ordinary duo target must be unchanged. The plate and the
    sequence are both required inputs, so this only runs when both resolved.
    """
    plates = _input_paths("ha", "_Ha.fits")
    if len(plates) != 1:
        raise NotEnoughFilesError(
            f"Broadband stacking needs exactly one _Ha plate, found {len(plates)}",
            [plate.name for plate in plates],
        )
    plate = plates[0]

    # merge_to = "bb" has already gathered every broadband sequence into one
    # directory of links. One sequence is linked directly instead.
    merged = _input_paths("lights", "bb_.seq")
    sequences = merged or [
        path
        for path in _input_paths("lights", ".seq")
        if _BROADBAND_SEQUENCE_MARKER in path.name
        and not any(marker in path.name for marker in _DUO_SEQUENCE_MARKERS)
    ]
    if len(sequences) != 1:
        raise NotEnoughFilesError(
            f"Broadband stacking needs exactly one sequence, found {len(sequences)}",
            [sequence.name for sequence in sequences],
        )
    sequence_file = sequences[0]
    work, sequence, frame_count = _prepare_broadband_sequence(sequence_file, plate)

    output = Path(context["output"].base) / "stacked_bb.fits"
    register, apply, stack = broadband_stack_commands(
        sequence,
        frame_count,
        plate,
        work,
        output,
        drizzle=_get_param("drizzle", ""),
        framing=_get_param("framing", _DUO_FRAMING if _duo_plate() else "max"),
        filtering=_get_param("filtering", _DUO_FILTERING if _duo_plate() else "-filter-wfwhm=80%"),
    )
    siril.run(register, context=context, cwd=str(work))
    write_reference_identity(work / f"{sequence}_.seq")
    siril.run(apply, context=context, cwd=str(work))
    plate_index = applied_member_index(work / f"r_{sequence}_.seq", frame_count + 1)
    siril.run(
        f"unselect r_{sequence} {plate_index} {plate_index}\n{stack}",
        context=context,
        cwd=str(work),
    )

    applied = resolve_fits_variant(work / f"r_{sequence}_{frame_count + 1:05d}.fit")
    assert_reference_kept_shape(plate, applied)
    logger.info(f"Saved broadband plate registered to {plate.name} at {output}")
