#!/usr/bin/env python3
"""
screen_prophage_terl.py

Screen every COMPASS prophage protein against a TerL reference set with
DIAMOND, to measure how many prophage regions actually carry a large
terminase subunit -- independently of geNomad's own annotations.

This cross-checks harvest_prophage_terl.py. That script finds TerL from
geNomad marker/description annotations; this one finds it by homology. The
disagreement between them is the interesting result:

    geNomad called TerL + DIAMOND hit  -> high confidence
    geNomad called TerL + no hit       -> annotation artifact
    geNomad silent    + DIAMOND hit    -> annotation gap, recovered
    geNomad silent    + no hit         -> genuinely no TerL (truncated or
                                          decayed prophage)

Two subcommands, because DIAMOND itself runs in a container on the cluster:

    prep    build the query FASTA + id map from geNomad output
    report  parse DIAMOND output into per-region calls and the cross-tab

Run 'prep' via run_terl_harvest.sbatch on a compute node, not on a Beocat
headnode -- it walks ~17k small files.

Between them, run DIAMOND (see run_terl_screen.sbatch). Use --very-sensitive:
TerL is divergent enough that default mode misses real homologs, which is
exactly the error that would make a prophage look terminase-free.

Query ids are short (q0000001) rather than the original geNomad gene names,
which are long and contain commas -- this keeps the DIAMOND output small and
avoids parsing surprises. The map file carries the full provenance.

Usage:
    python3 bin/screen_prophage_terl.py prep \
        --genomad-dir results_ecoli_8k/genomad_prophage --out-prefix screen

    python3 bin/screen_prophage_terl.py report \
        --hits screen_hits.tsv --map screen_query_map.tsv \
        --ref-tsv assets/terl_reference_114.tsv --out-prefix screen \
        --harvest-regions ecoli8k_terl_regions.tsv
"""

import argparse
import csv
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harvest_prophage_terl import (  # noqa: E402
    count_regions,
    find_samples,
    read_fasta,
    region_of,
)

MIN_TERL_AA = 250


def cmd_prep(args):
    samples = list(find_samples(args.genomad_dir))
    if not samples:
        sys.exit(f"error: no geNomad sample output under {args.genomad_dir}")
    print(f"found {len(samples)} samples", file=sys.stderr)

    prefix = args.out_prefix
    n_seqs = n_short = 0
    regions_per_sample = []
    with open(f"{prefix}_query.faa", "w") as fa, \
         open(f"{prefix}_query_map.tsv", "w") as mp:
        mp.write("qid\tsample\tregion\tgene\tlength_aa\n")
        for n, (sample, summary) in enumerate(samples, 1):
            faa = summary / f"{sample}_virus_proteins.faa"
            if not faa.exists():
                continue
            try:
                for gene, seq in read_fasta(faa):
                    seq = seq.rstrip("*")
                    # TerL is ~400-600 aa; skipping short proteins removes
                    # most of the query set at no cost to sensitivity.
                    if len(seq) < args.min_len:
                        n_short += 1
                        continue
                    n_seqs += 1
                    qid = f"q{n_seqs:07d}"
                    fa.write(f">{qid}\n")
                    for i in range(0, len(seq), 60):
                        fa.write(seq[i:i + 60] + "\n")
                    mp.write(f"{qid}\t{sample}\t{region_of(gene)}\t{gene}\t"
                             f"{len(seq)}\n")
            except OSError as exc:
                print(f"  warn: {sample}: {exc}", file=sys.stderr)
            regions_per_sample.append((sample, count_regions(summary, sample)))
            if args.progress_every and n % args.progress_every == 0:
                print(f"  {n} samples, {n_seqs} queries", file=sys.stderr)

    with open(f"{prefix}_regions.tsv", "w") as fh:
        fh.write("sample\tprophage_regions\n")
        for sample, n_regions in regions_per_sample:
            fh.write(f"{sample}\t{n_regions}\n")

    total_regions = sum(n for _, n in regions_per_sample)
    print("", file=sys.stderr)
    print(f"queries written  : {n_seqs}", file=sys.stderr)
    print(f"skipped as short : {n_short} (<{args.min_len} aa)", file=sys.stderr)
    print(f"prophage regions : {total_regions}", file=sys.stderr)
    print(f"\nnext: run DIAMOND on {prefix}_query.faa "
          f"(see run_terl_screen.sbatch)", file=sys.stderr)


def load_ref_meta(path):
    """tip -> (organism, host_group) from the reference provenance TSV."""
    meta = {}
    if not path:
        return meta
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            tip = row.get("tip") or row.get("name")
            if tip:
                meta[tip] = (row.get("organism", ""), row.get("host_group", ""))
    return meta


