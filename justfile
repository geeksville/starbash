# This is a set of [just](https://github.com/casey/just) recipes for developer tasks

default:
    just --list

init-devcontainer: install-starnet install-rc-astro use-workspace-config

clean-cache:
    rm -rf ~/.cache/starbash

# erase the DB
clean-db:
    rm -f ~/.local/share/starbash/db.sqlite3

# erase user settings and DB
clean-config: clean-db
    rm -f ~/.config/starbash/starbash.toml

clean-masters:
    rm -rf ./images/masters

clean-processed:
    rm -rf ./images/processed

install-completion:
    #!/usr/bin/env zsh
    sb --install-completion

# Install the starnet binaries
install-starnet:
    #!/usr/bin/env bash
    [ -f s ] && exit 0
    wget -O /tmp/starnet.deb https://download.starnetastro.com/StarNet2_linux_2.6.2-0241_ORT_x64.deb
    mkdir -p ~/packages
    sudo dpkg -i /tmp/starnet.deb
    rm /tmp/starnet.deb
    echo "Installed starnet binaries"

# install the rc-astro CLI tool 
install-rc-astro:
    #!/usr/bin/env bash
    [ -f /usr/local/bin/rc-astro ] && exit 0
    wget -O /tmp/rcastro.sh https://www.rc-astro-cdn.com/clients/2.6.10/rc-astro-cli-2.6.10-linux-x64.sh
    chmod a+x /tmp/rcastro.sh
    /tmp/rcastro.sh
    sudo /tmp/rc-astro-cli/install.sh
    echo "Installed rc-astro CLI tool"

# Run starnet (for testing)
starnet infile outfile="starless.tif" stride="256":
    LD_LIBRARY_PATH=~/packages/starnet ~/packages/starnet/starnet++ {{infile}} {{outfile}} {{stride}}

# Use our local git submodule version of the recipies
use-local-recipes:
    sb repo add /workspaces/starbash/starbash-recipes

# Use the github version
use-standard-recipes:
    sb repo remove file:///workspaces/starbash/starbash-recipes

# configure for a developer (myself) with my name/email and local repos
reinit-dev:
    #!/usr/bin/env bash
    echo "Reiniting a developer config..."
    sb user name "Kevin Hester"
    sb user email "kevinh@geeksville.com"
    sb repo add --master /mnt/pool/big/kevinh/telescope/masters | true
    sb repo add --processed /mnt/pool/big/kevinh/telescope/processed | true
    sb --install-completion

# wipe install and do standard reinit
common-init: clean-cache clean-config clean-masters install-completion use-local-recipes reinit-dev

# Use our 'big' test database and try not to lose settings if we can help it.  
reinit-big: # do subtasks below to guarantee ordering
    just use-workspace-config
    just use-usb-cache
    just reinit-dev
    just use-local-recipes
    sb repo add /mnt/pool/big/kevinh/telescope/from_asiair
    sb repo add /mnt/pool/big/kevinh/telescope/from_seestar
    sb repo add /mnt/pool/big/kevinh/telescope/from_astroboy
    sb info
    sb select list --brief

# Use a remote cache for starbash temp files
use-remote-cache:
    #!/usr/bin/env bash
    target=/mnt/pool/big/kevinh/telescope/starbash/cache
    mkdir -p "$target"
    mkdir -p ~/.cache
    [ "$(readlink ~/.cache/starbash)" = "$target" ] || { rm -rf ~/.cache/starbash && ln -s "$target" ~/.cache/starbash; }

# Use a USB cache for starbash temp files
use-usb-cache:
    #!/usr/bin/env bash
    target=/mnt/fast_stick/starbash/cache
    tmp_target=/mnt/fast_stick/starbash/tmp
    mkdir -p "$target" "$tmp_target"
    mkdir -p ~/.cache
    [ "$(readlink ~/.cache/starbash)" = "$target" ] || { rm -rf ~/.cache/starbash && ln -s "$target" ~/.cache/starbash; }
    # ~/.cache/starbash is the symlink above, so this creates cache/tmp -> /mnt/fast_stick/starbash/tmp
    [ "$(readlink ~/.cache/starbash/tmp)" = "$tmp_target" ] || { rm -rf ~/.cache/starbash/tmp && ln -s "$tmp_target" ~/.cache/starbash/tmp; }

