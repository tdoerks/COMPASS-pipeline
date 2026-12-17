#!/bin/bash
#SBATCH --job-name=terl_tree
#SBATCH --output=terl_tree_%j.log
#SBATCH --time=12:00:00
#SBATCH --cpus-per-task=8
#SBATCH --mem=16G
#SBATCH --mail-user=tylerdoe@ksu.edu
#SBATCH --mail-type=END,FAIL
#
# Build the preliminary prophage TerL phylogeny:
#
#   cluster representatives + TerL references
#     -> MAFFT L-INS-i     (--localpair --maxiterate 1000)
#     -> trimAl            (-automated1)
#     -> IQ-TREE 2         (-m MFP -B 1000 -alrt 1000)
#
# Runs on a compute node, not a Beocat headnode (icr-clymene / icr-helios).
#
# Choices, and why:
#
# * L-INS-i rather than --auto. At ~250 sequences the accurate mode is cheap,
#   whereas --auto would drop to a progressive method on sequence count alone.
#
# * trimAl -automated1. These are divergent sequences and include fragments
#   from truncated prophages, so an untrimmed alignment carries a lot of
#   poorly-aligned columns. -automated1 is trimAl's heuristic tuned for ML
#   tree building.
#
# * IQ-TREE rather than FastTree. ModelFinder (-m MFP) selects the protein
#   substitution model from the data instead of assuming one, and -B / -alrt
#   give two independent support measures. FastTree would take seconds rather
#   than minutes, but at this tip count there is no reason to trade the rigour.
#
# * References included in full (114), even though only 14 are enterobacterial.
#   The distant ones (archaeal, cyanophage, firmicute) will sit on long
#   branches, which is a genuine concern for resolution among the E. coli
#   prophages -- but pruning afterwards is one command, whereas starting narrow
#   means guessing which references matter before looking at anything.
#
# * Rooting: the archaeal TerL references are the outgroup. They are the only
#   sequences here whose hosts are not bacteria, so they root the tree without
#   sitting inside the ingroup. IQ-TREE is run unrooted; root at the archaeal
#   clade when viewing (the tip names carry REF_<organism>, and
#   assets/terl_reference_114.tsv gives host_group per reference).
#
# NOTE: tips represent wildly unequal numbers of genomes -- cluster sizes run
# from 4,882 down to 5. Each representative's name carries its cluster size
# (cluster<N>_n<size>_<tip>), so keep that visible when reading the tree. A tip
# standing for 4,882 prophages and one standing for 5 are not equals.

set -euo pipefail

REPO=/fastscratch/tylerdoe/COMPASS-phage-therapy
RUN=/fastscratch/tylerdoe/COMPASS-runs/new_set
WORK=$RUN/terl_tree_${REFSET:-all}

REPS=$RUN/terl98_reps.faa
REFS_ALL=$REPO/assets/terl_reference_114.faa
REF_TSV=$REPO/assets/terl_reference_114.tsv

# Which references to include. Set REFSET when submitting:
#   sbatch --export=ALL,REFSET=entero run_terl_tree.sbatch
#
#   all     all 114 references. Maximum context, but the archaeal/cyanophage/
#           firmicute TerLs share little alignable sequence with enterobacterial
#           ones, so MAFFT produces a very gappy alignment and trimAl then keeps
#           only the universal core. Measured on the first run: 3,380 columns
#           -> 179 after trimming, against 247 taxa. FEWER SITES THAN TAXA, so
#           support is weak exactly where it matters.
#   entero  enterobacterial + other gammaproteobacterial references only
#           (host_group in the reference TSV). Much less gappy, so far more
#           columns survive trimming. This is the one to interpret.
#   none    cluster representatives only, no references. Best column retention,
#           but nothing to anchor the tree to and no outgroup to root on.
REFSET=${REFSET:-all}

MAFFT_IMG=$RUN/mafft.sif
TRIMAL_IMG=$RUN/trimal.sif
IQTREE_IMG=$RUN/iqtree2.sif

mkdir -p "$WORK"
cd "$WORK"

for f in "$REPS" "$REFS_ALL"; do
    if [ ! -s "$f" ]; then
        echo "ERROR: $f not found" >&2
        echo "  reps come from: summarize_terl_clusters.py --extract 0.98" >&2
        exit 1
    fi
done

# Pull the containers once. Versions pinned, not :latest, so a rerun months
# from now produces the same tree.
pull() {  # pull <image-path> <docker-uri>
    if [ ! -s "$1" ]; then
        echo "== pulling $2 =="
        apptainer pull "$1" "docker://$2"
    fi
}
pull "$MAFFT_IMG"  "staphb/mafft:7.526"
pull "$TRIMAL_IMG" "staphb/trimal:1.5.1"
pull "$IQTREE_IMG" "staphb/iqtree2:2.4.0"

BIND="--bind $RUN --bind $REPO"

