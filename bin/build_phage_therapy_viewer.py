#!/usr/bin/env python3
"""
build_phage_therapy_viewer.py

Phage-therapy-focused interactive HTML viewer from COMPASS summary output.
Scores each bacterial isolate as a phage therapy candidate based on AMR burden
and prophage landscape, then visualizes candidates, resistance profiles,
prophage ecology, and strain diversity.

USAGE:
    python3 bin/build_phage_therapy_viewer.py \
        --compass compass_summary.tsv \
        [--phinder phinder_summary.tsv] \
        [--out phage_therapy_viewer.html]

Inputs:
    compass_summary.tsv   COMPASS pipeline summary (required)
    phinder_summary.tsv   PHINDER pipeline summary (optional — enables Phage Matching tab)

Output:
    phage_therapy_viewer.html   Self-contained interactive HTML
"""

import argparse
import csv
import json
import math
import time
import urllib.request
import urllib.parse
import os
import re
import sys
from collections import Counter, defaultdict

# ── NCBI accession name resolver ─────────────────────────────────────────────

def resolve_ncbi_names(accessions, batch=50, pause=0.4):
    """
    Query NCBI esummary to get sequence titles for RefSeq accessions.
    Only attempts NC_/NZ_/CP_ style accessions; skips SAMN-format entries.
    Returns {accession: short_name} dict.
    """
    results = {}
    # NCBI accessions start with uppercase letters; extract embedded accession from SAMN format
    # SAMN format: "{taxid}.{SAMN}.{accession}" e.g. "562.SAMN17373163.CP068990"
    samn_map = {}   # extracted_accession -> original_id
    for a in accessions:
        if re.match(r'^\d', a):
            parts = a.split('.')
            if len(parts) >= 3:
                embedded = parts[-1]
                if re.match(r'^[A-Z]{2}\d', embedded):
                    samn_map[embedded] = a
    refseq = [a for a in accessions if re.match(r'^[A-Z]', a)]
    refseq += list(samn_map.keys())
    if not refseq:
        return results
    print(f'Resolving {len(refseq)} accession names from NCBI...')
    for i in range(0, len(refseq), batch):
        chunk = refseq[i:i+batch]
        ids   = ','.join(chunk)
        url   = f'https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=nuccore&id={urllib.parse.quote(ids)}&retmode=json'
        try:
            with urllib.request.urlopen(url, timeout=15) as r:
                data = json.loads(r.read())
            for uid, doc in data.get('result', {}).items():
                if uid == 'uids':
                    continue
                title = doc.get('title', '') or doc.get('organism', '')
                # Shorten: strip ", complete genome" / "complete sequence" / strain cruft
                short = re.sub(r',?\s+(complete (genome|sequence)|partial (cds|sequence)|whole genome shotgun.*)', '', title, flags=re.IGNORECASE)
                short = re.sub(r'\s+strain\s+\S+', '', short)
                short = short.strip()
                # Map back to original accession by accession field
                acc = doc.get('accessionversion', '')
                base = acc.split('.')[0]
                for orig in chunk:
                    orig_base = orig.split('.')[0]
                    if orig_base == base:
                        results[orig] = short[:80] if short else orig
                    # Also map back SAMN-format originals via samn_map
                    if orig in samn_map.values():
                        pass  # handled below
                # Map SAMN originals: if embedded accession resolves, store under original ID
                if base in samn_map:
                    orig_id = samn_map[base]
                    results[orig_id] = short[:80] if short else orig_id
        except Exception as e:
            print(f'  NCBI lookup failed for batch {i//batch+1}: {e}')
        if i + batch < len(refseq):
            time.sleep(pause)
    print(f'  Resolved {len(results)}/{len(refseq)} names')
    return results

# ── Drug class keywords that indicate last-resort resistance ─────────────────
LAST_RESORT_CLASSES = {
    'carbapenem', 'colistin', 'polymyxin', 'cefiderocol',
    'tigecycline', 'fosfomycin',
}
LAST_RESORT_GENES = re.compile(
    r'\b(blaKPC|blaNDM|blaOXA-48|blaVIM|blaIMP|mcr-[0-9]|tet[A-Z]M|vanA|vanB)\b',
    re.IGNORECASE,
)

# ── AMR drug class → short label ─────────────────────────────────────────────
CLASS_LABELS = {
    'aminoglycoside': 'Aminoglycoside',
    'beta-lactam': 'β-lactam',
    'carbapenem': 'Carbapenem',
    'cephalosporin': 'Cephalosporin',
    'colistin': 'Colistin',
    'fluoroquinolone': 'Fluoroquinolone',
    'fosfomycin': 'Fosfomycin',
    'macrolide': 'Macrolide',
    'phenicol': 'Phenicol',
    'polymyxin': 'Polymyxin',
    'sulfonamide': 'Sulfonamide',
    'tetracycline': 'Tetracycline',
    'tigecycline': 'Tigecycline',
    'trimethoprim': 'Trimethoprim',
}

# ── Known antibiotic names (lowercase/underscore) from NCBI Pathogen Isolates TSV ──
# Used to detect phenotypic AST columns in the COMPASS summary TSV.
KNOWN_AST_DRUGS = {
    'ampicillin':                    'AMP',
    'azithromycin':                  'AZI',
    'cefoxitin':                     'FOX',
    'ceftriaxone':                   'AXO',
    'chloramphenicol':               'CHL',
    'ciprofloxacin':                 'CIP',
    'gentamicin':                    'GEN',
    'meropenem':                     'MEM',
    'nalidixic_acid':                'NAL',
    'streptomycin':                  'STR',
    'sulfisoxazole':                 'FIS',
    'tetracycline':                  'TET',
    'trimethoprim':                  'TMP',
    'trimethoprim-sulfamethoxazole': 'SXT',
    'trimethoprim/sulfamethoxazole': 'SXT',
    'colistin':                      'COL',
    'kanamycin':                     'KAN',
    'amikacin':                      'AMK',
    'imipenem':                      'IPM',
    'ertapenem':                     'ETP',
}
# Map AMR gene classes to relevant phenotypic drugs for concordance analysis
CLASS_TO_AST_DRUGS = {
    'aminoglycoside':  ['gentamicin', 'streptomycin', 'kanamycin', 'amikacin'],
    'beta-lactam':     ['ampicillin', 'ceftriaxone', 'cefoxitin'],
    'carbapenem':      ['meropenem', 'imipenem', 'ertapenem'],
    'fluoroquinolone': ['ciprofloxacin', 'nalidixic_acid'],
    'tetracycline':    ['tetracycline'],
    'macrolide':       ['azithromycin'],
    'phenicol':        ['chloramphenicol'],
    'sulfonamide':     ['sulfisoxazole'],
    'trimethoprim':    ['trimethoprim', 'trimethoprim-sulfamethoxazole'],
    'colistin':        ['colistin'],
}

# ── ICTV family -> typical lifestyle (for the exclusion tab) ─────────────────
# Only lytic families are phage-therapy candidates; temperate phages can lysogenize instead of
# killing, and chronic (filamentous) phages are released without lysis.
FAMILY_LIFESTYLE = {
    'Straboviridae': 'lytic', 'Autographiviridae': 'lytic', 'Drexlerviridae': 'lytic',
    'Demerecviridae': 'lytic', 'Herelleviridae': 'lytic', 'Chimalliviridae': 'lytic',
    'Schitoviridae': 'lytic', 'Ackermannviridae': 'lytic', 'Kyanoviridae': 'lytic',
    'Microviridae': 'lytic', 'Fiersviridae': 'lytic', 'Tectiviridae': 'lytic',
    'Corticoviridae': 'lytic', 'Salasmaviridae': 'lytic', 'Guelinviridae': 'lytic',
    'Peduoviridae': 'temperate', 'Inoviridae': 'chronic', 'Plasmaviridae': 'temperate',
}


def family_lifestyle(fam):
    if fam.endswith('(no family)'):
        return 'mostly temperate'   # lambdoid/Stx phages lost their family in the 2022 ICTV revision
    return FAMILY_LIFESTYLE.get(fam, '')


# ── helpers ───────────────────────────────────────────────────────────────────

def num(v, default=0):
    try:
        return float(v) if v not in ('', '-', 'N/A', None) else default
    except (ValueError, TypeError):
        return default

def parse_list(v, sep=','):
    if not v or v in ('-', 'N/A', 'None', 'none'):
        return []
    return [x.strip() for x in str(v).split(sep) if x.strip()]

