#!/usr/bin/env python3
"""
harvest_prophage_terl.py

Extract large terminase subunit (TerL) proteins from geNomad prophage output
across a COMPASS run, for downstream phage phylogeny.

TerL is the standard backbone marker for tailed-phage (Caudoviricetes)
phylogeny. geNomad spreads TerL across MANY marker profiles, so we cannot
filter on a hand-written marker list. Instead we bootstrap off the run itself:

  Pass 1  Read every *_virus_genes.tsv and collect the set of geNomad marker
          IDs whose annotation_description identifies a LARGE terminase
          subunit. Across thousands of samples this accumulates most of
          geNomad's TerL profiles, each vouched for by its own text.

  Pass 2  Select every gene whose marker is in that set -- including genes
          whose own description is blank or oddly worded -- and pull the
          sequences from the matching *_virus_proteins.faa.

Small terminase subunit (lambda Nu1 / "small terminase") is excluded: it is
short and poorly conserved, so it would corrupt the alignment.

Expected input layout (COMPASS GENOMAD_PROPHAGE publishDir):
    <genomad-dir>/<sample>/<sample>_genomad/<sample>_summary/
        <sample>_virus_genes.tsv
        <sample>_virus_proteins.faa
        <sample>_virus_summary.tsv

Outputs (written as <out-prefix>_*):
    *_terl.faa           TerL proteins, tip-safe headers
    *_terl_markers.tsv   AUDIT: every marker treated as TerL + its wordings
    *_terl_recovery.tsv  per-sample prophage regions vs TerL recovered
    *_terl_regions.tsv   tip id -> sample, full region name, gene, length

Review *_terl_markers.tsv before building a tree. If a profile in there is
really portal/small-subunit/something else, drop it with --exclude-marker and
rerun, rather than letting it into the alignment.

Usage:
    python3 bin/harvest_prophage_terl.py \
        --genomad-dir /bulk/tylerdoe/archives/COMPASS_ecoli_8k_2026-12-17/results_ecoli_8k/genomad_prophage \
        --out-prefix ecoli8k
"""

import argparse
import csv
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

# Wordings seen in geNomad output, e.g.
#   "Phage terminase, large subunit GpA"
#   "Terminase large subunit gpA, endonuclease domain"
LARGE_RE = re.compile(r"terminase", re.I)
LARGE_QUALIFIER_RE = re.compile(r"\blarge\b", re.I)
# Explicit small-subunit wordings, e.g.
#   "Phage DNA packaging protein, Nu1 subunit of terminase"
#   "Phage small terminase subunit"
SMALL_RE = re.compile(r"\bsmall\b|\bnu1\b|\bgpnu1\b", re.I)

NULL_VALUES = {"", "NA", "na", "N/A", "-", "None"}


def is_large_terminase(desc):
    """True only for an unambiguous LARGE terminase subunit description."""
    if not desc:
        return False
    if SMALL_RE.search(desc):
        return False
    return bool(LARGE_RE.search(desc) and LARGE_QUALIFIER_RE.search(desc))


def region_of(gene_name):
    """
    geNomad gene ids are '<region>_<index>'. The region names themselves carry
    underscores (COMPASS' awk rewrites whitespace), so strip exactly one
    trailing numeric field.
    """
    head, sep, tail = gene_name.rpartition("_")
    if sep and tail.isdigit():
        return head
    return gene_name


def find_samples(genomad_dir):
    """Yield (sample_id, summary_dir) for each sample with geNomad output."""
    for sample_dir in sorted(p for p in genomad_dir.iterdir() if p.is_dir()):
        sample = sample_dir.name
        summary = sample_dir / f"{sample}_genomad" / f"{sample}_summary"
        if (summary / f"{sample}_virus_genes.tsv").exists():
            yield sample, summary


def read_genes(path):
    """Yield gene rows from a geNomad *_genes.tsv."""
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            yield row


