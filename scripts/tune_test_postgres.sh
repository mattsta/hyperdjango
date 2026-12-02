#!/usr/bin/env bash
# Tune a LOCAL, TEST-ONLY PostgreSQL for the hyper-test suite.
#
#   bash scripts/tune_test_postgres.sh           # apply (then restart PostgreSQL)
#   bash scripts/tune_test_postgres.sh --reset   # undo every setting this applies
#
# NEVER run this against a PostgreSQL that holds data you care about: it turns
# off fsync and full-page writes, so a crash or power loss can corrupt the
# cluster. That is the trade a disposable test host makes, and the reason it is
# opt-in and separate from dev_bootstrap.sh.
#
# Why each setting (measured on a 10-core / 64 GB dev host, 2026-09-30): a full
# suite drives ~1,500 test files through hundreds of slot schemas, and with the
# stock settings its own checkpoints ran for minutes — one spent 161 s just
# syncing the 51,930 relation files the slot databases hold — while every
# commit waited behind them.
#
#   fsync / full_page_writes / synchronous_commit = off
#       No flush on commit and no sync at checkpoint: the checkpoint's sync
#       phase disappears and commits never wait on the disk. (Test sessions
#       already set synchronous_commit=off through the runner's locator.)
#   max_wal_size = 16GB, checkpoint_timeout = 30min
#       The suite's WAL volume forced a checkpoint every few minutes at 1 GB.
#   shared_buffers = 8GB, effective_cache_size = 32GB, wal_buffers = 64MB,
#   maintenance_work_mem = 1GB, random_page_cost = 1.1
#       Sized for a 64 GB machine with an SSD; shared_buffers needs a restart.
#
# Every setting goes through ALTER SYSTEM (postgresql.auto.conf), so --reset
# removes exactly these and nothing an operator wrote in postgresql.conf.

set -euo pipefail

SETTINGS=(
    "fsync=off"
    "full_page_writes=off"
    "synchronous_commit=off"
    "max_wal_size=16GB"
    "checkpoint_timeout=30min"
    "shared_buffers=8GB"
    "effective_cache_size=32GB"
    "wal_buffers=64MB"
    "maintenance_work_mem=1GB"
    "random_page_cost=1.1"
)

run() { psql -XqAt -d postgres -v ON_ERROR_STOP=1 -c "$1"; }

if [ "${1:-}" = "--reset" ]; then
    for kv in "${SETTINGS[@]}"; do
        run "ALTER SYSTEM RESET ${kv%%=*}"
    done
    echo "reset ${#SETTINGS[@]} settings — restart PostgreSQL to apply"
    exit 0
fi

for kv in "${SETTINGS[@]}"; do
    run "ALTER SYSTEM SET ${kv%%=*} = '${kv#*=}'"
done
echo "applied ${#SETTINGS[@]} settings — restart PostgreSQL to apply:"
echo "  macOS (Homebrew): brew services restart postgresql@18"
echo "  Linux (systemd):  sudo systemctl restart postgresql"