# keep the config/cache files in the workspace so that it lives even if the container is recreated
use-workspace-config:
    #!/usr/bin/env bash
    cwd=$(pwd)
    mkdir -p ~/.cache ~/.config ~/.local/share
    [ "$(readlink ~/.cache/starbash)" = "$cwd/.cache" ] || { rm -rf ~/.cache/starbash && ln -s "$cwd/.cache" ~/.cache/starbash; }
    [ "$(readlink ~/.config/starbash)" = "$cwd/.config" ] || { rm -rf ~/.config/starbash && ln -s "$cwd/.config" ~/.config/starbash; }
    [ "$(readlink ~/.local/share/starbash)" = "$cwd/.local" ] || { rm -rf ~/.local/share/starbash && ln -s "$cwd/.local" ~/.local/share/starbash; }

# use a config that just writes to the default locations
use-default-config:
    #!/usr/bin/env bash
    for d in ~/.config/starbash ~/.local/share/starbash ~/.cache/starbash; do
        [ -L "$d" ] && rm -f "$d"
        mkdir -p "$d"
    done

# our small standard set of test images (from ghcr.io/geeksville/starbash/test-data:latest)
reinit: common-init
    sb repo add /test-data/dwarf3
    sb repo add /test-data/asiair
    sb repo add /test-data/nina
    sb repo add /test-data/seestar
    sb info
    sb select list --brief

process-masters:
    sb process masters

reinit-masters: reinit process-masters

select-any:
    sb --verbose select any

# handy way of splitting my old test sessions from new
select-after:
    sb select date after 2025-08-01

# nina test target with no filter - just flats
select-no-filter:
    sb select any
    sb select target m45

# test target with just a simple filter on a Seestar (no flats, no bias)
select-seestar:
    sb select any
    sb select target Sadr

select-seestar-ir:
    sb select any
    sb select target m81

# select my current test target
select-current:
    sb select any
    #sb select target "ngc6888"
    #sb select target "sh2-91"
    #sb select target m101
    sb select target ngc7822
    # a good smallish duo test
    #sb select target ngc7635
    sb select target ngc2264

# test target that has Si and HaOiii filters
select-si-ha:
    sb select any
    sb select target m20 # or for a longer test: ngc281

# test using just the HaOiii filter
select-ha:
    sb select any
    sb select target ic1396

# select a small/fast to process target
select-small: select-seestar-ir

select-131:
    sb select telescope "Askar 131F"

select-80-ext:
    sb select telescope "Askar V 80mm extender"

process:
    sb process auto


# Use my external USB disk for scratch
process-big:
    STARBASH_CACHE_DIR=/mnt/fast_stick/starbash_tmp sb process auto

# process one typical session that is at least not huge
process-one: select-si-ha process

# Process all images
process-all: select-any process

# Process the currently failing test
process-fail: select-any
    sb select target m31 # m13 # ngc6960
    sb --debug process auto

code-coverage:
    poetry run pytest --cov --cov-report=html
    open htmlcov/index.html

db-browse:
    # via poetry --dev
    harlequin -a sqlite -r ~/.local/share/starbash/db.sqlite3

db-browse-gui:
    sqlitebrowser ~/.local/share/starbash/db.sqlite3

# just add the asiair repo if looking for a demo of adding a repo

# instead of pulling graxpert from pypi, use the local checkout
use-graxpert-local:
    # dont use stale build info - force it to rebuild from setup.py
    rm -rf GraXpert/graxpert.egg-info GraXpert/build
    poetry add --editable ./GraXpert --extras cpuonly

use-graxpert-pypi:
    poetry remove GraXpert
    poetry add graxpert --extras cpuonly

# instead of pulling toml-repo from pypi, use the local submodule
use-toml-repo-local:
    poetry add --editable ./toml-repo

use-toml-repo-pypi:
    poetry remove toml-repo
    poetry add toml-repo

# genera demo videos for the README
movies: movie-sample movie-process-auto movie-process-siril

# generate demo of auto processing
movie-process-auto: select-any
    #!/usr/bin/env bash
    export PROMPT="> "
    vhs doc/vhs/process-auto.tape

# demo of export to siril
movie-process-siril:
    #!/usr/bin/env bash
    export PROMPT="> "
    sb select target m20
    vhs doc/vhs/process-siril.tape
    rm -r ./siril-process

# generate video of basic browsing
movie-sample: select-any
    #!/usr/bin/env bash
    export PROMPT="> "
    vhs doc/vhs/sample-session.tape
    # Not needed - for the time being we just use the gif in our repo
    # vhs publish doc/vhs/sample-session.gif