def cmd_report(args):
    # query id -> (sample, region)
    qmap = {}
    with open(args.map, newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            qmap[row["qid"]] = (row["sample"], row["region"], row["gene"])
    print(f"{len(qmap)} queries in map", file=sys.stderr)

    ref_meta = load_ref_meta(args.ref_tsv)

    # Best passing hit per region.
    best = {}
    n_hits = n_pass = 0
    with open(args.hits) as fh:
        for line in fh:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 7:
                continue
            qid, sid, pident, _alen, evalue, bitscore, qcov = parts[:7]
            n_hits += 1
            try:
                evalue_f, bits, qcov_f, pid_f = (float(evalue), float(bitscore),
                                                 float(qcov), float(pident))
            except ValueError:
                continue
            if evalue_f > args.evalue or qcov_f < args.min_qcov:
                continue
            n_pass += 1
            entry = qmap.get(qid)
            if not entry:
                continue
            sample, region, gene = entry
            key = (sample, region)
            if key not in best or bits > best[key][0]:
                best[key] = (bits, sid, pid_f, evalue_f, qcov_f, gene)

    print(f"{n_hits} hit lines, {n_pass} passed "
          f"(evalue<={args.evalue}, qcov>={args.min_qcov})", file=sys.stderr)

    # All regions, including those with no hit.
    all_regions = {}
    with open(args.map, newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            all_regions[(row["sample"], row["region"])] = True

    prefix = args.out_prefix
    with open(f"{prefix}_region_calls.tsv", "w") as fh:
        fh.write("sample\tregion\tterl_hit\tbest_ref\tref_organism\t"
                 "ref_host_group\tpident\tevalue\tqcov\tgene\n")
        for (sample, region) in sorted(all_regions):
            hit = best.get((sample, region))
            if hit:
                _bits, sid, pid, ev, qcov, gene = hit
                organism, group = ref_meta.get(sid, ("", ""))
                fh.write(f"{sample}\t{region}\tyes\t{sid}\t{organism}\t{group}\t"
                         f"{pid:.1f}\t{ev:.2g}\t{qcov:.1f}\t{gene}\n")
            else:
                fh.write(f"{sample}\t{region}\tno\t\t\t\t\t\t\t\n")

    n_regions = len(all_regions)
    n_with = len(best)
    print("", file=sys.stderr)
    print(f"regions with a protein >= min-len : {n_regions}", file=sys.stderr)
    print(f"regions with a TerL hit           : {n_with}", file=sys.stderr)
    if n_regions:
        print(f"detection rate                    : {n_with / n_regions:.1%}",
              file=sys.stderr)

    if ref_meta:
        print("\nbest-hit reference by host group:", file=sys.stderr)
        groups = Counter(ref_meta.get(h[1], ("", "unknown"))[1]
                         for h in best.values())
        for label, n in groups.most_common():
            print(f"  {n:6d}  {label or 'unknown'}", file=sys.stderr)

    # Cross-tab against the annotation-based harvest.
    if args.harvest_regions:
        if not Path(args.harvest_regions).exists():
            sys.exit(f"error: --harvest-regions not found: {args.harvest_regions}\n"
                     f"       expected <prefix>_terl_regions.tsv from "
                     f"harvest_prophage_terl.py")
        annotated = set()
        with open(args.harvest_regions, newline="") as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
                annotated.add((row["sample"], row["region"]))
        tab = defaultdict(int)
        for key in all_regions:
            tab[(key in annotated, key in best)] += 1
        with open(f"{prefix}_crosstab.tsv", "w") as fh:
            fh.write("genomad_annotated\tdiamond_hit\tregions\tinterpretation\n")
            labels = {
                (True, True): "high confidence",
                (True, False): "annotation artifact - review",
                (False, True): "annotation gap - recovered by homology",
                (False, False): "no TerL - truncated or decayed",
            }
            for ann in (True, False):
                for dia in (True, False):
                    fh.write(f"{'yes' if ann else 'no'}\t"
                             f"{'yes' if dia else 'no'}\t"
                             f"{tab[(ann, dia)]}\t{labels[(ann, dia)]}\n")
        print("\ngeNomad annotation vs DIAMOND homology:", file=sys.stderr)
        for ann in (True, False):
            for dia in (True, False):
                print(f"  annotated={'yes' if ann else 'no ':3s} "
                      f"hit={'yes' if dia else 'no ':3s}  "
                      f"{tab[(ann, dia)]:6d}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("prep", help="build the DIAMOND query set")
    p.add_argument("--genomad-dir", required=True, type=Path)
    p.add_argument("--out-prefix", required=True)
    p.add_argument("--min-len", type=int, default=MIN_TERL_AA)
    p.add_argument("--progress-every", type=int, default=500)
    p.set_defaults(func=cmd_prep)

    r = sub.add_parser("report", help="parse DIAMOND output")
    r.add_argument("--hits", required=True,
                   help="DIAMOND outfmt 6 with qcovhsp as column 7")
    r.add_argument("--map", required=True, help="<prefix>_query_map.tsv")
    r.add_argument("--ref-tsv", default=None,
                   help="assets/terl_reference_114.tsv, for host groups")
    r.add_argument("--out-prefix", required=True)
    r.add_argument("--evalue", type=float, default=1e-5)
    r.add_argument("--min-qcov", type=float, default=50.0,
                   help="minimum %% query coverage; guards against the TerL "
                        "ATPase domain pulling in unrelated ATPases "
                        "(default: 50)")
    r.add_argument("--harvest-regions", default=None,
                   help="<prefix>_terl_regions.tsv from harvest_prophage_terl.py")
    r.set_defaults(func=cmd_report)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