def median(lst):
    if not lst:
        return 0
    s = sorted(lst)
    n = len(s)
    return (s[n // 2 - 1] + s[n // 2]) / 2 if n % 2 == 0 else s[n // 2]

# ── scoring ───────────────────────────────────────────────────────────────────

def amr_burden_score(classes_str, genes_str=''):
    """0–5: how hard antibiotics will be (more classes / last-resort = higher)."""
    classes = [c.lower() for c in parse_list(classes_str)]
    genes   = genes_str or ''
    last_resort = any(c in LAST_RESORT_CLASSES for c in classes) or bool(LAST_RESORT_GENES.search(genes))
    n = len(classes)
    if last_resort:
        return 5
    if n >= 8:
        return 4
    if n >= 5:
        return 3
    if n >= 3:
        return 2
    if n >= 1:
        return 1
    return 0

def prophage_susceptibility_score(n_prophages):
    """0–5: how receptive to new phage infection (fewer prophages = higher score)."""
    n = int(n_prophages or 0)
    if n <= 1:
        return 5
    if n <= 3:
        return 4
    if n <= 6:
        return 3
    if n <= 10:
        return 2
    if n <= 15:
        return 1
    return 0

def priority_tier(pt_score, last_resort):
    """1 (best candidate) → 4 (low priority)."""
    if pt_score >= 8 and last_resort:
        return 1
    if pt_score >= 7 or (pt_score >= 5 and last_resort):
        return 2
    if pt_score >= 3:
        return 3
    return 4

PRIORITY_LABEL  = {1: 'Priority 1 ★★★', 2: 'Priority 2 ★★', 3: 'Priority 3 ★', 4: 'Low priority'}
PRIORITY_COLOR  = {1: '#c0392b', 2: '#e67e22', 3: '#f1c40f', 4: '#27ae60'}
PRIORITY_BG     = {1: '#fdecea', 2: '#fef3e7', 3: '#fefde7', 4: '#eafaf1'}

# ── data loading ──────────────────────────────────────────────────────────────

def load_compass(path):
    rows = []
    with open(path, newline='') as f:
        for r in csv.DictReader(f, delimiter='\t'):
            classes_str = r.get('amr_classes', '') or ''
            genes_str   = r.get('top_amr_genes', '') or ''
            classes     = [c.lower() for c in parse_list(classes_str)]
            # Score resistance on mdr_classes (acquired genes + quinolone mutations, no intrinsic
            # E. coli hits) when the summary has it. amr_classes includes chromosomal pmrB/glpT
            # variants, which flagged ~90% of the 8k E. coli set as colistin/fosfomycin
            # "last-resort". Older summaries without mdr_classes fall back to amr_classes.
            res_str     = r['mdr_classes'] if 'mdr_classes' in r else classes_str
            res_classes = [c.lower() for c in parse_list(res_str)]
            last_resort = (any(c in LAST_RESORT_CLASSES for c in res_classes)
                           or bool(LAST_RESORT_GENES.search(genes_str)))
            n_prophages = int(num(r.get('num_prophages'), 0))
            amr_s  = amr_burden_score(res_str, genes_str)
            phg_s  = prophage_susceptibility_score(n_prophages)
            pt     = amr_s + phg_s
            tier   = priority_tier(pt, last_resort)

            rows.append({
                'id':             r.get('sample_id', ''),
                'organism':       r.get('organism', '') or '',
                'st':             r.get('mlst_st', '') or '',
                'scheme':         r.get('mlst_scheme', '') or '',
                'serovar':        r.get('serovar', '') or '',
                'state':          r.get('state', '') or '',
                'year':           r.get('year', '') or '',
                'source':         r.get('source', '') or '',
                'mdr_status':     r.get('mdr_status', '') or '',
                'amr_classes':    classes_str,
                'num_amr_classes':len(classes),
                'amr_classes_list': classes,
                'top_amr_genes':  genes_str,
                'last_resort':    last_resort,
                'num_amr_genes':  int(num(r.get('num_amr_genes'), 0)),
                'num_prophages':  n_prophages,
                'num_lytic':      int(num(r.get('num_lytic'), 0)),
                'num_lysogenic':  int(num(r.get('num_lysogenic'), 0)),
                'top_prophage_matches': r.get('top_prophage_matches', '') or '',
                # one best reference per prophage; absent in summaries built before this column existed
                'prophage_best_matches': r.get('prophage_best_matches', '') or '',
                'prophage_families_ictv': r.get('prophage_families_ictv', '') or '',
                'top_prophage_family': r.get('top_prophage_family', '') or '',
                'prophage_genera_ictv': r.get('prophage_genera_ictv', '') or '',
                'num_plasmids':   int(num(r.get('num_plasmids'), 0)),
                'inc_groups':     r.get('inc_groups', '') or '',
                'top_vf_genes':   r.get('top_virulence_genes', '') or r.get('top_vf_genes', '') or '',
                'stx_type':       r.get('stx_type', '') or '',
                # phage-therapy add-ons (absent in older summaries -> None / '')
                'defense_count':  (int(num(r.get('defense_system_count'), 0))
                                   if r.get('defense_system_count', '-') not in ('', '-', None) else None),
                'defense_types':  (r.get('defense_system_types', '') or '').replace('-', ''),
                'defense_crispr': r.get('defense_has_crispr_cas', '') or '',
                'antidefense_count': int(num(r.get('antidefense_system_count'), 0)),
                'antidefense_types': (r.get('antidefense_system_types', '') or '').replace('-', 'none'),
                'padloc_count':   (int(num(r.get('padloc_system_count'), 0))
                                   if r.get('padloc_system_count', '-') not in ('', '-', None) else None),
                'padloc_types':   (r.get('padloc_system_types', '') or '').replace('-', ''),
                'crispr_arrays':  int(num(r.get('crispr_array_count'), 0)),
                'crispr_spacers': int(num(r.get('crispr_spacer_count'), 0)),
                'serotype':       (r.get('serotype', '') or '').replace('-', '') if r.get('serotype') != '-' else '',
                'o_type':         r.get('o_type', '') if r.get('o_type') not in (None, '-') else '',
                'pathotype':      r.get('pathotype', '') if r.get('pathotype') not in (None, '-') else '',
                'stx_subtypes':   r.get('stx_subtypes', '') if r.get('stx_subtypes') not in (None, '-') else '',
                'assembly_quality': r.get('assembly_quality', '') or '',
                'n50':            int(num(r.get('n50'), 0)),
                'amr_score':      amr_s,
                'phage_score':    phg_s,
                'pt_score':       pt,
                'priority':       tier,
                'ast_sir':        {
                    col_l: v
                    for col, val in r.items()
                    for col_l in [col.lower().replace(' ', '_').replace('/', '_')]
                    if col_l in KNOWN_AST_DRUGS
                    for v in [(val or '').strip().upper()]
                    if v in ('S', 'I', 'R')
                },
            })
    print(f'COMPASS: {len(rows)} isolates loaded')
    return rows

def load_phinder(path):
    if not path or not os.path.exists(path):
        return []
    rows = []
    with open(path, newline='') as f:
        for r in csv.DictReader(f, delimiter='\t'):
            rows.append({
                'id':       r.get('sample_id', ''),
                'host':     r.get('host', '') or r.get('organism', '') or '',
                'lifestyle':r.get('lifestyle', '') or '',
                'taxonomy': r.get('taxonomy', '') or r.get('ictv_family', '') or '',
                'checkv':   r.get('checkv_quality', '') or '',
                'length':   int(num(r.get('genome_length'), 0)),
            })
    print(f'PHINDER: {len(rows)} phages loaded')
    return rows

# ── aggregate stats ───────────────────────────────────────────────────────────

def summarize(records, resolve_names=False):
    n = len(records)
    if n == 0:
        return {}
    mdr_counts   = Counter(r['mdr_status'] or 'Unknown' for r in records)
    tier_counts  = Counter(r['priority'] for r in records)
    last_resort_n = sum(1 for r in records if r['last_resort'])
    prophage_vals = [r['num_prophages'] for r in records]
    amr_class_vals = [r['num_amr_classes'] for r in records]
    sts = [r['st'] for r in records if r['st'] and r['st'] not in ('', '-', 'Novel', 'ND')]
    unique_sts = len(set(sts))

    # AMR class frequency across all isolates
    all_classes = []
    for r in records:
        all_classes.extend(r['amr_classes_list'])
    class_freq = Counter(all_classes)

    # Prophage family frequency
    phage_families = []
    for r in records:
        for hit in parse_list(r['top_prophage_matches']):
            # strip accession/score parts — keep first token
            fam = hit.split('|')[0].split('_')[0].strip()
            if fam:
                phage_families.append(fam)
    family_freq = Counter(phage_families)

    # ST frequency
    st_freq = Counter(sts)

    # Prophage exclusion data: for each organism, count how many isolates carry each phage ID.
    # Prefer prophage_best_matches (best reference for EVERY prophage in the isolate); fall back to
    # top_prophage_matches (top 3 rows overall — undercounts) for summaries built before it existed.
    # Format: "NC_001501.1(98.5%), phage_X(95.2%)" — extract IDs
    _phage_id_re = re.compile(r'([^\s,\(]+)\(\d+\.\d+%\)')
    # Fall back to 'All isolates' when organism column is unpopulated
    def _org_label(r):
        o = r['organism'].strip()
        return o if o else 'All isolates'
    orgs = sorted(set(_org_label(r) for r in records))
    exclusion_by_org = {}
    for org in orgs:
        org_recs = [r for r in records if _org_label(r) == org]
        n_org = len(org_recs)
        phage_counts = Counter()
        for r in org_recs:
            seen = set()
            for m in _phage_id_re.findall(r['prophage_best_matches'] or r['top_prophage_matches']):
                if m not in seen:
                    phage_counts[m] += 1
                    seen.add(m)
        exclusion_by_org[org] = {
            'n': n_org,
            'phage_freq': [
                {'id': pid, 'count': cnt, 'pct': round(100 * cnt / n_org, 1), 'name': ''}
                for pid, cnt in phage_counts.most_common(50)
            ],
        }

    # Resolve accession names via NCBI if requested
    if resolve_names:
        all_ids = list({e['id'] for org_data in exclusion_by_org.values()
                        for e in org_data['phage_freq']})
        name_map = resolve_ncbi_names(all_ids)
        for org_data in exclusion_by_org.values():
            for e in org_data['phage_freq']:
                e['name'] = name_map.get(e['id'], '')

    # ICTV-based exclusion: same structure but keyed by ICTV family names from geNomad
    # Only populated when prophage_families_ictv column exists (phage-therapy branch)
    has_ictv = any(r.get('prophage_families_ictv', '') not in ('', '-', 'unclassified')
                   for r in records)
    exclusion_ictv_by_org = {}
    if has_ictv:
        for org in orgs:
            org_recs = [r for r in records if _org_label(r) == org]
            n_org = len(org_recs)
            family_counts = Counter()
            for r in org_recs:
                fam_str = r.get('prophage_families_ictv', '') or ''
                if fam_str and fam_str not in ('-', 'unclassified'):
                    seen = set()
                    for fam in fam_str.split(';'):
                        fam = fam.strip()
                        if fam and fam not in seen:
                            family_counts[fam] += 1
                            seen.add(fam)
            exclusion_ictv_by_org[org] = {
                'n': n_org,
                'phage_freq': [
                    {'id': fam, 'count': cnt, 'pct': round(100 * cnt / n_org, 1), 'name': fam,
                     'lifestyle': family_lifestyle(fam)}
                    for fam, cnt in family_counts.most_common(50)
                ],
            }

    # MDR count: handle 'MDR'/'XDR'/'PDR' format AND 'Yes'/'No' format
    _mdr_pos  = {'MDR', 'XDR', 'PDR', 'Yes', 'yes'}
    _mdr_null = {'', '-', 'N/A', 'NA', 'Unknown', 'none'}
    mdr_n = sum(1 for r in records if
                r['mdr_status'] in _mdr_pos or
                (r['mdr_status'] in _mdr_null and r['amr_score'] >= 2))

    # Defense systems + receptor typing (only when DefenseFinder / ECTyper ran)
    df_recs = [r for r in records if r['defense_count'] is not None]
    defense = {}
    if df_recs:
        type_counts = Counter(t for r in df_recs for t in set(filter(None, r['defense_types'].split(';'))))
        by_tier = defaultdict(list)
        for r in df_recs:
            by_tier[r['priority']].append(r['defense_count'])
        defense = {
            'n': len(df_recs),
            'median_systems': median([r['defense_count'] for r in df_recs]),
            'crispr_pct': round(100 * sum(r['defense_crispr'] == 'Yes' for r in df_recs) / len(df_recs), 1),
            'none_n': sum(r['defense_count'] == 0 for r in df_recs),
            'type_freq': [{'type': t, 'count': c, 'pct': round(100 * c / len(df_recs), 1)}
                          for t, c in type_counts.most_common(40)],
            'median_by_tier': {str(k): median(v) for k, v in sorted(by_tier.items())},
            'hist': build_histogram([r['defense_count'] for r in df_recs], bins=list(range(0, 31))),
        }
    # PADLOC
    padloc_recs = [r for r in records if r['padloc_count'] is not None]
    padloc = {}
    if padloc_recs:
        padloc_type_counts = Counter(t for r in padloc_recs for t in set(filter(None, r['padloc_types'].split(';'))))
        padloc = {
            'n': len(padloc_recs),
            'type_freq': [{'type': t, 'count': c, 'pct': round(100 * c / len(padloc_recs), 1)}
                          for t, c in padloc_type_counts.most_common(40)],
        }

    # Antidefense systems (phage counter-defense genes found in bacterial genome)
    anti_recs = [r for r in records if r['antidefense_count'] > 0]
    antidefense = {}
    if df_recs:
        anti_type_counts = Counter(t for r in df_recs for t in set(filter(None, r['antidefense_types'].split(';')))
                                   if t and t != 'none')
        antidefense = {
            'n_with': len(anti_recs),
            'pct': round(100 * len(anti_recs) / len(df_recs), 1) if df_recs else 0,
            'type_freq': [{'type': t, 'count': c, 'pct': round(100 * c / len(df_recs), 1)}
                          for t, c in anti_type_counts.most_common(20)],
        }

    # CRISPR arrays + spacers from MINCED
    crispr_recs = [r for r in records if r['crispr_arrays'] > 0]
    crispr_minced = {
        'n_with_arrays': len(crispr_recs),
        'pct': round(100 * len(crispr_recs) / len(records), 1) if records else 0,
        'median_arrays':  median([r['crispr_arrays']  for r in records]),
        'median_spacers': median([r['crispr_spacers'] for r in records]),
        'total_spacers':  sum(r['crispr_spacers'] for r in records),
        'array_hist': [{'bin': int(b), 'count': c}
                       for b, c in sorted(build_histogram([r['crispr_arrays'] for r in records],
                                                          bins=list(range(0, 11))).items(), key=lambda x: int(x[0]))],
    }

    typed = [r for r in records if r['serotype'] or r['o_type']]
    receptors = {}
    if typed:
        receptors = {
            'n': len(typed),
            'serotypes': Counter(r['serotype'] or r['o_type'] for r in typed).most_common(25),
            'o_types': Counter(r['o_type'] for r in typed if r['o_type']).most_common(25),
            'pathotypes': Counter(r['pathotype'] for r in typed if r['pathotype']).most_common(10),
            'stx_subtypes': Counter(s.strip() for r in typed for s in r['stx_subtypes'].replace(',', ';').split(';')
                                    if s.strip()).most_common(15),
        }

    # ── Phenotypic AST stats ──────────────────────────────────────────────────
    _drug_counts = defaultdict(lambda: {'S': 0, 'I': 0, 'R': 0, 'n': 0})
    for r in records:
        for drug, sir in r.get('ast_sir', {}).items():
            _drug_counts[drug][sir] += 1
            _drug_counts[drug]['n'] += 1

    _drug_display = {
        'ampicillin': 'Ampicillin', 'azithromycin': 'Azithromycin',
        'cefoxitin': 'Cefoxitin', 'ceftriaxone': 'Ceftriaxone',
        'chloramphenicol': 'Chloramphenicol', 'ciprofloxacin': 'Ciprofloxacin',
        'gentamicin': 'Gentamicin', 'meropenem': 'Meropenem',
        'nalidixic_acid': 'Nalidixic acid', 'streptomycin': 'Streptomycin',
        'sulfisoxazole': 'Sulfisoxazole', 'tetracycline': 'Tetracycline',
        'trimethoprim': 'Trimethoprim', 'trimethoprim-sulfamethoxazole': 'TMP-SMX',
        'trimethoprim_sulfamethoxazole': 'TMP-SMX', 'colistin': 'Colistin',
        'kanamycin': 'Kanamycin', 'amikacin': 'Amikacin',
        'imipenem': 'Imipenem', 'ertapenem': 'Ertapenem',
    }
    ast_profile = sorted([
        {
            'drug': drug, 'label': _drug_display.get(drug, drug.replace('_', ' ').title()),
            'n': c['n'], 'R': c['R'], 'I': c['I'], 'S': c['S'],
            'r_pct': round(100 * c['R'] / c['n'], 1),
            'i_pct': round(100 * c['I'] / c['n'], 1),
            's_pct': round(100 * c['S'] / c['n'], 1),
        }
        for drug, c in _drug_counts.items() if c['n'] > 0
    ], key=lambda x: -x['r_pct'])

    # Genotype-phenotype concordance
    ast_concordance = []
    for cls, drugs in CLASS_TO_AST_DRUGS.items():
        geno_pos = [r for r in records if cls in r['amr_classes_list']]
        geno_neg = [r for r in records if cls not in r['amr_classes_list']]
        if not geno_pos:
            continue
        has_ast = [r for r in geno_pos if any(r.get('ast_sir', {}).get(d) for d in drugs)]
        if not has_ast:
            continue
        pheno_r_given_geno = sum(1 for r in has_ast
                                 if any(r.get('ast_sir', {}).get(d) == 'R' for d in drugs))
        false_neg = sum(1 for r in geno_neg
                        if any(r.get('ast_sir', {}).get(d) == 'R' for d in drugs))
        ast_concordance.append({
            'class': cls, 'label': CLASS_LABELS.get(cls, cls),
            'geno_n': len(geno_pos), 'has_ast': len(has_ast),
            'pheno_r': pheno_r_given_geno,
            'pct': round(100 * pheno_r_given_geno / max(len(has_ast), 1), 1),
            'false_neg': false_neg,
        })
    ast_concordance.sort(key=lambda x: -x['pct'])
    ast_n_isolates = sum(1 for r in records if r.get('ast_sir'))

    return {
        'n': n,
        'defense': defense,
        'padloc': padloc,
        'antidefense': antidefense,
        'crispr_minced': crispr_minced,
        'receptors': receptors,
        'mdr_n': mdr_n,
        'mdr_counts': dict(mdr_counts),
        'tier_counts': {str(k): v for k, v in tier_counts.items()},
        'last_resort_n': last_resort_n,
        'last_resort_pct': round(100 * last_resort_n / n, 1),
        'median_prophages': median(prophage_vals),
        'median_amr_classes': median(amr_class_vals),
        'unique_sts': unique_sts,
        'class_freq': dict(class_freq.most_common(20)),
        'family_freq': dict(family_freq.most_common(20)),
        'st_freq': dict(st_freq.most_common(25)),
        'prophage_hist': build_histogram(prophage_vals, bins=list(range(0, 25))),
        'exclusion_by_org': exclusion_by_org,
        'exclusion_ictv_by_org': exclusion_ictv_by_org,
        'ast_profile': ast_profile,
        'ast_concordance': ast_concordance,
        'ast_n_isolates': ast_n_isolates,
    }

def build_histogram(values, bins):
    counts = Counter()
    for v in values:
        b = min(int(v), max(bins))
        counts[b] += 1
    return {str(b): counts.get(b, 0) for b in bins}

# ── HTML builder ──────────────────────────────────────────────────────────────

def json_s(obj):
    return json.dumps(obj, ensure_ascii=False)

def build_html(records, phinder_records, stats, out_path):
    records_js   = json_s(records)
    phinder_js   = json_s(phinder_records)
    stats_js     = json_s(stats)
    priority_colors_js = json_s(PRIORITY_COLOR)
    priority_bg_js     = json_s(PRIORITY_BG)
    priority_labels_js = json_s({str(k): v for k, v in PRIORITY_LABEL.items()})
    has_phinder  = 'true' if phinder_records else 'false'
    has_ast      = 'true' if stats.get('ast_n_isolates', 0) > 0 else 'false'

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>COMPASS — Phage Therapy Viewer</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<style>
:root {{
  --bg: #f8f9fa; --card: #fff; --border: #dee2e6;
  --text: #212529; --muted: #6c757d;
  --p1: #c0392b; --p2: #e67e22; --p3: #f1c40f; --p4: #27ae60;
  --accent: #2980b9;
}}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        background: var(--bg); color: var(--text); font-size: 14px; }}
header {{ background: #1a252f; color: #fff; padding: 14px 24px; display: flex;
          align-items: center; gap: 12px; }}
