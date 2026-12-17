#!/usr/bin/env python3
"""
fetch_terl_reference.py

Build a curated, lifestyle-labelled large terminase subunit (TerL) reference
set from NCBI, for (a) screening COMPASS prophages for TerL and (b) serving as
the lytic/temperate reference group in a prophage phylogeny.

HOW REFERENCES ARE CHOSEN
-------------------------
Selection is a CURATED LIST (assets/terl_reference_phages.tsv), not an NCBI
keyword search. A search for "terminase large subunit" returns thousands of
proteins of mixed annotation quality, skewed toward whatever has been
sequenced most; that is a poor reference set. The TSV instead names
characterized phages spanning lifestyle and taxonomy, and is meant to be
edited by hand.

Two guards against the list being wrong:

  1. ACCESSION VERIFICATION. Accessions are the fragile part. For each entry
     the script pulls NCBI's own record title and requires the TSV's
     expect_organism to appear in it. A mismatch is reported and the entry
     DROPPED (override with --allow-mismatch). So a wrong accession is a loud
     failure, not a silently wrong reference sequence.

  2. ANNOTATION-BASED PROTEIN SELECTION. Rather than hardcoding protein
     accessions, every CDS translation is fetched and filtered with the SAME
     large-terminase test used by harvest_prophage_terl.py (imported, not
     copied, so the two cannot drift). Reference and query sequences are
     therefore selected by identical logic. The exact description each
     sequence was chosen on is recorded in the provenance table.

PRIVACY NOTE
------------
NCBI asks callers to identify themselves by email. None is sent unless you
pass --email yourself. Supplying one is a courtesy to NCBI and raises the
rate limit; it also means your address goes to an external service.

Outputs:
    <prefix>_terl_reference.faa         tips as REF_<name>_<lifestyle>
    <prefix>_terl_reference.tsv         provenance: accession, protein id,
                                        description, length, how it was chosen
Usage:
    python3 bin/fetch_terl_reference.py \
        --table assets/terl_reference_phages.tsv \
        --out-prefix terlref
"""

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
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

# [protein=...] / [protein_id=...] inside an NCBI fasta_cds_aa header
PROTEIN_RE = re.compile(r"\[protein=([^\]]*)\]")
PROTEIN_ID_RE = re.compile(r"\[protein_id=([^\]]*)\]")

MIN_TERL_AA = 250    # full-length TerL is ~400-600 aa


def read_table(path):
    """Parse the curated TSV, skipping comments and the header row."""
    rows, header = [], None
    with open(path) as fh:
        for raw in fh:
            line = raw.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            fields = line.split("\t")
            if header is None:
                header = fields
                continue
            row = dict(zip(header, fields))
            if row.get("accession"):
                rows.append(row)
    if header is None:
        raise SystemExit(f"error: no header row found in {path}")
    for need in ("name", "accession", "expect_organism", "lifestyle"):
        if need not in header:
            raise SystemExit(f"error: {path} is missing column '{need}'")
    return rows


def eutils(endpoint, params, email, api_key, retries=4):
    """Call an E-utilities endpoint, with retries and polite rate limiting."""
    params = dict(params, tool=TOOL)
    if email:
        params["email"] = email
    if api_key:
        params["api_key"] = api_key
    url = f"{EUTILS}/{endpoint}?" + urllib.parse.urlencode(params)
    delay = 1.0
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read().decode("utf-8", "replace")
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
            if attempt == retries:
                raise RuntimeError(f"{endpoint} failed after {retries} tries: {exc}")
            print(f"    retry {attempt}/{retries - 1} ({exc})", file=sys.stderr)
            time.sleep(delay)
            delay *= 2
    raise RuntimeError("unreachable")


def record_title(accession, email, api_key):
    """NCBI's own title for an accession -- used to verify the accession."""
    text = eutils("esummary", {"db": "nuccore", "id": accession,
                               "retmode": "json"}, email, api_key)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    result = data.get("result", {})
    for key, val in result.items():
        if key == "uids" or not isinstance(val, dict):
            continue
        if val.get("error"):
            return None
        return val.get("title") or None
    return None


def fetch_cds_proteins(accession, email, api_key):
    """Yield (protein_id, description, sequence) for every CDS translation."""
    text = eutils("efetch", {"db": "nuccore", "id": accession,
                             "rettype": "fasta_cds_aa", "retmode": "text"},
                  email, api_key)
    name, chunks = None, []
    for line in text.splitlines():
        if line.startswith(">"):
            if name is not None:
                yield name, "".join(chunks)
            name, chunks = line[1:], []
        elif line.strip():
            chunks.append(line.strip())
    if name is not None:
        yield name, "".join(chunks)


