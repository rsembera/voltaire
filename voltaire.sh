#!/bin/bash
export PYTHONPATH="/home/rick/Applications/voltaire"
exec python3 -m voltaire.app "$@"