# Build the reference subset for this REFSET.
REFS=$WORK/refs_${REFSET}.faa
case "$REFSET" in
  all)
    cp "$REFS_ALL" "$REFS"
    ;;
  none)
    : > "$REFS"
    ;;
  entero)
    python3 - "$REFS_ALL" "$REF_TSV" "$REFS" <<'PYSUB'
import sys
faa, tsv, out = sys.argv[1:4]
keep = set()
with open(tsv) as fh:
    header = fh.readline().rstrip("\n").split("\t")
    ti, gi = header.index("tip"), header.index("host_group")
    for line in fh:
        f = line.rstrip("\n").split("\t")
        if len(f) > max(ti, gi) and f[gi] in ("enterobacterial", "other_gammaproteo"):
            keep.add(f[ti])
written, emit = 0, False
with open(faa) as fh, open(out, "w") as oh:
    for line in fh:
        if line.startswith(">"):
            emit = line[1:].split()[0] in keep
            written += emit
        if emit:
            oh.write(line)
print(f"  reference subset: {written} of {len(keep)} gammaproteobacterial tips")
PYSUB
    ;;
  *)
    echo "ERROR: REFSET must be all, entero or none (got '$REFSET')" >&2
    exit 1
    ;;
esac

echo "== input (REFSET=$REFSET) =="
echo "  cluster representatives : $(grep -c '>' "$REPS")"
echo "  references              : $(grep -c '>' "$REFS" || echo 0)"

cat "$REPS" "$REFS" > "$WORK/terl_combined.faa"
echo "  combined                : $(grep -c '>' "$WORK/terl_combined.faa")"

# Guard against duplicate names: IQ-TREE will refuse, and a silent collision
# would quietly drop a tip.
DUPES=$(grep '^>' "$WORK/terl_combined.faa" | sort | uniq -d | head)
if [ -n "$DUPES" ]; then
    echo "ERROR: duplicate sequence names in the combined FASTA:" >&2
    echo "$DUPES" >&2
    exit 1
fi

echo
echo "== MAFFT L-INS-i =="
apptainer exec $BIND "$MAFFT_IMG" mafft --version
apptainer exec $BIND "$MAFFT_IMG" mafft \
    --localpair \
    --maxiterate 1000 \
    --thread "${SLURM_CPUS_PER_TASK}" \
    --reorder \
    "$WORK/terl_combined.faa" > "$WORK/terl_aln.faa"
echo "  alignment columns: $(awk '/^>/{if(seen)exit; seen=1; next}
    {c+=length($0)} END{print c}' "$WORK/terl_aln.faa")"

echo
echo "== trimAl -automated1 =="
apptainer exec $BIND "$TRIMAL_IMG" trimal --version
apptainer exec $BIND "$TRIMAL_IMG" trimal \
    -in "$WORK/terl_aln.faa" \
    -out "$WORK/terl_trimmed.faa" \
    -automated1 \
    -htmlout "$WORK/terl_trimmed.html"

TRIMMED_COLS=$(awk '/^>/{if(seen)exit; seen=1; next}
    {c+=length($0)} END{print c}' "$WORK/terl_trimmed.faa")
NTIPS=$(grep -c '>' "$WORK/terl_combined.faa")
echo "  columns after trimming: $TRIMMED_COLS (from $(awk '/^>/{if(s)exit; s=1; next}
    {c+=length($0)} END{print c}' "$WORK/terl_aln.faa"))"
echo "  taxa: $NTIPS"
if [ "$TRIMMED_COLS" -lt "$NTIPS" ]; then
    echo "  WARNING: fewer alignment columns than taxa -- support will be weak."
    echo "           Try REFSET=entero, or trimAl -gt 0.5 instead of -automated1."
fi

if [ ! -s "$WORK/terl_trimmed.faa" ]; then
    echo "ERROR: trimAl produced an empty alignment -- -automated1 can strip" >&2
    echo "       everything when sequences are too divergent. Retry with a" >&2
    echo "       gap-threshold instead, e.g. -gt 0.5." >&2
    exit 1
fi

echo
echo "== IQ-TREE 2 =="
apptainer exec $BIND "$IQTREE_IMG" iqtree2 --version
apptainer exec $BIND "$IQTREE_IMG" iqtree2 \
    -s "$WORK/terl_trimmed.faa" \
    --prefix "$WORK/terl_tree" \
    -m MFP \
    -B 1000 \
    -alrt 1000 \
    -T "${SLURM_CPUS_PER_TASK}" \
    -redo

echo
echo "== done =="
echo "  tree      : $WORK/terl_tree.treefile"
echo "  support   : $WORK/terl_tree.contree (consensus)"
echo "  model     : $(grep -m1 'Best-fit model' "$WORK/terl_tree.iqtree" || true)"
echo "  log       : $WORK/terl_tree.iqtree"
echo
echo "Annotate tips with:"
echo "  $RUN/terl98_tip_annotation.tsv          (cluster size, deepest rank)"
echo "  $REPO/assets/terl_reference_114.tsv     (reference host_group, organism)"