def pick_terl(proteins):
    """
    Choose the TerL from a genome's CDS translations.

    Primary rule: the shared is_large_terminase() test, identical to the one
    used on the prophage queries. Fallback: any 'terminase' that is explicitly
    not a small subunit and is long enough -- some RefSeq records word the
    large subunit without the word "large". Fallbacks are flagged in the
    provenance table so they can be reviewed rather than trusted.
    """
    primary, fallback = [], []
    for header, seq in proteins:
        seq = seq.rstrip("*")
        desc = (PROTEIN_RE.search(header) or [None, ""])[1] if PROTEIN_RE.search(header) else ""
        pid_match = PROTEIN_ID_RE.search(header)
        pid = pid_match.group(1) if pid_match else header.split()[0]
        if len(seq) < MIN_TERL_AA:
            continue
        if is_large_terminase(desc):
            primary.append((pid, desc, seq))
        elif LARGE_RE.search(desc) and not SMALL_RE.search(desc):
            fallback.append((pid, desc, seq))
    if primary:
        best = max(primary, key=lambda t: len(t[2]))
        return best, "description", len(primary)
    if fallback:
        best = max(fallback, key=lambda t: len(t[2]))
        return best, "fallback_no_large_keyword", len(fallback)
    return None, "none", 0


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--table", required=True, type=Path,
                    help="curated TSV, e.g. assets/terl_reference_phages.tsv")
    ap.add_argument("--out-prefix", required=True)
    ap.add_argument("--email", default=None,
                    help="optional contact address sent to NCBI; omitted by "
                         "default so no personal address leaves the machine")
    ap.add_argument("--api-key", default=None,
                    help="optional NCBI API key (raises the rate limit)")
    ap.add_argument("--allow-mismatch", action="store_true",
                    help="keep entries whose NCBI title does not match "
                         "expect_organism (NOT recommended)")
    ap.add_argument("--dry-run", action="store_true",
                    help="list what would be fetched, contact nothing")
    args = ap.parse_args()

    rows = read_table(args.table)
    print(f"{len(rows)} reference entries in {args.table}", file=sys.stderr)
    if args.dry_run:
        for row in rows:
            print(f"  {row['name']:10s} {row['accession']:14s} "
                  f"{row['lifestyle']:10s} {row['expect_organism']}")
        return

    # Without an API key NCBI allows ~3 requests/sec; we make 2 per entry.
    pause = 0.15 if args.api_key else 0.40

    kept, problems = [], []
    for row in rows:
        name, acc = row["name"], row["accession"]
        print(f"  {name} ({acc})", file=sys.stderr)

        title = record_title(acc, args.email, args.api_key)
        time.sleep(pause)
        if title is None:
            problems.append((name, acc, "accession not found at NCBI"))
            continue
        if row["expect_organism"].lower() not in title.lower():
            msg = f"title mismatch: expected '{row['expect_organism']}', got '{title}'"
            if not args.allow_mismatch:
                problems.append((name, acc, msg))
                continue
            problems.append((name, acc, "KEPT ANYWAY: " + msg))

        try:
            proteins = list(fetch_cds_proteins(acc, args.email, args.api_key))
        except RuntimeError as exc:
            problems.append((name, acc, str(exc)))
            continue
        time.sleep(pause)
        if not proteins:
            problems.append((name, acc, "no CDS translations in record"))
            continue

        best, how, n_cand = pick_terl(proteins)
        if best is None:
            problems.append((name, acc,
                             f"no terminase found among {len(proteins)} CDS"))
            continue
        pid, desc, seq = best
        kept.append({
            "tip": f"REF_{name}_{row['lifestyle']}",
            "name": name,
            "accession": acc,
            "title": title,
            "lifestyle": row["lifestyle"],
            "family": row.get("family", ""),
            "protein_id": pid,
            "description": desc,
            "length": len(seq),
            "selected_by": how,
            "n_candidates": n_cand,
            "seq": seq,
        })
        flag = "" if how == "description" else f"  [{how}]"
        print(f"    {pid}  {len(seq)} aa  {desc}{flag}", file=sys.stderr)

    prefix = args.out_prefix
    with open(f"{prefix}_terl_reference.faa", "w") as fh:
        for rec in kept:
            fh.write(f">{rec['tip']}\n")
            for i in range(0, len(rec["seq"]), 60):
                fh.write(rec["seq"][i:i + 60] + "\n")

    cols = ["tip", "name", "accession", "lifestyle", "family", "protein_id",
            "length", "selected_by", "n_candidates", "description", "title"]
    with open(f"{prefix}_terl_reference.tsv", "w") as fh:
        fh.write("\t".join(cols) + "\n")
        for rec in kept:
            fh.write("\t".join(str(rec[c]) for c in cols) + "\n")

    n_lytic = sum(1 for r in kept if r["lifestyle"] == "lytic")
    n_temp = sum(1 for r in kept if r["lifestyle"] == "temperate")
    print("", file=sys.stderr)
    print(f"references written : {len(kept)} ({n_lytic} lytic, "
          f"{n_temp} temperate)", file=sys.stderr)
    fallbacks = [r for r in kept if r["selected_by"] != "description"]
    if fallbacks:
        print(f"chosen by fallback : {len(fallbacks)} -- REVIEW these in "
              f"{prefix}_terl_reference.tsv", file=sys.stderr)
        for r in fallbacks:
            print(f"    {r['name']}: {r['description']}", file=sys.stderr)
    if problems:
        print("", file=sys.stderr)
        print(f"PROBLEMS ({len(problems)}) -- fix accessions in "
              f"{args.table} and rerun:", file=sys.stderr)
        for name, acc, msg in problems:
            print(f"    {name} ({acc}): {msg}", file=sys.stderr)
    if len(kept) < 2:
        sys.exit("error: fewer than 2 references usable; nothing to screen against")


if __name__ == "__main__":
    main()
