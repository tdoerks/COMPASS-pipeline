#!/bin/bash
#SBATCH --job-name=terl_cluster
#SBATCH --output=terl_cluster_%j.log
#SBATCH --time=2:00:00
#SBATCH --cpus-per-task=8
#SBATCH --mem=16G
#SBATCH --mail-user=tylerdoe@ksu.edu
#SBATCH --mail-type=END,FAIL
#
# PRELIMINARY TerL clustering sweep: CD-HIT at six identity thresholds, to see
# what group structure is in the 22k prophage TerL proteins before deciding
# anything. No sequence QC filtering at this stage -- this is a look, not the
# final set.
#
# Runs on a compute node, not a Beocat headnode (icr-clymene / icr-helios).
#
# -aS 0.8 requires the shorter sequence to be 80% covered by the alignment.
# This is NOT sequence filtering, it is a clustering parameter: CD-HIT imposes
# no coverage cutoff by default, so a 280 aa fragment would otherwise cluster
# into a 600 aa full-length TerL and inflate the large clusters. Fragments are
# common here because these are truncated prophages.
#
# -n 5 is the word size CD-HIT requires for thresholds of 0.7 and above.

set -euo pipefail

REPO=/fastscratch/tylerdoe/COMPASS-phage-therapy
RUN=/fastscratch/tylerdoe/COMPASS-runs/new_set
IN=$RUN/ecoli8k_terl.faa
OUT=$RUN/terl_clusters
IMG=$RUN/cdhit.sif

mkdir -p "$OUT"
cd "$OUT"

if [ ! -s "$IN" ]; then
    echo "ERROR: $IN not found -- run run_terl_harvest.sbatch first" >&2
    exit 1
fi

if [ ! -s "$IMG" ]; then
    echo "== pulling cd-hit =="
    apptainer pull "$IMG" docker://quay.io/biocontainers/cd-hit:4.8.1--h5ca1c30_13
fi

CDHIT="apptainer exec --bind $RUN --bind $REPO $IMG cd-hit"

echo "== input: $(grep -c '>' "$IN") TerL proteins =="

for C in 0.70 0.80 0.85 0.90 0.95 0.98; do
    TAG=${C/./}
    echo
    echo "== cd-hit -c $C =="
    $CDHIT \
        -i "$IN" \
        -o "$OUT/terl_c${TAG}" \
        -c "$C" \
        -n 5 \
        -aS 0.8 \
        -d 0 \
        -M 14000 \
        -T "${SLURM_CPUS_PER_TASK}"
    echo "   representatives: $(grep -c '>' "$OUT/terl_c${TAG}")"
done

echo
echo "== done =="
echo "Now summarise:"
echo "  python3 $REPO/bin/summarize_terl_clusters.py \\"
echo "      --clstr-dir $OUT --min-size 5"