# release a new version pypi
bump-version newver="patch": test
    bin/new-version.sh {{newver}}

_lint:
    poetry run ruff check src/ tests/

# Run type checking with basedpyright (same errors as Pylance in VS Code)
_typecheck:
    poetry run basedpyright

# Run all linting checks (ruff + basedpyright)
lint: format _lint _typecheck

format:
    # Trailing whitespace is handled by the two ruff steps below: ruff check --fix
    # fixes W291/W293 and ruff format normalises the rest.  This recipe used to run a
    # bare `sed -i` first, which was redundant (it matched one level deep - 125 files,
    # where ruff covers 203), was a no-op on a clean tree, and left GNU sed's temp
    # files behind in tests/ whenever the run was interrupted.
    poetry run ruff check --fix src/ tests/
    poetry run ruff format src/ tests/

# standard quick test
test:
    poetry run pytest # test must pass

# Regenerate the local Jekyll report site.
site-rewrite:
    sb publish github rewrite

# serve the local Jekyll report site.
site-serve:
    sudo bundle install --quiet --gemfile ~/.local/state/starbash/publish/site/Gemfile
    bundle exec --gemfile ~/.local/state/starbash/publish/site/Gemfile jekyll build --source ~/.local/state/starbash/publish/site --destination ~/.local/state/starbash/publish/_site
    bundle exec --gemfile ~/.local/state/starbash/publish/site/Gemfile jekyll serve --source ~/.local/state/starbash/publish/site --destination ~/.local/state/starbash/publish/_site

# Regenerate and serve the local Jekyll report site.
site-view: site-rewrite site-serve

# a slow through test
test-slow: test process-one

test-integration:
    #!/usr/bin/env bash
    set -euo pipefail
    # If the USB cache's tmp symlink is in place, point TMPDIR at it so Python's
    # temp usage (pytest tmp dirs, tool scratch files, ...) stays off the /tmp
    # filesystem, which fills up during the integration runs.
    if [ -L "$HOME/.cache/starbash/tmp" ] && [ -d "$HOME/.cache/starbash/tmp" ]; then
        export TMPDIR="$HOME/.cache/starbash/tmp"
        echo "test-integration: using TMPDIR=$TMPDIR"
    fi
    poetry run pytest -m integration -n 0 -v

# record the end-to-end GUI movie (tests/gui_integration), then open it
test-integration-gui:
    #!/usr/bin/env bash
    set -euo pipefail
    movie="${STARBASH_GUI_MOVIE:-/tmp/gui.mp4}"
    # -n 0 on purpose: the movie must come from one process, and the recorder films that
    # process's one window.  The suite skips itself (with a printed reason) when there is
    # no ffmpeg or no dataset, so a bare container run is not a failure.  The dataset is
    # /test-data/asiair by default (one target, ~5 minutes end to end); set
    # GUI_MOVIE_TEST_DATA=/test-data to film the whole tree instead.
    STARBASH_GUI_MOVIE="$movie" poetry run pytest tests/gui_integration -m gui_integration -n 0 -v
    echo "Movie written to $movie - opening it..."
    if command -v xdg-open >/dev/null && xdg-open "$movie" >/dev/null 2>&1; then
        exit 0
    fi
    if command -v ffplay >/dev/null; then
        exec ffplay -autoexit -loglevel error "$movie"
    fi
    echo "No movie player found (install xdg-open or ffplay); the movie is still at $movie"

# Test in-place siril script usage
test-scripts:
    sb select target m13 # An easy test target from the small dataset
    # sb repo add ./siril-scripts/processing/VeraLux_HyperMetric_Stretch.toml
    sb process auto

# show dependency graph of tasks (requires graphviz installed)
depends:
    # options must precede the task name, and use = form:
    sb process doit graph --reverse --horizontal --show-subtasks --output=/tmp/tasks.dot process_all
    dot -Tsvg /tmp/tasks.dot -o /tmp/tasks.svg     # or -Tpng
    open /tmp/tasks.svg

#
# The desktop GUI (optional - needs the `gui` extra: `poetry install -E gui`)
#

# Run the starbash desktop GUI
gui:
    poetry run sb gui

# Download a copy of siril for experimenting with script export
download-siril:
    -git clone https://gitlab.com/free-astro/siril.git reference/siril