#!/usr/bin/env python3
"""
cluster_taxonomy.py

Attach geNomad ICTV taxonomy to TerL clusters, to answer "what are the big
clusters?" and to provide tip annotations for the tree.

The join is:

    *_members.tsv  (cluster -> tip)          from summarize_terl_clusters.py
    *_terl_regions.tsv (tip -> sample, region)  from harvest_prophage_terl.py
    geNomad virus summary (sample, region -> taxonomy)

The taxonomy comes either from the already-aggregated
genomad_prophage_summary.tsv (its genomad_virus_summary_json column holds
per-region seq + taxonomy -- one file, fast), or, failing that, by walking the
per-sample geNomad output. Prefer the aggregate: walking 8,449 sample
directories belongs in a batch job.

Unmatched regions are counted and reported rather than dropped silently -- a
naming mismatch between geNomad's seq_name and the region derived from gene
names would otherwise look like "no taxonomy available".

Outputs:
    <prefix>_cluster_taxonomy.tsv   per cluster: size, representative, sample
                                    count, top family/genus, family breakdown
    <prefix>_tip_annotation.tsv     per representative tip, for the tree:
                                    cluster, size, family, genus

Usage:
    python3 bin/cluster_taxonomy.py \
        --members terl_clusters/terl_c098_members.tsv \
        --regions ecoli8k_terl_regions.tsv \
        --genomad-summary results_ecoli_8k/summary/genomad_prophage_summary.tsv \
        --min-size 5 --out-prefix terl98
"""

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harvest_prophage_terl import find_samples  # noqa: E402

csv.field_size_limit(min(sys.maxsize, 2**31 - 1))

UNCLASSIFIED = "unclassified"


def ictv_from_taxonomy(tax):
    """
    geNomad taxonomy string -> (family, genus, raw, deepest).

    geNomad frequently stops at class (Caudoviricetes) and populates no family
    or genus at all, so family/genus alone report everything as unclassified
    and hide the fact that taxonomy WAS assigned. `raw` keeps the whole string
    and `deepest` the last populated rank, so the real resolution is visible.
    """
    raw = (tax or "").strip()
    parts = [p.strip() for p in raw.split(";")]
    family = parts[6] if len(parts) > 6 and parts[6] else UNCLASSIFIED
    genus = parts[8] if len(parts) > 8 and parts[8] else UNCLASSIFIED
    populated = [p for p in parts if p]
    deepest = populated[-1] if populated else UNCLASSIFIED
    return family, genus, raw or UNCLASSIFIED, deepest


def load_taxonomy_from_summary(path):
    """(sample, seq) -> (family, genus) from genomad_prophage_summary.tsv."""
    tax = {}
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            sample = row.get("sample_id", "")
            blob = row.get("genomad_virus_summary_json", "") or "[]"
            try:
                entries = json.loads(blob)
            except json.JSONDecodeError:
                continue
            for entry in entries:
                seq = entry.get("seq", "")
                if seq:
                    tax[(sample, seq)] = ictv_from_taxonomy(entry.get("taxonomy"))
    return tax


