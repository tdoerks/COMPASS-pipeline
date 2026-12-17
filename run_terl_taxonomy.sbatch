#!/bin/bash
#SBATCH --job-name=terl_taxonomy
#SBATCH --output=terl_taxonomy_%j.log
#SBATCH --time=2:00:00
#SBATCH --cpus-per-task=1
#SBATCH --mem=8G
#SBATCH --mail-user=tylerdoe@ksu.edu
#SBATCH --mail-type=END,FAIL
#
# Attach geNomad ICTV taxonomy to the TerL clusters by walking the per-sample
# geNomad output -- the fallback when genomad_prophage_summary.tsv is not
# available.
#
# Walks ~8,449 virus_summary.tsv files, so it runs on a compute node, not a
# Beocat headnode (icr-clymene / icr-helios). The files are small, so this is
# much quicker than the harvest, which also read the gene tables.
#
# If genomad_prophage_summary.tsv DOES exist, skip this job and pass
# --genomad-summary to bin/cluster_taxonomy.py directly in an salloc instead.

set -euo pipefail

REPO=/fastscratch/tylerdoe/COMPASS-phage-therapy
RUN=/fastscratch/tylerdoe/COMPASS-runs/new_set
GENOMAD=$RUN/results_ecoli_8k/genomad_prophage
MEMBERS=$RUN/terl_clusters/terl_c098_members.tsv
REGIONS=$RUN/ecoli8k_terl_regions.tsv

cd "$RUN"

for f in "$MEMBERS" "$REGIONS"; do
    if [ ! -s "$f" ]; then
        echo "ERROR: $f not found" >&2
        exit 1
    fi
done

echo "== cluster taxonomy from per-sample geNomad output =="
python3 "$REPO/bin/cluster_taxonomy.py" \
    --members "$MEMBERS" \
    --regions "$REGIONS" \
    --genomad-dir "$GENOMAD" \
    --min-size 5 \
    --out-prefix "$RUN/terl98"

echo
echo "== done =="
echo "  $RUN/terl98_cluster_taxonomy.tsv"
echo "  $RUN/terl98_tip_annotation.tsv"
