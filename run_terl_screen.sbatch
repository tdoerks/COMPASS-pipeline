#!/bin/bash
#SBATCH --job-name=terl_screen
#SBATCH --output=terl_screen_%j.log
#SBATCH --time=8:00:00
#SBATCH --cpus-per-task=16
#SBATCH --mem=32G
#SBATCH --mail-user=tylerdoe@ksu.edu
#SBATCH --mail-type=END,FAIL
#
# Screen COMPASS prophage proteins against the TerL reference set.
#
# Run run_terl_harvest.sbatch FIRST (it does the harvest + prep steps on a
# compute node), then submit this. Afterwards run the matching 'report'
# subcommand -- the final line prints it.
#
# Do NOT run any of these steps on a Beocat headnode (icr-clymene /
# icr-helios): they walk ~17k small files and heavy I/O on a shared login node
# degrades the cluster for everyone.
#
# --very-sensitive is deliberate: TerL is divergent, and DIAMOND's default
# mode misses real homologs. A missed homolog here looks like "this prophage
# has no terminase", which is the exact wrong conclusion.

set -euo pipefail

REPO=/fastscratch/tylerdoe/COMPASS-phage-therapy
RUN=/fastscratch/tylerdoe/COMPASS-runs/new_set
PREFIX=$RUN/terl_screen
REF=$REPO/assets/terl_reference_114.faa
IMG=$RUN/diamond.sif

cd "$RUN"

if [ ! -s "${PREFIX}_query.faa" ]; then
    echo "ERROR: ${PREFIX}_query.faa not found -- run the prep step first:" >&2
    echo "  python3 $REPO/bin/screen_prophage_terl.py prep \\" >&2
    echo "      --genomad-dir results_ecoli_8k/genomad_prophage \\" >&2
    echo "      --out-prefix $PREFIX" >&2
    exit 1
fi

# Pull the container once (the pipeline uses this same image for DIAMOND).
if [ ! -s "$IMG" ]; then
    echo "== pulling staphb/diamond =="
    apptainer pull "$IMG" docker://staphb/diamond
fi

RUN_DIAMOND="apptainer exec --bind $RUN --bind $REPO $IMG diamond"

echo "== diamond version =="
$RUN_DIAMOND --version

echo "== makedb: $(grep -c '>' "$REF") reference proteins =="
$RUN_DIAMOND makedb --in "$REF" --db "${PREFIX}_ref" --threads "${SLURM_CPUS_PER_TASK}"

echo "== blastp: $(grep -c '>' "${PREFIX}_query.faa") queries =="
$RUN_DIAMOND blastp \
    --query "${PREFIX}_query.faa" \
    --db "${PREFIX}_ref" \
    --out "${PREFIX}_hits.tsv" \
    --outfmt 6 qseqid sseqid pident length evalue bitscore qcovhsp \
    --very-sensitive \
    --evalue 1e-5 \
    --max-target-seqs 5 \
    --threads "${SLURM_CPUS_PER_TASK}"

echo "== done: $(wc -l < "${PREFIX}_hits.tsv") hit lines =="
echo
echo "Now run:"
echo "  python3 $REPO/bin/screen_prophage_terl.py report \\"
echo "      --hits ${PREFIX}_hits.tsv \\"
echo "      --map ${PREFIX}_query_map.tsv \\"
echo "      --ref-tsv $REPO/assets/terl_reference_114.tsv \\"
echo "      --out-prefix $PREFIX \\"
echo "      --harvest-regions $RUN/ecoli8k_terl_regions.tsv"