def load_taxonomy_from_dir(genomad_dir):
    """(sample, seq) -> (family, genus) by walking per-sample geNomad output."""
    tax = {}
    for n, (sample, summary) in enumerate(find_samples(genomad_dir), 1):
        path = summary / f"{sample}_virus_summary.tsv"
        if not path.exists():
            continue
        try:
            with open(path, newline="") as fh:
                for row in csv.DictReader(fh, delimiter="\t"):
                    seq = row.get("seq_name", "")
                    if seq:
                        tax[(sample, seq)] = ictv_from_taxonomy(row.get("taxonomy"))
        except OSError as exc:
            print(f"  warn: {sample}: {exc}", file=sys.stderr)
        if n % 1000 == 0:
            print(f"  {n} samples, {len(tax)} regions", file=sys.stderr)
    return tax


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--members", required=True, type=Path,
                    help="*_members.tsv from summarize_terl_clusters.py")
    ap.add_argument("--regions", required=True, type=Path,
                    help="*_terl_regions.tsv from harvest_prophage_terl.py")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--genomad-summary", type=Path,
                     help="genomad_prophage_summary.tsv (preferred: one file)")
    src.add_argument("--genomad-dir", type=Path,
                     help="per-sample geNomad output (slow; use a batch job)")
    ap.add_argument("--min-size", type=int, default=1,
                    help="only report clusters at least this large")
    ap.add_argument("--out-prefix", required=True)
    ap.add_argument("--top-families", type=int, default=3,
                    help="families to list in the breakdown (default 3)")
    args = ap.parse_args()

    # tip -> (sample, region)
    tip_region = {}
    with open(args.regions, newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            tip_region[row["tip"]] = (row["sample"], row["region"])
    print(f"{len(tip_region)} tips in {args.regions.name}", file=sys.stderr)

    if args.genomad_summary:
        print(f"reading taxonomy from {args.genomad_summary.name}", file=sys.stderr)
        tax = load_taxonomy_from_summary(args.genomad_summary)
    else:
        print(f"walking {args.genomad_dir} for taxonomy", file=sys.stderr)
        tax = load_taxonomy_from_dir(args.genomad_dir)
    print(f"{len(tax)} regions with taxonomy", file=sys.stderr)

    # cluster -> members
    clusters = defaultdict(list)
    rep_of = {}
    size_of = {}
    with open(args.members, newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            cid = int(row["cluster"])
            clusters[cid].append(row["member"])
            rep_of[cid] = row["representative"]
            size_of[cid] = int(row["size"])

    n_unmatched = 0
    rows = []
    for cid, members in clusters.items():
        if size_of[cid] < args.min_size:
            continue
        families, genera, samples = Counter(), Counter(), set()
        deepests, raws = Counter(), Counter()
        for tip in members:
            entry = tip_region.get(tip)
            if not entry:
                n_unmatched += 1
                continue
            sample, region = entry
            samples.add(sample)
            hit = tax.get((sample, region))
            if hit is None:
                n_unmatched += 1
                families[UNCLASSIFIED] += 1
                genera[UNCLASSIFIED] += 1
                deepests[UNCLASSIFIED] += 1
                continue
            families[hit[0]] += 1
            genera[hit[1]] += 1
            raws[hit[2]] += 1
            deepests[hit[3]] += 1
        top_fam = families.most_common(1)[0][0] if families else UNCLASSIFIED
        top_gen = genera.most_common(1)[0][0] if genera else UNCLASSIFIED
        breakdown = "; ".join(f"{f} ({n})" for f, n
                              in families.most_common(args.top_families))
        top_deepest = deepests.most_common(1)[0][0] if deepests else UNCLASSIFIED
        top_raw = raws.most_common(1)[0][0] if raws else UNCLASSIFIED
        rows.append({
            "cluster": cid,
            "size": size_of[cid],
            "representative": rep_of[cid],
            "n_samples": len(samples),
            "top_family": top_fam,
            "top_genus": top_gen,
            "deepest_rank": top_deepest,
            "family_breakdown": breakdown,
            "top_taxonomy": top_raw,
        })

    rows.sort(key=lambda r: -r["size"])

    cols = ["cluster", "size", "representative", "n_samples", "top_family",
            "top_genus", "deepest_rank", "family_breakdown", "top_taxonomy"]
    with open(f"{args.out_prefix}_cluster_taxonomy.tsv", "w") as fh:
        fh.write("\t".join(cols) + "\n")
        for row in rows:
            fh.write("\t".join(str(row[c]) for c in cols) + "\n")

    # Tip annotation keyed the way the extracted FASTA names them.
    with open(f"{args.out_prefix}_tip_annotation.tsv", "w") as fh:
        fh.write("tip\tcluster\tsize\tfamily\tgenus\tdeepest_rank\t"
                 "n_samples\n")
        for row in rows:
            tip = f"cluster{row['cluster']}_n{row['size']}_{row['representative']}"
            fh.write(f"{tip}\t{row['cluster']}\t{row['size']}\t"
                     f"{row['top_family']}\t{row['top_genus']}\t"
                     f"{row['deepest_rank']}\t{row['n_samples']}\n")

    print("", file=sys.stderr)
    print(f"clusters reported : {len(rows)}", file=sys.stderr)
    if n_unmatched:
        print(f"members with no taxonomy : {n_unmatched} "
              f"-- if this is most of them, geNomad seq_name and the derived "
              f"region name disagree", file=sys.stderr)
    print("", file=sys.stderr)
    print(f"{'cluster':>8} {'size':>6} {'samples':>8}  deepest rank assigned",
          file=sys.stderr)
    for row in rows[:15]:
        print(f"{row['cluster']:>8} {row['size']:>6} {row['n_samples']:>8}  "
              f"{row['deepest_rank']}", file=sys.stderr)
    all_deep = Counter(r["deepest_rank"] for r in rows)
    print("\ndeepest rank across reported clusters:", file=sys.stderr)
    for label, n in all_deep.most_common(8):
        print(f"  {n:4d}  {label}", file=sys.stderr)


if __name__ == "__main__":
    main()