def read_fasta(path):
    """Yield (first_token_of_header, sequence) from a FASTA file."""
    name, chunks = None, []
    with open(path) as fh:
        for line in fh:
            line = line.rstrip("\n")
            if line.startswith(">"):
                if name is not None:
                    yield name, "".join(chunks)
                name, chunks = line[1:].split(None, 1)[0], []
            elif line:
                chunks.append(line.strip())
    if name is not None:
        yield name, "".join(chunks)


def count_regions(summary, sample):
    """Number of prophage regions geNomad called for this sample."""
    path = summary / f"{sample}_virus_summary.tsv"
    if not path.exists():
        return 0
    with open(path) as fh:
        return max(sum(1 for _ in fh) - 1, 0)


def pass1_collect_markers(samples, progress_every):
    """Build marker -> Counter(description) for markers that look like TerL."""
    marker_desc = defaultdict(Counter)
    for n, (sample, summary) in enumerate(samples, 1):
        try:
            for row in read_genes(summary / f"{sample}_virus_genes.tsv"):
                marker = (row.get("marker") or "").strip()
                if marker in NULL_VALUES:
                    continue
                desc = (row.get("annotation_description") or "").strip()
                if is_large_terminase(desc):
                    marker_desc[marker][desc] += 1
        except OSError as exc:
            print(f"  warn: {sample}: {exc}", file=sys.stderr)
        if progress_every and n % progress_every == 0:
            print(f"  pass 1: {n} samples, {len(marker_desc)} TerL markers",
                  file=sys.stderr)
    return marker_desc


