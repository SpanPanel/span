#!/bin/bash

# Create the environment where there is none. An existing one is left alone: it may
# hold a local library (developer.md, "Working against unreleased library code"),
# and `uv sync` would put the published one back. Judged by pytest rather than by
# the folder, which an interrupted first sync leaves behind empty.
if [[ ! -x .venv/bin/pytest ]]; then
    if ! uv sync; then
        echo "Failed to install dependencies. Please check the output above."
        exit 1
    fi
fi

# Install pre-commit hooks (only if not already installed). Asked of git rather
# than assumed to be `.git/hooks`, because a worktree's `.git` is a file and its
# hooks live in the shared common directory.
hooks_path=$(git rev-parse --git-path hooks/pre-commit)
if [[ ! -f "$hooks_path" ]]; then
    prek install
    echo "Git hooks installed successfully!"
fi
