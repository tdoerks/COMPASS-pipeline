#!/bin/bash
#SBATCH --job-name=terl_harvest
#SBATCH --output=terl_harvest_%j.log
#SBATCH --time=4:00:00
#SBATCH --cpus-per-task=2
#SBATCH --mem=8G
#SBATCH --mail-user=tylerdoe@ksu.edu
#SBATCH --mail-type=END,FAIL
#
# Harvest TerL from geNomad annotations AND build the DIAMOND query set.
#
# Both steps walk ~17k small files under results_*/genomad_prophage, so they
# belong on a compute node, not a Beocat headnode (icr-clymene / icr-helios) --
# heavy small-file I/O on a shared login node degrades the cluster for everyone.
# Submit this instead of running the scripts interactively.
#
# Single-threaded Python; the job is I/O bound, so extra cores do not help.

set -euo pipefail

REPO=/fastscratch/tylerdoe/COMPASS-phage-therapy
RUN=/fastscratch/tylerdoe/COMPASS-runs/new_set
GENOMAD=$RUN/results_ecoli_8k/genomad_prophage

cd "$RUN"

if [ ! -d "$GENOMAD" ]; then
    echo "ERROR: $GENOMAD not found" >&2
    exit 1
fi

echo "== harvest: TerL from geNomad marker annotations =="
python3 "$REPO/bin/harvest_prophage_terl.py" \
    --genomad-dir "$GENOMAD" \
    --out-prefix "$RUN/ecoli8k"

echo
echo "== prep: DIAMOND query set =="
python3 "$REPO/bin/screen_prophage_terl.py" prep \
    --genomad-dir "$GENOMAD" \
    --out-prefix "$RUN/terl_screen"

echo
echo "== done =="
echo "Review $RUN/ecoli8k_terl_markers.tsv, then submit:"
echo "  sbatch $REPO/run_terl_screen.sbatch"