def pass2_extract(samples, terl_markers, min_len, progress_every):
    """Pull sequences for every gene whose marker is in terl_markers."""
    records, recovery, short = [], [], []
    for n, (sample, summary) in enumerate(samples, 1):
        wanted = {}
        try:
            for row in read_genes(summary / f"{sample}_virus_genes.tsv"):
                marker = (row.get("marker") or "").strip()
                if marker in terl_markers:
                    gene = (row.get("gene") or "").strip()
                    if gene:
                        wanted[gene] = (row.get("annotation_description") or "").strip()
        except OSError as exc:
            print(f"  warn: {sample}: {exc}", file=sys.stderr)
            continue

        n_regions = count_regions(summary, sample)
        hits = []
        if wanted:
            faa = summary / f"{sample}_virus_proteins.faa"
            try:
                for gene, seq in read_fasta(faa):
                    if gene not in wanted:
                        continue
                    seq = seq.rstrip("*")
                    if len(seq) < min_len:
                        short.append((sample, gene, len(seq)))
                        continue
                    hits.append((gene, seq, wanted[gene]))
            except OSError as exc:
                print(f"  warn: {sample}: {exc}", file=sys.stderr)

        # Deduplicate to one TerL per prophage region: keep the longest.
        best = {}
        for gene, seq, desc in hits:
            region = region_of(gene)
            if region not in best or len(seq) > len(best[region][1]):
                best[region] = (gene, seq, desc)

        for idx, region in enumerate(sorted(best), 1):
            gene, seq, desc = best[region]
            records.append({
                "tip": f"{sample}_r{idx}",
                "sample": sample,
                "region": region,
                "gene": gene,
                "length": len(seq),
                "description": desc,
                "seq": seq,
            })

        recovery.append((sample, n_regions, len(best)))
        if progress_every and n % progress_every == 0:
            print(f"  pass 2: {n} samples, {len(records)} TerL", file=sys.stderr)
    return records, recovery, short


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--genomad-dir", required=True, type=Path,
                    help="results_ecoli_8k/genomad_prophage")
    ap.add_argument("--out-prefix", required=True,
                    help="prefix for output files")
    ap.add_argument("--min-len", type=int, default=250,
                    help="drop TerL shorter than this many aa (default: 250; "
                         "full-length TerL is ~400-600 aa, so this removes "
                         "domain fragments from truncated prophages)")
    ap.add_argument("--exclude-marker", action="append", default=[],
                    metavar="GENOMAD.xxxxx.VV",
                    help="marker ID to treat as NOT TerL; repeatable. Use "
                         "after reviewing the *_terl_markers.tsv audit table")
    ap.add_argument("--progress-every", type=int, default=500,
                    help="progress line every N samples (0 to silence)")
    args = ap.parse_args()

    if not args.genomad_dir.is_dir():
        sys.exit(f"error: not a directory: {args.genomad_dir}")

    samples = list(find_samples(args.genomad_dir))
    if not samples:
        sys.exit(f"error: no geNomad sample output under {args.genomad_dir}\n"
                 f"       expected <sample>/<sample>_genomad/<sample>_summary/")
    print(f"found {len(samples)} samples with geNomad output", file=sys.stderr)

    print("pass 1: collecting TerL marker profiles", file=sys.stderr)
    marker_desc = pass1_collect_markers(samples, args.progress_every)
    excluded = set(args.exclude_marker)
    terl_markers = set(marker_desc) - excluded
    print(f"  {len(terl_markers)} TerL marker profiles"
          + (f" ({len(excluded & set(marker_desc))} excluded by request)"
             if excluded else ""), file=sys.stderr)
    if not terl_markers:
        sys.exit("error: no TerL markers found -- check annotation_description "
                 "wording in a *_virus_genes.tsv")

    print("pass 2: extracting sequences", file=sys.stderr)
    records, recovery, short = pass2_extract(
        samples, terl_markers, args.min_len, args.progress_every)

    prefix = args.out_prefix
    with open(f"{prefix}_terl.faa", "w") as fh:
        for rec in records:
            fh.write(f">{rec['tip']}\n")
            for i in range(0, len(rec["seq"]), 60):
                fh.write(rec["seq"][i:i + 60] + "\n")

    with open(f"{prefix}_terl_markers.tsv", "w") as fh:
        fh.write("marker\tn_genes\tdescriptions\n")
        for marker in sorted(marker_desc, key=lambda m: -sum(marker_desc[m].values())):
            counts = marker_desc[marker]
            wordings = "; ".join(f"{d} ({n})" for d, n in counts.most_common())
            flag = "\tEXCLUDED" if marker in excluded else ""
            fh.write(f"{marker}\t{sum(counts.values())}\t{wordings}{flag}\n")

    with open(f"{prefix}_terl_recovery.tsv", "w") as fh:
        fh.write("sample\tprophage_regions\tterl_recovered\n")
        for sample, n_regions, n_terl in recovery:
            fh.write(f"{sample}\t{n_regions}\t{n_terl}\n")

    with open(f"{prefix}_terl_regions.tsv", "w") as fh:
        fh.write("tip\tsample\tregion\tgene\tlength_aa\tdescription\n")
        for rec in records:
            fh.write("\t".join([rec["tip"], rec["sample"], rec["region"],
                                rec["gene"], str(rec["length"]),
                                rec["description"]]) + "\n")

    total_regions = sum(r[1] for r in recovery)
    with_terl = sum(1 for r in recovery if r[2])
    print("", file=sys.stderr)
    print(f"samples                : {len(recovery)}", file=sys.stderr)
    print(f"samples with >=1 TerL  : {with_terl}", file=sys.stderr)
    print(f"prophage regions       : {total_regions}", file=sys.stderr)
    print(f"TerL sequences written : {len(records)}", file=sys.stderr)
    if total_regions:
        print(f"region recovery rate   : {len(records) / total_regions:.1%}",
              file=sys.stderr)
    if short:
        print(f"dropped as too short   : {len(short)} (<{args.min_len} aa)",
              file=sys.stderr)
    print("", file=sys.stderr)
    print(f"REVIEW {prefix}_terl_markers.tsv before aligning.", file=sys.stderr)


if __name__ == "__main__":
    main()
