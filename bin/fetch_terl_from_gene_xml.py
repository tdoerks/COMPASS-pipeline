#!/usr/bin/env python3
"""
fetch_terl_from_gene_xml.py

Turn an NCBI Gene search result (Entrezgene XML, e.g. a 'terL' gene symbol
search saved as gene_result.xml) into a usable TerL protein reference set.

Gene records carry metadata and protein ACCESSIONS but no sequences, so this
parses out the accessions, fetches the proteins in batches from NCBI Protein,
and verifies from each protein's own defline that it really is a large
terminase subunit -- a Gene symbol search matches on symbol alone, so records
with a blank locus need checking rather than trusting.

Taxonomic breadth is recorded, not silently accepted. A terL symbol search
spans phages of wildly different hosts, archaeal viruses included. That
breadth is useful for SCREENING (a divergent reference set detects more
distant TerL) but harmful for a PHYLOGENY aimed at one host group, where very
distant references sit on long branches and degrade resolution in the clade
of interest. The output therefore carries a host_group column so the two
purposes can draw on different subsets of the same file.

Lifestyle is left blank: NCBI does not record it. Fill it in by hand, or take
labelled anchors from assets/terl_reference_phages.tsv.

Outputs:
    <prefix>_gene_terl.faa    proteins, tips as REF_<organism>
    <prefix>_gene_terl.tsv    provenance: gene id, organism, host_group,
                              accession, description, length, is_terminase
    <prefix>_gene_terl_rejected.tsv   records dropped, with the reason

Usage:
    python3 bin/fetch_terl_from_gene_xml.py \
        --xml gene_result.xml --out-prefix terl140
"""

import argparse
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harvest_prophage_terl import (  # noqa: E402  same logic, not a copy
    LARGE_RE,
    SMALL_RE,
    is_large_terminase,
)

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
TOOL = "compass-pipeline"           # generic; no personal identifiers
USER_AGENT = f"{TOOL}/1.0 (+https://github.com/tdoerks/COMPASS-pipeline)"

PROTEIN_ACC_RE = re.compile(r"^(?:YP|NP|WP)_\d+")
MIN_TERL_AA = 250

# Coarse host grouping, so a phylogeny can be restricted to the relevant
# neighbourhood while screening still uses everything. Matched against the
# organism name, first hit wins.
HOST_GROUPS = [
    ("archaeal", r"Halobacterium|Natrialba|Haloarcula|Haloferax|Sulfolobus|"
                 r"Thermococcus|Pyrococcus|Methanobacterium|Halorubrum"),
    ("cyanophage", r"Synechococcus|Prochlorococcus|Cyanophage|Anabaena|Nostoc"),
    ("enterobacterial", r"Escherichia|Enterobacteria|Salmonella|Shigella|"
                        r"Klebsiella|Enterobacter|Citrobacter|Yersinia|"
                        r"Stx\d*.?converting|Tequatrovirus|Lambdavirus"),
    ("other_gammaproteo", r"Pseudomonas|Vibrio|Acinetobacter|Xylella|"
                          r"Stenotrophomonas|Xanthomonas|Haemophilus|Burkholderia|Bcep"),
    ("firmicute", r"Staphylococcus|Streptococcus|Enterococcus|Bacillus|"
                  r"Listeria|Lactococcus|Lactobacillus|Clostridium"),
    ("actinobacterial", r"Mycobacterium|Rhodococcus|Gordonia|Tsukamurella|"
                        r"Tetrasphaera|Corynebacterium|Streptomyces|Arthrobacter"),
]


def host_group(organism):
    for label, pattern in HOST_GROUPS:
        if re.search(pattern, organism, re.I):
            return label
    return "other"