header h1 {{ font-size: 20px; font-weight: 600; }}
header .sub {{ font-size: 13px; color: #adb5bd; margin-left: auto; }}
.disclaimer {{ background: #fff3cd; border-bottom: 2px solid #ffc107;
               padding: 8px 24px; font-size: 12px; color: #856404; }}
.statsbar {{ display: flex; gap: 0; border-bottom: 1px solid var(--border);
             background: var(--card); }}
.stat {{ flex: 1; text-align: center; padding: 10px 6px;
         border-right: 1px solid var(--border); }}
.stat:last-child {{ border-right: none; }}
.stat .val {{ font-size: 22px; font-weight: 700; color: var(--accent); }}
.stat .lbl {{ font-size: 11px; color: var(--muted); margin-top: 2px; }}
nav {{ background: var(--card); border-bottom: 2px solid var(--border);
       display: flex; gap: 0; overflow-x: auto; }}
nav button {{ padding: 10px 18px; border: none; background: none; cursor: pointer;
              font-size: 13px; color: var(--muted); border-bottom: 3px solid transparent;
              white-space: nowrap; transition: all .15s; }}
nav button.active {{ color: var(--accent); border-bottom-color: var(--accent);
                     font-weight: 600; }}
nav button:hover {{ background: #f0f4f8; color: var(--text); }}
.tab {{ display: none; padding: 20px 24px; }}
.tab.active {{ display: block; }}
.grid-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 16px; }}
.grid-3 {{ display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 16px; margin-bottom: 16px; }}
@media(max-width: 900px) {{ .grid-2,.grid-3 {{ grid-template-columns: 1fr; }} }}
.card {{ background: var(--card); border: 1px solid var(--border); border-radius: 6px;
         padding: 16px; }}
.card h3 {{ font-size: 13px; font-weight: 600; color: var(--muted);
            text-transform: uppercase; letter-spacing: .5px; margin-bottom: 12px; }}
.chart-wrap {{ position: relative; height: 240px; }}
.chart-wrap-lg {{ position: relative; height: 320px; }}
table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
thead th {{ background: #f0f4f8; padding: 7px 9px; text-align: left;
            border-bottom: 2px solid var(--border); cursor: pointer;
            user-select: none; white-space: nowrap; }}
thead th:hover {{ background: #e2e8f0; }}
tbody tr {{ border-bottom: 1px solid #f1f3f5; }}
tbody tr:hover {{ background: #f8f9fa; }}
td {{ padding: 6px 9px; vertical-align: top; }}
.badge {{ display: inline-block; padding: 2px 7px; border-radius: 10px;
          font-size: 11px; font-weight: 600; white-space: nowrap; }}
.tag {{ display: inline-block; padding: 1px 5px; border-radius: 3px;
        font-size: 10px; background: #e9ecef; color: #495057; margin: 1px; }}
.tag.lr {{ background: #fde8e8; color: #c0392b; }}
.filter-bar {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 14px;
               align-items: center; }}
.filter-bar label {{ font-size: 12px; color: var(--muted); }}
.filter-bar select, .filter-bar input {{ padding: 5px 8px; border: 1px solid var(--border);
  border-radius: 4px; font-size: 12px; background: var(--card); }}
.filter-bar input[type=checkbox] {{ width: auto; margin-right: 4px; }}
.score-bar {{ display: flex; align-items: center; gap: 6px; }}
.score-bar .fill {{ height: 8px; border-radius: 4px; min-width: 4px; }}
.section-title {{ font-size: 16px; font-weight: 600; margin-bottom: 14px;
                  padding-bottom: 8px; border-bottom: 1px solid var(--border); }}
.info-box {{ background: #e8f4fd; border-left: 4px solid var(--accent);
             padding: 10px 14px; border-radius: 0 4px 4px 0; font-size: 12.5px;
             margin-bottom: 14px; line-height: 1.5; }}
.score-legend {{ display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; font-size: 12px; }}
.score-legend span {{ display: flex; align-items: center; gap: 5px; }}
.dot {{ width: 12px; height: 12px; border-radius: 50%; display: inline-block; }}
#phinder-tab-btn {{ display: none; }}
#ast-tab-btn {{ display: none; }}
</style>
</head>
<body>

<header>
  <div>
    <h1>COMPASS — Phage Therapy Viewer</h1>
  </div>
  <div class="sub" id="hdr-sub"></div>
</header>

<div class="disclaimer">
  For research use only. Phage therapy candidacy scores are computational estimates
  based on AMR burden and prophage landscape — not a clinical recommendation.
  Phage susceptibility requires empirical testing.
</div>

<div class="statsbar" id="statsbar"></div>

<nav>
  <button class="active" onclick="showTab('overview')">Overview</button>
  <button onclick="showTab('candidates')">Candidate Ranking</button>
  <button onclick="showTab('amr')">AMR Profile</button>
  <button onclick="showTab('prophage')">Prophage Landscape</button>
  <button onclick="showTab('strains')">Strain Diversity</button>
  <button onclick="showTab('exclusion')">Prophage Exclusion</button>
  <button onclick="showTab('defense')">Defense &amp; Receptors</button>
  <button id="ast-tab-btn" onclick="showTab('ast')">Phenotypic AMR</button>
  <button id="phinder-tab-btn" onclick="showTab('matching')">Phage Matching</button>
</nav>

<!-- ── OVERVIEW TAB ────────────────────────────────────────────────────── -->
<div id="tab-overview" class="tab active">
  <div class="info-box">
    <strong>Phage Therapy Score</strong> = AMR Burden (0–5) + Prophage Susceptibility (0–5).
    Higher AMR burden = antibiotics are failing.
    Lower prophage count = bacteria more receptive to new phage infection.
    <strong>Priority 1 ★★★</strong> isolates have last-resort resistance <em>and</em> low prophage burden — the strongest candidates.
  </div>
  <div class="score-legend">
    <span><span class="dot" style="background:#c0392b"></span>Priority 1 — Last-resort resistance + low prophage burden</span>
    <span><span class="dot" style="background:#e67e22"></span>Priority 2 — High AMR, tractable phage target</span>
    <span><span class="dot" style="background:#f1c40f"></span>Priority 3 — Moderate candidate</span>
    <span><span class="dot" style="background:#27ae60"></span>Priority 4 — Low priority (antibiotics still viable)</span>
  </div>
  <div class="grid-2">
    <div class="card">
      <h3>Candidate Priority Distribution</h3>
      <div class="chart-wrap"><canvas id="chart-priority"></canvas></div>
    </div>
    <div class="card">
      <h3>MDR Classification</h3>
      <div class="chart-wrap"><canvas id="chart-mdr"></canvas></div>
    </div>
  </div>
  <div class="card">
    <h3>AMR Burden vs. Prophage Count (each dot = one isolate)</h3>
    <div class="chart-wrap-lg"><canvas id="chart-scatter"></canvas></div>
  </div>
</div>

<!-- ── CANDIDATE RANKING TAB ──────────────────────────────────────────── -->
<div id="tab-candidates" class="tab">
  <div class="filter-bar">
    <label>Priority:</label>
    <select id="f-priority" onchange="renderCandidates()">
      <option value="">All</option>
      <option value="1">Priority 1 ★★★</option>
      <option value="2">Priority 2 ★★</option>
      <option value="3">Priority 3 ★</option>
      <option value="4">Low priority</option>
    </select>
    <label>Organism:</label>
    <select id="f-organism" onchange="renderCandidates()"></select>
    <label><input type="checkbox" id="f-lr" onchange="renderCandidates()"> Last-resort only</label>
    <label style="margin-left:auto">Search: <input type="text" id="f-search" oninput="renderCandidates()" placeholder="ID / ST / gene…" style="width:160px"></label>
  </div>
  <div style="overflow-x:auto">
    <table id="tbl-candidates">
      <thead>
        <tr>
          <th onclick="sortBy('priority')">Priority ↕</th>
          <th onclick="sortBy('pt_score')">PT Score ↕</th>
          <th onclick="sortBy('id')">Sample ID ↕</th>
          <th onclick="sortBy('organism')">Organism ↕</th>
          <th onclick="sortBy('st')">ST ↕</th>
          <th onclick="sortBy('mdr_status')">MDR Status ↕</th>
          <th onclick="sortBy('num_amr_classes')">AMR Classes ↕</th>
          <th onclick="sortBy('num_prophages')">Prophages ↕</th>
          <th onclick="sortBy('serotype')" title="ECTyper O:H — O-antigen is a key phage receptor">Serotype ↕</th>
          <th onclick="sortBy('defense_count')" title="DefenseFinder anti-phage systems (hover a cell for types)">Defense systems ↕</th>
          <th>Last Resort</th>
          <th>Top AMR Genes</th>
        </tr>
      </thead>
      <tbody id="cand-tbody"></tbody>
    </table>
  </div>
  <div id="cand-count" style="margin-top:8px;font-size:12px;color:var(--muted)"></div>
</div>

<!-- ── AMR PROFILE TAB ────────────────────────────────────────────────── -->
<div id="tab-amr" class="tab">
  <div class="grid-2">
    <div class="card">
      <h3>Resistance Class Frequency</h3>
      <div class="chart-wrap-lg"><canvas id="chart-amr-classes"></canvas></div>
    </div>
    <div class="card">
      <h3>MDR Status Breakdown</h3>
      <div class="chart-wrap"><canvas id="chart-amr-mdr"></canvas></div>
    </div>
  </div>
  <div class="card">
    <h3>Last-Resort Resistance Genes Detected</h3>
    <div id="lr-genes-table" style="overflow-x:auto;margin-top:8px"></div>
  </div>
</div>

<!-- ── PROPHAGE LANDSCAPE TAB ─────────────────────────────────────────── -->
<div id="tab-prophage" class="tab">
  <div class="grid-2">
    <div class="card">
      <h3>Prophage Count Distribution</h3>
      <div class="chart-wrap"><canvas id="chart-phg-hist"></canvas></div>
    </div>
    <div class="card">
      <h3>Lytic vs Lysogenic Prophages</h3>
      <div class="chart-wrap"><canvas id="chart-phg-lifestyle"></canvas></div>
    </div>
  </div>
  <div class="grid-2">
    <div class="card">
      <h3>Top Prophage Families / Matches</h3>
      <div class="chart-wrap"><canvas id="chart-phg-families"></canvas></div>
    </div>
    <div class="card">
      <h3>Superinfection Immunity Risk</h3>
      <div id="si-risk-content"></div>
    </div>
  </div>
</div>

<!-- ── STRAIN DIVERSITY TAB ───────────────────────────────────────────── -->
<div id="tab-strains" class="tab">
  <div class="grid-2">
    <div class="card">
      <h3>Top Sequence Types (ST)</h3>
      <div class="chart-wrap-lg"><canvas id="chart-st"></canvas></div>
    </div>
    <div class="card">
      <h3>Phage Coverage Estimate</h3>
      <div id="coverage-content" style="margin-top:8px"></div>
    </div>
  </div>
</div>

<!-- ── PROPHAGE EXCLUSION TAB ─────────────────────────────────────────── -->
<div id="tab-exclusion" class="tab">
  <div class="info-box">
    <strong>Exclusion Principle:</strong> Bacteria carrying a prophage are already immune to re-infection
    by that phage family (superinfection immunity). The most common prophages in a species are the ones
    to <em>avoid</em> for phage therapy. The rare or absent ones represent the <strong>candidate window</strong>
    — phage types the host population hasn't encountered and can't block.
  </div>
  <div class="filter-bar">
    <label>Organism:</label>
    <select id="excl-org" onchange="renderExclusion()"></select>
    <label style="margin-left:12px">Source:</label>
    <select id="excl-source" onchange="renderExclusion()">
      <option value="diamond">DIAMOND accessions</option>
      <option value="ictv">ICTV families (geNomad)</option>
    </select>
    <label style="margin-left:12px">Candidate threshold:</label>
    <select id="excl-thresh" onchange="renderExclusion()">
      <option value="5">≤ 5% of isolates (strict)</option>
      <option value="10" selected>≤ 10% of isolates (moderate)</option>
      <option value="20">≤ 20% of isolates (relaxed)</option>
    </select>
    <span id="excl-summary" style="margin-left:auto;font-size:12px;color:var(--muted)"></span>
  </div>
  <div class="grid-2">
    <div class="card" style="grid-column:1/-1">
      <h3>Prophage Frequency in Selected Organism (top 30)</h3>
      <p style="font-size:11px;color:var(--muted);margin-bottom:8px">
        Red = common in this host species → likely excluded by superinfection immunity.
        Green = rare or absent → candidate therapeutic phage window.
        <span id="excl-source-note"></span>
      </p>
      <div style="position:relative;height:360px"><canvas id="chart-excl-bar"></canvas></div>
    </div>
  </div>
  <div class="card">
    <h3>Full Prophage Table</h3>
    <div style="overflow-x:auto;margin-top:6px">
      <table id="tbl-excl">
        <thead><tr>
          <th id="excl-col-id">Prophage ID / Accession</th>
          <th>Organism / Description</th>
          <th>Isolates carrying it</th>
          <th>% of organism isolates</th>
          <th>Lifestyle</th>
          <th>Verdict</th>
        </tr></thead>
        <tbody id="excl-tbody"></tbody>
      </table>
    </div>
  </div>
</div>

<!-- ── PHAGE MATCHING TAB ─────────────────────────────────────────────── -->
<div id="tab-defense" class="tab">
  <div class="info-box">
    <strong>Why this matters:</strong> a lytic phage has to (1) bind a receptor — for STEC the O-antigen is a
    major one, so serotype predicts which phages can adsorb — and (2) get past the host's anti-phage defense
    systems (restriction-modification, abortive infection, CRISPR-Cas, CBASS, Gabija, …). Prophage exclusion
    only covers related temperate phages; this tab covers what decides lytic-phage success.
    Defense systems: DefenseFinder. Serotype / pathotype / stx subtype: ECTyper.
  </div>
  <div id="defense-content"></div>
</div>

<!-- ── PHENOTYPIC AMR TAB ──────────────────────────────────────────────── -->
<div id="tab-ast" class="tab">
  <div class="info-box">
    <strong>Phenotypic AMR</strong> — susceptibility test results (S/I/R) from NCBI Pathogen
    Isolates, joined to COMPASS isolates by assembly accession. The resistance profile shows
    phenotypic rates per antibiotic. The concordance table compares genomic AMR gene detection
    (AMRFinder) to observed phenotypic resistance — high concordance validates the AMR burden
    score used for phage therapy candidate ranking.
  </div>
  <div id="ast-content">
    <p style="color:var(--muted)">No phenotypic AST data found — rerun
    <code>generate_compass_summary.py</code> with
    <code>--metadata &lt;ncbi_isolates.tsv&gt;</code> to include it.</p>
  </div>
</div>

<div id="tab-matching" class="tab">
  <div class="info-box">
    PHINDER phages are matched to bacterial isolates by host organism. Exact host range
    requires empirical plaque assays — this tab shows which PHINDER phage types are
    available for each bacterial species group in the dataset.
  </div>
  <div id="matching-content"></div>
</div>

<script>
// ── data ──────────────────────────────────────────────────────────────────
const RECORDS         = {records_js};
const PHINDER         = {phinder_js};
const STATS           = {stats_js};
const PRIORITY_COLORS = {priority_colors_js};
const PRIORITY_BG     = {priority_bg_js};
const PRIORITY_LABELS = {priority_labels_js};
const HAS_PHINDER     = {has_phinder};
const HAS_AST         = {has_ast};

// ── tab switching ─────────────────────────────────────────────────────────
function showTab(name) {{
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('nav button').forEach(b => b.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  event.target.classList.add('active');
}}

// ── stats bar ─────────────────────────────────────────────────────────────
function renderStatsBar() {{
  const n = RECORDS.length;
  const lr = RECORDS.filter(r => r.last_resort).length;
  const p1 = RECORDS.filter(r => r.priority === 1).length;
  const mdn_phg = median(RECORDS.map(r => r.num_prophages));
  const pct_mdr = STATS.mdr_n;
  document.getElementById('hdr-sub').textContent = `${{n}} isolates`;
  document.getElementById('statsbar').innerHTML = [
    ['Isolates', n],
    ['Priority 1 ★★★', p1],
    ['Last-Resort Resistance', lr + ' (' + pct(lr,n) + '%)'],
    ['MDR / XDR / PDR', pct_mdr + ' (' + pct(pct_mdr,n) + '%)'],
    ['Median Prophages', mdn_phg.toFixed(1)],
    ['Unique STs', STATS.unique_sts],
  ].map(([l,v]) => `<div class="stat"><div class="val">${{v}}</div><div class="lbl">${{l}}</div></div>`).join('');
}}

function pct(a,b) {{ return b ? (100*a/b).toFixed(1) : 0; }}
function median(arr) {{
  if (!arr.length) return 0;
  const s = [...arr].sort((a,b)=>a-b);
  const m = Math.floor(s.length/2);
  return s.length%2 ? s[m] : (s[m-1]+s[m])/2;
}}

// ── overview charts ───────────────────────────────────────────────────────
function renderOverview() {{
  // Priority donut
  const tierC = STATS.tier_counts;
  new Chart(document.getElementById('chart-priority'), {{
    type: 'doughnut',
    data: {{
      labels: ['Priority 1 ★★★','Priority 2 ★★','Priority 3 ★','Low priority'],
      datasets: [{{ data: [tierC['1']||0,tierC['2']||0,tierC['3']||0,tierC['4']||0],
        backgroundColor: ['#c0392b','#e67e22','#f1c40f','#27ae60'], borderWidth: 2 }}]
    }},
    options: {{ responsive:true, maintainAspectRatio:false,
      plugins: {{ legend: {{ position:'right' }} }} }}
  }});

  // MDR donut
  const mdr = STATS.mdr_counts;
  const mdrKeys = Object.keys(mdr).sort();
  const mdrColors = mdrKeys.map(k => ({{
    'PDR':'#c0392b','XDR':'#e74c3c','MDR':'#e67e22',
    'Susceptible':'#27ae60','Non-MDR':'#2ecc71','Unknown':'#95a5a6'
  }})[k] || '#bdc3c7');
  new Chart(document.getElementById('chart-mdr'), {{
    type: 'doughnut',
    data: {{
      labels: mdrKeys,
      datasets: [{{ data: mdrKeys.map(k=>mdr[k]), backgroundColor: mdrColors, borderWidth: 2 }}]
    }},
    options: {{ responsive:true, maintainAspectRatio:false,
      plugins: {{ legend: {{ position:'right' }} }} }}
  }});

  // Scatter: AMR classes vs prophage count, colored by priority
  const scatterData = RECORDS.map(r => ({{
    x: r.num_amr_classes, y: r.num_prophages,
    label: r.id + ' (' + (r.st||'?') + ')',
    priority: r.priority,
  }}));
  const byPriority = [1,2,3,4].map(p => ({{
    label: PRIORITY_LABELS[p],
    data: scatterData.filter(d=>d.priority===p).map(d=>({{x:d.x,y:d.y,label:d.label}})),
    backgroundColor: PRIORITY_COLORS[p] + '99',
    borderColor: PRIORITY_COLORS[p],
    pointRadius: 5, pointHoverRadius: 7,
  }}));
  new Chart(document.getElementById('chart-scatter'), {{
    type: 'scatter',
    data: {{ datasets: byPriority }},
    options: {{
      responsive:true, maintainAspectRatio:false,
      plugins: {{
        legend: {{ position:'top' }},
        tooltip: {{ callbacks: {{ label: ctx => ctx.raw.label + ' | AMR:' + ctx.raw.x + ' Phg:' + ctx.raw.y }} }}
      }},
      scales: {{
        x: {{ title: {{ display:true, text:'AMR Drug Classes Detected' }} }},
        y: {{ title: {{ display:true, text:'Prophage Count' }} }},
      }}
    }}
  }});
}}

// ── candidate ranking ─────────────────────────────────────────────────────
let sortCol = 'priority', sortAsc = true;
function sortBy(col) {{
  if (sortCol === col) sortAsc = !sortAsc;
  else {{ sortCol = col; sortAsc = true; }}
  renderCandidates();
}}

function renderCandidates() {{
  const fp = document.getElementById('f-priority').value;
  const fo = document.getElementById('f-organism').value;
  const lr = document.getElementById('f-lr').checked;
  const fs = document.getElementById('f-search').value.toLowerCase();

  let rows = RECORDS.filter(r => {{
    if (fp && r.priority !== +fp) return false;
    if (fo && !r.organism.toLowerCase().includes(fo.toLowerCase())) return false;
    if (lr && !r.last_resort) return false;
    if (fs && !(r.id+r.st+r.top_amr_genes+r.organism+r.serotype+r.defense_types).toLowerCase().includes(fs)) return false;
    return true;
  }});

  rows.sort((a,b) => {{
    let av = a[sortCol] ?? -1, bv = b[sortCol] ?? -1;
    if (typeof av === 'string') {{ av=av.toLowerCase(); bv=bv.toLowerCase(); }}
    if (av < bv) return sortAsc ? -1 : 1;
    if (av > bv) return sortAsc ? 1 : -1;
    return 0;
  }});

  const tbody = document.getElementById('cand-tbody');
  tbody.innerHTML = rows.map(r => {{
    const col  = PRIORITY_COLORS[r.priority];
    const bg   = PRIORITY_BG[r.priority];
    const lbl  = PRIORITY_LABELS[r.priority];
    const lrBadge = r.last_resort
      ? `<span class="badge" style="background:#fde8e8;color:#c0392b">⚠ Last-resort</span>` : '—';
    const topGenes = r.top_amr_genes ? r.top_amr_genes.split(',').slice(0,4)
      .map(g=>`<span class="tag${{r.last_resort && g.match(/KPC|NDM|OXA-48|VIM|IMP|mcr/i) ? ' lr' : ''}}">${{g.trim()}}</span>`).join('') : '—';
    const scoreBar = `<div class="score-bar">
      <span style="width:24px;text-align:right;font-weight:700">${{r.pt_score}}</span>
      <div class="fill" style="width:${{r.pt_score*18}}px;background:${{col}}"></div>
    </div>`;
    return `<tr style="background:${{bg}}">
      <td><span class="badge" style="background:${{col}};color:#fff">${{lbl}}</span></td>
      <td>${{scoreBar}}</td>
      <td style="font-family:monospace;font-size:11px">${{r.id}}</td>
      <td><em>${{r.organism||'—'}}</em></td>
      <td>${{r.st ? 'ST'+r.st : '—'}}</td>
      <td>${{r.mdr_status||'—'}}</td>
      <td style="text-align:center">${{r.num_amr_classes}}</td>
      <td style="text-align:center">${{r.num_prophages}}</td>
      <td style="font-size:11px">${{r.serotype || r.o_type || '—'}}</td>
      <td style="text-align:center" title="${{r.defense_types.split(';').join(', ')}}">${{r.defense_count === null ? '—' : r.defense_count}}</td>
      <td>${{lrBadge}}</td>
      <td>${{topGenes}}</td>
    </tr>`;
  }}).join('');

  document.getElementById('cand-count').textContent =
    `Showing ${{rows.length}} of ${{RECORDS.length}} isolates`;
}}

function populateOrganismFilter() {{
  const orgs = [...new Set(RECORDS.map(r=>r.organism).filter(Boolean))].sort();
  const sel = document.getElementById('f-organism');
  sel.innerHTML = '<option value="">All organisms</option>' +
    orgs.map(o=>`<option value="${{o}}">${{o}}</option>`).join('');
}}

// ── AMR profile ───────────────────────────────────────────────────────────
function renderAMR() {{
  const cf = STATS.class_freq;
  const labels = Object.keys(cf);
  const vals   = labels.map(k=>cf[k]);
  const colors = labels.map(l =>
    ['carbapenem','colistin','polymyxin','tigecycline','cefiderocol','fosfomycin']
      .includes(l.toLowerCase()) ? '#c0392b' : '#3498db');

  new Chart(document.getElementById('chart-amr-classes'), {{
    type: 'bar',
    data: {{
      labels, datasets: [{{ label:'Isolates', data:vals, backgroundColor:colors }}]
    }},
    options: {{
      indexAxis:'y', responsive:true, maintainAspectRatio:false,
      plugins:{{ legend:{{display:false}},
        tooltip:{{callbacks:{{label:c=>`${{c.raw}} isolates (${{pct(c.raw,RECORDS.length)}}%)`}}}}
      }},
      scales:{{ x:{{title:{{display:true,text:'Isolate count'}}}} }}
    }}
  }});

  const mdr = STATS.mdr_counts;
  const mdrKeys = Object.keys(mdr).sort();
  const mdrColors = mdrKeys.map(k=>({{'PDR':'#c0392b','XDR':'#e74c3c','MDR':'#e67e22',
    'Susceptible':'#27ae60','Non-MDR':'#2ecc71'}})[k]||'#bdc3c7');
  new Chart(document.getElementById('chart-amr-mdr'), {{
    type: 'doughnut',
    data: {{ labels:mdrKeys, datasets:[{{data:mdrKeys.map(k=>mdr[k]),
      backgroundColor:mdrColors, borderWidth:2}}] }},
    options: {{ responsive:true, maintainAspectRatio:false,
      plugins:{{legend:{{position:'right'}}}} }}
  }});

  // Last-resort genes table
  const lrRows = RECORDS.filter(r=>r.last_resort);
  const geneCounts = {{}};
  lrRows.forEach(r => {{
    r.top_amr_genes.split(',').forEach(g => {{
      g = g.trim();
      if (/KPC|NDM|OXA-48|VIM|IMP|mcr-/i.test(g)) geneCounts[g] = (geneCounts[g]||0)+1;
    }});
  }});
  const lrDiv = document.getElementById('lr-genes-table');
  if (Object.keys(geneCounts).length === 0) {{
    lrDiv.innerHTML = '<p style="color:var(--muted);font-size:12px">No last-resort resistance genes detected in top_amr_genes.</p>';
  }} else {{
    const sorted = Object.entries(geneCounts).sort((a,b)=>b[1]-a[1]);
    lrDiv.innerHTML = `<table><thead><tr><th>Gene</th><th>Isolates</th><th>% of collection</th></tr></thead>
      <tbody>${{sorted.map(([g,c])=>`<tr><td><span class="tag lr">${{g}}</span></td>
        <td>${{c}}</td><td>${{pct(c,RECORDS.length)}}%</td></tr>`).join('')}}</tbody></table>`;
  }}
}}

// ── prophage landscape ────────────────────────────────────────────────────
function renderProphage() {{
  // Histogram
  const hist = STATS.prophage_hist;
  const hLabels = Object.keys(hist).map(k => +k === 24 ? '24+' : k);
  new Chart(document.getElementById('chart-phg-hist'), {{
    type: 'bar',
    data: {{
      labels: hLabels,
      datasets: [{{ label:'Isolates', data:Object.values(hist),
        backgroundColor:'#3498db88', borderColor:'#2980b9', borderWidth:1 }}]
    }},
    options: {{
      responsive:true, maintainAspectRatio:false,
      plugins:{{legend:{{display:false}}}},
      scales:{{
        x:{{title:{{display:true,text:'Prophage count'}}}},
        y:{{title:{{display:true,text:'Isolates'}}}}
      }}
    }}
  }});

  // Lytic vs lysogenic — group into bins
  const bins = [0,1,2,3,4,5,6,7,8,9,'10+'];
  const lyticBins = {{}}, lysoBins = {{}};
  bins.forEach(b=>{{ lyticBins[b]=0; lysoBins[b]=0; }});
  RECORDS.forEach(r=>{{
    const k = r.num_prophages >= 10 ? '10+' : r.num_prophages;
    lyticBins[k]  = (lyticBins[k]||0) + r.num_lytic;
    lysoBins[k]   = (lysoBins[k]||0) + r.num_lysogenic;
  }});
  new Chart(document.getElementById('chart-phg-lifestyle'), {{
    type: 'bar',
    data: {{
      labels: bins.map(String),
      datasets: [
        {{ label:'Lytic', data:bins.map(b=>lyticBins[b]),
           backgroundColor:'#e74c3c88', borderColor:'#c0392b', borderWidth:1 }},
        {{ label:'Lysogenic', data:bins.map(b=>lysoBins[b]),
           backgroundColor:'#8e44ad88', borderColor:'#7d3c98', borderWidth:1 }}
      ]
    }},
    options: {{
      responsive:true, maintainAspectRatio:false,
      scales:{{
        x:{{stacked:true, title:{{display:true,text:'Prophages per isolate'}}}},
        y:{{stacked:true, title:{{display:true,text:'Total phage count'}}}}
      }}
    }}
  }});

  // Top families
  const ff = STATS.family_freq;
  const ffLabels = Object.keys(ff).slice(0,15);
  new Chart(document.getElementById('chart-phg-families'), {{
    type: 'bar',
    data: {{
      labels: ffLabels,
      datasets:[{{ label:'Hits', data:ffLabels.map(k=>ff[k]),
        backgroundColor:'#9b59b688', borderColor:'#8e44ad', borderWidth:1 }}]
    }},
    options: {{
      indexAxis:'y', responsive:true, maintainAspectRatio:false,
      plugins:{{legend:{{display:false}}}},
      scales:{{x:{{title:{{display:true,text:'Total hits'}}}}}}
    }}
  }});

  // Superinfection risk
  const risk = [
    [0, 1, 'Low', '#27ae60', 'Minimal prophage content — highly receptive to new phage infection'],
    [2, 5, 'Moderate', '#f1c40f', 'Some prophage present — partial immunity possible for related phages'],
    [6, 12, 'Elevated', '#e67e22', 'High prophage burden — superinfection immunity likely for some phage families'],
    [13, 999, 'High', '#c0392b', 'Very high prophage burden — strong superinfection immunity; cocktail approach recommended'],
  ];
  const riskCounts = risk.map(([lo,hi,lbl,col,desc]) => {{
    const n = RECORDS.filter(r => r.num_prophages >= lo && r.num_prophages <= hi).length;
    return {{lo,hi,lbl,col,desc,n}};
  }});
  document.getElementById('si-risk-content').innerHTML =
    riskCounts.map(r => `
      <div style="margin-bottom:12px">
        <div style="display:flex;align-items:center;gap:8px;margin-bottom:3px">
          <span class="badge" style="background:${{r.col}};color:#fff">${{r.lbl}}</span>
          <strong style="font-size:13px">${{r.n}} isolates (${{pct(r.n,RECORDS.length)}}%)</strong>
          <span style="font-size:11px;color:var(--muted)">${{r.lo}}–${{r.hi == 999 ? '∞' : r.hi}} prophages</span>
        </div>
        <div style="font-size:12px;color:var(--muted)">${{r.desc}}</div>
      </div>`).join('');
}}

// ── strain diversity ──────────────────────────────────────────────────────
function renderStrains() {{
  const sf = STATS.st_freq;
  const stLabels = Object.keys(sf).map(k => 'ST' + k);
  const stVals   = Object.values(sf);
  const total    = RECORDS.length;

  new Chart(document.getElementById('chart-st'), {{
    type: 'bar',
    data: {{
      labels: stLabels,
      datasets:[{{ label:'Isolates', data:stVals,
        backgroundColor:'#2980b988', borderColor:'#2980b9', borderWidth:1 }}]
    }},
    options: {{
      responsive:true, maintainAspectRatio:false,
      plugins:{{ legend:{{display:false}},
        tooltip:{{callbacks:{{label:c=>`${{c.raw}} isolates (${{pct(c.raw,total)}}%)`}}}}
      }},
      scales:{{ x:{{title:{{display:true,text:'Sequence Type'}}}},
                y:{{title:{{display:true,text:'Isolate count'}}}} }}
    }}
  }});

  // Coverage estimate
  const stArr = Object.entries(sf).sort((a,b)=>b[1]-a[1]);
  let cumulative = 0, coverageHTML = '<table><thead><tr><th>Top N STs</th><th>Isolates covered</th><th>% of collection</th></tr></thead><tbody>';
  [1,2,5,10].forEach(topN => {{
    const cov = stArr.slice(0,topN).reduce((s,[,c])=>s+c,0);
    coverageHTML += `<tr><td>Top ${{topN}} ST${{topN>1?'s':''}}</td><td>${{cov}}</td><td>${{pct(cov,total)}}%</td></tr>`;
  }});
  coverageHTML += `<tr><td>All ${{stArr.length}} STs</td><td>${{total}}</td><td>100%</td></tr>`;
  coverageHTML += '</tbody></table>';
  coverageHTML += `<p style="margin-top:12px;font-size:12px;color:var(--muted)">
    A phage targeting the top ST may cover ${{pct(stArr[0]?.[1]||0, total)}}% of isolates.
    A 5-phage cocktail targeting the top 5 STs could cover ~${{pct(stArr.slice(0,5).reduce((s,[,c])=>s+c,0),total)}}% of the collection.
    (Note: phage host range extends by receptor, not strictly by ST — empirical validation required.)</p>`;
  document.getElementById('coverage-content').innerHTML = coverageHTML;
}}

// ── prophage exclusion ────────────────────────────────────────────────────
let _exclChart = null;

function initExclusionOrgFilter() {{
  const orgs = Object.keys(STATS.exclusion_by_org).sort();
  const sel = document.getElementById('excl-org');
  sel.innerHTML = orgs.map(o => `<option value="${{o}}">${{o}}</option>`).join('');
  // Hide ICTV option if no geNomad data available
  const srcSel = document.getElementById('excl-source');
  const hasICTV = Object.keys(STATS.exclusion_ictv_by_org||{{}}).length > 0;
  srcSel.querySelector('option[value="ictv"]').disabled = !hasICTV;
  if (!hasICTV) srcSel.querySelector('option[value="ictv"]').textContent += ' (not available — run geNomad)';
}}

function renderExclusion() {{
  const org    = document.getElementById('excl-org').value;
  const thresh = +document.getElementById('excl-thresh').value;
  const src    = document.getElementById('excl-source').value;
  const hasICTV = Object.keys(STATS.exclusion_ictv_by_org||{{}}).length > 0;

  // Choose data source; fall back to DIAMOND if ICTV not available
  let data;
  if (src === 'ictv' && hasICTV) {{
    data = (STATS.exclusion_ictv_by_org||{{}})[org];
    document.getElementById('excl-source-note').textContent =
      'Source: ICTV family names from geNomad. "(no family)" = prophage has no ICTV family (e.g. most ' +
      'lambdoid/Stx phages since 2022) — family-level taxonomy cannot separate these; use DIAMOND or clustering.';
    document.getElementById('excl-col-id').textContent = 'ICTV Family';
  }} else {{
    data = STATS.exclusion_by_org[org];
    document.getElementById('excl-source-note').textContent =
      hasICTV ? 'Source: DIAMOND prophage database accessions.' : '';
    document.getElementById('excl-col-id').textContent = 'Prophage ID / Accession';
  }}
  if (!data) return;

  const all    = data.phage_freq;          // [{{id, count, pct}}, ...] already sorted desc
  const top30  = all.slice(0, 30);
  const nTotal = data.n;
  // Rare temperate/chronic families are not therapy candidates regardless of prevalence
  const notTherapy = p => ['temperate', 'chronic', 'mostly temperate'].includes(p.lifestyle || '');
  const nCand  = all.filter(p => p.pct <= thresh && !notTherapy(p)).length;
  const nExcl  = all.filter(p => p.pct > thresh).length;
  const nNot   = all.filter(p => p.pct <= thresh && notTherapy(p)).length;

  document.getElementById('excl-summary').textContent =
    `${{nTotal}} isolates · ${{nExcl}} excluded · ${{nCand}} candidate (≤${{thresh}}%)` +
    (nNot ? ` · ${{nNot}} rare but temperate/chronic` : '');

  // Bar chart
  const labels  = top30.map(p => p.id.length > 28 ? p.id.slice(0,25)+'…' : p.id);
  const vals    = top30.map(p => p.pct);
  const colors  = top30.map(p => {{
    const t = Math.min(p.pct / 50, 1);   // 0→green, 50%+→red
    const r = Math.round(39  + t * (192 - 39));
    const g = Math.round(174 + t * (57  - 174));
    const b = Math.round(96  + t * (43  - 96));
    return `rgba(${{r}},${{g}},${{b}},0.85)`;
  }});
  const threshLine = Array(top30.length).fill(thresh);

  if (_exclChart) _exclChart.destroy();
  _exclChart = new Chart(document.getElementById('chart-excl-bar'), {{
    data: {{
      labels,
      datasets: [
        {{ type:'bar', label:'% isolates carrying prophage', data:vals,
           backgroundColor:colors, borderWidth:0, yAxisID:'y' }},
        {{ type:'line', label:`Candidate threshold (${{thresh}}%)`, data:threshLine,
           borderColor:'#2c3e50', borderDash:[6,4], borderWidth:1.5,
           pointRadius:0, fill:false, yAxisID:'y' }},
      ]
    }},
    options: {{
      responsive:true, maintainAspectRatio:false,
      plugins:{{
        legend:{{position:'top'}},
        tooltip:{{callbacks:{{
          label: ctx => ctx.datasetIndex===0
            ? `${{ctx.raw.toFixed(1)}}% of ${{nTotal}} isolates (${{top30[ctx.dataIndex].count}} isolates)`
            : `Candidate threshold: ${{thresh}}%`
        }}}}
      }},
      scales:{{
        x:{{ticks:{{font:{{size:10}}}}}},
        y:{{min:0, max:100, title:{{display:true,text:'% of isolates'}}}}
      }}
    }}
  }});

  // Table
  const tbody = document.getElementById('excl-tbody');
  tbody.innerHTML = all.map(p => {{
    const isCandidate = p.pct <= thresh;
    const badge = !isCandidate
      ? `<span class="badge" style="background:#c0392b;color:#fff">Exclude</span>`
      : notTherapy(p)
        ? `<span class="badge" style="background:#95a5a6;color:#fff" title="Rare as a prophage, but temperate/chronic phages are not used for therapy">Not a therapy phage</span>`
        : `<span class="badge" style="background:#27ae60;color:#fff">Candidate window</span>`;
    const lifeCell = `<td style="font-size:11px">${{p.lifestyle || '—'}}</td>`;
    const nameCell = p.name
      ? `<td style="font-size:11px;color:#555;max-width:260px">${{p.name}}</td>`
      : `<td style="color:var(--muted);font-size:11px">—</td>`;
    return `<tr>
      <td style="font-family:monospace;font-size:11px">${{p.id}}</td>
      ${{nameCell}}
      <td style="text-align:center">${{p.count}}</td>
      <td style="text-align:center">${{p.pct}}%</td>
      ${{lifeCell}}
      <td>${{badge}}</td>
    </tr>`;
  }}).join('');
}}

// ── defense systems + receptors ──────────────────────────────────────────
function renderDefense() {{
  const d = STATS.defense || {{}}, rc = STATS.receptors || {{}};
  const el = document.getElementById('defense-content');
  if (!d.n && !rc.n) {{
    el.innerHTML = `<p style="color:var(--muted)">No DefenseFinder / ECTyper results in this summary.
      Run COMPASS with the phage-therapy databases set up (bin/setup_phage_therapy_dbs.sh).</p>`;
    return;
  }}
  const tbl = (head, rows) => `<table><thead><tr>${{head.map(h => `<th>${{h}}</th>`).join('')}}</tr></thead>
    <tbody>${{rows.map(r => `<tr>${{r.map(c => `<td>${{c}}</td>`).join('')}}</tr>`).join('')}}</tbody></table>`;
  let html = '';
  if (d.n) {{
    const tiers = Object.entries(d.median_by_tier).map(([t, m]) => `${{PRIORITY_LABELS[t] || t}}: ${{m}}`).join(' · ');
    html += `<div class="info-box" style="background:#f8f9fa">
      <b>${{d.n}}</b> isolates screened · median <b>${{d.median_systems}}</b> defense systems per isolate ·
      <b>${{d.crispr_pct}}%</b> carry CRISPR-Cas · <b>${{d.none_n}}</b> with none detected<br>
      <span style="font-size:12px;color:var(--muted)">Median systems by priority tier — ${{tiers}}</span></div>
      <div class="grid-2"><div class="card"><h3>Defense system prevalence (% of isolates)</h3>
        <div style="position:relative;height:${{Math.max(260, d.type_freq.length * 16)}}px"><canvas id="chart-defense"></canvas></div></div>
      <div class="card"><h3>Defense system types</h3>
        ${{tbl(['System', 'Isolates', '%'], d.type_freq.map(t => [t.type, t.count, t.pct + '%']))}}</div></div>`;
  }}
  // PADLOC section
  const pl = STATS.padloc || {{}};
  if (pl.n) {{
    html += `<div class="grid-2" style="margin-top:16px">
      <div class="card"><h3>PADLOC defense systems (% of isolates)</h3>
        <div style="position:relative;height:${{Math.max(200, pl.type_freq.length * 16)}}px"><canvas id="chart-padloc"></canvas></div></div>
      <div class="card"><h3>PADLOC system types</h3>
        <p style="font-size:12px;color:var(--muted);margin-bottom:8px">${{pl.n}} isolates screened · second caller alongside DefenseFinder</p>
        ${{tbl(['System', 'Isolates', '%'], pl.type_freq.map(t => [t.type, t.count, t.pct + '%']))}}</div></div>`;
  }}

  // Antidefense section
  const ad = STATS.antidefense || {{}};
  if (ad.n_with !== undefined) {{
    const adRows = (ad.type_freq || []).map(t => [t.type, t.count, t.pct + '%']);
    html += `<div class="grid-2" style="margin-top:16px">
      <div class="card"><h3>Antidefense systems</h3>
        <p style="font-size:12px;color:var(--muted);margin-bottom:8px">
          <b>${{ad.n_with}}</b> isolates (${{ad.pct}}%) carry phage-encoded counter-defense genes in their chromosome
          (prophage or MGE-borne). Antidefense presence may enable incoming lytic phages to overcome RM/CRISPR barriers.</p>
        ${{adRows.length ? tbl(['System type', 'Isolates', '%'], adRows) :
          '<p style="color:var(--muted);font-size:12px">No antidefense systems detected.</p>'}}</div>
      <div class="card"><h3>CRISPR arrays (MINCED)</h3>
        ${{renderCrisprSection(STATS.crispr_minced || {{}})}}</div></div>`;
  }}

  if (rc.n) {{
    html += `<div class="grid-2" style="margin-top:16px">
      <div class="card"><h3>Serotypes (O:H) — ${{rc.n}} typed</h3>${{tbl(['Serotype', 'Isolates'], rc.serotypes)}}</div>
      <div class="card"><h3>Pathotype</h3>${{tbl(['Pathotype', 'Isolates'], rc.pathotypes)}}
        <h3 style="margin-top:14px">stx subtypes (ECTyper)</h3>${{tbl(['Subtype', 'Isolates'], rc.stx_subtypes)}}</div></div>`;
  }}
  el.innerHTML = html;
  if (d.n) {{
    new Chart(document.getElementById('chart-defense'), {{
      type: 'bar',
      data: {{ labels: d.type_freq.map(t => t.type),
               datasets: [{{ label: '% of isolates', data: d.type_freq.map(t => t.pct),
                             backgroundColor: 'rgba(52,73,94,0.8)', borderWidth: 0 }}] }},
      options: {{ indexAxis: 'y', responsive: true, maintainAspectRatio: false,
                  plugins: {{ legend: {{ display: false }} }},
                  scales: {{ x: {{ min: 0, max: 100, title: {{ display: true, text: '% of isolates' }} }},
                             y: {{ ticks: {{ font: {{ size: 10 }} }} }} }} }}
    }});
  }}
  if (pl.n && document.getElementById('chart-padloc')) {{
    new Chart(document.getElementById('chart-padloc'), {{
      type: 'bar',
      data: {{ labels: pl.type_freq.map(t => t.type),
               datasets: [{{ label: '% of isolates', data: pl.type_freq.map(t => t.pct),
                             backgroundColor: 'rgba(41,128,185,0.8)', borderWidth: 0 }}] }},
      options: {{ indexAxis: 'y', responsive: true, maintainAspectRatio: false,
                  plugins: {{ legend: {{ display: false }} }},
                  scales: {{ x: {{ min: 0, max: 100, title: {{ display: true, text: '% of isolates' }} }},
                             y: {{ ticks: {{ font: {{ size: 10 }} }} }} }} }}
    }});
  }}
}}

function renderCrisprSection(cm) {{
  if (!cm || cm.n_with_arrays === undefined) return '<p style="color:var(--muted);font-size:12px">No MINCED data.</p>';
  const bars = (cm.array_hist || []).map(b =>
    `<div style="display:flex;align-items:center;gap:6px;margin:2px 0;font-size:11px">
      <span style="width:16px;text-align:right;color:var(--muted)">${{b.bin}}</span>
      <div style="background:#16a085;height:12px;width:${{Math.round(b.count / Math.max(...(cm.array_hist||[{{count:1}}]).map(x=>x.count)) * 120)}}px"></div>
      <span style="color:var(--muted)">${{b.count}}</span></div>`).join('');
  return `<p style="font-size:12px;margin-bottom:8px">
    <b>${{cm.n_with_arrays}}</b> isolates (${{cm.pct}}%) have ≥1 CRISPR array ·
    median <b>${{cm.median_arrays}}</b> arrays · median <b>${{cm.median_spacers}}</b> spacers ·
    <b>${{cm.total_spacers}}</b> total spacers across all isolates</p>
    <p style="font-size:11px;color:var(--muted);margin-bottom:6px">Arrays per isolate distribution:</p>
    ${{bars}}`;
}}

// ── phenotypic AMR ────────────────────────────────────────────────────────
function renderAST() {{
  if (!HAS_AST) return;
  const el = document.getElementById('ast-content');
  const profile = STATS.ast_profile || [];
  const concordance = STATS.ast_concordance || [];
  const nIso = STATS.ast_n_isolates || 0;

  // Summary card
  const anyR = profile.reduce((s,d) => s + d.R, 0);
  const totalObs = profile.reduce((s,d) => s + d.n, 0);
  const topR = profile.length ? profile[0] : null;

  let html = `<div style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:20px">
    ${{[
      ['Isolates with AST data', nIso],
      ['Antibiotics tested', profile.length],
      ['Highest resistance', topR ? topR.label+' ('+topR.r_pct+'%)' : '—'],
    ].map(([l,v])=>`<div class="stat"><div class="val">${{v}}</div><div class="lbl">${{l}}</div></div>`).join('')}}
  </div>`;

  // Stacked S/I/R bar chart
  if (profile.length) {{
    html += `<h3 class="section-title">Resistance Profile (% S / I / R per antibiotic)</h3>
    <div style="position:relative;height:${{Math.max(260, profile.length * 28)}}px;margin-bottom:28px">
      <canvas id="chart-ast-profile"></canvas></div>`;
  }}

  // Concordance table
  if (concordance.length) {{
    html += `<h3 class="section-title" style="margin-top:8px">Genotype–Phenotype Concordance</h3>
    <p class="muted" style="margin-bottom:12px">Of isolates with a genomic AMR marker detected, what % are also phenotypically resistant?
    High concordance validates the AMR burden score. <em>False negatives</em> = phenotypically R without the genomic marker (acquired resistance not in AMRFinder DB, or expression effects).</p>
    <div style="overflow-x:auto"><table>
      <thead><tr>
        <th>AMR Class</th><th>Genomic+</th><th>With AST</th>
        <th>Pheno R</th><th>Concordance</th><th style="color:var(--muted)">False neg.</th>
      </tr></thead><tbody>
      ${{concordance.map(c => `<tr>
        <td><strong>${{c.label}}</strong></td>
        <td>${{c.geno_n}}</td>
        <td>${{c.has_ast}}</td>
        <td>${{c.pheno_r}}</td>
        <td><div style="display:flex;align-items:center;gap:8px">
          <div style="flex:0 0 80px;height:10px;background:#eee;border-radius:5px;overflow:hidden">
            <div style="width:${{c.pct}}%;height:100%;background:${{c.pct>=80?'#c0392b':c.pct>=50?'#e67e22':'#27ae60'}}"></div>
          </div>
          <strong>${{c.pct}}%</strong>
        </div></td>
        <td style="color:var(--muted)">${{c.false_neg}}</td>
      </tr>`).join('')}}
      </tbody>
    </table></div>`;
  }}

  el.innerHTML = html;

  // Draw stacked bar chart
  if (profile.length) {{
    new Chart(document.getElementById('chart-ast-profile'), {{
      type: 'bar',
      data: {{
        labels: profile.map(d => d.label),
        datasets: [
          {{ label: 'Susceptible', data: profile.map(d => d.s_pct), backgroundColor: '#27ae60' }},
          {{ label: 'Intermediate', data: profile.map(d => d.i_pct), backgroundColor: '#f39c12' }},
          {{ label: 'Resistant', data: profile.map(d => d.r_pct), backgroundColor: '#c0392b' }},
        ]
      }},
      options: {{
        indexAxis: 'y',
        responsive: true, maintainAspectRatio: false,
        plugins: {{ legend: {{ position: 'top' }}, tooltip: {{
          callbacks: {{ label: ctx => `${{ctx.dataset.label}}: ${{ctx.raw}}%` }}
        }} }},
        scales: {{
          x: {{ stacked: true, min: 0, max: 100, ticks: {{ callback: v => v+'%' }} }},
          y: {{ stacked: true }}
        }}
      }}
    }});
  }}
}}

// ── phage matching ────────────────────────────────────────────────────────
function renderMatching() {{
  if (!HAS_PHINDER) return;
  document.getElementById('phinder-tab-btn').style.display = '';

  // Group PHINDER phages by host organism
  const phagesByHost = {{}};
  PHINDER.forEach(p => {{
    const h = p.host || 'Unknown';
    (phagesByHost[h] = phagesByHost[h]||[]).push(p);
  }});

  // Group COMPASS isolates by organism
  const isolatesByOrg = {{}};
  RECORDS.forEach(r => {{
    const o = r.organism || 'Unknown';
    (isolatesByOrg[o] = isolatesByOrg[o]||[]).push(r);
  }});

  let html = '';
  Object.entries(isolatesByOrg).sort((a,b)=>b[1].length-a[1].length).forEach(([org, isos]) => {{
    // Find matching phages (case-insensitive genus match)
    const genus = org.split(' ')[0].toLowerCase();
    const matching = PHINDER.filter(p => p.host.toLowerCase().includes(genus));

    const p1 = isos.filter(i=>i.priority===1).length;
    const lr = isos.filter(i=>i.last_resort).length;

    html += `<div class="card" style="margin-bottom:14px">
      <div style="display:flex;align-items:baseline;gap:10px;margin-bottom:10px">
        <h3 style="text-transform:none;font-size:14px"><em>${{org}}</em></h3>
        <span style="font-size:12px;color:var(--muted)">${{isos.length}} isolates</span>
        ${{p1?`<span class="badge" style="background:#c0392b;color:#fff">${{p1}} Priority 1</span>`:''}}
        ${{lr?`<span class="badge" style="background:#fde8e8;color:#c0392b">${{lr}} last-resort</span>`:''}}

      </div>`;

    if (matching.length === 0) {{
      html += `<p style="font-size:12px;color:var(--muted)">No matching phages in PHINDER library for this organism.</p>`;
    }} else {{
      html += `<table><thead><tr><th>Phage ID</th><th>Lifestyle</th><th>Taxonomy</th><th>CheckV Quality</th><th>Genome (bp)</th></tr></thead><tbody>`;
      matching.forEach(p => {{
        html += `<tr><td style="font-family:monospace;font-size:11px">${{p.id}}</td>
          <td>${{p.lifestyle||'—'}}</td><td>${{p.taxonomy||'—'}}</td>
          <td>${{p.checkv||'—'}}</td><td>${{p.length?p.length.toLocaleString():'—'}}</td></tr>`;
      }});
      html += `</tbody></table>`;
    }}
    html += `</div>`;
  }});
  document.getElementById('matching-content').innerHTML = html;
}}

// ── init ──────────────────────────────────────────────────────────────────
window.addEventListener('DOMContentLoaded', () => {{
  renderStatsBar();
  renderOverview();
  populateOrganismFilter();
  renderCandidates();
  renderAMR();
  renderProphage();
  renderStrains();
  initExclusionOrgFilter();
  renderExclusion();
  renderDefense();
  if (HAS_AST) {{
    document.getElementById('ast-tab-btn').style.display = '';
    renderAST();
  }}
  if (HAS_PHINDER) {{
    document.getElementById('phinder-tab-btn').style.display = '';
    renderMatching();
  }}
}});
</script>
</body>
</html>
"""
    with open(out_path, 'w') as f:
        f.write(html)
    print(f'Wrote: {out_path}')

# ── main ──────────────────────────────────────────────────────────────────────

def parse_args():
    p = argparse.ArgumentParser(description='Build phage therapy viewer from COMPASS output')
    p.add_argument('--compass',  default=os.environ.get('COMPASS_TSV', 'compass_summary.tsv'),
                   help='Path to compass_summary.tsv')
    p.add_argument('--phinder', default=None,
                   help='Path to PHINDER summary TSV (optional, enables Phage Matching tab)')
    p.add_argument('--out', default='phage_therapy_viewer.html',
                   help='Output HTML path (default: phage_therapy_viewer.html)')
    p.add_argument('--resolve-names', action='store_true',
                   help='Query NCBI to resolve prophage accessions to organism names (requires internet, ~10s)')
    return p.parse_args()

def main():
    args = parse_args()
    if not os.path.exists(args.compass):
        sys.exit(f'ERROR: COMPASS summary not found: {args.compass}')
    records  = load_compass(args.compass)
    phinder  = load_phinder(args.phinder) if args.phinder else []
    stats    = summarize(records, resolve_names=args.resolve_names)
    build_html(records, phinder, stats, args.out)
    p1 = sum(1 for r in records if r['priority'] == 1)
    lr = sum(1 for r in records if r['last_resort'])
    print(f'Priority 1 candidates: {p1}')
    print(f'Last-resort resistance: {lr} ({100*lr/max(len(records),1):.1f}%)')
    print(f'MDR / high AMR burden:  {stats["mdr_n"]} ({100*stats["mdr_n"]/max(len(records),1):.1f}%)')
    print(f'Unique STs: {stats["unique_sts"]}')
    # Sample check — first record's key fields
    if records:
        r0 = records[0]
        print(f'[debug] sample[0]: mdr_status={r0["mdr_status"]!r} amr_score={r0["amr_score"]} amr_classes={r0["amr_classes"]!r}')

if __name__ == '__main__':
    main()
