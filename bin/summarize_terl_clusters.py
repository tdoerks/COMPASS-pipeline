#!/usr/bin/env python3
"""
summarize_terl_clusters.py

Summarise a CD-HIT identity sweep over prophage TerL proteins, so a clustering
threshold can be chosen from the data instead of by eye.

Reads the *.clstr files produced by run_terl_cluster.sbatch and reports, per
threshold:

    clusters            how many groups
    singletons          clusters of one, and their share of all sequences
    clusters >= N       groups meeting the minimum size
    seqs in those       how much of the data they hold
    median / max size   shape of the distribution
    top-10 share        whether a few groups swallow everything

The collapse curve (clusters vs threshold) shows where loosening the
threshold stops splitting real groups and starts merging distinct ones: look
for where the cluster count flattens.

Optionally writes the representative sequences for clusters meeting the
minimum size, for a given threshold.

NOTE ON --min-size: filtering out small clusters discards rare and divergent
lineages, which is a biased filter -- it keeps the abundant lambdoid/Stx
prophages and removes exactly the unusual ones. Fine for a preliminary look
at the dominant structure; not a basis for claims about diversity. The full
cluster table is always written, so nothing is lost.

Usage:
    python3 bin/summarize_terl_clusters.py --clstr-dir terl_clusters --min-size 5

    python3 bin/summarize_terl_clusters.py --clstr-dir terl_clusters \
        --min-size 5 --extract 0.90 --faa ecoli8k_terl.faa --out-prefix terl90
"""

import argparse
import re
import sys
from pathlib import Path

# CD-HIT .clstr member line:
#   0\t641aa, >name... *            (representative)
#   1\t590aa, >name... at 85.00%
MEMBER_RE = re.compile(r"^\s*\d+\s+(\d+)aa,\s+>(.*?)\.\.\.\s*(\*|at\s|$)")


def parse_clstr(path):
    """Return [[(name, length, is_rep), ...], ...] -- one list per cluster."""
    clusters, current = [], None
    with open(path) as fh:
        for line in fh:
            if line.startswith(">"):
                if current is not None:
                    clusters.append(current)
                current = []
                continue
            m = MEMBER_RE.match(line)
            if m and current is not None:
                length, name, tail = m.group(1), m.group(2), m.group(3)
                current.append((name, int(length), tail.strip() == "*"))
    if current is not None:
        clusters.append(current)
    return clusters


def threshold_of(path):
    """terl_c090.clstr -> 0.90"""
    m = re.search(r"_c(\d+)\.clstr$", path.name)
    if not m:
        return None
    digits = m.group(1)
    return float(f"0.{digits[1:]}") if digits.startswith("0") else float(f"0.{digits}")


def read_fasta(path):
    name, chunks = None, []
    with open(path) as fh:
        for line in fh:
            line = line.rstrip("\n")
            if line.startswith(">"):
                if name is not None:
                    yield name, "".join(chunks)
                name, chunks = line[1:].split(None, 1)[0], []
            elif line.strip():
                chunks.append(line.strip())
    if name is not None:
        yield name, "".join(chunks)


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--clstr-dir", required=True, type=Path)
    ap.add_argument("--min-size", type=int, default=5,
                    help="cluster size to report as the minimum (default 5)")
    ap.add_argument("--extract", type=float, default=None,
                    metavar="0.90",
                    help="also write representatives for this threshold")
    ap.add_argument("--faa", type=Path, default=None,
                    help="the clustered FASTA, required with --extract")
    ap.add_argument("--out-prefix", default=None,
                    help="output prefix, required with --extract")
    args = ap.parse_args()

    paths = sorted(args.clstr_dir.glob("*.clstr"))
    if not paths:
        sys.exit(f"error: no *.clstr files in {args.clstr_dir}")

    print(f"{'thresh':>7} {'clusters':>9} {'singletons':>11} {'sing%':>7} "
          f"{'>=' + str(args.min_size):>7} {'seqs in':>9} {'seq%':>6} "
          f"{'median':>7} {'max':>7} {'top10%':>7}")
    print("-" * 86)

    tables = {}
    for path in paths:
        thresh = threshold_of(path)
        clusters = parse_clstr(path)
        sizes = sorted((len(c) for c in clusters), reverse=True)
        total = sum(sizes)
        if not total:
            continue
        singles = sum(1 for s in sizes if s == 1)
        big = [s for s in sizes if s >= args.min_size]
        in_big = sum(big)
        median = sorted(sizes)[len(sizes) // 2]
        top10 = sum(sizes[:10])
        label = f"{thresh:.2f}" if thresh is not None else path.stem
        print(f"{label:>7} {len(clusters):>9} {singles:>11} "
              f"{singles / total * 100:>6.1f}% {len(big):>7} {in_big:>9} "
              f"{in_big / total * 100:>5.1f}% {median:>7} {sizes[0]:>7} "
              f"{top10 / total * 100:>6.1f}%")
        tables[thresh] = (path, clusters)

    # Per-threshold cluster membership tables, so nothing is lost.
    for thresh, (path, clusters) in tables.items():
        out = args.clstr_dir / f"{path.stem}_members.tsv"
        with open(out, "w") as fh:
            fh.write("cluster\tsize\trepresentative\tmember\tlength_aa\n")
            for i, members in enumerate(clusters):
                rep = next((n for n, _l, r in members if r), members[0][0])
                for name, length, _is_rep in members:
                    fh.write(f"{i}\t{len(members)}\t{rep}\t{name}\t{length}\n")
    print(f"\nper-cluster membership written next to each .clstr "
          f"(*_members.tsv)", file=sys.stderr)

    if args.extract is not None:
        if not args.faa or not args.out_prefix:
            sys.exit("error: --extract requires --faa and --out-prefix")
        match = [(t, v) for t, v in tables.items()
                 if t is not None and abs(t - args.extract) < 1e-9]
        if not match:
            sys.exit(f"error: no .clstr for threshold {args.extract}; "
                     f"have {sorted(t for t in tables if t is not None)}")
        _thresh, (_path, clusters) = match[0]
        keep = {}
        for i, members in enumerate(clusters):
            if len(members) < args.min_size:
                continue
            rep = next((n for n, _l, r in members if r), members[0][0])
            keep[rep] = (i, len(members))
        seqs = dict(read_fasta(args.faa))
        missing = [r for r in keep if r not in seqs]
        if missing:
            print(f"warn: {len(missing)} representatives not found in "
                  f"{args.faa} (first: {missing[0]})", file=sys.stderr)
        written = 0
        with open(f"{args.out_prefix}_reps.faa", "w") as fh:
            for rep, (cid, size) in sorted(keep.items(), key=lambda kv: -kv[1][1]):
                seq = seqs.get(rep)
                if not seq:
                    continue
                fh.write(f">cluster{cid}_n{size}_{rep}\n")
                for j in range(0, len(seq), 60):
                    fh.write(seq[j:j + 60] + "\n")
                written += 1
        print(f"\nextracted {written} representatives "
              f"(clusters >= {args.min_size} at {args.extract}) -> "
              f"{args.out_prefix}_reps.faa", file=sys.stderr)


if __name__ == "__main__":
    main()