def safe_tip(organism, used):
    """Newick-safe tip label, deduplicated."""
    tip = re.sub(r"[^A-Za-z0-9]+", "_", organism).strip("_")[:50] or "unknown"
    tip = f"REF_{tip}"
    if tip in used:
        n = 2
        while f"{tip}_{n}" in used:
            n += 1
        tip = f"{tip}_{n}"
    used.add(tip)
    return tip


def parse_gene_xml(path):
    """Extract (gene_id, organism, locus, [protein accessions]) per record."""
    root = ET.parse(path).getroot()
    records = []
    for gene in root.findall("Entrezgene"):
        gene_id = gene.findtext(".//Gene-track_geneid", "")
        organism = gene.findtext(".//Org-ref_taxname", "") or "unknown"
        locus = gene.findtext(".//Gene-ref_locus", "") or ""
        accs = []
        for commentary in gene.iter("Gene-commentary"):
            acc = (commentary.findtext("Gene-commentary_accession", "") or "").strip()
            if PROTEIN_ACC_RE.match(acc) and acc not in accs:
                accs.append(acc)
        records.append({"gene_id": gene_id, "organism": organism,
                        "locus": locus, "accessions": accs})
    return records


def eutils(endpoint, params, email, api_key, retries=4):
    params = dict(params, tool=TOOL)
    if email:
        params["email"] = email
    if api_key:
        params["api_key"] = api_key
    data = urllib.parse.urlencode(params).encode()
    delay = 1.0
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(f"{EUTILS}/{endpoint}", data=data,
                                     headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read().decode("utf-8", "replace")
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
            if attempt == retries:
                raise RuntimeError(f"{endpoint} failed after {retries} tries: {exc}")
            print(f"    retry {attempt}/{retries - 1} ({exc})", file=sys.stderr)
            time.sleep(delay)
            delay *= 2
    raise RuntimeError("unreachable")


def fetch_proteins(accessions, email, api_key, batch_size=100, pause=0.40):
    """Return {accession: (defline_description, sequence)}."""
    out = {}
    for start in range(0, len(accessions), batch_size):
        batch = accessions[start:start + batch_size]
        print(f"  fetching proteins {start + 1}-{start + len(batch)} "
              f"of {len(accessions)}", file=sys.stderr)
        text = eutils("efetch.fcgi", {"db": "protein", "id": ",".join(batch),
                                      "rettype": "fasta", "retmode": "text"},
                      email, api_key)
        acc, desc, chunks = None, "", []
        for line in text.splitlines():
            if line.startswith(">"):
                if acc:
                    out[acc] = (desc, "".join(chunks))
                header = line[1:]
                first, _, rest = header.partition(" ")
                acc = first.split("|")[-1] if "|" in first else first
                acc = acc.split(".")[0]
                # strip the trailing [Organism] from the defline
                desc = re.sub(r"\s*\[[^\]]*\]\s*$", "", rest).strip()
                chunks = []
            elif line.strip():
                chunks.append(line.strip())
        if acc:
            out[acc] = (desc, "".join(chunks))
        time.sleep(pause)
    return out


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--xml", required=True, type=Path,
                    help="Entrezgene XML from an NCBI Gene search")
    ap.add_argument("--out-prefix", required=True)
    ap.add_argument("--email", default=None,
                    help="optional contact address sent to NCBI; omitted by "
                         "default so no personal address leaves the machine")
    ap.add_argument("--api-key", default=None)
    ap.add_argument("--min-len", type=int, default=MIN_TERL_AA,
                    help=f"drop proteins shorter than this (default {MIN_TERL_AA})")
    ap.add_argument("--keep-unverified", action="store_true",
                    help="keep proteins whose defline does not say terminase "
                         "(NOT recommended -- review the rejected table first)")
    ap.add_argument("--dry-run", action="store_true",
                    help="parse the XML and report, contact nothing")
    args = ap.parse_args()

    records = parse_gene_xml(args.xml)
    print(f"{len(records)} Gene records in {args.xml}", file=sys.stderr)
    no_acc = [r for r in records if not r["accessions"]]
    if no_acc:
        print(f"  {len(no_acc)} with no protein accession", file=sys.stderr)

    print("\nhost groups in this set:", file=sys.stderr)
    for label, n in Counter(host_group(r["organism"])
                            for r in records).most_common():
        print(f"  {n:4d}  {label}", file=sys.stderr)

    if args.dry_run:
        return

    wanted = []
    for rec in records:
        if rec["accessions"]:
            wanted.append(rec["accessions"][0])
    uniq = list(dict.fromkeys(wanted))
    print(f"\nfetching {len(uniq)} protein sequences", file=sys.stderr)
    seqs = fetch_proteins(uniq, args.email, args.api_key)
    print(f"  got {len(seqs)}", file=sys.stderr)

    kept, rejected, used = [], [], set()
    for rec in records:
        organism = rec["organism"]
        if not rec["accessions"]:
            rejected.append((rec["gene_id"], organism, "", "",
                             "no protein accession in Gene record"))
            continue
        acc = rec["accessions"][0]
        hit = seqs.get(acc.split(".")[0])
        if hit is None:
            rejected.append((rec["gene_id"], organism, acc, "",
                             "protein not returned by NCBI"))
            continue
        desc, seq = hit
        seq = seq.rstrip("*")
        if len(seq) < args.min_len:
            rejected.append((rec["gene_id"], organism, acc, desc,
                             f"too short ({len(seq)} aa)"))
            continue
        if SMALL_RE.search(desc):
            rejected.append((rec["gene_id"], organism, acc, desc,
                             "small terminase subunit"))
            continue
        verified = is_large_terminase(desc) or bool(LARGE_RE.search(desc))
        if not verified and not args.keep_unverified:
            rejected.append((rec["gene_id"], organism, acc, desc,
                             "defline does not say terminase"))
            continue
        kept.append({
            "tip": safe_tip(organism, used),
            "gene_id": rec["gene_id"],
            "organism": organism,
            "host_group": host_group(organism),
            "locus": rec["locus"],
            "accession": acc,
            "description": desc,
            "length": len(seq),
            "is_terminase": "yes" if is_large_terminase(desc) else "by_keyword",
            "seq": seq,
        })

    prefix = args.out_prefix
    with open(f"{prefix}_gene_terl.faa", "w") as fh:
        for rec in kept:
            fh.write(f">{rec['tip']}\n")
            for i in range(0, len(rec["seq"]), 60):
                fh.write(rec["seq"][i:i + 60] + "\n")

    cols = ["tip", "gene_id", "organism", "host_group", "locus", "accession",
            "length", "is_terminase", "description"]
    with open(f"{prefix}_gene_terl.tsv", "w") as fh:
        fh.write("\t".join(cols) + "\n")
        for rec in kept:
            fh.write("\t".join(str(rec[c]) for c in cols) + "\n")

    with open(f"{prefix}_gene_terl_rejected.tsv", "w") as fh:
        fh.write("gene_id\torganism\taccession\tdescription\treason\n")
        for row in rejected:
            fh.write("\t".join(row) + "\n")

    print("", file=sys.stderr)
    print(f"kept     : {len(kept)}", file=sys.stderr)
    print(f"rejected : {len(rejected)}", file=sys.stderr)
    lengths = sorted(r["length"] for r in kept)
    if lengths:
        print(f"length   : {lengths[0]}-{lengths[-1]} aa "
              f"(median {lengths[len(lengths) // 2]})", file=sys.stderr)
    print("\nkept by host group:", file=sys.stderr)
    for label, n in Counter(r["host_group"] for r in kept).most_common():
        print(f"  {n:4d}  {label}", file=sys.stderr)
    print(f"\nLifestyle is NOT set -- fill it in, or use the labelled anchors "
          f"in assets/terl_reference_phages.tsv", file=sys.stderr)


if __name__ == "__main__":
    main()
